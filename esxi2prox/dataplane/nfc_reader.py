"""Direct ESXi -> Proxmox HTTPS NFC reader (no VDDK required).

Reads VMDK byte ranges directly from an ESXi HttpNfcLease URL (opened on a
quiesced VM snapshot, so it works even while the source VM is powered on).
"""

from __future__ import annotations

import hashlib
import ssl
from typing import Optional
import urllib.request


class HttpNfcReader:
    """Reads VMDK byte ranges directly from ESXi over HTTPS port 443."""

    def __init__(
        self,
        nfc_url: str,
        thumbprint: Optional[str] = None,
        verify_ssl: bool = False,
        timeout: float = 60.0,
    ) -> None:
        self.nfc_url = nfc_url
        self.thumbprint = thumbprint
        self.verify_ssl = verify_ssl
        self.timeout = timeout
        self._ssl_ctx: Optional[ssl.SSLContext] = None

    def open(self, _vmdk_path: str = "") -> None:
        if not self.nfc_url:
            raise ValueError("nfc_url is required for HttpNfcReader")
        ctx = ssl.create_default_context() if self.verify_ssl else ssl._create_unverified_context()
        self._ssl_ctx = ctx

    def read_extent(self, offset: int, length: int) -> bytes:
        if self._ssl_ctx is None:
            raise RuntimeError("HttpNfcReader is not open")
        if offset < 0 or length <= 0:
            raise ValueError(f"Invalid extent offset={offset}, length={length}")

        end_byte = offset + length - 1
        req = urllib.request.Request(
            self.nfc_url,
            headers={"Range": f"bytes={offset}-{end_byte}"},
            method="GET",
        )
        with urllib.request.urlopen(req, context=self._ssl_ctx, timeout=self.timeout) as resp:
            status = getattr(resp, "status", 200)
            if status == 206:
                data = resp.read()
            elif status == 200:
                # Server ignored Range; skip to offset and read exact length
                remaining_skip = offset
                while remaining_skip > 0:
                    discard = resp.read(min(1024 * 1024, remaining_skip))
                    if not discard:
                        raise EOFError(f"Unexpected EOF skipping to offset {offset}")
                    remaining_skip -= len(discard)
                data = resp.read(length)
            else:
                raise IOError(f"Unexpected HTTP status {status} from ESXi NFC")

        if len(data) != length:
            raise IOError(
                f"HttpNfcReader length mismatch at offset={offset}: expected={length}, got={len(data)}"
            )
        return data

    def verify_thumbprint(self, der_cert: bytes) -> bool:
        if not self.thumbprint:
            return True
        digest = hashlib.sha1(der_cert).hexdigest().upper()
        formatted = ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))
        return formatted == self.thumbprint.upper()

    def close(self) -> None:
        self._ssl_ctx = None
