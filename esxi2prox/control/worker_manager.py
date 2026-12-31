"""Manages and monitors the Proxmox-side Data Plane worker over SSH.

Only exchanges JSON control commands, metadata, progress, and status.
Never relays disk data through the Ubuntu Control Plane.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional
import json

from esxi2prox.models import (
    DiskMigrationSpec,
    ESXiCredentials,
    ProxmoxCredentials,
    TransferProgress,
)


@dataclass
class PreflightResult:
    ok: bool
    vddk_available: bool
    vddk_version: Optional[str]
    esxi_reachable: bool
    esxi_port_443_ok: bool
    esxi_port_902_ok: bool
    direct_path_verified: bool
    details: Dict[str, Any]
    errors: List[str]
    recommended_backend: str = "http_nfc"


class WorkerManager:
    """Starts, monitors, and controls Data Plane workers on Proxmox via SSH."""

    def __init__(self, proxmox_creds: ProxmoxCredentials) -> None:
        self.creds = proxmox_creds
        self._ssh: Any = None

    def connect(self) -> None:
        import paramiko

        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        kwargs: Dict[str, Any] = {
            "hostname": self.creds.host,
            "port": self.creds.ssh_port,
            "username": self.creds.ssh_user,
        }
        if self.creds.ssh_key_path:
            kwargs["key_filename"] = self.creds.ssh_key_path
        elif self.creds.password:
            kwargs["password"] = self.creds.password
        client.connect(**kwargs)
        self._ssh = client

    def close(self) -> None:
        if self._ssh is not None:
            self._ssh.close()
            self._ssh = None

    def __enter__(self) -> "WorkerManager":
        self.connect()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _require_ssh(self) -> Any:
        if self._ssh is None:
            raise RuntimeError("WorkerManager SSH is not connected")
        return self._ssh

    def run_preflight(
        self, esxi_host: str, esxi_port: int = 443, vddk_libdir: Optional[str] = None
    ) -> PreflightResult:
        """Execute preflight validation directly on the Proxmox Data Plane host."""
        ssh = self._require_ssh()
        cmd = f"python3 -m esxi2prox.dataplane.preflight --esxi-host {esxi_host} --esxi-port {esxi_port} --json"
        if vddk_libdir:
            cmd += f" --vddk-libdir {vddk_libdir}"
        _, stdout, stderr = ssh.exec_command(cmd)
        out = stdout.read().decode("utf-8", errors="replace").strip()
        err = stderr.read().decode("utf-8", errors="replace").strip()
        exit_code = stdout.channel.recv_exit_status()
        if not out:
            return PreflightResult(
                ok=False,
                vddk_available=False,
                vddk_version=None,
                esxi_reachable=False,
                esxi_port_443_ok=False,
                esxi_port_902_ok=False,
                direct_path_verified=False,
                details={"stderr": err, "exit_code": exit_code},
                errors=[err or f"Preflight failed with exit code {exit_code}"],
            )
        data = json.loads(out)
        return PreflightResult(
            ok=bool(data.get("ok", False)),
            vddk_available=bool(data.get("vddk_available", False)),
            vddk_version=data.get("vddk_version"),
            recommended_backend=str(data.get("recommended_backend", "http_nfc")),
            esxi_reachable=bool(data.get("esxi_reachable", False)),
            esxi_port_443_ok=bool(data.get("esxi_port_443_ok", False)),
            esxi_port_902_ok=bool(data.get("esxi_port_902_ok", False)),
            direct_path_verified=bool(data.get("direct_path_verified", False)),
            details=data.get("details", {}),
            errors=list(data.get("errors", [])),
        )

    def run_transfer(
        self,
        job_id: str,
        esxi_creds: ESXiCredentials,
        thumbprint: str,
        vm_moref: str,
        snapshot_moref: str,
        disks: List[DiskMigrationSpec],
        vddk_libdir: Optional[str] = None,
        resume: bool = True,
        on_progress: Optional[Callable[[TransferProgress], None]] = None,
    ) -> List[TransferProgress]:
        """Start the Proxmox Data Plane worker and stream JSON progress updates."""
        ssh = self._require_ssh()
        payload = {
            "job_id": job_id,
            "esxi": {
                "host": esxi_creds.host,
                "port": esxi_creds.port,
                "username": esxi_creds.username,
                "password": esxi_creds.password,
                "thumbprint": thumbprint,
            },
            "vm_moref": vm_moref,
            "snapshot_moref": snapshot_moref,
            "vddk_libdir": vddk_libdir,
            "resume": resume,
            "disks": [d.to_dict() for d in disks],
        }

        use_vddk = any(d.backend.value == "vddk" for d in disks)
        if use_vddk:
            lib_dir = f"{vddk_libdir.rstrip('/')}/lib64" if vddk_libdir else "/usr/lib/vmware-vix-disklib/lib64"
            cmd = f"LD_LIBRARY_PATH={lib_dir} python3 -m esxi2prox.dataplane.worker --stdin-config"
        else:
            cmd = "python3 -m esxi2prox.dataplane.worker --stdin-config"

        stdin, stdout, stderr = ssh.exec_command(cmd)
        stdin.write(json.dumps(payload))
        stdin.channel.shutdown_write()

        latest: Dict[int, TransferProgress] = {}
        for raw_line in iter(stdout.readline, ""):
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("type") == "progress":
                prog = TransferProgress.from_dict(msg["data"])
                latest[prog.disk_key] = prog
                if on_progress:
                    on_progress(prog)
            elif msg.get("type") == "error":
                raise RuntimeError(f"Data Plane worker error: {msg.get('message')}")

        exit_code = stdout.channel.recv_exit_status()
        err_text = stderr.read().decode("utf-8", errors="replace").strip()
        if exit_code != 0:
            raise RuntimeError(
                f"Data Plane worker exited with {exit_code}: {err_text}"
            )
        return list(latest.values())
