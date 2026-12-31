"""Migration job state management on the Control Plane."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional
import json
import os

from esxi2prox.models import DiskMigrationSpec, JobStatus, TransferProgress, utc_now_iso
from esxi2prox.manifest import DEFAULT_STATE_DIR


@dataclass
class MigrationJobState:
    """Persistent control-plane state for a migration job (never stores disk data)."""

    job_id: str
    source_vm_name: str
    target_vm_name: str
    target_vmid: int
    target_node: str
    esxi_host: str
    proxmox_host: str
    status: str = JobStatus.CREATED.value
    snapshot_name: Optional[str] = None
    snapshot_moref: Optional[str] = None
    disks: List[DiskMigrationSpec] = field(default_factory=list)
    progress: Dict[int, TransferProgress] = field(default_factory=dict)
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "job_id": self.job_id,
            "source_vm_name": self.source_vm_name,
            "target_vm_name": self.target_vm_name,
            "target_vmid": self.target_vmid,
            "target_node": self.target_node,
            "esxi_host": self.esxi_host,
            "proxmox_host": self.proxmox_host,
            "status": self.status,
            "snapshot_name": self.snapshot_name,
            "snapshot_moref": self.snapshot_moref,
            "disks": [d.to_dict() for d in self.disks],
            "progress": {str(k): v.to_dict() for k, v in self.progress.items()},
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MigrationJobState":
        return cls(
            job_id=data["job_id"],
            source_vm_name=data["source_vm_name"],
            target_vm_name=data["target_vm_name"],
            target_vmid=int(data["target_vmid"]),
            target_node=data["target_node"],
            esxi_host=data["esxi_host"],
            proxmox_host=data["proxmox_host"],
            status=data.get("status", JobStatus.CREATED.value),
            snapshot_name=data.get("snapshot_name"),
            snapshot_moref=data.get("snapshot_moref"),
            disks=[DiskMigrationSpec.from_dict(d) for d in data.get("disks", [])],
            progress={
                int(k): TransferProgress.from_dict(v)
                for k, v in data.get("progress", {}).items()
            },
            created_at=data.get("created_at", utc_now_iso()),
            updated_at=data.get("updated_at", utc_now_iso()),
            error=data.get("error"),
        )


class StateStore:
    """Atomic JSON persistence for migration job states."""

    def __init__(self, base_dir: Optional[Path] = None) -> None:
        self.base_dir = Path(base_dir) if base_dir else DEFAULT_STATE_DIR
        self.jobs_dir = self.base_dir / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)

    def path_for(self, job_id: str) -> Path:
        safe_id = os.path.basename(job_id)
        if safe_id != job_id or not safe_id:
            raise ValueError(f"Invalid job_id: {job_id!r}")
        return self.jobs_dir / f"{safe_id}.json"

    def save(self, state: MigrationJobState) -> Path:
        state.updated_at = utc_now_iso()
        target = self.path_for(state.job_id)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state.to_dict(), indent=2), encoding="utf-8")
        os.replace(tmp, target)
        return target

    def load(self, job_id: str) -> MigrationJobState:
        path = self.path_for(job_id)
        if not path.exists():
            raise FileNotFoundError(f"Job state not found: {job_id}")
        return MigrationJobState.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def list_jobs(self) -> List[MigrationJobState]:
        jobs: List[MigrationJobState] = []
        for path in sorted(self.jobs_dir.glob("*.json")):
            try:
                jobs.append(
                    MigrationJobState.from_dict(json.loads(path.read_text(encoding="utf-8")))
                )
            except (json.JSONDecodeError, KeyError, TypeError):
                continue
        return jobs
