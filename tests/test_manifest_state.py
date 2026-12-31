"""Unit tests for ManifestStore and StateStore persistence."""

from __future__ import annotations

from pathlib import Path

from esxi2prox.manifest import ManifestStore, ResourceManifest
from esxi2prox.models import DiskExtent, DiskMigrationSpec, JobStatus, TransferMode
from esxi2prox.state import MigrationJobState, StateStore


def test_manifest_roundtrip(tmp_path: Path) -> None:
    store = ManifestStore(base_dir=tmp_path)
    m = ResourceManifest(job_id="job-test-1", source_vm_name="db01")
    store.save(m)
    loaded = store.load("job-test-1")
    assert loaded.job_id == "job-test-1"
    assert loaded.source_vm_name == "db01"


def test_state_roundtrip(tmp_path: Path) -> None:
    store = StateStore(base_dir=tmp_path)
    state = MigrationJobState(
        job_id="job-test-2",
        source_vm_name="app01",
        target_vm_name="app01",
        target_vmid=200,
        target_node="pve1",
        esxi_host="10.0.0.10",
        proxmox_host="10.0.0.20",
        status=JobStatus.TRANSFERRING.value,
        disks=[
            DiskMigrationSpec(
                disk_key=2000,
                vmdk_path="[ds1] app01/app01.vmdk",
                size_bytes=4096,
                target_storage="ceph",
                transfer_mode=TransferMode.CBT_INCREMENTAL,
                cbt_change_id="52 00 11/1",
                extents=[DiskExtent(offset=0, length=4096)],
            )
        ],
    )
    store.save(state)
    loaded = store.load("job-test-2")
    assert loaded.target_vmid == 200
    assert loaded.disks[0].transfer_mode == TransferMode.CBT_INCREMENTAL
    assert loaded.disks[0].extents[0].length == 4096
