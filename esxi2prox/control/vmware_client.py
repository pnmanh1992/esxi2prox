"""VMware vSphere/ESXi API orchestration for the Control Plane.

Only exchanges metadata, snapshots, CBT extent lists, and commands.
Never reads or relays VMDK disk data.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional
import hashlib
import ssl
import socket

from esxi2prox.models import DiskExtent, ESXiCredentials, TransferMode


@dataclass
class VMwareDiskInfo:
    disk_key: int
    label: str
    vmdk_path: str
    size_bytes: int
    cbt_enabled: bool
    change_id: Optional[str] = None


@dataclass
class VMwareSnapshotInfo:
    name: str
    moref: str
    description: str
    create_time: str


class NfcLeaseSession:
    """Manages an active VMware HttpNfcLease on the Control Plane (keepalive/complete)."""

    def __init__(self, lease: Any, disk_urls: Dict[str, str]) -> None:
        self.lease = lease
        self.disk_urls = disk_urls

    def url_for_disk(self, disk_key: int) -> Optional[str]:
        key_str = str(disk_key)
        if key_str in self.disk_urls:
            return self.disk_urls[key_str]
        for k, url in self.disk_urls.items():
            if key_str in k:
                return url
        if len(self.disk_urls) == 1:
            return next(iter(self.disk_urls.values()))
        return None

    def keepalive(self, percent: int) -> None:
        self.lease.HttpNfcLeaseProgress(max(0, min(99, int(percent))))

    def complete(self) -> None:
        self.lease.HttpNfcLeaseProgress(100)
        self.lease.HttpNfcLeaseComplete()

    def abort(self) -> None:
        try:
            self.lease.HttpNfcLeaseAbort()
        except Exception:
            pass


def _ensure_ssl_wrap_socket() -> None:
    """Compatibility shim for older apt-packaged pyVmomi on Python 3.12+."""
    if hasattr(ssl, "wrap_socket"):
        return

    def _wrap_socket(
        sock: socket.socket,
        keyfile: Optional[str] = None,
        certfile: Optional[str] = None,
        server_side: bool = False,
        cert_reqs: int = ssl.CERT_NONE,
        ssl_version: int = ssl.PROTOCOL_TLS_CLIENT,
        ca_certs: Optional[str] = None,
        do_handshake_on_connect: bool = True,
        suppress_ragged_eofs: bool = True,
        ciphers: Optional[str] = None,
    ) -> ssl.SSLSocket:
        ctx = ssl.SSLContext(
            ssl.PROTOCOL_TLS_SERVER if server_side else ssl.PROTOCOL_TLS_CLIENT
        )
        ctx.check_hostname = False
        ctx.verify_mode = cert_reqs
        if certfile:
            ctx.load_cert_chain(certfile=certfile, keyfile=keyfile)
        if ca_certs:
            ctx.load_verify_locations(cafile=ca_certs)
        if ciphers:
            ctx.set_ciphers(ciphers)
        return ctx.wrap_socket(
            sock,
            server_side=server_side,
            do_handshake_on_connect=do_handshake_on_connect,
            suppress_ragged_eofs=suppress_ragged_eofs,
        )

    ssl.wrap_socket = _wrap_socket  # type: ignore[attr-defined]


class VMwareClient:
    """Orchestrates VMware API calls from the Ubuntu Control Plane."""

    def __init__(self, creds: ESXiCredentials) -> None:
        self.creds = creds
        self._si: Any = None

    def connect(self) -> None:
        _ensure_ssl_wrap_socket()
        from pyVim.connect import SmartConnect
        from pyVmomi import vim  # noqa: F401

        context = None
        if not self.creds.verify_ssl:
            context = ssl._create_unverified_context()
        self._si = SmartConnect(
            host=self.creds.host,
            user=self.creds.username,
            pwd=self.creds.password,
            port=self.creds.port,
            sslContext=context,
        )

    def disconnect(self) -> None:
        if self._si is not None:
            from pyVim.connect import Disconnect

            Disconnect(self._si)
            self._si = None

    def __enter__(self) -> "VMwareClient":
        self.connect()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.disconnect()

    def _require_si(self) -> Any:
        if self._si is None:
            raise RuntimeError("VMwareClient is not connected")
        return self._si

    def get_esxi_thumbprint(self) -> str:
        """Fetch SHA-1 thumbprint of the ESXi/vCenter host for VDDK verification."""
        if self.creds.thumbprint:
            return self.creds.thumbprint
        ctx = ssl._create_unverified_context()
        with socket.create_connection((self.creds.host, self.creds.port), timeout=10) as sock:
            with ctx.wrap_socket(sock, server_hostname=self.creds.host) as ssock:
                der_cert = ssock.getpeercert(binary_form=True)
        digest = hashlib.sha1(der_cert).hexdigest().upper()
        return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))

    def find_vm(self, vm_name: str) -> Any:
        from pyVmomi import vim

        si = self._require_si()
        content = si.RetrieveContent()
        view = content.viewManager.CreateContainerView(
            content.rootFolder, [vim.VirtualMachine], True
        )
        try:
            for vm in view.view:
                if vm.name == vm_name:
                    return vm
        finally:
            view.Destroy()
        raise LookupError(f"VMware VM not found: {vm_name}")

    def get_vm_moref(self, vm: Any) -> str:
        return str(vm._moId)

    def is_vm_powered_on(self, vm: Any) -> bool:
        from pyVmomi import vim

        return vm.runtime.powerState == vim.VirtualMachine.PowerState.poweredOn

    def ensure_cbt_enabled(self, vm: Any) -> bool:
        """Enable Changed Block Tracking (CBT) on the VM if not already enabled."""
        if getattr(vm.config, "changeTrackingEnabled", False):
            return False
        from pyVmomi import vim

        spec = vim.vm.ConfigSpec(changeTrackingEnabled=True)
        task = vm.ReconfigVM_Task(spec)
        self._wait_for_task(task)
        return True

    def list_disks(self, vm: Any) -> List[VMwareDiskInfo]:
        from pyVmomi import vim

        disks: List[VMwareDiskInfo] = []
        cbt_enabled = bool(getattr(vm.config, "changeTrackingEnabled", False))
        for dev in vm.config.hardware.device:
            if isinstance(dev, vim.vm.device.VirtualDisk):
                backing = dev.backing
                vmdk_path = getattr(backing, "fileName", "")
                change_id = getattr(backing, "changeId", None)
                disks.append(
                    VMwareDiskInfo(
                        disk_key=int(dev.key),
                        label=str(dev.deviceInfo.label),
                        vmdk_path=vmdk_path,
                        size_bytes=int(dev.capacityInBytes),
                        cbt_enabled=cbt_enabled,
                        change_id=change_id,
                    )
                )
        return disks

    def create_migration_snapshot(self, vm: Any, job_id: str) -> VMwareSnapshotInfo:
        snap_name = f"esxi2prox-job-{job_id}"
        description = f"esxi2prox migration snapshot for {job_id}"
        task = vm.CreateSnapshot_Task(
            name=snap_name,
            description=description,
            memory=False,
            quiesce=True,
        )
        snap = self._wait_for_task(task)
        return VMwareSnapshotInfo(
            name=snap_name,
            moref=str(snap._moId),
            description=description,
            create_time=str(getattr(snap.config, "createTime", "")),
        )

    def query_extents(
        self,
        vm: Any,
        snapshot_moref: str,
        disk_key: int,
        size_bytes: int,
        previous_change_id: Optional[str] = None,
        chunk_size: int = 16 * 1024 * 1024,
    ) -> tuple[TransferMode, List[DiskExtent], Optional[str]]:
        """Query CBT changed areas or fall back to full-disk chunked extents."""
        snap_obj = self._find_snapshot_by_moref(vm, snapshot_moref)
        if snap_obj is None:
            raise LookupError(f"Snapshot {snapshot_moref} not found on VM {vm.name}")

        cbt_enabled = bool(getattr(vm.config, "changeTrackingEnabled", False))
        new_change_id: Optional[str] = None
        for dev in snap_obj.config.hardware.device:
            if getattr(dev, "key", None) == disk_key:
                new_change_id = getattr(dev.backing, "changeId", None)
                break

        if cbt_enabled and previous_change_id:
            changed = vm.QueryChangedDiskAreas(
                snapshot=snap_obj,
                deviceKey=disk_key,
                startOffset=0,
                changeId=previous_change_id,
            )
            extents = [
                DiskExtent(offset=int(area.start), length=int(area.length))
                for area in (changed.changedArea or [])
                if int(area.length) > 0
            ]
            return TransferMode.CBT_INCREMENTAL, extents, new_change_id

        # Full disk extents (aligned chunk_size)
        extents: List[DiskExtent] = []
        offset = 0
        while offset < size_bytes:
            length = min(chunk_size, size_bytes - offset)
            extents.append(DiskExtent(offset=offset, length=length))
            offset += length
        return TransferMode.FULL, extents, new_change_id

    def list_snapshots(self, vm: Any) -> List[VMwareSnapshotInfo]:
        results: List[VMwareSnapshotInfo] = []
        if not vm.snapshot or not vm.snapshot.rootSnapshotList:
            return results

        def _walk(nodes: List[Any]) -> None:
            for node in nodes:
                results.append(
                    VMwareSnapshotInfo(
                        name=str(node.name),
                        moref=str(node.snapshot._moId),
                        description=str(node.description or ""),
                        create_time=str(node.createTime),
                    )
                )
                if node.childSnapshotList:
                    _walk(node.childSnapshotList)

        _walk(vm.snapshot.rootSnapshotList)
        return results

    def remove_snapshot(self, vm: Any, snapshot_moref: str, consolidate: bool = True) -> None:
        snap = self._find_snapshot_by_moref(vm, snapshot_moref)
        if snap is None:
            raise LookupError(f"Snapshot {snapshot_moref} not found")
        task = snap.RemoveSnapshot_Task(removeChildren=False, consolidate=consolidate)
        self._wait_for_task(task)

    def consolidate_disks(self, vm: Any) -> None:
        if getattr(vm.runtime, "consolidationNeeded", False):
            task = vm.ConsolidateVMDisks_Task()
            self._wait_for_task(task)

    def get_snapshot_disk_paths(self, vm: Any, snapshot_moref: str) -> Dict[int, str]:
        """Return frozen VMDK datastore paths for each disk at the given snapshot."""
        snap_obj = self._find_snapshot_by_moref(vm, snapshot_moref)
        if snap_obj is None:
            raise LookupError(f"Snapshot {snapshot_moref} not found on VM {vm.name}")
        paths: Dict[int, str] = {}
        for dev in snap_obj.config.hardware.device:
            backing = getattr(dev, "backing", None)
            file_name = getattr(backing, "fileName", None)
            if file_name and getattr(dev, "key", None) is not None:
                paths[int(dev.key)] = str(file_name)
        return paths

    def open_snapshot_nfc_lease(self, vm: Any, snapshot_moref: str) -> Optional["NfcLeaseSession"]:
        """Open an HttpNfcLease on a VM snapshot; returns None if ESXi reports NotSupported."""
        from pyVmomi import vim, vmodl
        import time

        snap_obj = self._find_snapshot_by_moref(vm, snapshot_moref)
        if snap_obj is None:
            raise LookupError(f"Snapshot {snapshot_moref} not found on VM {vm.name}")

        try:
            lease = snap_obj.ExportSnapshot()
        except vmodl.fault.NotSupported:
            return None

        while lease.state == vim.HttpNfcLease.State.initializing:
            time.sleep(0.5)
        if lease.state == vim.HttpNfcLease.State.error:
            raise RuntimeError(f"HttpNfcLease failed: {lease.error}")
        if lease.state != vim.HttpNfcLease.State.ready:
            raise RuntimeError(f"Unexpected HttpNfcLease state: {lease.state}")

        disk_urls: Dict[str, str] = {}
        for dev_url in lease.info.deviceUrl:
            url = str(dev_url.url).replace("*", self.creds.host)
            if getattr(dev_url, "disk", False):
                disk_urls[str(dev_url.key)] = url
                if getattr(dev_url, "targetId", None):
                    disk_urls[str(dev_url.targetId)] = url
        return NfcLeaseSession(lease=lease, disk_urls=disk_urls)

    def needs_consolidation(self, vm: Any) -> bool:
        return bool(getattr(vm.runtime, "consolidationNeeded", False))

    def _find_snapshot_by_moref(self, vm: Any, moref: str) -> Optional[Any]:
        if not vm.snapshot or not vm.snapshot.rootSnapshotList:
            return None

        def _walk(nodes: List[Any]) -> Optional[Any]:
            for node in nodes:
                if str(node.snapshot._moId) == moref:
                    return node.snapshot
                if node.childSnapshotList:
                    found = _walk(node.childSnapshotList)
                    if found is not None:
                        return found
            return None

        return _walk(vm.snapshot.rootSnapshotList)

    def _wait_for_task(self, task: Any) -> Any:
        from pyVmomi import vim
        import time

        while task.info.state in (
            vim.TaskInfo.State.running,
            vim.TaskInfo.State.queued,
        ):
            time.sleep(1.0)
        if task.info.state == vim.TaskInfo.State.error:
            msg = getattr(task.info.error, "msg", str(task.info.error))
            raise RuntimeError(f"VMware task failed: {msg}")
        return task.info.result
