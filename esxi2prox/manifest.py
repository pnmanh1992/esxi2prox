"""Persistent resource ownership manifest for safe tracking and cleanup."""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional
import json
import os

from esxi2prox.models import JobStatus, utc_now_iso


DEFAULT_STATE_DIR = Path.home() / ".esxi2prox"


@dataclass
class SnapshotRecord:
    name: str
    moref: str
    vm_name: str
    vm_moref: str
    job_id: str
    created_at: str = field(default_factory=utc_now_iso)
    size_bytes: int = 0
    deleted: bool = False


@dataclass
class TargetVMRecord:
    vmid: int
    node: str
    name: str
    job_id: str
    tags: List[str] = field(default_factory=list)
    completed: bool = False
    deleted: bool = False


@dataclass
class TargetDiskRecord:
    volume_id: str
    storage: str
    node: str
    job_id: str
    size_bytes: int = 0
    is_temporary: bool = False
    deleted: bool = False


@dataclass
class LocalFileRecord:
    path: str
    kind: str  # "temp", "cache", "recovery_metadata", "log"
    job_id: str
    size_bytes: int = 0
    created_at: str = field(default_factory=utc_now_iso)
    expires_at: Optional[str] = None
    deleted: bool = False


@dataclass
class ResourceManifest:
    """Tracks all resources created or owned by a single migration job."""

    job_id: str
    status: str = JobStatus.CREATED.value
    created_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)
    completed_at: Optional[str] = None
    esxi_host: Optional[str] = None
    proxmox_host: Optional[str] = None
    source_vm_name: Optional[str] = None
    source_vm_moref: Optional[str] = None
    snapshots: List[SnapshotRecord] = field(default_factory=list)
    target_vm: Optional[TargetVMRecord] = None
    target_disks: List[TargetDiskRecord] = field(default_factory=list)
    local_files: List[LocalFileRecord] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "completed_at": self.completed_at,
            "esxi_host": self.esxi_host,
            "proxmox_host": self.proxmox_host,
            "source_vm_name": self.source_vm_name,
            "source_vm_moref": self.source_vm_moref,
            "snapshots": [asdict(s) for s in self.snapshots],
            "target_vm": asdict(self.target_vm) if self.target_vm else None,
            "target_disks": [asdict(d) for d in self.target_disks],
            "local_files": [asdict(f) for f in self.local_files],
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ResourceManifest":
        target_vm_data = data.get("target_vm")
        return cls(
            job_id=data["job_id"],
            status=data.get("status", JobStatus.CREATED.value),
            created_at=data.get("created_at", utc_now_iso()),
            updated_at=data.get("updated_at", utc_now_iso()),
            completed_at=data.get("completed_at"),
            esxi_host=data.get("esxi_host"),
            proxmox_host=data.get("proxmox_host"),
            source_vm_name=data.get("source_vm_name"),
            source_vm_moref=data.get("source_vm_moref"),
            snapshots=[SnapshotRecord(**s) for s in data.get("snapshots", [])],
            target_vm=TargetVMRecord(**target_vm_data) if target_vm_data else None,
            target_disks=[TargetDiskRecord(**d) for d in data.get("target_disks", [])],
            local_files=[LocalFileRecord(**f) for f in data.get("local_files", [])],
            metadata=data.get("metadata", {}),
        )


class ManifestStore:
    """Atomic JSON persistence for job resource ownership manifests."""

    def __init__(self, base_dir: Optional[Path] = None) -> None:
        self.base_dir = Path(base_dir) if base_dir else DEFAULT_STATE_DIR
        self.manifests_dir = self.base_dir / "manifests"
        self.manifests_dir.mkdir(parents=True, exist_ok=True)

    def path_for(self, job_id: str) -> Path:
        safe_id = os.path.basename(job_id)
        if safe_id != job_id or not safe_id:
            raise ValueError(f"Invalid job_id: {job_id!r}")
        return self.manifests_dir / f"{safe_id}.json"

    def save(self, manifest: ResourceManifest) -> Path:
        manifest.updated_at = utc_now_iso()
        target = self.path_for(manifest.job_id)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(manifest.to_dict(), indent=2), encoding="utf-8")
        os.replace(tmp, target)
        return target

    def load(self, job_id: str) -> ResourceManifest:
        path = self.path_for(job_id)
        if not path.exists():
            raise FileNotFoundError(f"Manifest not found for job {job_id}")
        data = json.loads(path.read_text(encoding="utf-8"))
        return ResourceManifest.from_dict(data)

    def exists(self, job_id: str) -> bool:
        return self.path_for(job_id).exists()

    def list_manifests(self) -> List[ResourceManifest]:
        results: List[ResourceManifest] = []
        for path in sorted(self.manifests_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                results.append(ResourceManifest.from_dict(data))
            except (json.JSONDecodeError, KeyError, TypeError):
                continue
        return results
