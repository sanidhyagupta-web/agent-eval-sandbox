"""
Data models, enums, and exceptions for the multi-format data import pipeline.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import List, Optional


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class FileFormat(str, Enum):
    """Supported input file formats."""

    CSV = "csv"
    EXCEL = "excel"
    JSON = "json"
    JSONL = "jsonl"
    TSV = "tsv"


class ColumnType(str, Enum):
    """Supported column data types for schema definition."""

    STRING = "string"
    INTEGER = "integer"
    FLOAT = "float"
    BOOLEAN = "boolean"
    DATE = "date"
    DATETIME = "datetime"
    EMAIL = "email"


# ---------------------------------------------------------------------------
# Schema models
# ---------------------------------------------------------------------------


@dataclass
class ColumnSchema:
    """Definition of a single column in an import schema.

    Attributes:
        name: Column name as it appears in the source file header.
        type: Expected data type for this column's values.
        required: Whether this column must be present in every row.
        max_length: Optional maximum character length (applies to STRING/EMAIL).
        pattern: Optional regex pattern the value must match.
    """

    name: str
    type: ColumnType
    required: bool
    max_length: Optional[int] = None
    pattern: Optional[str] = None


@dataclass
class ImportSchema:
    """Top-level schema that describes an expected import file structure.

    Attributes:
        name: Human-readable schema name.
        version: Schema version string (e.g. "1.0").
        columns: Ordered list of column definitions.
        allow_extra_columns: When True, columns not defined in the schema
            are silently retained.  When False they are ignored.
        encoding: Expected file encoding (default: utf-8).
    """

    name: str
    version: str
    columns: List[ColumnSchema]
    allow_extra_columns: bool = True
    encoding: str = "utf-8"

    # Convenience helpers ------------------------------------------------

    def get_column(self, name: str) -> Optional[ColumnSchema]:
        """Return the ColumnSchema with the given name, or None."""
        for col in self.columns:
            if col.name == name:
                return col
        return None

    def required_columns(self) -> List[str]:
        """Return names of all required columns."""
        return [col.name for col in self.columns if col.required]

    def column_names(self) -> List[str]:
        """Return names of all defined columns."""
        return [col.name for col in self.columns]


# ---------------------------------------------------------------------------
# Row and result models
# ---------------------------------------------------------------------------


@dataclass
class ImportRow:
    """Represents a single row processed by the import pipeline.

    Attributes:
        row_number: 1-based row number in the source file (including header).
        raw_data: Original key/value pairs as read from the file.
        parsed_data: Key/value pairs after type coercion and transformation.
        errors: List of validation or coercion error messages for this row.
    """

    row_number: int
    raw_data: dict
    parsed_data: dict
    errors: List[str] = field(default_factory=list)

    @property
    def is_valid(self) -> bool:
        """True when the row has no errors."""
        return len(self.errors) == 0


@dataclass
class ImportResult:
    """Aggregate result of a completed (or dry-run) import operation.

    Attributes:
        total_rows: Total data rows encountered (header excluded).
        success_rows: Rows successfully validated and loaded.
        error_rows: Rows that had at least one validation error.
        skipped_rows: Rows skipped for reasons other than errors (e.g. blanks).
        errors: List of ImportRow objects that contained errors.
        warnings: Non-fatal warning messages accumulated during the run.
        duration_seconds: Wall-clock time for the entire pipeline run.
    """

    total_rows: int
    success_rows: int
    error_rows: int
    skipped_rows: int
    errors: List[ImportRow]
    warnings: List[str]
    duration_seconds: float

    @property
    def success_rate(self) -> float:
        """Fraction of data rows that succeeded (0.0 – 1.0)."""
        if self.total_rows == 0:
            return 0.0
        return self.success_rows / self.total_rows

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"ImportResult(total={self.total_rows}, success={self.success_rows}, "
            f"errors={self.error_rows}, skipped={self.skipped_rows}, "
            f"duration={self.duration_seconds:.2f}s)"
        )


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------


class ImportError(Exception):
    """Base class for all import-pipeline exceptions."""


class UnsupportedFormatError(ImportError):
    """Raised when the file format cannot be determined or is not supported.

    Example::

        raise UnsupportedFormatError("Cannot handle .parquet files")
    """

    def __init__(self, message: str, filepath: Optional[str] = None) -> None:
        super().__init__(message)
        self.filepath = filepath


class SchemaValidationError(ImportError):
    """Raised when the file's structure is fundamentally incompatible with the
    declared schema (e.g. required columns are entirely absent from the header).

    Attributes:
        missing_columns: Column names that were declared required but not found.
    """

    def __init__(
        self,
        message: str,
        missing_columns: Optional[List[str]] = None,
    ) -> None:
        super().__init__(message)
        self.missing_columns: List[str] = missing_columns or []


class ImportSizeLimitError(ImportError):
    """Raised when the input file exceeds the configured size limit.

    Attributes:
        file_size_bytes: Actual file size in bytes.
        limit_bytes: Configured limit in bytes.
    """

    def __init__(
        self,
        message: str,
        file_size_bytes: Optional[int] = None,
        limit_bytes: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.file_size_bytes = file_size_bytes
        self.limit_bytes = limit_bytes
