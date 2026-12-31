"""Control Plane migration orchestrator."""

from __future__ import annotations

from typing import Callable, Dict, Optional

from esxi2prox.control.proxmox_client import ProxmoxClient
from esxi2prox.control.vmware_client import VMwareClient
from esxi2prox.control.worker_manager import PreflightResult, WorkerManager
from esxi2prox.manifest import (
    ManifestStore,
    ResourceManifest,
    SnapshotRecord,
    TargetDiskRecord,
    TargetVMRecord,
)
from esxi2prox.models import (
    DiskMigrationSpec,
    ESXiCredentials,
    JobStatus,
    ProxmoxCredentials,
    TransferBackend,
    TransferMode,
    TransferProgress,
    generate_job_id,
    utc_now_iso,
)
from esxi2prox.state import MigrationJobState, StateStore


class MigrationOrchestrator:
    """Coordinates Control Plane APIs and Data Plane workers without relaying disk data."""

    def __init__(
        self,
        esxi_creds: ESXiCredentials,
        proxmox_creds: ProxmoxCredentials,
        state_store: Optional[StateStore] = None,
        manifest_store: Optional[ManifestStore] = None,
    ) -> None:
        self.esxi_creds = esxi_creds
        self.proxmox_creds = proxmox_creds
        self.state_store = state_store or StateStore()
        self.manifest_store = manifest_store or ManifestStore()

    def run_migration(
        self,
        source_vm_name: str,
        target_storage: str,
        target_vm_name: Optional[str] = None,
        target_vmid: Optional[int] = None,
        vddk_libdir: Optional[str] = None,
        previous_change_ids: Optional[Dict[int, str]] = None,
        confirm_callback: Optional[Callable[[MigrationJobState, PreflightResult], bool]] = None,
        progress_callback: Optional[Callable[[TransferProgress], None]] = None,
        job_id: Optional[str] = None,
    ) -> MigrationJobState:
        job_id = job_id or generate_job_id()
        target_vm_name = target_vm_name or source_vm_name

        # 1. Pre-flight check on Proxmox Data Plane (VDDK + direct ESXi network path)
        with WorkerManager(self.proxmox_creds) as wm:
            preflight = wm.run_preflight(
                esxi_host=self.esxi_creds.host,
                esxi_port=self.esxi_creds.port,
                vddk_libdir=vddk_libdir,
            )
            if not preflight.ok:
                raise RuntimeError(
                    f"Data Plane preflight failed: {'; '.join(preflight.errors)}"
                )

        # 2. Discover VMware VM & Proxmox target VMID (metadata only)
        pve = ProxmoxClient(self.proxmox_creds)
        pve.connect()
        vmid = target_vmid or pve.next_vmid()

        with VMwareClient(self.esxi_creds) as vmw:
            vm = vmw.find_vm(source_vm_name)
            vm_moref = vmw.get_vm_moref(vm)
            thumbprint = vmw.get_esxi_thumbprint()
            vmw_disks = vmw.list_disks(vm)

            backend = (
                TransferBackend.VDDK
                if preflight.recommended_backend == TransferBackend.VDDK.value
                else TransferBackend.HTTP_NFC
            )
            disk_specs = [
                DiskMigrationSpec(
                    disk_key=d.disk_key,
                    vmdk_path=d.vmdk_path,
                    size_bytes=d.size_bytes,
                    target_storage=target_storage,
                    backend=backend,
                    previous_change_id=(previous_change_ids or {}).get(d.disk_key),
                )
                for d in vmw_disks
            ]

            state = MigrationJobState(
                job_id=job_id,
                source_vm_name=source_vm_name,
                target_vm_name=target_vm_name,
                target_vmid=vmid,
                target_node=self.proxmox_creds.node,
                esxi_host=self.esxi_creds.host,
                proxmox_host=self.proxmox_creds.host,
                status=JobStatus.PREFLIGHT.value,
                disks=disk_specs,
            )
            self.state_store.save(state)

            manifest = ResourceManifest(
                job_id=job_id,
                status=JobStatus.PREFLIGHT.value,
                esxi_host=self.esxi_creds.host,
                proxmox_host=self.proxmox_creds.host,
                source_vm_name=source_vm_name,
                source_vm_moref=vm_moref,
            )
            self.manifest_store.save(manifest)

            if confirm_callback and not confirm_callback(state, preflight):
                state.status = JobStatus.ABANDONED.value
                manifest.status = JobStatus.ABANDONED.value
                self.state_store.save(state)
                self.manifest_store.save(manifest)
                raise RuntimeError("Migration cancelled by user")

            try:
                # 3. Create tagged VMware snapshot
                snap = vmw.create_migration_snapshot(vm, job_id)
                state.snapshot_name = snap.name
                state.snapshot_moref = snap.moref
                state.status = JobStatus.SNAPSHOT_CREATED.value
                manifest.snapshots.append(
                    SnapshotRecord(
                        name=snap.name,
                        moref=snap.moref,
                        vm_name=source_vm_name,
                        vm_moref=vm_moref,
                        job_id=job_id,
                    )
                )
                manifest.status = JobStatus.SNAPSHOT_CREATED.value
                self.state_store.save(state)
                self.manifest_store.save(manifest)

                # 4. Query CBT / Full extents and provision Proxmox VM + disks
                pve.create_target_vm(vmid=vmid, name=target_vm_name, job_id=job_id)
                manifest.target_vm = TargetVMRecord(
                    vmid=vmid,
                    node=self.proxmox_creds.node,
                    name=target_vm_name,
                    job_id=job_id,
                    tags=[f"esxi2prox-job-{job_id}"],
                    completed=False,
                )
                self.manifest_store.save(manifest)

                for idx, spec in enumerate(state.disks):
                    mode, extents, new_cid = vmw.query_extents(
                        vm=vm,
                        snapshot_moref=snap.moref,
                        disk_key=spec.disk_key,
                        size_bytes=spec.size_bytes,
                        previous_change_id=(
                            spec.previous_change_id
                            if spec.backend == TransferBackend.VDDK
                            else None
                        ),
                    )
                    spec.transfer_mode = mode if spec.backend == TransferBackend.VDDK else TransferMode.FULL
                    spec.extents = extents
                    spec.cbt_change_id = new_cid

                    slot = f"scsi{idx}"
                    vol_id = pve.allocate_disk(
                        vmid=vmid,
                        slot=slot,
                        storage=spec.target_storage,
                        size_bytes=spec.size_bytes,
                    )
                    spec.target_volume_id = vol_id
                    manifest.target_disks.append(
                        TargetDiskRecord(
                            volume_id=vol_id,
                            storage=spec.target_storage,
                            node=self.proxmox_creds.node,
                            job_id=job_id,
                            size_bytes=spec.size_bytes,
                        )
                    )

                state.status = JobStatus.TRANSFERRING.value
                manifest.status = JobStatus.TRANSFERRING.value
                self.state_store.save(state)
                self.manifest_store.save(manifest)

                # 5. Execute direct ESXi -> Proxmox Data Plane transfer
                nfc_lease = None
                if backend == TransferBackend.HTTP_NFC:
                    nfc_lease = vmw.open_snapshot_nfc_lease(vm, snap.moref)
                    if nfc_lease is not None:
                        for spec in state.disks:
                            spec.nfc_url = nfc_lease.url_for_disk(spec.disk_key)
                            if not spec.nfc_url:
                                nfc_lease.abort()
                                raise RuntimeError(
                                    f"Could not resolve HttpNfcLease URL for disk {spec.disk_key}"
                                )
                    else:
                        # Standalone ESXi may report NotSupported on ExportSnapshot();
                        # fall back to direct /folder/ HTTPS datastore streaming of the frozen snapshot chain.
                        snap_paths = vmw.get_snapshot_disk_paths(vm, snap.moref)
                        for spec in state.disks:
                            spec.backend = TransferBackend.ESXI_DATASTORE
                            if spec.disk_key in snap_paths:
                                spec.vmdk_path = snap_paths[spec.disk_key]
                    self.state_store.save(state)

                def _on_prog(prog: TransferProgress) -> None:
                    state.progress[prog.disk_key] = prog
                    self.state_store.save(state)
                    if nfc_lease is not None and prog.total_bytes > 0:
                        pct = int((prog.bytes_transferred * 99) // prog.total_bytes)
                        nfc_lease.keepalive(pct)
                    if progress_callback:
                        progress_callback(prog)

                try:
                    with WorkerManager(self.proxmox_creds) as wm:
                        wm.run_transfer(
                            job_id=job_id,
                            esxi_creds=self.esxi_creds,
                            thumbprint=thumbprint,
                            vm_moref=vm_moref,
                            snapshot_moref=snap.moref,
                            disks=state.disks,
                            vddk_libdir=vddk_libdir,
                            resume=True,
                            on_progress=_on_prog,
                        )
                    if nfc_lease is not None:
                        nfc_lease.complete()
                except Exception:
                    if nfc_lease is not None:
                        nfc_lease.abort()
                    raise

                # 6. Finalize
                state.status = JobStatus.FINALIZING.value
                self.state_store.save(state)
                pve.mark_vm_completed(vmid=vmid, job_id=job_id)

                state.status = JobStatus.COMPLETED.value
                manifest.status = JobStatus.COMPLETED.value
                manifest.completed_at = utc_now_iso()
                if manifest.target_vm:
                    manifest.target_vm.completed = True
                self.state_store.save(state)
                self.manifest_store.save(manifest)
                return state

            except Exception as exc:
                state.status = JobStatus.FAILED.value
                state.error = str(exc)
                manifest.status = JobStatus.FAILED.value
                self.state_store.save(state)
                self.manifest_store.save(manifest)
                raise
