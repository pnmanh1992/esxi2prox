"""Unit tests for the independent Cleanup Manager."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from esxi2prox.cleanup.manager import CleanupManager
from esxi2prox.cleanup.models import CleanupMode, CleanupScope
from esxi2prox.manifest import (
    LocalFileRecord,
    ManifestStore,
    ResourceManifest,
    SnapshotRecord,
    TargetDiskRecord,
    TargetVMRecord,
)
from esxi2prox.models import JobStatus


def _build_manifest(
    tmp_path: Path,
    job_id: str = "job-20261231T000000Z-abcd1234",
    status: str = JobStatus.FAILED.value,
    completed_vm: bool = False,
) -> tuple[ManifestStore, ResourceManifest, Path, Path, Path]:
    store = ManifestStore(base_dir=tmp_path)
    temp_file = tmp_path / f"{job_id}.tmp"
    temp_file.write_bytes(b"x" * 1024)
    recovery_file = tmp_path / f"{job_id}.recovery.json"
    recovery_file.write_text("{}", encoding="utf-8")
    log_file = tmp_path / f"{job_id}.log"
    log_file.write_text("log", encoding="utf-8")

    manifest = ResourceManifest(
        job_id=job_id,
        status=status,
        source_vm_name="web01",
        source_vm_moref="vm-10",
        snapshots=[
            SnapshotRecord(
                name=f"esxi2prox-job-{job_id}",
                moref="snapshot-11",
                vm_name="web01",
                vm_moref="vm-10",
                job_id=job_id,
                size_bytes=4096,
            )
        ],
        target_vm=TargetVMRecord(
            vmid=105,
            node="pve",
            name="web01",
            job_id=job_id,
            tags=[f"esxi2prox-job-{job_id}"],
            completed=completed_vm,
        ),
        target_disks=[
            TargetDiskRecord(
                volume_id="local-lvm:vm-105-disk-0",
                storage="local-lvm",
                node="pve",
                job_id=job_id,
                size_bytes=1024 * 1024,
            )
        ],
        local_files=[
            LocalFileRecord(path=str(temp_file), kind="temp", job_id=job_id, size_bytes=1024),
            LocalFileRecord(
                path=str(recovery_file), kind="recovery_metadata", job_id=job_id, size_bytes=2
            ),
            LocalFileRecord(path=str(log_file), kind="log", job_id=job_id, size_bytes=3),
        ],
    )
    store.save(manifest)
    return store, manifest, temp_file, recovery_file, log_file


def test_dry_run_reports_reclaimable_and_protects_completed_vm(tmp_path: Path) -> None:
    store, manifest, temp_file, recovery_file, log_file = _build_manifest(
        tmp_path, status=JobStatus.COMPLETED.value, completed_vm=True
    )
    mgr = CleanupManager(manifest_store=store, log_dir=tmp_path / "logs")
    report = mgr.run(mode=CleanupMode.SUCCESSFUL, dry_run=True)

    assert report.dry_run is True
    eligible_ids = {c.identifier for c in report.plan.eligible_candidates}
    assert any("esxi2prox-job-" in i for i in eligible_ids)
    assert str(temp_file) in eligible_ids
    # Completed target VM, recovery metadata, and logs must NOT be eligible
    assert not any("vmid=105" in i for i in eligible_ids)
    assert str(recovery_file) not in eligible_ids
    assert str(log_file) not in eligible_ids
    assert report.plan.total_reclaimable_bytes == 4096 + 1024


def test_execute_requires_confirmation(tmp_path: Path) -> None:
    store, *_ = _build_manifest(tmp_path)
    mgr = CleanupManager(manifest_store=store, log_dir=tmp_path / "logs")
    with pytest.raises(RuntimeError, match="Explicit confirmation required"):
        mgr.run(mode=CleanupMode.FAILED, dry_run=False, confirm_callback=lambda _p: False)


def test_execute_failed_cleanup_deletes_snapshot_incomplete_vm_and_temp(tmp_path: Path) -> None:
    store, manifest, temp_file, recovery_file, log_file = _build_manifest(
        tmp_path, status=JobStatus.FAILED.value, completed_vm=False
    )

    vmw = MagicMock()
    vm_obj = SimpleNamespace(name="web01")
    vmw.find_vm.return_value = vm_obj
    vmw.list_snapshots.side_effect = [
        [SimpleNamespace(name=f"esxi2prox-job-{manifest.job_id}", moref="snapshot-11")],
        [],
    ]
    vmw.needs_consolidation.return_value = False

    pve = MagicMock()
    pve.vm_exists.return_value = True
    pve.get_vm_config.return_value = {
        "tags": f"esxi2prox-job-{manifest.job_id}",
        "description": f"esxi2prox_job_id={manifest.job_id};status=migrating",
    }

    mgr = CleanupManager(
        manifest_store=store,
        vmware_client=vmw,
        proxmox_client=pve,
        log_dir=tmp_path / "logs",
    )
    report = mgr.run(
        mode=CleanupMode.FAILED,
        job_id=manifest.job_id,
        dry_run=False,
        confirm_callback=lambda _p: True,
    )

    vmw.remove_snapshot.assert_called_once_with(vm_obj, "snapshot-11", consolidate=True)
    pve.delete_vm.assert_called_once_with(105, "pve", purge=True)
    assert not temp_file.exists()
    assert recovery_file.exists()
    assert log_file.exists()
    assert any(r.action == "deleted" for r in report.results)
    assert report.remaining_snapshots == []


def test_unverified_ownership_is_skipped(tmp_path: Path) -> None:
    store = ManifestStore(base_dir=tmp_path)
    manifest = ResourceManifest(
        job_id="job-1",
        status=JobStatus.FAILED.value,
        source_vm_name="web01",
        snapshots=[
            SnapshotRecord(
                name="manual-user-snapshot",
                moref="snapshot-99",
                vm_name="web01",
                vm_moref="vm-10",
                job_id="job-1",
            )
        ],
    )
    store.save(manifest)

    mgr = CleanupManager(manifest_store=store, log_dir=tmp_path / "logs")
    plan = mgr.build_plan(mode=CleanupMode.SELECTIVE, job_id="job-1", scopes=[CleanupScope.SOURCE])
    assert len(plan.eligible_candidates) == 0
    assert len(plan.skipped_candidates) == 1
    assert "Ownership unverified" in plan.skipped_candidates[0].reason
