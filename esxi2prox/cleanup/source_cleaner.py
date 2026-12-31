"""Source (VMware) cleanup: removes only migration-created snapshots and consolidates."""

from __future__ import annotations

import logging
from typing import Any, List, Optional

from esxi2prox.cleanup.models import (
    CleanupActionResult,
    CleanupCandidate,
    CleanupScope,
)
from esxi2prox.manifest import ManifestStore, ResourceManifest


class SourceCleaner:
    """Safely identifies and removes migration-created VMware snapshots."""

    def __init__(
        self,
        vmware_client: Optional[Any],
        manifest_store: ManifestStore,
        logger: logging.Logger,
    ) -> None:
        self.vmware_client = vmware_client
        self.manifest_store = manifest_store
        self.logger = logger

    @staticmethod
    def _expected_snapshot_prefix(job_id: str) -> str:
        return f"esxi2prox-job-{job_id}"

    def plan(self, manifest: ResourceManifest) -> List[CleanupCandidate]:
        candidates: List[CleanupCandidate] = []
        for snap in manifest.snapshots:
            if snap.deleted:
                continue

            # Ownership check: manifest job_id AND snapshot name must match job_id
            expected_name = self._expected_snapshot_prefix(manifest.job_id)
            if snap.job_id != manifest.job_id or expected_name not in snap.name:
                candidates.append(
                    CleanupCandidate(
                        job_id=manifest.job_id,
                        scope=CleanupScope.SOURCE,
                        resource_type="vmware_snapshot",
                        identifier=f"{snap.vm_name}:{snap.name} ({snap.moref})",
                        size_bytes=snap.size_bytes,
                        ownership_verified=False,
                        eligible=False,
                        reason="Ownership unverified: snapshot job_id/tag mismatch",
                    )
                )
                continue

            # Never delete original VM or VMDK; only snapshot is eligible
            candidates.append(
                CleanupCandidate(
                    job_id=manifest.job_id,
                    scope=CleanupScope.SOURCE,
                    resource_type="vmware_snapshot",
                    identifier=f"{snap.vm_name}:{snap.name} ({snap.moref})",
                    size_bytes=snap.size_bytes,
                    ownership_verified=True,
                    eligible=True,
                    reason=f"Migration snapshot for {manifest.job_id}",
                )
            )
        return candidates

    def execute(
        self,
        manifest: ResourceManifest,
        candidates: List[CleanupCandidate],
    ) -> tuple[List[CleanupActionResult], List[str], List[str]]:
        results: List[CleanupActionResult] = []
        remaining_snapshots: List[str] = []
        consolidation_errors: List[str] = []

        if self.vmware_client is None:
            for cand in candidates:
                results.append(
                    CleanupActionResult(
                        candidate=cand,
                        action="skipped",
                        message="VMware client not connected; cannot execute source cleanup",
                    )
                )
            return results, remaining_snapshots, consolidation_errors

        if not manifest.source_vm_name:
            for cand in candidates:
                results.append(
                    CleanupActionResult(
                        candidate=cand,
                        action="skipped",
                        message="Missing source_vm_name in manifest",
                    )
                )
            return results, remaining_snapshots, consolidation_errors

        vm = self.vmware_client.find_vm(manifest.source_vm_name)
        live_snaps = {s.moref: s for s in self.vmware_client.list_snapshots(vm)}

        for cand in candidates:
            if not (cand.eligible and cand.ownership_verified):
                self.logger.info("SKIP source %s: %s", cand.identifier, cand.reason)
                results.append(
                    CleanupActionResult(candidate=cand, action="skipped", message=cand.reason)
                )
                continue

            # Find matching snapshot record
            snap_rec = next(
                (
                    s
                    for s in manifest.snapshots
                    if not s.deleted and f"{s.vm_name}:{s.name} ({s.moref})" == cand.identifier
                ),
                None,
            )
            if snap_rec is None:
                msg = "Snapshot record not found in manifest"
                results.append(CleanupActionResult(candidate=cand, action="skipped", message=msg))
                continue

            live = live_snaps.get(snap_rec.moref)
            if live is None:
                snap_rec.deleted = True
                self.manifest_store.save(manifest)
                msg = "Snapshot already absent on ESXi; marked deleted in manifest"
                self.logger.info("SKIP/SYNC source %s: %s", cand.identifier, msg)
                results.append(CleanupActionResult(candidate=cand, action="skipped", message=msg))
                continue

            if self._expected_snapshot_prefix(manifest.job_id) not in live.name:
                msg = f"Live snapshot name {live.name!r} does not match job_id {manifest.job_id}"
                self.logger.warning("SKIP source %s: %s", cand.identifier, msg)
                results.append(CleanupActionResult(candidate=cand, action="skipped", message=msg))
                continue

            try:
                self.vmware_client.remove_snapshot(vm, snap_rec.moref, consolidate=True)
                snap_rec.deleted = True
                self.manifest_store.save(manifest)
                self.logger.info("DELETED source snapshot %s", cand.identifier)
                results.append(
                    CleanupActionResult(
                        candidate=cand,
                        action="deleted",
                        message="Snapshot removed and consolidated",
                    )
                )
            except Exception as exc:
                self.logger.error("ERROR deleting snapshot %s: %s", cand.identifier, exc)
                results.append(
                    CleanupActionResult(candidate=cand, action="error", message=str(exc))
                )

        # Post-deletion consolidation & remaining snapshot check
        try:
            if self.vmware_client.needs_consolidation(vm):
                self.vmware_client.consolidate_disks(vm)
        except Exception as exc:
            err_msg = f"Consolidation failed for {manifest.source_vm_name}: {exc}"
            self.logger.error(err_msg)
            consolidation_errors.append(err_msg)

        for s in self.vmware_client.list_snapshots(vm):
            remaining_snapshots.append(f"{s.name} ({s.moref})")

        return results, remaining_snapshots, consolidation_errors
