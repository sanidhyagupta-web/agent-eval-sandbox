"""
ImportPipeline — orchestrates file detection, parsing, validation,
transformation, and batch loading for multi-format data imports.
"""

from __future__ import annotations

import csv
import io
import logging
import os
import time
from typing import Any, Dict, List, Optional, Tuple

from .models import (
    FileFormat,
    ImportResult,
    ImportRow,
    ImportSchema,
    ImportSizeLimitError,
    UnsupportedFormatError,
)
from .parsers import CsvParser, ExcelParser, JsonParser, SchemaValidator

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_MAX_FILE_SIZE_BYTES = 100 * 1024 * 1024  # 100 MB
_DEFAULT_BATCH_SIZE = 500

# Extension → FileFormat mapping (lowercase)
_EXTENSION_MAP: Dict[str, FileFormat] = {
    ".csv": FileFormat.CSV,
    ".tsv": FileFormat.TSV,
    ".tab": FileFormat.TSV,
    ".xlsx": FileFormat.EXCEL,
    ".xls": FileFormat.EXCEL,
    ".xlsm": FileFormat.EXCEL,
    ".json": FileFormat.JSON,
    ".jsonl": FileFormat.JSONL,
    ".ndjson": FileFormat.JSONL,
}

# Magic bytes → FileFormat (checked before extension fallback)
_MAGIC_MAP: List[Tuple[bytes, FileFormat]] = [
    (b"PK\x03\x04", FileFormat.EXCEL),  # ZIP-based .xlsx
    (b"\xd0\xcf\x11\xe0", FileFormat.EXCEL),  # OLE2 .xls
    (b"[", FileFormat.JSON),  # JSON array
    (b"{", FileFormat.JSON),  # JSON object (likely JSONL)
]


# ---------------------------------------------------------------------------
# ImportPipeline
# ---------------------------------------------------------------------------


class ImportPipeline:
    """End-to-end import pipeline that detects format, parses, validates,
    transforms, and loads data from a file.

    Args:
        schema: :class:`~importer.models.ImportSchema` describing the expected
            file structure.
        loader: Object that implements ``bulk_insert(rows: List[dict]) -> None``.
            Pass ``None`` for dry-run-only usage.
        config: Optional configuration dict.  Recognised keys:

            * ``batch_size`` (int) – rows per :meth:`load_batch` call.
            * ``max_file_size`` (int) – override the 100 MB limit in bytes.
            * ``sheet_name`` (str) – sheet name for Excel files.
            * ``date_format`` (str) – strptime format for date normalisation.
            * ``trim_strings`` (bool) – strip whitespace from string fields
              (default: ``True``).
    """

    def __init__(
        self,
        schema: ImportSchema,
        loader: Any,
        config: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.schema = schema
        self.loader = loader
        self.config: Dict[str, Any] = config or {}

        self._csv_parser = CsvParser()
        self._excel_parser = ExcelParser()
        self._json_parser = JsonParser()
        self._validator = SchemaValidator()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def run(
        self,
        filepath: str,
        format: Optional[FileFormat] = None,
    ) -> ImportResult:
        """Execute the full import pipeline.

        Steps:
        1. Validate file size.
        2. Detect format (unless *format* is provided).
        3. Parse raw rows using the appropriate parser.
        4. Validate and coerce each row with :class:`~importer.parsers.SchemaValidator`.
        5. Transform valid rows via :meth:`transform_row`.
        6. Load valid rows in batches via :meth:`load_batch`.
        7. Return an :class:`~importer.models.ImportResult`.

        Args:
            filepath: Absolute path to the file to import.
            format: Force a specific format; auto-detected when ``None``.

        Returns:
            :class:`~importer.models.ImportResult` with counters and any error
            rows.
        """
        start_time = time.monotonic()

        self.validate_file_size(filepath)

        fmt = format if format is not None else self.detect_format(filepath)
        raw_rows = self._parse(filepath, fmt)

        total_rows = len(raw_rows)
        error_import_rows: List[ImportRow] = []
        valid_rows: List[dict] = []
        skipped_rows = 0
        warnings: List[str] = []

        for idx, raw in enumerate(raw_rows, start=2):  # 2 = first data row after header
            annotated = dict(raw)
            annotated["__row_number__"] = idx
            import_row = self._validator.validate_row(annotated, self.schema)
            warnings.extend(
                [w for w in import_row.errors if "cannot coerce" in w or "truncated" in w]
            )
            if import_row.is_valid:
                transformed = self.transform_row(import_row.parsed_data)
                valid_rows.append(transformed)
            else:
                error_import_rows.append(import_row)

        loaded_count = 0
        load_errors: List[str] = []

        if valid_rows:
            batch_size = self.config.get("batch_size", _DEFAULT_BATCH_SIZE)
            loaded_count, load_errors = self.load_batch(valid_rows, batch_size=batch_size)

        if load_errors:
            warnings.extend(load_errors)

        duration = time.monotonic() - start_time

        return ImportResult(
            total_rows=total_rows,
            success_rows=loaded_count,
            error_rows=len(error_import_rows),
            skipped_rows=skipped_rows,
            errors=error_import_rows,
            warnings=warnings,
            duration_seconds=duration,
        )

    def dry_run(
        self,
        filepath: str,
        format: Optional[FileFormat] = None,
    ) -> ImportResult:
        """Run the full pipeline without calling the loader.

        Useful for pre-flight validation.  The :attr:`loader` is never invoked.

        Args:
            filepath: Path to the source file.
            format: Optional forced format.

        Returns:
            :class:`~importer.models.ImportResult` with ``success_rows``
            reflecting how many rows *would* have been loaded.
        """
        start_time = time.monotonic()

        self.validate_file_size(filepath)

        fmt = format if format is not None else self.detect_format(filepath)
        raw_rows = self._parse(filepath, fmt)

        total_rows = len(raw_rows)
        error_import_rows: List[ImportRow] = []
        valid_rows: List[dict] = []
        warnings: List[str] = []

        for idx, raw in enumerate(raw_rows, start=2):
            annotated = dict(raw)
            annotated["__row_number__"] = idx
            import_row = self._validator.validate_row(annotated, self.schema)
            if import_row.is_valid:
                valid_rows.append(self.transform_row(import_row.parsed_data))
            else:
                error_import_rows.append(import_row)

        duration = time.monotonic() - start_time

        return ImportResult(
            total_rows=total_rows,
            success_rows=len(valid_rows),
            error_rows=len(error_import_rows),
            skipped_rows=0,
            errors=error_import_rows,
            warnings=warnings,
            duration_seconds=duration,
        )

    def detect_format(self, filepath: str) -> FileFormat:
        """Determine the file format from magic bytes, then file extension.

        Magic-byte detection takes priority over the extension so that
        misnamed files (e.g. ``data.csv`` that is actually an Excel file) are
        handled correctly.

        Args:
            filepath: Path to the file.

        Returns:
            The detected :class:`~importer.models.FileFormat`.

        Raises:
            :class:`~importer.models.UnsupportedFormatError`: If the format
                cannot be determined.
        """
        # Check magic bytes first
        try:
            with open(filepath, "rb") as fh:
                magic = fh.read(8)
            for prefix, fmt in _MAGIC_MAP:
                if magic.startswith(prefix):
                    # Distinguish JSON array vs JSONL from extension when ambiguous
                    if fmt == FileFormat.JSON:
                        ext = os.path.splitext(filepath)[1].lower()
                        if ext in (".jsonl", ".ndjson"):
                            return FileFormat.JSONL
                    return fmt
        except OSError:
            pass

        # Fall back to extension
        ext = os.path.splitext(filepath)[1].lower()
        if ext in _EXTENSION_MAP:
            return _EXTENSION_MAP[ext]

        raise UnsupportedFormatError(
            f"Cannot determine file format for '{filepath}'",
            filepath=filepath,
        )

    def transform_row(self, row: dict) -> dict:
        """Apply configured transformations to a coerced row dict.

        Transformations applied (in order):
        1. String trimming (enabled by default; disable with
           ``config["trim_strings"] = False``).
        2. Date normalisation: ``datetime.date`` / ``datetime.datetime`` values
           are converted to ISO-8601 strings when ``config["date_format"]``
           is ``"iso"`` (the default).

        Args:
            row: Coerced row dict from :class:`~importer.parsers.SchemaValidator`.

        Returns:
            Transformed row dict.
        """
        from datetime import date, datetime

        trim = self.config.get("trim_strings", True)
        date_fmt = self.config.get("date_format", "iso")

        result: Dict[str, Any] = {}
        for key, value in row.items():
            if trim and isinstance(value, str):
                value = value.strip()
            if date_fmt == "iso" and isinstance(value, (date, datetime)):
                value = value.isoformat()
            result[key] = value

        return result

    def load_batch(
        self,
        rows: List[dict],
        batch_size: int = _DEFAULT_BATCH_SIZE,
    ) -> Tuple[int, List[str]]:
        """Insert *rows* into the loader in batches of *batch_size*.

        Calls ``self.loader.bulk_insert(batch)`` for each slice.  Each call is
        independent; a failure in one batch does not abort subsequent batches.

        Args:
            rows: Fully validated and transformed row dicts.
            batch_size: Maximum rows per ``bulk_insert`` call.

        Returns:
            ``(loaded_count, error_messages)`` where *loaded_count* is the
            total number of rows successfully handed to the loader and
            *error_messages* contains any exception messages from failed
            batches.
        """
        loaded_count = 0
        errors: List[str] = []

        for start in range(0, len(rows), batch_size):
            batch = rows[start : start + batch_size]
            try:
                self.loader.bulk_insert(batch)
                loaded_count += len(batch)
            except Exception as exc:
                errors.append(
                    f"Batch starting at row {start + 1} failed: {exc}"
                )

        return loaded_count, errors

    def validate_file_size(self, filepath: str) -> None:
        """Raise :class:`~importer.models.ImportSizeLimitError` if the file
        exceeds the configured size limit (default: 100 MB).

        Args:
            filepath: Path to the file to check.

        Raises:
            :class:`~importer.models.ImportSizeLimitError`: When the file
                size exceeds the limit.
        """
        limit = self.config.get("max_file_size", _MAX_FILE_SIZE_BYTES)
        try:
            size = os.path.getsize(filepath)
        except OSError:
            return  # If we can't stat the file, let the parser fail naturally

        if size > limit:
            raise ImportSizeLimitError(
                f"File '{filepath}' is {size} bytes, exceeding the "
                f"{limit}-byte limit",
                file_size_bytes=size,
                limit_bytes=limit,
            )

    def generate_error_report(self, result: ImportResult) -> str:
        """Serialise all error rows from *result* into a CSV string.

        The output CSV contains columns:
        ``row_number``, ``error_messages``, and one column per raw-data key
        found across all error rows.

        Args:
            result: An :class:`~importer.models.ImportResult` returned by
                :meth:`run` or :meth:`dry_run`.

        Returns:
            A UTF-8 CSV string suitable for writing to a file or HTTP response.
        """
        if not result.errors:
            return ""

        # Collect all raw-data keys for a consistent header
        all_keys: List[str] = []
        seen_keys: set = set()
        for import_row in result.errors:
            for k in import_row.raw_data.keys():
                if k not in seen_keys:
                    all_keys.append(k)
                    seen_keys.add(k)

        fieldnames = ["row_number", "error_messages"] + all_keys

        output = io.StringIO()
        writer = csv.DictWriter(
            output,
            fieldnames=fieldnames,
            extrasaction="ignore",
            lineterminator="\n",
        )
        writer.writeheader()

        for import_row in result.errors:
            record: Dict[str, Any] = {
                "row_number": import_row.row_number,
                "error_messages": " | ".join(import_row.errors),
            }
            record.update(import_row.raw_data)
            writer.writerow(record)

        return output.getvalue()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _parse(self, filepath: str, fmt: FileFormat) -> List[dict]:
        """Dispatch to the appropriate parser based on *fmt*.

        Args:
            filepath: Source file path.
            fmt: Detected or forced file format.

        Returns:
            List of raw row dicts from the parser.

        Raises:
            :class:`~importer.models.UnsupportedFormatError`: For unhandled
                format values.
        """
        sheet_name = self.config.get("sheet_name")

        if fmt in (FileFormat.CSV, FileFormat.TSV):
            return self._csv_parser.parse(filepath, self.schema)
        elif fmt == FileFormat.EXCEL:
            return self._excel_parser.parse(
                filepath, self.schema, sheet_name=sheet_name
            )
        elif fmt in (FileFormat.JSON, FileFormat.JSONL):
            return self._json_parser.parse(filepath, self.schema)
        else:
            raise UnsupportedFormatError(
                f"No parser registered for format '{fmt}'",
                filepath=filepath,
            )
