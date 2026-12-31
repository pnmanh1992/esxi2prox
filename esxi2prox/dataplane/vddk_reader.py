"""VMware VDDK/NBDSSL direct reader running on the Proxmox Data Plane."""

from __future__ import annotations

import ctypes
from pathlib import Path
from typing import Optional

from esxi2prox.dataplane.preflight import DEFAULT_VDDK_PATHS


SECTOR_SIZE = 512
VIXDISKLIB_FLAG_OPEN_READ_ONLY = 1 << 2


class _VixDiskLibConnectParams(ctypes.Structure):
    _fields_ = [
        ("vmxSpec", ctypes.c_char_p),
        ("serverName", ctypes.c_char_p),
        ("credType", ctypes.c_int),
        ("userName", ctypes.c_char_p),
        ("password", ctypes.c_char_p),
        ("port", ctypes.c_uint32),
        ("nfcHostPort", ctypes.c_uint32),
        ("thumbPrint", ctypes.c_char_p),
    ]


class VDDKReader:
    """Reads VMDK byte ranges directly from ESXi over NBDSSL using libvixDiskLib."""

    def __init__(
        self,
        esxi_host: str,
        esxi_port: int,
        username: str,
        password: str,
        thumbprint: str,
        vm_moref: str,
        snapshot_moref: str,
        vddk_libdir: Optional[str] = None,
    ) -> None:
        self.esxi_host = esxi_host
        self.esxi_port = esxi_port
        self.username = username
        self.password = password
        self.thumbprint = thumbprint
        self.vm_moref = vm_moref
        self.snapshot_moref = snapshot_moref
        self.vddk_libdir = vddk_libdir
        self._lib: Optional[ctypes.CDLL] = None
        self._conn = ctypes.c_void_p()
        self._handle = ctypes.c_void_p()

    def _locate_lib(self) -> Path:
        candidates = []
        if self.vddk_libdir:
            candidates.append(Path(self.vddk_libdir) / "libvixDiskLib.so")
            candidates.append(Path(self.vddk_libdir) / "lib64" / "libvixDiskLib.so")
        candidates.extend(Path(p) for p in DEFAULT_VDDK_PATHS)
        for cand in candidates:
            if cand.exists():
                return cand
        raise FileNotFoundError("libvixDiskLib.so not found on Proxmox Data Plane node")

    def open(self, vmdk_path: str) -> None:
        lib_path = self._locate_lib()
        self._lib = ctypes.CDLL(str(lib_path))

        libdir_bytes = str(lib_path.parent).encode("utf-8")
        err = self._lib.VixDiskLib_InitEx(7, 0, None, None, None, libdir_bytes, None)
        if err != 0:
            raise RuntimeError(f"VixDiskLib_InitEx failed with code {err}")

        vmx_spec = f"moref={self.vm_moref}".encode("utf-8")
        params = _VixDiskLibConnectParams(
            vmxSpec=vmx_spec,
            serverName=self.esxi_host.encode("utf-8"),
            credType=1,  # VIXDISKLIB_CRED_UID
            userName=self.username.encode("utf-8"),
            password=self.password.encode("utf-8"),
            port=self.esxi_port,
            nfcHostPort=902,
            thumbPrint=self.thumbprint.encode("utf-8"),
        )
        err = self._lib.VixDiskLib_ConnectEx(
            ctypes.byref(params),
            True,
            self.snapshot_moref.encode("utf-8"),
            b"nbdssl",
            ctypes.byref(self._conn),
        )
        if err != 0:
            raise RuntimeError(f"VixDiskLib_ConnectEx failed with code {err}")

        err = self._lib.VixDiskLib_Open(
            self._conn,
            vmdk_path.encode("utf-8"),
            VIXDISKLIB_FLAG_OPEN_READ_ONLY,
            ctypes.byref(self._handle),
        )
        if err != 0:
            raise RuntimeError(f"VixDiskLib_Open({vmdk_path}) failed with code {err}")

    def read_extent(self, offset: int, length: int) -> bytes:
        if self._lib is None or not self._handle:
            raise RuntimeError("VDDKReader is not open")
        if offset % SECTOR_SIZE != 0 or length % SECTOR_SIZE != 0:
            raise ValueError(
                f"Offset ({offset}) and length ({length}) must be 512-byte sector aligned"
            )
        start_sector = offset // SECTOR_SIZE
        num_sectors = length // SECTOR_SIZE
        buf = (ctypes.c_ubyte * length)()
        err = self._lib.VixDiskLib_Read(
            self._handle,
            ctypes.c_uint64(start_sector),
            ctypes.c_uint64(num_sectors),
            buf,
        )
        if err != 0:
            raise RuntimeError(
                f"VixDiskLib_Read(offset={offset}, len={length}) failed with code {err}"
            )
        return bytes(buf)

    def close(self) -> None:
        if self._lib is not None:
            if self._handle:
                self._lib.VixDiskLib_Close(self._handle)
                self._handle = ctypes.c_void_p()
            if self._conn:
                self._lib.VixDiskLib_Disconnect(self._conn)
                self._conn = ctypes.c_void_p()
            self._lib.VixDiskLib_Exit()
            self._lib = None
