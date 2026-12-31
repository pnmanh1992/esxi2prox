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

    def _remove_job_snapshot(
        self,
        vmw: VMwareClient,
        vm: Any,
        snap_moref: str,
        manifest: ResourceManifest,
    ) -> None:
        """Remove a migration-created snapshot and update the ownership manifest."""
        vmw.remove_snapshot(vm, snap_moref, consolidate=True)
        if vmw.needs_consolidation(vm):
            vmw.consolidate_disks(vm)
        for rec in manifest.snapshots:
            if rec.moref == snap_moref:
                rec.deleted = True
        self.manifest_store.save(manifest)

    def _run_transfer_phase(
        self,
        vmw: VMwareClient,
        vm: Any,
        snap_moref: str,
        thumbprint: str,
        vm_moref: str,
        state: MigrationJobState,
        vddk_libdir: Optional[str],
        resume: bool,
        progress_callback: Optional[Callable[[TransferProgress], None]],
        transfer_job_id: Optional[str] = None,
    ) -> None:
        nfc_lease = None
        if any(d.backend == TransferBackend.HTTP_NFC for d in state.disks):
            nfc_lease = vmw.open_snapshot_nfc_lease(vm, snap_moref)
            if nfc_lease is not None:
                for spec in state.disks:
                    if spec.backend == TransferBackend.HTTP_NFC:
                        spec.nfc_url = nfc_lease.url_for_disk(spec.disk_key)
                        if not spec.nfc_url:
                            nfc_lease.abort()
                            raise RuntimeError(
                                f"Could not resolve HttpNfcLease URL for disk {spec.disk_key}"
                            )
            else:
                snap_paths = vmw.get_snapshot_disk_paths(vm, snap_moref)
                for spec in state.disks:
                    if spec.backend == TransferBackend.HTTP_NFC:
                        spec.backend = TransferBackend.ESXI_DATASTORE
                        if spec.disk_key in snap_paths:
                            spec.vmdk_path = snap_paths[spec.disk_key]
            self.state_store.save(state)

        last_save = [0.0]

        def _on_prog(prog: TransferProgress) -> None:
            import time

            state.progress[prog.disk_key] = prog
            now = time.monotonic()
            if prog.state == "completed" or (now - last_save[0]) >= 5.0:
                self.state_store.save(state)
                last_save[0] = now
            if nfc_lease is not None and prog.total_bytes > 0:
                pct = int((prog.bytes_transferred * 99) // prog.total_bytes)
                nfc_lease.keepalive(pct)
            if progress_callback:
                progress_callback(prog)

        try:
            with WorkerManager(self.proxmox_creds) as wm:
                wm.run_transfer(
                    job_id=transfer_job_id or state.job_id,
                    esxi_creds=self.esxi_creds,
                    thumbprint=thumbprint,
                    vm_moref=vm_moref,
                    snapshot_moref=snap_moref,
                    disks=state.disks,
                    vddk_libdir=vddk_libdir,
                    resume=resume,
                    on_progress=_on_prog,
                )
            if nfc_lease is not None:
                nfc_lease.complete()
        except Exception:
            if nfc_lease is not None:
                nfc_lease.abort()
            raise

    def run_migration(
        self,
        source_vm_name: str,
        target_storage: str,
        target_vm_name: Optional[str] = None,
        target_vmid: Optional[int] = None,
        vddk_libdir: Optional[str] = None,
        previous_change_ids: Optional[Dict[int, str]] = None,
        warm_cutover: Optional[bool] = None,
        auto_cleanup_snapshot: bool = True,
        confirm_callback: Optional[Callable[[MigrationJobState, PreflightResult], bool]] = None,
        cutover_confirm_callback: Optional[Callable[[MigrationJobState, Callable[[], bool]], bool]] = None,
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
            if warm_cutover is None:
                warm_cutover = (backend == TransferBackend.VDDK) and vmw.is_vm_powered_on(vm)
            if warm_cutover and backend != TransferBackend.VDDK:
                raise RuntimeError(
                    "Warm cutover (CBT incremental) requires VDDK backend on the Proxmox Data Plane"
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
                if warm_cutover:
                    vmw.ensure_cbt_enabled(vm)

                # 3. Create tagged VMware snapshot (Phase 1)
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
                            if (spec.backend == TransferBackend.VDDK and not warm_cutover)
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

                # 5. Execute direct ESXi -> Proxmox Data Plane transfer (Phase 1)
                self._run_transfer_phase(
                    vmw=vmw,
                    vm=vm,
                    snap_moref=snap.moref,
                    thumbprint=thumbprint,
                    vm_moref=vm_moref,
                    state=state,
                    vddk_libdir=vddk_libdir,
                    resume=True,
                    progress_callback=progress_callback,
                )

                # Auto-remove Phase 1 snapshot on source VM
                if auto_cleanup_snapshot or warm_cutover:
                    self._remove_job_snapshot(vmw, vm, snap.moref, manifest)

                # Phase 2 & 3: Waiting Confirm -> Final CBT Cutoff
                if warm_cutover:
                    state.status = JobStatus.WAITING_CUTOVER.value
                    manifest.status = JobStatus.WAITING_CUTOVER.value
                    self.state_store.save(state)
                    self.manifest_store.save(manifest)

                    if cutover_confirm_callback and not cutover_confirm_callback(
                        state, lambda: vmw.is_vm_powered_on(vm)
                    ):
                        state.status = JobStatus.ABANDONED.value
                        manifest.status = JobStatus.ABANDONED.value
                        self.state_store.save(state)
                        self.manifest_store.save(manifest)
                        raise RuntimeError("Warm cutover cancelled by user")

                    cutover_tag = f"{job_id}-cutover"
                    snap2 = vmw.create_migration_snapshot(vm, cutover_tag)
                    state.snapshot_name = snap2.name
                    state.snapshot_moref = snap2.moref
                    manifest.snapshots.append(
                        SnapshotRecord(
                            name=snap2.name,
                            moref=snap2.moref,
                            vm_name=source_vm_name,
                            vm_moref=vm_moref,
                            job_id=job_id,
                        )
                    )
                    self.manifest_store.save(manifest)

                    has_changes = False
                    for spec in state.disks:
                        if not spec.cbt_change_id:
                            raise RuntimeError(
                                f"Missing Phase 1 CBT changeId for disk {spec.disk_key}; cannot run CBT cutoff"
                            )
                        mode, extents, new_cid = vmw.query_extents(
                            vm=vm,
                            snapshot_moref=snap2.moref,
                            disk_key=spec.disk_key,
                            size_bytes=spec.size_bytes,
                            previous_change_id=spec.cbt_change_id,
                        )
                        spec.previous_change_id = spec.cbt_change_id
                        spec.cbt_change_id = new_cid
                        spec.transfer_mode = mode
                        spec.extents = extents
                        if extents:
                            has_changes = True

                    state.status = JobStatus.CUTOVER_TRANSFERRING.value
                    manifest.status = JobStatus.CUTOVER_TRANSFERRING.value
                    self.state_store.save(state)
                    self.manifest_store.save(manifest)

                    if has_changes:
                        # Filter only disks that actually have CBT changed extents
                        orig_disks = state.disks
                        state.disks = [d for d in orig_disks if d.extents]
                        try:
                            self._run_transfer_phase(
                                vmw=vmw,
                                vm=vm,
                                snap_moref=snap2.moref,
                                thumbprint=thumbprint,
                                vm_moref=vm_moref,
                                state=state,
                                vddk_libdir=vddk_libdir,
                                resume=False,
                                progress_callback=progress_callback,
                                transfer_job_id=cutover_tag,
                            )
                        finally:
                            state.disks = orig_disks

                    if auto_cleanup_snapshot or warm_cutover:
                        self._remove_job_snapshot(vmw, vm, snap2.moref, manifest)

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
