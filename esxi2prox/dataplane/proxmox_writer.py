"""Direct Proxmox storage writer with offset/length and SHA-256 verification."""

from __future__ import annotations

import hashlib
import os
import subprocess
from typing import Optional


class ProxmoxStorageWriter:
    """Writes blocks directly to Proxmox storage devices/files on the target node."""

    def __init__(self, volume_id: str, device_path: Optional[str] = None) -> None:
        self.volume_id = volume_id
        self.device_path = device_path or self.resolve_volume_path(volume_id)
        self._fd: Optional[int] = None

    @staticmethod
    def resolve_volume_path(volume_id: str) -> str:
        """Resolve a Proxmox volume ID (e.g. local-lvm:vm-100-disk-0) via pvesm path."""
        clean_env = {k: v for k, v in os.environ.items() if k != "LD_LIBRARY_PATH"}
        proc = subprocess.run(
            ["pvesm", "path", volume_id],
            capture_output=True,
            text=True,
            env=clean_env,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"pvesm path {volume_id} failed (rc={proc.returncode}): "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        path = proc.stdout.strip()
        if not path:
            raise RuntimeError(f"pvesm path returned empty path for {volume_id}")
        return path

    def open(self) -> None:
        flags = os.O_RDWR
        if not os.path.exists(self.device_path):
            raise FileNotFoundError(f"Proxmox target path not found: {self.device_path}")
        self._fd = os.open(self.device_path, flags)

    def write_and_verify(
        self,
        offset: int,
        data: bytes,
        expected_sha256: Optional[str] = None,
        do_fsync: bool = True,
        readback: bool = True,
    ) -> str:
        if self._fd is None:
            raise RuntimeError("ProxmoxStorageWriter is not open")
        if offset < 0 or len(data) == 0:
            raise ValueError(f"Invalid write extent: offset={offset}, len={len(data)}")

        source_hash = expected_sha256 or hashlib.sha256(data).hexdigest()

        written = 0
        view = memoryview(data)
        while written < len(data):
            n = os.pwrite(self._fd, view[written:], offset + written)
            if n <= 0:
                raise OSError(f"Short pwrite at offset {offset + written}")
            written += n

        if do_fsync:
            os.fsync(self._fd)

        if not readback:
            return source_hash

        # Read-back verification to guarantee written block integrity
        readback_buf = bytearray()
        remaining = len(data)
        pos = offset
        while remaining > 0:
            chunk = os.pread(self._fd, remaining, pos)
            if not chunk:
                raise OSError(f"Unexpected EOF during read-back verify at {pos}")
            readback_buf.extend(chunk)
            pos += len(chunk)
            remaining -= len(chunk)

        actual_hash = hashlib.sha256(readback_buf).hexdigest()
        if actual_hash != source_hash:
            raise IOError(
                f"Integrity mismatch at offset={offset} len={len(data)}: "
                f"expected={source_hash} actual={actual_hash}"
            )
        return actual_hash

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.fsync(self._fd)
            finally:
                os.close(self._fd)
                self._fd = None

    def __enter__(self) -> "ProxmoxStorageWriter":
        self.open()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()
