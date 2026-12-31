"""Unit tests for Data Plane extent validation, resumable checkpoints, and integrity."""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from esxi2prox.dataplane.preflight import run_preflight
from esxi2prox.dataplane.proxmox_writer import ProxmoxStorageWriter
from esxi2prox.dataplane.worker import CheckpointStore, transfer_disk, validate_extent_bounds
from esxi2prox.models import DiskExtent, DiskMigrationSpec


def test_preflight_falls_back_to_http_nfc_without_vddk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "esxi2prox.dataplane.preflight.check_vddk",
        lambda _dir=None: {"vddk_available": False, "vddk_version": None, "error": "not found"},
    )
    monkeypatch.setattr(
        "esxi2prox.dataplane.preflight.check_tls_handshake",
        lambda _h, _p: (True, None),
    )
    monkeypatch.setattr(
        "esxi2prox.dataplane.preflight.check_tcp_port",
        lambda _h, _p: (False, "closed"),
    )
    res = run_preflight("10.0.0.10", 443)
    assert res["ok"] is True
    assert res["recommended_backend"] == "http_nfc"
    assert res["direct_path_verified"] is True


def test_validate_extent_bounds() -> None:
    validate_extent_bounds(0, 512, 4096)
    with pytest.raises(ValueError, match="sector aligned"):
        validate_extent_bounds(100, 512, 4096)
    with pytest.raises(ValueError, match="exceeds disk size"):
        validate_extent_bounds(4096, 512, 4096)


def test_transfer_disk_resumes_and_verifies_sha256(tmp_path: Path) -> None:
    target_img = tmp_path / "target.raw"
    target_img.write_bytes(b"\x00" * 2048)

    chunk0 = b"A" * 1024
    chunk1 = b"B" * 1024

    spec = DiskMigrationSpec(
        disk_key=2000,
        vmdk_path="[ds1] vm/vm.vmdk",
        size_bytes=2048,
        target_storage="local-lvm",
        target_volume_id="local-lvm:vm-100-disk-0",
        target_device_path=str(target_img),
        extents=[
            DiskExtent(offset=0, length=1024, checksum_sha256=hashlib.sha256(chunk0).hexdigest()),
            DiskExtent(offset=1024, length=1024, checksum_sha256=hashlib.sha256(chunk1).hexdigest()),
        ],
    )

    checkpoints = CheckpointStore(base_dir=tmp_path / "ckpt")
    # Pre-seed checkpoint as if extent 0 already completed before interruption
    checkpoints.save(
        "job-resumable",
        2000,
        {"completed_indices": [0], "last_verified_offset": 1024, "bytes_transferred": 1024},
    )

    reader = MagicMock()
    reader.read_extent.return_value = chunk1
    writer = ProxmoxStorageWriter(volume_id=spec.target_volume_id, device_path=str(target_img))

    prog = transfer_disk("job-resumable", spec, reader, writer, checkpoints, resume=True)

    reader.read_extent.assert_called_once_with(1024, 1024)
    assert prog.completed_extents == 2
    assert prog.bytes_transferred == 2048
    assert prog.last_verified_offset == 2048
    assert target_img.read_bytes()[1024:2048] == chunk1
