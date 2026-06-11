"""
Import job lifecycle management.

ImportJobManager is the single authority for creating, querying, and mutating
ImportJob objects.  It wraps a SQLAlchemy-compatible session and exposes a
clean domain API so that HTTP handlers and CLI scripts do not have to touch
the session directly.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

from .models import (
    FileFormat,
    ImportConfig,
    ImportJob,
    ImportJobNotFound,
    ImportRecord,
    ImportStatus,
    RecordStatus,
)

logger = logging.getLogger(__name__)


class ImportJobManager:
    """Manage the lifecycle of ImportJob objects backed by *db_session*.

    The manager does not execute import work itself; that is the responsibility
    of :class:`~importer.batch_processor.BatchProcessor`.  The manager:

    * Creates and persists new job metadata rows.
    * Provides query helpers used by REST endpoints and the admin UI.
    * Handles job cancellation and retry bookkeeping.
    * Cleans up old completed jobs.
    """

    def __init__(self, db_session) -> None:
        self.db = db_session

    # ------------------------------------------------------------------
    # Job creation
    # ------------------------------------------------------------------

    def create_job(
        self,
        name: str,
        source_path: str,
        fmt: FileFormat,
        config: Optional[ImportConfig] = None,
    ) -> ImportJob:
        """Persist a new ImportJob in PENDING state and return it.

        Args:
            name: Human-readable label for the job (used in dashboards / logs).
            source_path: Absolute or relative path to the source file on the
                import worker's filesystem.
            fmt: Declared format of the source file.
            config: Optional :class:`~importer.models.ImportConfig` overriding
                defaults.

        Returns:
            The newly created and persisted ImportJob.
        """
        job = ImportJob.create(name=name, source_path=source_path, fmt=fmt, config=config)
        self.db.add(job)
        self.db.commit()
        logger.info("Created import job id=%s name=%r", job.id, job.name)
        return job

    # ------------------------------------------------------------------
    # Job retrieval
    # ------------------------------------------------------------------

    def get_job(self, job_id: str) -> ImportJob:
        """Return the ImportJob with *job_id*, or raise ImportJobNotFound."""
        job = self.db.query(ImportJob).filter(ImportJob.id == job_id).first()
        if job is None:
            raise ImportJobNotFound(job_id)
        return job

    def list_jobs(
        self,
        status: Optional[ImportStatus] = None,
        from_date: Optional[datetime] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> Tuple[List[ImportJob], int]:
        """Return a paginated list of ImportJob objects with optional filters.

        Args:
            status: When provided, only jobs in this status are returned.
            from_date: When provided, only jobs whose ``started_at`` is on or
                after this timestamp are returned.
            page: 1-based page number.
            page_size: Number of records per page (max 100).

        Returns:
            Tuple of (page_of_jobs, total_count).
        """
        page_size = min(page_size, 100)
        query = self.db.query(ImportJob)

        if status is not None:
            query = query.filter(ImportJob.status == status)

        if from_date is not None:
            query = query.filter(ImportJob.started_at >= from_date)

        total = query.count()
        offset = (page - 1) * page_size
        jobs = (
            query.order_by(ImportJob.started_at.desc())
            .offset(offset)
            .limit(page_size)
            .all()
        )
        return jobs, total

    # ------------------------------------------------------------------
    # Job state transitions
    # ------------------------------------------------------------------

    def start_job(self, job_id: str) -> ImportJob:
        """Transition a PENDING job to RUNNING and persist the change.

        This method only updates metadata; the caller is responsible for
        actually invoking a BatchProcessor to do the work.

        Raises:
            ImportJobNotFound: If no job with *job_id* exists.
            ValueError: If the job is not in PENDING state.
        """
        job = self.get_job(job_id)
        if job.status != ImportStatus.PENDING:
            raise ValueError(
                f"Job {job_id} cannot be started from status {job.status.value!r}. "
                "Only PENDING jobs can be started."
            )
        job.status = ImportStatus.RUNNING
        job.started_at = datetime.utcnow()
        self.db.commit()
        logger.info("Started job id=%s", job_id)
        return job

    def cancel_job(self, job_id: str) -> bool:
        """Attempt to cancel a job that is PENDING or RUNNING.

        Returns True if the job was cancelled, False if it was already in a
        terminal state (COMPLETE, FAILED) and therefore could not be cancelled.

        Raises:
            ImportJobNotFound: If no job with *job_id* exists.
        """
        job = self.get_job(job_id)
        if job.is_terminal:
            logger.warning(
                "Cannot cancel job id=%s — already in terminal state %s",
                job_id,
                job.status.value,
            )
            return False

        job.status = ImportStatus.FAILED
        job.error = "Cancelled by operator."
        job.completed_at = datetime.utcnow()
        self.db.commit()
        logger.info("Cancelled job id=%s", job_id)
        return True

    def retry_failed_job(self, job_id: str) -> ImportJob:
        """Reset a FAILED job back to PENDING so it can be re-queued.

        A new job row is NOT created; the same job id is reused so that audit
        logs remain coherent.  Progress counters are reset to zero.

        Raises:
            ImportJobNotFound: If no job with *job_id* exists.
            ValueError: If the job is not in FAILED state.
        """
        job = self.get_job(job_id)
        if job.status != ImportStatus.FAILED:
            raise ValueError(
                f"Job {job_id} cannot be retried from status {job.status.value!r}. "
                "Only FAILED jobs can be retried."
            )

        job.status = ImportStatus.PENDING
        job.error = None
        job.started_at = None
        job.completed_at = None
        job.processed_records = 0
        job.failed_records = 0
        job.skipped_records = 0
        self.db.commit()
        logger.info("Reset job id=%s to PENDING for retry", job_id)
        return job

    # ------------------------------------------------------------------
    # Record queries
    # ------------------------------------------------------------------

    def get_job_records(
        self,
        job_id: str,
        status: Optional[RecordStatus] = None,
        page: int = 1,
        page_size: int = 100,
    ) -> Tuple[List[ImportRecord], int]:
        """Return paginated ImportRecord rows for *job_id*.

        Args:
            job_id: Parent job identifier.
            status: When provided, filter to records with this status only.
            page: 1-based page number.
            page_size: Number of records per page (max 500).

        Returns:
            Tuple of (page_of_records, total_count).

        Raises:
            ImportJobNotFound: If no job with *job_id* exists.
        """
        # Ensure the job exists (raises if not)
        self.get_job(job_id)

        page_size = min(page_size, 500)
        query = self.db.query(ImportRecord).filter(ImportRecord.job_id == job_id)

        if status is not None:
            query = query.filter(ImportRecord.status == status)

        total = query.count()
        offset = (page - 1) * page_size
        records = (
            query.order_by(ImportRecord.row_number.asc())
            .offset(offset)
            .limit(page_size)
            .all()
        )
        return records, total

    # ------------------------------------------------------------------
    # Aggregate statistics
    # ------------------------------------------------------------------

    def get_import_stats(
        self,
        from_date: datetime,
        to_date: datetime,
    ) -> Dict:
        """Return aggregate statistics for all jobs in a date range.

        The returned dict contains:
        * ``total_jobs`` — number of jobs started in the window.
        * ``complete_jobs`` — number that reached COMPLETE status.
        * ``failed_jobs`` — number that ended in FAILED status.
        * ``total_records_processed`` — sum of processed_records across all jobs.
        * ``total_records_failed`` — sum of failed_records across all jobs.
        * ``total_records_skipped`` — sum of skipped_records across all jobs.
        * ``average_duration_seconds`` — mean wall-clock time for completed jobs.
        """
        jobs: List[ImportJob] = (
            self.db.query(ImportJob)
            .filter(
                ImportJob.started_at >= from_date,
                ImportJob.started_at <= to_date,
            )
            .all()
        )

        complete = [j for j in jobs if j.status == ImportStatus.COMPLETE]
        failed = [j for j in jobs if j.status == ImportStatus.FAILED]
        durations = [
            j.duration_seconds
            for j in complete
            if j.duration_seconds is not None
        ]

        return {
            "total_jobs": len(jobs),
            "complete_jobs": len(complete),
            "failed_jobs": len(failed),
            "total_records_processed": sum(j.processed_records for j in jobs),
            "total_records_failed": sum(j.failed_records for j in jobs),
            "total_records_skipped": sum(j.skipped_records for j in jobs),
            "average_duration_seconds": (
                sum(durations) / len(durations) if durations else None
            ),
        }

    # ------------------------------------------------------------------
    # Housekeeping
    # ------------------------------------------------------------------

    def cleanup_old_jobs(self, older_than_days: int) -> int:
        """Delete terminal jobs (and their records) older than *older_than_days*.

        Only jobs in COMPLETE or FAILED state are eligible for deletion.
        RUNNING and PAUSED jobs are never deleted by this routine.

        Returns:
            The number of ImportJob rows deleted.
        """
        cutoff = datetime.utcnow() - timedelta(days=older_than_days)

        old_jobs: List[ImportJob] = (
            self.db.query(ImportJob)
            .filter(
                ImportJob.status.in_([ImportStatus.COMPLETE, ImportStatus.FAILED]),
                ImportJob.completed_at <= cutoff,
            )
            .all()
        )

        deleted_count = 0
        for job in old_jobs:
            # Delete child records first to avoid FK constraint violations
            self.db.query(ImportRecord).filter(
                ImportRecord.job_id == job.id
            ).delete(synchronize_session=False)
            self.db.delete(job)
            deleted_count += 1

        if deleted_count:
            self.db.commit()
            logger.info(
                "Cleaned up %d old import jobs (older than %d days)",
                deleted_count,
                older_than_days,
            )

        return deleted_count
