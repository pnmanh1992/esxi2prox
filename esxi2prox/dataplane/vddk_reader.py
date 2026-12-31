"""VMware VDDK/NBDSSL direct reader running on the Proxmox Data Plane."""

from __future__ import annotations

import ctypes
from pathlib import Path
from typing import Optional

DEFAULT_VDDK_PATHS = [
    "/usr/lib/vmware-vix-disklib/lib64/libvixDiskLib.so",
    "/opt/vmware-vix-disklib/lib64/libvixDiskLib.so",
    "/usr/local/lib/vmware-vix-disklib/lib64/libvixDiskLib.so",
]


SECTOR_SIZE = 512
VIXDISKLIB_FLAG_OPEN_READ_ONLY = 1 << 2


class _VixDiskLibConnectParams(ctypes.Structure):
    _fields_ = [
        ("vmxSpec", ctypes.c_char_p),
        ("serverName", ctypes.c_char_p),
        ("thumbPrint", ctypes.c_char_p),
        ("privateUse", ctypes.c_long),
        ("credType", ctypes.c_int),
        ("userName", ctypes.c_char_p),
        ("password", ctypes.c_char_p),
        ("_creds_reserved", ctypes.c_void_p),
        ("port", ctypes.c_uint32),
        ("nfcHostPort", ctypes.c_uint32),
        ("vimApiVer", ctypes.c_char_p),
        ("reserved", ctypes.c_char * 8),
        ("state", ctypes.c_void_p),
        ("_spec_and_type", ctypes.c_uint8 * 128),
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

    def _check_err(self, err: int, op: str) -> None:
        if err == 0:
            return
        msg = f"code {err}"
        if self._lib is not None and hasattr(self._lib, "VixDiskLib_GetErrorText"):
            self._lib.VixDiskLib_GetErrorText.restype = ctypes.c_void_p
            ptr = self._lib.VixDiskLib_GetErrorText(ctypes.c_uint64(err), None)
            if ptr:
                text = ctypes.cast(ptr, ctypes.c_char_p).value
                if text:
                    msg = f"{err}: {text.decode('utf-8', errors='replace')}"
                if hasattr(self._lib, "VixDiskLib_FreeErrorText"):
                    self._lib.VixDiskLib_FreeErrorText(ctypes.c_void_p(ptr))
        raise RuntimeError(f"{op} failed ({msg})")

    def open(self, vmdk_path: str) -> None:
        lib_path = self._locate_lib()
        self._lib = ctypes.CDLL(str(lib_path))
        for fn in (
            "VixDiskLib_InitEx",
            "VixDiskLib_ConnectEx",
            "VixDiskLib_Open",
            "VixDiskLib_Read",
        ):
            getattr(self._lib, fn).restype = ctypes.c_uint64

        libdir_bytes = str(lib_path.parent.parent).encode("utf-8")
        err = self._lib.VixDiskLib_InitEx(6, 0, None, None, None, libdir_bytes, None)
        self._check_err(err, "VixDiskLib_InitEx")

        vmx_spec = f"moref={self.vm_moref}".encode("utf-8")
        server_b = self.esxi_host.encode("utf-8")
        thumb_b = self.thumbprint.encode("utf-8")
        user_b = self.username.encode("utf-8")
        pass_b = self.password.encode("utf-8")
        snap_b = self.snapshot_moref.encode("utf-8")

        has_alloc = hasattr(self._lib, "VixDiskLib_AllocateConnectParams")
        if has_alloc:
            self._lib.VixDiskLib_AllocateConnectParams.restype = ctypes.POINTER(
                _VixDiskLibConnectParams
            )
            params_ptr = self._lib.VixDiskLib_AllocateConnectParams()
            params = params_ptr.contents
        else:
            params = _VixDiskLibConnectParams()
            params_ptr = ctypes.pointer(params)

        try:
            params.vmxSpec = vmx_spec
            params.serverName = server_b
            params.thumbPrint = thumb_b
            params.credType = 1  # VIXDISKLIB_CRED_UID
            params.userName = user_b
            params.password = pass_b
            params.port = self.esxi_port
            params.nfcHostPort = 902

            err = self._lib.VixDiskLib_ConnectEx(
                params_ptr,
                ctypes.c_bool(True),
                snap_b,
                b"nbdssl",
                ctypes.byref(self._conn),
            )
            self._check_err(err, "VixDiskLib_ConnectEx")
        finally:
            if has_alloc and hasattr(self._lib, "VixDiskLib_FreeConnectParams"):
                self._lib.VixDiskLib_FreeConnectParams(params_ptr)

        err = self._lib.VixDiskLib_Open(
            self._conn,
            vmdk_path.encode("utf-8"),
            VIXDISKLIB_FLAG_OPEN_READ_ONLY,
            ctypes.byref(self._handle),
        )
        self._check_err(err, f"VixDiskLib_Open({vmdk_path})")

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
        self._check_err(err, f"VixDiskLib_Read(offset={offset}, len={length})")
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
