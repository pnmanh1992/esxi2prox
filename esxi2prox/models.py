"""Shared data models for esxi2prox Control Plane, Data Plane, and Cleanup."""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional
import uuid


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def generate_job_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    short = uuid.uuid4().hex[:8]
    return f"job-{stamp}-{short}"


class JobStatus(str, Enum):
    CREATED = "created"
    PREFLIGHT = "preflight"
    SNAPSHOT_CREATED = "snapshot_created"
    TRANSFERRING = "transferring"
    WAITING_CUTOVER = "waiting_cutover"
    CUTOVER_TRANSFERRING = "cutover_transferring"
    FINALIZING = "finalizing"
    COMPLETED = "completed"
    FAILED = "failed"
    ABANDONED = "abandoned"


class TransferMode(str, Enum):
    FULL = "full"
    CBT_INCREMENTAL = "cbt_incremental"


class TransferBackend(str, Enum):
    VDDK = "vddk"
    HTTP_NFC = "http_nfc"
    ESXI_DATASTORE = "esxi_datastore"


@dataclass
class ESXiCredentials:
    host: str
    username: str
    password: str
    port: int = 443
    verify_ssl: bool = False
    thumbprint: Optional[str] = None
    datacenter: Optional[str] = None


@dataclass
class ProxmoxCredentials:
    host: str
    username: str
    password: Optional[str] = None
    token_name: Optional[str] = None
    token_value: Optional[str] = None
    api_port: int = 8006
    ssh_port: int = 22
    ssh_user: str = "root"
    ssh_key_path: Optional[str] = None
    node: str = "pve"
    verify_ssl: bool = False


@dataclass
class DiskExtent:
    """Represents a contiguous byte range in a VMDK."""

    offset: int
    length: int
    checksum_sha256: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DiskExtent":
        return cls(
            offset=int(data["offset"]),
            length=int(data["length"]),
            checksum_sha256=data.get("checksum_sha256"),
        )


@dataclass
class DiskMigrationSpec:
    """Metadata for a single VMDK -> Proxmox volume transfer."""

    disk_key: int
    vmdk_path: str
    size_bytes: int
    target_storage: str
    target_volume_id: Optional[str] = None
    target_device_path: Optional[str] = None
    transfer_mode: TransferMode = TransferMode.FULL
    backend: TransferBackend = TransferBackend.HTTP_NFC
    nfc_url: Optional[str] = None
    cbt_change_id: Optional[str] = None
    previous_change_id: Optional[str] = None
    extents: List[DiskExtent] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["transfer_mode"] = self.transfer_mode.value
        d["backend"] = self.backend.value
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DiskMigrationSpec":
        return cls(
            disk_key=int(data["disk_key"]),
            vmdk_path=data["vmdk_path"],
            size_bytes=int(data["size_bytes"]),
            target_storage=data["target_storage"],
            target_volume_id=data.get("target_volume_id"),
            target_device_path=data.get("target_device_path"),
            transfer_mode=TransferMode(data.get("transfer_mode", TransferMode.FULL.value)),
            backend=TransferBackend(data.get("backend", TransferBackend.HTTP_NFC.value)),
            nfc_url=data.get("nfc_url"),
            cbt_change_id=data.get("cbt_change_id"),
            previous_change_id=data.get("previous_change_id"),
            extents=[DiskExtent.from_dict(e) for e in data.get("extents", [])],
        )


@dataclass
class TransferProgress:
    """Progress and integrity state reported by the Proxmox Data Plane worker."""

    job_id: str
    disk_key: int
    bytes_transferred: int
    total_bytes: int
    completed_extents: int
    total_extents: int
    last_verified_offset: int
    checksum_mismatches: int = 0
    state: str = "running"
    error: Optional[str] = None
    updated_at: str = field(default_factory=utc_now_iso)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TransferProgress":
        return cls(**data)
