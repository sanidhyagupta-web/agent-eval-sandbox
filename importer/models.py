"""
Data models for the batch import pipeline.

Defines job lifecycle enumerations, core dataclasses for import jobs and records,
configuration defaults, and domain exceptions used throughout the importer package.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Dict, List, Optional


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class ImportStatus(str, Enum):
    """Lifecycle states for an ImportJob."""

    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETE = "complete"
    FAILED = "failed"


class RecordStatus(str, Enum):
    """Processing outcome for a single ImportRecord."""

    VALID = "valid"
    INVALID = "invalid"
    DUPLICATE = "duplicate"
    SKIPPED = "skipped"


class FileFormat(str, Enum):
    """Supported source file formats."""

    CSV = "csv"
    JSON = "json"
    PARQUET = "parquet"
    EXCEL = "excel"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class ImportConfig:
    """Tunable parameters controlling how a job is executed.

    Attributes:
        batch_size: Number of source records processed per database flush.
        skip_duplicates: When True, duplicate records are skipped rather than
            raising an error.
        fail_fast: When True, the job aborts on the first invalid record.
        validate_before_insert: When True, validation runs before any DB write.
        encoding: Character encoding used when opening text-based source files.
        delimiter: Column separator for CSV sources.
    """

    batch_size: int = 500
    skip_duplicates: bool = True
    fail_fast: bool = False
    validate_before_insert: bool = True
    encoding: str = "utf-8"
    delimiter: str = ","


# ---------------------------------------------------------------------------
# Core dataclasses
# ---------------------------------------------------------------------------


@dataclass
class ImportJob:
    """Represents a single import job and its accumulated progress.

    An ImportJob is created by ImportJobManager.create_job() and mutated in-place
    as the BatchProcessor works through the source file.
    """

    id: str
    name: str
    source_path: str
    format: FileFormat
    status: ImportStatus
    total_records: int
    processed_records: int
    failed_records: int
    skipped_records: int
    started_at: Optional[datetime]
    completed_at: Optional[datetime]
    error: Optional[str]
    config: Dict

    @classmethod
    def create(
        cls,
        name: str,
        source_path: str,
        fmt: FileFormat,
        config: Optional[ImportConfig] = None,
    ) -> "ImportJob":
        """Factory: build a new job in PENDING state with a fresh UUID."""
        return cls(
            id=str(uuid.uuid4()),
            name=name,
            source_path=source_path,
            format=fmt,
            status=ImportStatus.PENDING,
            total_records=0,
            processed_records=0,
            failed_records=0,
            skipped_records=0,
            started_at=None,
            completed_at=None,
            error=None,
            config=config.__dict__ if config else ImportConfig().__dict__,
        )

    # ------------------------------------------------------------------
    # Convenience helpers
    # ------------------------------------------------------------------

    @property
    def is_terminal(self) -> bool:
        return self.status in (ImportStatus.COMPLETE, ImportStatus.FAILED)

    @property
    def duration_seconds(self) -> Optional[float]:
        if self.started_at is None:
            return None
        end = self.completed_at or datetime.utcnow()
        return (end - self.started_at).total_seconds()

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "source_path": self.source_path,
            "format": self.format.value,
            "status": self.status.value,
            "total_records": self.total_records,
            "processed_records": self.processed_records,
            "failed_records": self.failed_records,
            "skipped_records": self.skipped_records,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "error": self.error,
        }


@dataclass
class ImportRecord:
    """Represents one row from the source file as it moves through the pipeline.

    Attributes:
        job_id: Foreign key back to the owning ImportJob.
        row_number: 1-based position in the source file (useful for error reporting).
        raw_data: Original un-modified row as read from disk.
        parsed_data: Normalised, type-coerced version of raw_data (None if invalid).
        status: Outcome of validation / deduplication.
        validation_errors: Human-readable list of problems found during validation.
        inserted_id: Primary key assigned by the database after a successful insert.
    """

    job_id: str
    row_number: int
    raw_data: Dict
    parsed_data: Optional[Dict]
    status: RecordStatus
    validation_errors: List[str]
    inserted_id: Optional[str] = None

    def is_insertable(self) -> bool:
        return self.status == RecordStatus.VALID and self.parsed_data is not None

    def to_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "row_number": self.row_number,
            "status": self.status.value,
            "validation_errors": self.validation_errors,
            "inserted_id": self.inserted_id,
        }


# ---------------------------------------------------------------------------
# Domain exceptions
# ---------------------------------------------------------------------------


class ImportError(Exception):
    """Base class for all import-pipeline errors."""


class ImportJobNotFound(ImportError):
    """Raised when a job_id does not correspond to any known ImportJob."""

    def __init__(self, job_id: str) -> None:
        super().__init__(f"No import job found with id={job_id!r}")
        self.job_id = job_id


class ImportValidationError(ImportError):
    """Raised when a record fails schema validation and fail_fast is enabled."""

    def __init__(self, row_number: int, errors: List[str]) -> None:
        super().__init__(
            f"Validation failed at row {row_number}: {'; '.join(errors)}"
        )
        self.row_number = row_number
        self.errors = errors


class ImportSourceError(ImportError):
    """Raised when the source file cannot be read (missing, corrupt, wrong format)."""

    def __init__(self, source_path: str, reason: str) -> None:
        super().__init__(f"Cannot read source {source_path!r}: {reason}")
        self.source_path = source_path
        self.reason = reason


class DuplicateRecordError(ImportError):
    """Raised when a duplicate is detected and skip_duplicates is False."""

    def __init__(self, key: str) -> None:
        super().__init__(f"Duplicate record detected for key={key!r}")
        self.key = key
