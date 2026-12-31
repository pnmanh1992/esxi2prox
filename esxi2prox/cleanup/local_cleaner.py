"""Local cleanup: removes obsolete temp files and expired cache while retaining logs & recovery metadata."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from pathlib import Path
from typing import List

from esxi2prox.cleanup.models import (
    CleanupActionResult,
    CleanupCandidate,
    CleanupScope,
)
from esxi2prox.manifest import ManifestStore, ResourceManifest
from esxi2prox.models import JobStatus


class LocalCleaner:
    """Cleans local temporary files and expired transfer cache safely."""

    def __init__(self, manifest_store: ManifestStore, logger: logging.Logger) -> None:
        self.manifest_store = manifest_store
        self.logger = logger

    @staticmethod
    def _is_expired(expires_at: str | None) -> bool:
        if not expires_at:
            return False
        try:
            exp = datetime.fromisoformat(expires_at)
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            return datetime.now(timezone.utc) >= exp
        except ValueError:
            return False

    def plan(self, manifest: ResourceManifest) -> List[CleanupCandidate]:
        candidates: List[CleanupCandidate] = []
        is_completed = manifest.status == JobStatus.COMPLETED.value

        for f in manifest.local_files:
            if f.deleted:
                continue

            if f.job_id != manifest.job_id:
                candidates.append(
                    CleanupCandidate(
                        job_id=manifest.job_id,
                        scope=CleanupScope.LOCAL,
                        resource_type="local_file",
                        identifier=f.path,
                        size_bytes=f.size_bytes,
                        ownership_verified=False,
                        eligible=False,
                        reason="Ownership unverified: local file job_id mismatch",
                    )
                )
                continue

            if f.kind == "log":
                candidates.append(
                    CleanupCandidate(
                        job_id=manifest.job_id,
                        scope=CleanupScope.LOCAL,
                        resource_type="local_file",
                        identifier=f.path,
                        size_bytes=f.size_bytes,
                        ownership_verified=True,
                        eligible=False,
                        reason="Retained: migration logs are preserved",
                    )
                )
                continue

            if f.kind == "recovery_metadata":
                candidates.append(
                    CleanupCandidate(
                        job_id=manifest.job_id,
                        scope=CleanupScope.LOCAL,
                        resource_type="local_file",
                        identifier=f.path,
                        size_bytes=f.size_bytes,
                        ownership_verified=True,
                        eligible=False,
                        reason=(
                            "Protected: recovery metadata cannot be deleted before completion"
                            if not is_completed
                            else "Retained: essential recovery metadata is preserved"
                        ),
                    )
                )
                continue

            if f.kind == "cache":
                expired = self._is_expired(f.expires_at) or is_completed
                candidates.append(
                    CleanupCandidate(
                        job_id=manifest.job_id,
                        scope=CleanupScope.LOCAL,
                        resource_type="local_file",
                        identifier=f.path,
                        size_bytes=f.size_bytes,
                        ownership_verified=True,
                        eligible=expired,
                        reason=(
                            "Expired transfer cache"
                            if expired
                            else "Active transfer cache not yet expired"
                        ),
                    )
                )
                continue

            if f.kind == "temp":
                p = Path(f.path)
                size = p.stat().st_size if p.exists() else f.size_bytes
                candidates.append(
                    CleanupCandidate(
                        job_id=manifest.job_id,
                        scope=CleanupScope.LOCAL,
                        resource_type="local_file",
                        identifier=f.path,
                        size_bytes=size,
                        ownership_verified=True,
                        eligible=True,
                        reason="Obsolete temporary file",
                    )
                )

        return candidates

    def execute(
        self,
        manifest: ResourceManifest,
        candidates: List[CleanupCandidate],
    ) -> List[CleanupActionResult]:
        results: List[CleanupActionResult] = []
        for cand in candidates:
            if not (cand.eligible and cand.ownership_verified):
                self.logger.info("SKIP local %s: %s", cand.identifier, cand.reason)
                results.append(
                    CleanupActionResult(candidate=cand, action="skipped", message=cand.reason)
                )
                continue

            rec = next(
                (f for f in manifest.local_files if not f.deleted and f.path == cand.identifier),
                None,
            )
            if rec is None:
                results.append(
                    CleanupActionResult(
                        candidate=cand,
                        action="skipped",
                        message="Local file already marked deleted",
                    )
                )
                continue

            # Double-check safety invariant: never delete recovery metadata before completion
            if rec.kind == "recovery_metadata" and manifest.status != JobStatus.COMPLETED.value:
                msg = "Safety block: recovery metadata cannot be deleted before migration completion"
                self.logger.warning("SKIP local %s: %s", cand.identifier, msg)
                results.append(CleanupActionResult(candidate=cand, action="skipped", message=msg))
                continue

            path = Path(rec.path)
            try:
                if path.exists():
                    path.unlink()
                rec.deleted = True
                self.manifest_store.save(manifest)
                self.logger.info("DELETED local file %s", cand.identifier)
                results.append(
                    CleanupActionResult(
                        candidate=cand, action="deleted", message="Local file removed"
                    )
                )
            except Exception as exc:
                self.logger.error("ERROR deleting local file %s: %s", cand.identifier, exc)
                results.append(
                    CleanupActionResult(candidate=cand, action="error", message=str(exc))
                )

        return results
