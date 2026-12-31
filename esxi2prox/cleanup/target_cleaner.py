"""Target (Proxmox) cleanup: removes only incomplete migration VMs and temporary disks."""

from __future__ import annotations

import logging
from typing import Any, List, Optional

from esxi2prox.cleanup.models import (
    CleanupActionResult,
    CleanupCandidate,
    CleanupMode,
    CleanupScope,
)
from esxi2prox.manifest import ManifestStore, ResourceManifest
from esxi2prox.models import JobStatus


class TargetCleaner:
    """Safely identifies and removes incomplete Proxmox migration VMs and temp disks."""

    def __init__(
        self,
        proxmox_client: Optional[Any],
        manifest_store: ManifestStore,
        logger: logging.Logger,
    ) -> None:
        self.proxmox_client = proxmox_client
        self.manifest_store = manifest_store
        self.logger = logger

    def plan(
        self, manifest: ResourceManifest, mode: CleanupMode
    ) -> List[CleanupCandidate]:
        candidates: List[CleanupCandidate] = []
        is_job_completed = manifest.status == JobStatus.COMPLETED.value

        # Evaluate target VM
        tvm = manifest.target_vm
        if tvm is not None and not tvm.deleted:
            if tvm.completed or is_job_completed:
                candidates.append(
                    CleanupCandidate(
                        job_id=manifest.job_id,
                        scope=CleanupScope.TARGET,
                        resource_type="proxmox_vm",
                        identifier=f"vmid={tvm.vmid} ({tvm.name}@{tvm.node})",
                        size_bytes=sum(d.size_bytes for d in manifest.target_disks if not d.deleted),
                        ownership_verified=tvm.job_id == manifest.job_id,
                        eligible=False,
                        reason="Protected: successfully migrated target VM is never auto-deleted",
                    )
                )
            elif tvm.job_id != manifest.job_id or f"esxi2prox-job-{manifest.job_id}" not in tvm.tags:
                candidates.append(
                    CleanupCandidate(
                        job_id=manifest.job_id,
                        scope=CleanupScope.TARGET,
                        resource_type="proxmox_vm",
                        identifier=f"vmid={tvm.vmid} ({tvm.name}@{tvm.node})",
                        size_bytes=0,
                        ownership_verified=False,
                        eligible=False,
                        reason="Ownership unverified: VM tag/job_id mismatch",
                    )
                )
            else:
                disk_bytes = sum(d.size_bytes for d in manifest.target_disks if not d.deleted)
                candidates.append(
                    CleanupCandidate(
                        job_id=manifest.job_id,
                        scope=CleanupScope.TARGET,
                        resource_type="proxmox_vm",
                        identifier=f"vmid={tvm.vmid} ({tvm.name}@{tvm.node})",
                        size_bytes=disk_bytes,
                        ownership_verified=True,
                        eligible=True,
                        reason=f"Incomplete migration VM for {manifest.job_id} (mode={mode.value})",
                    )
                )

        # Evaluate temporary/orphaned disks
        for disk in manifest.target_disks:
            if disk.deleted:
                continue
            if is_job_completed and not disk.is_temporary:
                continue
            if disk.job_id != manifest.job_id:
                candidates.append(
                    CleanupCandidate(
                        job_id=manifest.job_id,
                        scope=CleanupScope.TARGET,
                        resource_type="proxmox_disk",
                        identifier=f"{disk.volume_id}@{disk.node}",
                        size_bytes=disk.size_bytes,
                        ownership_verified=False,
                        eligible=False,
                        reason="Ownership unverified: disk job_id mismatch",
                    )
                )
                continue
            if disk.is_temporary:
                candidates.append(
                    CleanupCandidate(
                        job_id=manifest.job_id,
                        scope=CleanupScope.TARGET,
                        resource_type="proxmox_disk",
                        identifier=f"{disk.volume_id}@{disk.node}",
                        size_bytes=disk.size_bytes,
                        ownership_verified=True,
                        eligible=True,
                        reason=f"Temporary migration disk for {manifest.job_id}",
                    )
                )

        return candidates

    def execute(
        self,
        manifest: ResourceManifest,
        candidates: List[CleanupCandidate],
    ) -> List[CleanupActionResult]:
        results: List[CleanupActionResult] = []
        if self.proxmox_client is None:
            for cand in candidates:
                results.append(
                    CleanupActionResult(
                        candidate=cand,
                        action="skipped",
                        message="Proxmox client not connected; cannot execute target cleanup",
                    )
                )
            return results

        for cand in candidates:
            if not (cand.eligible and cand.ownership_verified):
                self.logger.info("SKIP target %s: %s", cand.identifier, cand.reason)
                results.append(
                    CleanupActionResult(candidate=cand, action="skipped", message=cand.reason)
                )
                continue

            if cand.resource_type == "proxmox_vm" and manifest.target_vm is not None:
                tvm = manifest.target_vm
                try:
                    if not self.proxmox_client.vm_exists(tvm.vmid, tvm.node):
                        tvm.deleted = True
                        for d in manifest.target_disks:
                            d.deleted = True
                        self.manifest_store.save(manifest)
                        results.append(
                            CleanupActionResult(
                                candidate=cand,
                                action="skipped",
                                message="Target VM already absent on Proxmox; synced manifest",
                            )
                        )
                        continue

                    cfg = self.proxmox_client.get_vm_config(tvm.vmid, tvm.node)
                    desc = str(cfg.get("description", ""))
                    tags = str(cfg.get("tags", ""))
                    if manifest.job_id not in desc and f"esxi2prox-job-{manifest.job_id}" not in tags:
                        msg = "Live Proxmox VM config lacks job_id ownership tag; refusing delete"
                        self.logger.warning("SKIP target %s: %s", cand.identifier, msg)
                        results.append(
                            CleanupActionResult(candidate=cand, action="skipped", message=msg)
                        )
                        continue

                    self.proxmox_client.delete_vm(tvm.vmid, tvm.node, purge=True)
                    tvm.deleted = True
                    for d in manifest.target_disks:
                        d.deleted = True
                    self.manifest_store.save(manifest)
                    self.logger.info("DELETED target VM %s", cand.identifier)
                    results.append(
                        CleanupActionResult(
                            candidate=cand,
                            action="deleted",
                            message="Incomplete Proxmox VM and its disks deleted",
                        )
                    )
                except Exception as exc:
                    self.logger.error("ERROR deleting target VM %s: %s", cand.identifier, exc)
                    results.append(
                        CleanupActionResult(candidate=cand, action="error", message=str(exc))
                    )

            elif cand.resource_type == "proxmox_disk":
                disk = next(
                    (
                        d
                        for d in manifest.target_disks
                        if not d.deleted and f"{d.volume_id}@{d.node}" == cand.identifier
                    ),
                    None,
                )
                if disk is None:
                    results.append(
                        CleanupActionResult(
                            candidate=cand,
                            action="skipped",
                            message="Disk already marked deleted in manifest",
                        )
                    )
                    continue
                try:
                    self.proxmox_client.delete_volume(disk.storage, disk.volume_id, disk.node)
                    disk.deleted = True
                    self.manifest_store.save(manifest)
                    self.logger.info("DELETED target disk %s", cand.identifier)
                    results.append(
                        CleanupActionResult(
                            candidate=cand,
                            action="deleted",
                            message="Temporary Proxmox volume deleted",
                        )
                    )
                except Exception as exc:
                    self.logger.error("ERROR deleting target disk %s: %s", cand.identifier, exc)
                    results.append(
                        CleanupActionResult(candidate=cand, action="error", message=str(exc))
                    )

        return results
