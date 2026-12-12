"""Thin boto3 wrapper for the backup subsystem.

One S3 client shape for everything backup-related: the chunkstore's S3
backend (thousands of small HEAD/PUT/CopyObject calls — the reason this is
boto3 and not an ``aws`` CLI shell-out), streaming multipart uploads for
pg_dump snapshots, and the health check's HeadBucket.
"""

from __future__ import annotations

import datetime
import logging
import re
from collections.abc import Iterator
from typing import Any

from oduflow.settings import BackupSettings

logger = logging.getLogger("oduflow")

# S3 multipart minimum part size is 5 MiB; start with 16 MiB parts.
_PART_SIZE = 16 * 1024 * 1024
_PART_SIZE_MAX = 256 * 1024 * 1024


def _part_size(part_number: int) -> int:
    """Part size for a stream of unknown total length.

    S3 caps an object at 10,000 parts, so fixed 16 MiB parts silently cap a
    streaming backup at ~156 GiB — the 10,001st upload_part fails mid-backup.
    The size doubles every 1000 parts instead (16, 32, 64, 128, then 256 MiB),
    which covers ~1.7 TiB within the part limit while small backups keep the
    exact 16 MiB behaviour and the in-memory buffer stays <= 256 MiB.
    """
    return min(_PART_SIZE_MAX, _PART_SIZE << ((part_number - 1) // 1000))


def make_client(backup: BackupSettings, *, probe: bool = False) -> Any:
    import boto3
    from botocore.config import Config

    kwargs: dict[str, Any] = {
        "aws_access_key_id": backup.access_key,
        "aws_secret_access_key": backup.secret_key,
        "config": Config(
            connect_timeout=2 if probe else 60,
            read_timeout=3 if probe else 60,
            retries={"max_attempts": 0 if probe else 3, "mode": "standard"},
            # Parallel chunk uploads must not starve on the connection
            # pool (botocore's default is 10 < upload_threads).
            max_pool_connections=max(10, backup.upload_threads + 4),
            s3={"addressing_style": "path"} if backup.endpoint else {},
        ),
    }
    if backup.region:
        kwargs["region_name"] = backup.region
    if backup.endpoint:
        kwargs["endpoint_url"] = backup.endpoint
    return boto3.client("s3", **kwargs)


def check_s3(backup: BackupSettings) -> dict[str, Any]:
    """HeadBucket health probe. Returns {"ok": bool, "error": str}."""
    try:
        make_client(backup, probe=True).head_bucket(Bucket=backup.bucket)
        return {"ok": True, "error": ""}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


class S3Storage:
    """chunkstore Storage protocol over an S3 bucket prefix."""

    def __init__(self, backup: BackupSettings, prefix: str, client: Any = None):
        self.bucket = backup.bucket
        self.prefix = prefix.strip("/")
        self.client = client or make_client(backup)

    def _key(self, key: str) -> str:
        return f"{self.prefix}/{key}" if self.prefix else key

    def exists(self, key: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=self._key(key))
            return True
        except self.client.exceptions.ClientError as exc:
            code = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code == 404:
                return False
            raise

    def get(self, key: str) -> bytes:
        resp = self.client.get_object(Bucket=self.bucket, Key=self._key(key))
        data: bytes = resp["Body"].read()
        return data

    def put(self, key: str, data: bytes) -> None:
        self.client.put_object(Bucket=self.bucket, Key=self._key(key), Body=data)

    def put_if_absent(self, key: str, data: bytes) -> bool:
        """Create-only PutObject (``If-None-Match: *``); False if *key* exists.

        AWS S3 (and recent MinIO/R2) honour the conditional write. Backends or
        SDKs without it fall back to exists()+put — the racy pre-conditional
        behaviour, kept so a conservative store cannot break backups outright.
        """
        from botocore.exceptions import ParamValidationError

        try:
            self.client.put_object(
                Bucket=self.bucket, Key=self._key(key), Body=data, IfNoneMatch="*"
            )
            return True
        except ParamValidationError:
            pass  # SDK too old to know the parameter — fall back below.
        except self.client.exceptions.ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code == "PreconditionFailed" or status == 412:
                return False
            # A concurrent conditional write on the same key: someone else is
            # creating it right now — treat as "already exists" and re-read.
            if code == "ConditionalRequestConflict" or status == 409:
                return False
            if code not in ("NotImplemented", "InvalidArgument", "InvalidRequest"):
                raise
            logger.warning(
                "S3 backend does not support conditional writes (%s); "
                "falling back to exists()+put for %s",
                code,
                key,
            )
        if self.exists(key):
            return False
        self.put(key, data)
        return True

    def list(self, prefix: str) -> list[str]:
        full_prefix = self._key(prefix)
        keys: list[str] = []
        paginator = self.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=full_prefix):
            for obj in page.get("Contents", []):
                key = obj["Key"]
                if self.prefix:
                    key = key[len(self.prefix) + 1 :]
                keys.append(key)
        return sorted(keys)

    def abort_stale_dumps(self, before: datetime.datetime) -> None:
        """Clean up after a crash. Some stores lack multipart listing rights."""
        prefix = self._key("db/")
        try:
            pages = self.client.get_paginator("list_multipart_uploads")
            for page in pages.paginate(Bucket=self.bucket, Prefix=prefix):
                for upload in page.get("Uploads", []):
                    if upload["Initiated"] < before and re.fullmatch(
                        re.escape(prefix) + r"[0-9]{8}T[0-9]{6}Z\.pgdump", upload["Key"]
                    ):
                        self.client.abort_multipart_upload(
                            Bucket=self.bucket,
                            Key=upload["Key"],
                            UploadId=upload["UploadId"],
                        )
        except Exception:
            logger.warning(
                "Failed to clean up stale multipart database uploads", exc_info=True
            )

    def rename(self, src: str, dst: str) -> None:
        # S3 has no rename: CopyObject + DeleteObject (fossilization path).
        self.client.copy_object(
            Bucket=self.bucket,
            Key=self._key(dst),
            CopySource={"Bucket": self.bucket, "Key": self._key(src)},
        )
        self.client.delete_object(Bucket=self.bucket, Key=self._key(src))

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=self._key(key))


def multipart_upload_stream(
    client: Any,
    bucket: str,
    key: str,
    frames: Iterator[bytes],
) -> int:
    """Stream an unbounded byte iterator into S3 as a multipart upload.

    Buffers frames into parts sized by :func:`_part_size` (16 MiB growing to
    256 MiB, no temp disk) so long streams never hit S3's 10,000-part cap.
    Returns total bytes. Aborts the multipart upload on any failure so no
    orphaned parts accrue storage costs.
    """
    upload = client.create_multipart_upload(Bucket=bucket, Key=key)
    upload_id = upload["UploadId"]
    parts: list[dict[str, Any]] = []
    total = 0
    buffer = bytearray()
    try:
        part_number = 1

        def _flush_part() -> None:
            nonlocal part_number
            if not buffer:
                return
            resp = client.upload_part(
                Bucket=bucket,
                Key=key,
                PartNumber=part_number,
                UploadId=upload_id,
                Body=bytes(buffer),
            )
            parts.append({"ETag": resp["ETag"], "PartNumber": part_number})
            part_number += 1
            buffer.clear()

        for frame in frames:
            if not frame:
                continue
            buffer.extend(frame)
            total += len(frame)
            if len(buffer) >= _part_size(part_number):
                _flush_part()
        _flush_part()
        if not parts:
            # Zero-byte stream: complete_multipart_upload needs >= 1 part.
            client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)
            client.put_object(Bucket=bucket, Key=key, Body=b"")
            return 0
        client.complete_multipart_upload(
            Bucket=bucket,
            Key=key,
            UploadId=upload_id,
            MultipartUpload={"Parts": parts},
        )
        return total
    except BaseException:
        try:
            client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)
        except Exception:
            logger.warning("Could not abort multipart upload %s", key)
        raise
