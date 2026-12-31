"""Proxmox VE API orchestration for the Control Plane."""

from __future__ import annotations

from typing import Any, Dict, List, Optional
import time

from esxi2prox.models import ProxmoxCredentials


class ProxmoxClient:
    """Orchestrates Proxmox VE API calls from the Ubuntu Control Plane."""

    def __init__(self, creds: ProxmoxCredentials) -> None:
        self.creds = creds
        self._api: Any = None

    def connect(self) -> None:
        from proxmoxer import ProxmoxAPI

        kwargs: Dict[str, Any] = {
            "host": self.creds.host,
            "user": self.creds.username,
            "port": self.creds.api_port,
            "verify_ssl": self.creds.verify_ssl,
        }
        if self.creds.token_name and self.creds.token_value:
            kwargs["token_name"] = self.creds.token_name
            kwargs["token_value"] = self.creds.token_value
        else:
            kwargs["password"] = self.creds.password
        self._api = ProxmoxAPI(**kwargs)

    def _require_api(self) -> Any:
        if self._api is None:
            raise RuntimeError("ProxmoxClient is not connected")
        return self._api

    def next_vmid(self) -> int:
        api = self._require_api()
        return int(api.cluster.nextid.get())

    def vm_exists(self, vmid: int, node: Optional[str] = None) -> bool:
        api = self._require_api()
        target_node = node or self.creds.node
        try:
            api.nodes(target_node).qemu(vmid).config.get()
            return True
        except Exception:
            return False

    def get_vm_config(self, vmid: int, node: Optional[str] = None) -> Dict[str, Any]:
        api = self._require_api()
        target_node = node or self.creds.node
        return dict(api.nodes(target_node).qemu(vmid).config.get())

    def _wait_for_task(
        self, upid: Any, node: Optional[str] = None, timeout: float = 120.0
    ) -> None:
        if not isinstance(upid, str) or not upid.startswith("UPID:"):
            return
        api = self._require_api()
        target_node = node or self.creds.node
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = api.nodes(target_node).tasks(upid).status.get()
            if status.get("status") == "stopped":
                exit_status = status.get("exitstatus")
                if exit_status != "OK":
                    raise RuntimeError(
                        f"Proxmox task {upid} failed: {exit_status}"
                    )
                return
            time.sleep(0.5)
        raise TimeoutError(f"Timed out waiting for Proxmox task {upid}")

    def create_target_vm(
        self,
        vmid: int,
        name: str,
        job_id: str,
        memory_mb: int = 4096,
        cores: int = 2,
        node: Optional[str] = None,
    ) -> None:
        api = self._require_api()
        target_node = node or self.creds.node
        tag = f"esxi2prox-job-{job_id}"
        description = f"esxi2prox_job_id={job_id};status=migrating"
        upid = api.nodes(target_node).qemu.post(
            vmid=vmid,
            name=name,
            memory=memory_mb,
            cores=cores,
            scsihw="virtio-scsi-single",
            ostype="l26",
            tags=tag,
            description=description,
        )
        self._wait_for_task(upid, target_node)

    def allocate_disk(
        self,
        vmid: int,
        slot: str,
        storage: str,
        size_bytes: int,
        node: Optional[str] = None,
    ) -> str:
        """Allocate a target disk on Proxmox storage and return its volume_id."""
        api = self._require_api()
        target_node = node or self.creds.node
        size_gb = max(1, (size_bytes + (1024**3 - 1)) // (1024**3))
        upid = api.nodes(target_node).qemu(vmid).config.put(
            **{slot: f"{storage}:{size_gb}"}
        )
        self._wait_for_task(upid, target_node)
        cfg = self.get_vm_config(vmid, target_node)
        disk_val = str(cfg.get(slot, ""))
        volume_id = disk_val.split(",")[0]
        return volume_id

    def mark_vm_completed(self, vmid: int, job_id: str, node: Optional[str] = None) -> None:
        api = self._require_api()
        target_node = node or self.creds.node
        api.nodes(target_node).qemu(vmid).config.put(
            description=f"esxi2prox_job_id={job_id};status=completed"
        )

    def list_storage_volumes(
        self, storage: str, node: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        api = self._require_api()
        target_node = node or self.creds.node
        return list(api.nodes(target_node).storage(storage).content.get())

    def delete_vm(
        self, vmid: int, node: Optional[str] = None, purge: bool = True
    ) -> None:
        api = self._require_api()
        target_node = node or self.creds.node
        upid = api.nodes(target_node).qemu(vmid).delete(
            purge=1 if purge else 0,
            **{"destroy-unreferenced-disks": 1},
        )
        self._wait_for_task(upid, target_node)

    def delete_volume(
        self, storage: str, volume_id: str, node: Optional[str] = None
    ) -> None:
        api = self._require_api()
        target_node = node or self.creds.node
        api.nodes(target_node).storage(storage).content(volume_id).delete()
