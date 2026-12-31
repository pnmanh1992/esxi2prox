"""Independent Cleanup Manager orchestrating source, target, and local cleanup."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence

from esxi2prox.cleanup.local_cleaner import LocalCleaner
from esxi2prox.cleanup.models import (
    CleanupMode,
    CleanupPlan,
    CleanupReport,
    CleanupScope,
)
from esxi2prox.cleanup.source_cleaner import SourceCleaner
from esxi2prox.cleanup.target_cleaner import TargetCleaner
from esxi2prox.manifest import DEFAULT_STATE_DIR, ManifestStore, ResourceManifest
from esxi2prox.models import JobStatus


class CleanupManager:
    """Dedicated cleanup manager, completely independent from the migration engine."""

    def __init__(
        self,
        manifest_store: Optional[ManifestStore] = None,
        vmware_client: Optional[Any] = None,
        proxmox_client: Optional[Any] = None,
        log_dir: Optional[Path] = None,
    ) -> None:
        self.manifest_store = manifest_store or ManifestStore()
        self.vmware_client = vmware_client
        self.proxmox_client = proxmox_client
        self.log_dir = Path(log_dir) if log_dir else (DEFAULT_STATE_DIR / "logs")
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = self.log_dir / "cleanup.log"
        self.logger = self._setup_logger()

        self.source_cleaner = SourceCleaner(vmware_client, self.manifest_store, self.logger)
        self.target_cleaner = TargetCleaner(proxmox_client, self.manifest_store, self.logger)
        self.local_cleaner = LocalCleaner(self.manifest_store, self.logger)

    def _setup_logger(self) -> logging.Logger:
        logger = logging.getLogger(f"esxi2prox.cleanup.{id(self)}")
        logger.setLevel(logging.INFO)
        if not logger.handlers:
            fh = logging.FileHandler(self.log_path, encoding="utf-8")
            fh.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
            )
            logger.addHandler(fh)
        return logger

    def select_manifests(
        self,
        mode: CleanupMode,
        job_id: Optional[str] = None,
        abandoned_after_hours: int = 24,
    ) -> List[ResourceManifest]:
        if job_id:
            return [self.manifest_store.load(job_id)]

        all_manifests = self.manifest_store.list_manifests()
        if mode == CleanupMode.SUCCESSFUL:
            return [m for m in all_manifests if m.status == JobStatus.COMPLETED.value]
        if mode == CleanupMode.FAILED:
            return [m for m in all_manifests if m.status == JobStatus.FAILED.value]
        if mode == CleanupMode.ABANDONED:
            cutoff = datetime.now(timezone.utc) - timedelta(hours=abandoned_after_hours)
            selected: List[ResourceManifest] = []
            for m in all_manifests:
                if m.status == JobStatus.ABANDONED.value:
                    selected.append(m)
                elif m.status in (
                    JobStatus.CREATED.value,
                    JobStatus.PREFLIGHT.value,
                    JobStatus.SNAPSHOT_CREATED.value,
                    JobStatus.TRANSFERRING.value,
                    JobStatus.WAITING_CUTOVER.value,
                    JobStatus.CUTOVER_TRANSFERRING.value,
                ):
                    try:
                        updated = datetime.fromisoformat(m.updated_at)
                        if updated.tzinfo is None:
                            updated = updated.replace(tzinfo=timezone.utc)
                        if updated < cutoff:
                            selected.append(m)
                    except ValueError:
                        continue
            return selected
        # SELECTIVE without job_id returns all manifests for inspection
        return all_manifests

    def build_plan(
        self,
        mode: CleanupMode = CleanupMode.SELECTIVE,
        job_id: Optional[str] = None,
        scopes: Optional[Sequence[CleanupScope]] = None,
        abandoned_after_hours: int = 24,
    ) -> CleanupPlan:
        active_scopes = set(scopes) if scopes else {
            CleanupScope.SOURCE,
            CleanupScope.TARGET,
            CleanupScope.LOCAL,
        }
        manifests = self.select_manifests(
            mode=mode, job_id=job_id, abandoned_after_hours=abandoned_after_hours
        )
        plan = CleanupPlan(
            job_ids=[m.job_id for m in manifests],
            mode=mode,
        )
        for m in manifests:
            if CleanupScope.SOURCE in active_scopes:
                plan.candidates.extend(self.source_cleaner.plan(m))
            if CleanupScope.TARGET in active_scopes:
                plan.candidates.extend(self.target_cleaner.plan(m, mode))
            if CleanupScope.LOCAL in active_scopes:
                plan.candidates.extend(self.local_cleaner.plan(m))
        return plan

    def run(
        self,
        mode: CleanupMode = CleanupMode.SELECTIVE,
        job_id: Optional[str] = None,
        scopes: Optional[Sequence[CleanupScope]] = None,
        dry_run: bool = True,
        confirm_callback: Optional[Callable[[CleanupPlan], bool]] = None,
        abandoned_after_hours: int = 24,
    ) -> CleanupReport:
        plan = self.build_plan(
            mode=mode,
            job_id=job_id,
            scopes=scopes,
            abandoned_after_hours=abandoned_after_hours,
        )
        if dry_run:
            self.logger.info(
                "DRY-RUN cleanup mode=%s jobs=%s eligible=%d reclaimable=%dB",
                mode.value,
                plan.job_ids,
                len(plan.eligible_candidates),
                plan.total_reclaimable_bytes,
            )
            return CleanupReport(dry_run=True, plan=plan, log_path=str(self.log_path))

        if confirm_callback is None or not confirm_callback(plan):
            raise RuntimeError("Explicit confirmation required before executing destructive cleanup")

        results = []
        remaining_snaps: List[str] = []
        consolidation_errors: List[str] = []

        for jid in plan.job_ids:
            manifest = self.manifest_store.load(jid)
            job_cands = [c for c in plan.candidates if c.job_id == jid]

            src_cands = [c for c in job_cands if c.scope == CleanupScope.SOURCE]
            if src_cands:
                res, rem, cerr = self.source_cleaner.execute(manifest, src_cands)
                results.extend(res)
                remaining_snaps.extend(rem)
                consolidation_errors.extend(cerr)

            tgt_cands = [c for c in job_cands if c.scope == CleanupScope.TARGET]
            if tgt_cands:
                results.extend(self.target_cleaner.execute(manifest, tgt_cands))

            loc_cands = [c for c in job_cands if c.scope == CleanupScope.LOCAL]
            if loc_cands:
                results.extend(self.local_cleaner.execute(manifest, loc_cands))

        return CleanupReport(
            dry_run=False,
            plan=plan,
            results=results,
            remaining_snapshots=remaining_snaps,
            consolidation_errors=consolidation_errors,
            log_path=str(self.log_path),
        )
