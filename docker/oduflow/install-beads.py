"""Install the Beads CLI (bd) into /usr/local/bin during the image build.

Usage: python3 install-beads.py <version|latest>

"latest" resolves the newest stable GitHub release through the
/releases/latest redirect, which never points at a pre-release. The archive is
verified against the release's checksums.txt and only the regular file named
"bd" is taken from it.
"""

import hashlib
import io
import platform
import re
import sys
import tarfile
import urllib.request

BASE = "https://github.com/steveyegge/beads/releases"
TARGET = "/usr/local/bin/bd"


def fetch(url: str, timeout: int = 60) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return response.read()


def main() -> None:
    version = sys.argv[1].removeprefix("v") if len(sys.argv) > 1 else "latest"
    if version == "latest":
        with urllib.request.urlopen(BASE + "/latest", timeout=60) as response:
            match = re.search(r"/releases/tag/v?(\d+\.\d+\.\d+)$", response.geturl())
        if not match:
            sys.exit("Could not resolve the latest Beads release")
        version = match.group(1)
    arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}[
        platform.machine().lower()
    ]
    asset = f"beads_{version}_linux_{arch}.tar.gz"
    url = f"{BASE}/download/v{version}/"
    sums = fetch(url + "checksums.txt").decode()
    expected = next(
        (line.split()[0] for line in sums.splitlines() if line.endswith(" " + asset)),
        None,
    )
    if not expected:
        sys.exit(f"No checksum published for {asset}")
    data = fetch(url + asset, timeout=300)
    if hashlib.sha256(data).hexdigest() != expected:
        sys.exit(f"{asset}: sha256 mismatch")
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        member = next(
            (m for m in archive if m.isreg() and m.name.split("/")[-1] == "bd"), None
        )
        source = archive.extractfile(member) if member else None
        if source is None:
            sys.exit(f"{asset} contains no bd executable")
        with open(TARGET, "wb") as out:
            out.write(source.read())
    print(f"Installed Beads {version} ({arch})")


if __name__ == "__main__":
    main()
