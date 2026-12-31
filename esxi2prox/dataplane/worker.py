"""Proxmox-side Data Plane worker.

Reads VMDK blocks directly from ESXi via VDDK/NBDSSL and writes directly to
Proxmox storage. Supports resumable checkpoints, CBT incremental extents,
and per-extent SHA-256 integrity verification.
"""

from __future__ import annotations

import argparse
import faulthandler
import hashlib
import json
import os
from pathlib import Path
import queue
import sys
import threading
from typing import Any, Dict, List, Optional

from esxi2prox.dataplane.proxmox_writer import ProxmoxStorageWriter
from esxi2prox.dataplane.vddk_reader import SECTOR_SIZE, VDDKReader
from esxi2prox.models import DiskMigrationSpec, TransferBackend, TransferProgress, utc_now_iso


DEFAULT_CHECKPOINT_DIR = Path("/var/lib/esxi2prox/checkpoints")


class CheckpointStore:
    """Persistent checkpoint per (job_id, disk_key) for resumable transfers."""

    def __init__(self, base_dir: Optional[Path] = None) -> None:
        self.base_dir = Path(base_dir) if base_dir else DEFAULT_CHECKPOINT_DIR
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def path_for(self, job_id: str, disk_key: int) -> Path:
        safe_job = os.path.basename(job_id)
        return self.base_dir / f"{safe_job}-disk-{disk_key}.json"

    def load(self, job_id: str, disk_key: int) -> Dict[str, Any]:
        p = self.path_for(job_id, disk_key)
        if not p.exists():
            return {"completed_indices": [], "last_verified_offset": 0, "bytes_transferred": 0}
        return json.loads(p.read_text(encoding="utf-8"))

    def save(self, job_id: str, disk_key: int, data: Dict[str, Any]) -> None:
        p = self.path_for(job_id, disk_key)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, p)


def _emit(msg_type: str, data: Any) -> None:
    print(json.dumps({"type": msg_type, "data": data}), flush=True)


def validate_extent_bounds(offset: int, length: int, disk_size: int) -> None:
    if offset < 0 or length <= 0:
        raise ValueError(f"Invalid extent offset={offset}, length={length}")
    if offset + length > disk_size:
        raise ValueError(
            f"Extent [{offset}, {offset + length}) exceeds disk size {disk_size}"
        )
    if offset % SECTOR_SIZE != 0 or length % SECTOR_SIZE != 0:
        raise ValueError(f"Extent ({offset}, {length}) is not 512-byte sector aligned")


def transfer_disk(
    job_id: str,
    spec: DiskMigrationSpec,
    reader: Any,
    writer: ProxmoxStorageWriter,
    checkpoints: CheckpointStore,
    resume: bool = True,
    readback_verify: bool = False,
    sync_batch: int = 8,
) -> TransferProgress:
    """Stream all extents for a single disk directly from ESXi to Proxmox with read/write pipelining."""
    ckpt = (
        checkpoints.load(job_id, spec.disk_key)
        if resume
        else {"completed_indices": [], "last_verified_offset": 0, "bytes_transferred": 0}
    )
    completed_set = set(ckpt.get("completed_indices", []))
    bytes_transferred = int(ckpt.get("bytes_transferred", 0))
    last_verified_offset = int(ckpt.get("last_verified_offset", 0))
    total_extents = len(spec.extents)
    total_bytes = sum(e.length for e in spec.extents)

    pending = [
        (idx, extent)
        for idx, extent in enumerate(spec.extents)
        if idx not in completed_set
    ]
    for _idx, extent in pending:
        validate_extent_bounds(extent.offset, extent.length, spec.size_bytes)

    if not pending:
        return TransferProgress(
            job_id=job_id,
            disk_key=spec.disk_key,
            bytes_transferred=bytes_transferred,
            total_bytes=total_bytes,
            completed_extents=len(completed_set),
            total_extents=total_extents,
            last_verified_offset=last_verified_offset,
            state="completed",
        )

    read_q: "queue.Queue[Any]" = queue.Queue(maxsize=2)
    stop_event = threading.Event()
    sentinel = object()

    def _reader_loop() -> None:
        try:
            for idx, extent in pending:
                if stop_event.is_set():
                    break
                data = reader.read_extent(extent.offset, extent.length)
                if len(data) != extent.length:
                    raise IOError(
                        f"Read length mismatch: expected {extent.length}, got {len(data)}"
                    )
                digest = hashlib.sha256(data).hexdigest()
                if extent.checksum_sha256 and digest != extent.checksum_sha256:
                    raise IOError(
                        f"Source checksum mismatch at offset {extent.offset}"
                    )
                read_q.put((idx, extent, data, digest))
        except BaseException as exc:
            read_q.put(exc)
        finally:
            read_q.put(sentinel)

    reader.open(spec.vmdk_path)
    try:
        with writer:
            t = threading.Thread(target=_reader_loop, daemon=True)
            t.start()
            processed = 0
            total_pending = len(pending)
            while True:
                item = read_q.get()
                if item is sentinel:
                    break
                if isinstance(item, BaseException):
                    stop_event.set()
                    raise item

                idx, extent, data, digest = item
                processed += 1
                is_batch_edge = (processed % sync_batch == 0) or (processed == total_pending)

                writer.write_and_verify(
                    extent.offset,
                    data,
                    expected_sha256=digest,
                    do_fsync=is_batch_edge,
                    readback=readback_verify,
                )

                completed_set.add(idx)
                bytes_transferred += extent.length
                last_verified_offset = max(
                    last_verified_offset, extent.offset + extent.length
                )

                if is_batch_edge:
                    checkpoints.save(
                        job_id,
                        spec.disk_key,
                        {
                            "completed_indices": sorted(completed_set),
                            "last_verified_offset": last_verified_offset,
                            "bytes_transferred": bytes_transferred,
                            "updated_at": utc_now_iso(),
                        },
                    )
                    prog = TransferProgress(
                        job_id=job_id,
                        disk_key=spec.disk_key,
                        bytes_transferred=bytes_transferred,
                        total_bytes=total_bytes,
                        completed_extents=len(completed_set),
                        total_extents=total_extents,
                        last_verified_offset=last_verified_offset,
                        state="completed" if len(completed_set) == total_extents else "running",
                    )
                    _emit("progress", prog.to_dict())
            t.join()
    finally:
        stop_event.set()
        reader.close()

    return TransferProgress(
        job_id=job_id,
        disk_key=spec.disk_key,
        bytes_transferred=bytes_transferred,
        total_bytes=total_bytes,
        completed_extents=len(completed_set),
        total_extents=total_extents,
        last_verified_offset=last_verified_offset,
        state="completed",
    )


def main(argv: Optional[List[str]] = None) -> int:
    faulthandler.enable()
    parser = argparse.ArgumentParser(description="Proxmox Data Plane transfer worker")
    parser.add_argument("--stdin-config", action="store_true", required=True)
    args = parser.parse_args(argv)

    if args.stdin_config:
        cfg = json.loads(sys.stdin.read())
    else:
        raise SystemExit("--stdin-config is required")

    job_id = cfg["job_id"]
    esxi = cfg["esxi"]
    resume = bool(cfg.get("resume", True))
    checkpoints = CheckpointStore()

    try:
        for d in cfg["disks"]:
            spec = DiskMigrationSpec.from_dict(d)
            if not spec.target_volume_id:
                raise ValueError(f"Missing target_volume_id for disk {spec.disk_key}")
            if spec.backend == TransferBackend.VDDK:
                reader: Any = VDDKReader(
                    esxi_host=esxi["host"],
                    esxi_port=int(esxi.get("port", 443)),
                    username=esxi["username"],
                    password=esxi["password"],
                    thumbprint=esxi["thumbprint"],
                    vm_moref=cfg["vm_moref"],
                    snapshot_moref=cfg["snapshot_moref"],
                    vddk_libdir=cfg.get("vddk_libdir"),
                )
                writer = ProxmoxStorageWriter(
                    volume_id=spec.target_volume_id,
                    device_path=spec.target_device_path,
                )
                transfer_disk(
                    job_id,
                    spec,
                    reader,
                    writer,
                    checkpoints,
                    resume=resume,
                    readback_verify=bool(cfg.get("readback_verify", False)),
                )
            elif spec.backend == TransferBackend.HTTP_NFC:
                from esxi2prox.dataplane.nfc_reader import HttpNfcReader

                if not spec.nfc_url:
                    raise ValueError(f"Missing nfc_url for http_nfc transfer on disk {spec.disk_key}")
                reader = HttpNfcReader(
                    nfc_url=spec.nfc_url,
                    thumbprint=esxi.get("thumbprint"),
                )
                writer = ProxmoxStorageWriter(
                    volume_id=spec.target_volume_id,
                    device_path=spec.target_device_path,
                )
                transfer_disk(
                    job_id,
                    spec,
                    reader,
                    writer,
                    checkpoints,
                    resume=resume,
                    readback_verify=bool(cfg.get("readback_verify", False)),
                )
            elif spec.backend == TransferBackend.ESXI_DATASTORE:
                from esxi2prox.dataplane.datastore_reader import (
                    DatastoreFlatReader,
                    ESXiDatastoreClient,
                    convert_snapshot_chain_to_proxmox,
                    resolve_vmdk_chain,
                )

                ds_client = ESXiDatastoreClient(
                    esxi_host=esxi["host"],
                    esxi_port=int(esxi.get("port", 443)),
                    username=esxi["username"],
                    password=esxi["password"],
                )
                chain = resolve_vmdk_chain(ds_client, spec.vmdk_path)
                if len(chain) == 1 and len(chain[0][3]) == 1 and chain[0][3][0][0] in ("VMFS", "FLAT"):
                    ds_name, rel_path, _p, extents = chain[0]
                    import os as _os
                    base_dir = _os.path.dirname(rel_path)
                    flat_rel = f"{base_dir}/{extents[0][1]}".lstrip("/") if base_dir else extents[0][1]
                    reader = DatastoreFlatReader(ds_client, ds_name, flat_rel)
                    writer = ProxmoxStorageWriter(
                        volume_id=spec.target_volume_id,
                        device_path=spec.target_device_path,
                    )
                    transfer_disk(
                    job_id,
                    spec,
                    reader,
                    writer,
                    checkpoints,
                    resume=resume,
                    readback_verify=bool(cfg.get("readback_verify", False)),
                )
                else:
                    target_dev = spec.target_device_path or ProxmoxStorageWriter.resolve_volume_path(
                        spec.target_volume_id
                    )
                    convert_snapshot_chain_to_proxmox(
                        client=ds_client,
                        job_id=job_id,
                        disk_key=spec.disk_key,
                        top_vmdk_path=spec.vmdk_path,
                        target_device_path=target_dev,
                    )
                    prog = TransferProgress(
                        job_id=job_id,
                        disk_key=spec.disk_key,
                        bytes_transferred=spec.size_bytes,
                        total_bytes=spec.size_bytes,
                        completed_extents=len(spec.extents),
                        total_extents=len(spec.extents),
                        last_verified_offset=spec.size_bytes,
                        state="completed",
                    )
                    _emit("progress", prog.to_dict())
        return 0
    except Exception as exc:
        print(json.dumps({"type": "error", "message": str(exc)}), flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
