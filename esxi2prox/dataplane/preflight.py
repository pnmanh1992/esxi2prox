"""Pre-flight validation for Proxmox Data Plane: VDDK compatibility & direct ESXi network path."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
from typing import Any, Dict, List, Optional


DEFAULT_VDDK_PATHS = [
    "/usr/lib/vmware-vix-disklib/lib64/libvixDiskLib.so",
    "/opt/vmware-vix-disklib/lib64/libvixDiskLib.so",
    "/usr/local/lib/vmware-vix-disklib/lib64/libvixDiskLib.so",
]


def check_vddk(vddk_libdir: Optional[str] = None) -> Dict[str, Any]:
    """Validate VDDK shared library availability and symbol compatibility."""
    candidates: List[Path] = []
    if vddk_libdir:
        candidates.append(Path(vddk_libdir) / "libvixDiskLib.so")
        candidates.append(Path(vddk_libdir) / "lib64" / "libvixDiskLib.so")
    for p in DEFAULT_VDDK_PATHS:
        candidates.append(Path(p))

    found_lib: Optional[Path] = None
    for cand in candidates:
        if cand.exists():
            found_lib = cand
            break

    nbdkit_bin = shutil.which("nbdkit")
    if found_lib is None and not nbdkit_bin:
        return {
            "vddk_available": False,
            "vddk_version": None,
            "library_path": None,
            "error": "Neither libvixDiskLib.so nor nbdkit-vddk-plugin found on Proxmox node",
        }

    if found_lib is not None:
        try:
            lib = ctypes.CDLL(str(found_lib))
            has_init = hasattr(lib, "VixDiskLib_InitEx")
            has_read = hasattr(lib, "VixDiskLib_Read")
            if not (has_init and has_read):
                return {
                    "vddk_available": False,
                    "vddk_version": None,
                    "library_path": str(found_lib),
                    "error": "libvixDiskLib.so missing required VixDiskLib_InitEx/Read symbols",
                }
            return {
                "vddk_available": True,
                "vddk_version": found_lib.parent.parent.name,
                "library_path": str(found_lib),
                "error": None,
            }
        except OSError as exc:
            return {
                "vddk_available": False,
                "vddk_version": None,
                "library_path": str(found_lib),
                "error": f"Failed to load libvixDiskLib.so: {exc}",
            }

    # Fallback check: nbdkit vddk plugin
    try:
        proc = subprocess.run(
            [nbdkit_bin, "--dump-plugin", "vddk"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0:
            return {
                "vddk_available": True,
                "vddk_version": "nbdkit-vddk",
                "library_path": nbdkit_bin,
                "error": None,
            }
    except Exception as exc:
        return {
            "vddk_available": False,
            "vddk_version": None,
            "library_path": nbdkit_bin,
            "error": f"nbdkit vddk check failed: {exc}",
        }

    return {
        "vddk_available": False,
        "vddk_version": None,
        "library_path": None,
        "error": "VDDK validation failed",
    }


def check_tcp_port(host: str, port: int, timeout: float = 5.0) -> tuple[bool, Optional[str]]:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True, None
    except OSError as exc:
        return False, str(exc)


def check_tls_handshake(host: str, port: int, timeout: float = 5.0) -> tuple[bool, Optional[str]]:
    try:
        ctx = ssl._create_unverified_context()
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host):
                return True, None
    except Exception as exc:
        return False, str(exc)


def run_preflight(
    esxi_host: str, esxi_port: int = 443, vddk_libdir: Optional[str] = None
) -> Dict[str, Any]:
    errors: List[str] = []
    vddk_info = check_vddk(vddk_libdir)

    p443_ok, p443_err = check_tls_handshake(esxi_host, esxi_port)
    if not p443_ok:
        errors.append(f"Direct TLS to ESXi {esxi_host}:{esxi_port} failed: {p443_err}")

    p902_ok, p902_err = check_tcp_port(esxi_host, 902)

    vddk_ok = bool(vddk_info["vddk_available"])
    if vddk_ok and p443_ok and p902_ok:
        recommended_backend = "vddk"
        direct_ok = True
    elif p443_ok:
        # HttpNfcLease (ExportSnapshot) streams directly over ESXi port 443 without VDDK
        recommended_backend = "http_nfc"
        direct_ok = True
    else:
        recommended_backend = "none"
        direct_ok = False
        if not vddk_ok and vddk_info["error"]:
            errors.append(vddk_info["error"])
        if not p902_ok:
            errors.append(f"Direct NFC/NBDSSL port 902 to ESXi {esxi_host}:902 failed: {p902_err}")

    ok = direct_ok
    return {
        "ok": ok,
        "vddk_available": vddk_ok,
        "vddk_version": vddk_info.get("vddk_version"),
        "recommended_backend": recommended_backend,
        "esxi_reachable": p443_ok,
        "esxi_port_443_ok": p443_ok,
        "esxi_port_902_ok": p902_ok,
        "direct_path_verified": direct_ok,
        "details": {
            "vddk": vddk_info,
            "recommended_backend": recommended_backend,
            "hostname": socket.gethostname(),
            "pid": os.getpid(),
        },
        "errors": errors,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Proxmox Data Plane preflight check")
    parser.add_argument("--esxi-host", required=True)
    parser.add_argument("--esxi-port", type=int, default=443)
    parser.add_argument("--vddk-libdir", default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    result = run_preflight(args.esxi_host, args.esxi_port, args.vddk_libdir)
    if args.json:
        print(json.dumps(result))
    else:
        print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
