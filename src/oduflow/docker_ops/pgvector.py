"""Compatibility with pg_dump metadata for the admin-owned vector extension."""

from __future__ import annotations

import gzip
import re

# pg_dump emits a separate TOC entry for the extension's comment. Other
# comments, including ones on user objects called "vector", must be restored.
_VECTOR_TOC_COMMENT = (
    r"/^[0-9]+; [0-9]+ [0-9]+ COMMENT - EXTENSION vector[[:space:]]*$/d"
)


def archive_command(
    tool: list[str], archive: str, *, gzipped: bool = False
) -> list[str]:
    """Run pg_restore with just the vector extension comment left out."""
    listing = 'pg_restore --list "$archive"'
    restore = '"$@" --use-list="$toc" "$archive"'
    if gzipped:
        # --list closes stdin once it has read the header and TOC. Check the
        # whole gzip stream (including its checksum) during the actual load.
        listing = '(set +o pipefail; gzip -dc "$archive" | pg_restore --list)'
        restore = 'gzip -dc "$archive" | "$@" --use-list="$toc"'
    script = (
        "set -eo pipefail\narchive=$1\nshift\ntoc=$(mktemp)\n"
        "trap 'rm -f \"$toc\"' EXIT\n"
        f"{listing} | sed -E '{_VECTOR_TOC_COMMENT}' > \"$toc\"\n{restore}"
    )
    return ["bash", "-c", script, "pg_restore", archive, *tool]


_VECTOR_COMMENT = re.compile(
    rb"""\s*COMMENT ON EXTENSION (?:vector|"vector") IS (?:'(?:[^']|'')*'|NULL);\s*"""
)


def only_dump_comments(path: str, numbers: set[int], *, gzipped: bool) -> bool:
    """Check all ownership errors in one pass, even for compressed SQL dumps."""
    if not numbers:
        return True
    remaining = numbers.copy()
    opener = gzip.open if gzipped else open
    with opener(path, "rb") as dump:
        for number, line in enumerate(dump, 1):
            if number in remaining:
                if not _VECTOR_COMMENT.fullmatch(line):
                    return False
                remaining.remove(number)
                if not remaining:
                    return True
    return False
