"""
Format-specific parsers and schema validator for the import pipeline.

Parsers:
    CsvParser  — handles CSV, TSV, and semicolon-delimited files.
    ExcelParser — handles .xlsx/.xls files via openpyxl.
    JsonParser  — handles JSON arrays and JSONL (newline-delimited JSON).

Validator:
    SchemaValidator — validates and coerces a single row dict against an
                      ImportSchema.
"""

from __future__ import annotations

import csv
import io
import json
import re
import logging
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple

from .models import (
    ColumnSchema,
    ColumnType,
    ImportRow,
    ImportSchema,
    SchemaValidationError,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_COMMENT_PREFIX = "#"
_ENCODING_ATTEMPTS = ["utf-8-sig", "utf-8", "latin-1", "cp1252"]
_SNIFF_SIZE = 4096
_HEADER_SCAN_ROWS = 10
_HEADER_DENSITY_THRESHOLD = 0.5  # fraction of cells that must be non-empty strings


# ---------------------------------------------------------------------------
# CsvParser
# ---------------------------------------------------------------------------


class CsvParser:
    """Parser for CSV, TSV, and delimiter-separated value files."""

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def parse(self, filepath: str, schema: ImportSchema) -> List[dict]:
        """Open *filepath*, detect encoding/delimiter, and return row dicts.

        Rows whose first non-whitespace character is ``#`` are treated as
        comments and skipped.  The first non-comment row is treated as the
        header.

        Args:
            filepath: Absolute path to the source file.
            schema: Import schema (used to validate the header).

        Returns:
            List of ``{column_name: raw_string_value}`` dicts, one per data
            row.

        Raises:
            SchemaValidationError: If required columns are missing from the
                header.
        """
        encoding = self.detect_encoding(filepath)
        delimiter = self.detect_delimiter(filepath)

        rows: List[dict] = []
        header: Optional[List[str]] = None

        with open(filepath, newline="", encoding=encoding, errors="replace") as fh:
            reader = csv.reader(fh, delimiter=delimiter)
            for raw_row in reader:
                # Skip comment lines
                if raw_row and raw_row[0].lstrip().startswith(_COMMENT_PREFIX):
                    continue
                # Skip completely blank lines
                if not any(cell.strip() for cell in raw_row):
                    continue

                if header is None:
                    header = [col.strip() for col in raw_row]
                    missing = self.validate_header(header, schema)
                    if missing:
                        raise SchemaValidationError(
                            f"Required columns missing from header: {missing}",
                            missing_columns=missing,
                        )
                    continue

                # Pad / trim row to match header length
                padded = raw_row + [""] * max(0, len(header) - len(raw_row))
                row_dict = {header[i]: padded[i] for i in range(len(header))}
                rows.append(row_dict)

        return rows

    def detect_delimiter(self, filepath: str) -> str:
        """Sniff the first *_SNIFF_SIZE* bytes to detect the field delimiter.

        Recognised delimiters: comma (``,``), semicolon (``;``), tab (``\\t``).

        Returns:
            The detected delimiter character.  Defaults to ``,`` if detection
            is inconclusive.
        """
        encoding = self.detect_encoding(filepath)
        try:
            with open(filepath, encoding=encoding, errors="replace") as fh:
                sample = fh.read(_SNIFF_SIZE)
        except OSError:
            return ","

        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
            return dialect.delimiter
        except csv.Error:
            # Fall back to counting occurrences
            counts = {
                ",": sample.count(","),
                ";": sample.count(";"),
                "\t": sample.count("\t"),
            }
            best = max(counts, key=lambda k: counts[k])
            return best if counts[best] > 0 else ","

    def detect_encoding(self, filepath: str) -> str:
        """Attempt to decode the file using several encodings in priority order.

        The priority order is: UTF-8-BOM, UTF-8, latin-1, cp1252.

        Returns:
            The first encoding that successfully decodes the entire file.
            Falls back to ``latin-1`` (which never raises) as a last resort.
        """
        for enc in _ENCODING_ATTEMPTS:
            try:
                with open(filepath, encoding=enc, errors="strict") as fh:
                    fh.read()
                return enc
            except (UnicodeDecodeError, LookupError):
                continue
        return "latin-1"

    def validate_header(
        self, headers: List[str], schema: ImportSchema
    ) -> List[str]:
        """Return the names of required columns absent from *headers*.

        Args:
            headers: Column names extracted from the file's header row.
            schema: Import schema whose required columns are checked.

        Returns:
            List of missing required column names (empty list when valid).
        """
        normalised = {h.strip().lower() for h in headers}
        missing: List[str] = []
        for col in schema.columns:
            if col.required and col.name.lower() not in normalised:
                missing.append(col.name)
        return missing


# ---------------------------------------------------------------------------
# ExcelParser
# ---------------------------------------------------------------------------


class ExcelParser:
    """Parser for Excel workbooks (.xlsx / .xls) using *openpyxl*."""

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def parse(
        self,
        filepath: str,
        schema: ImportSchema,
        sheet_name: Optional[str] = None,
    ) -> List[dict]:
        """Load an Excel workbook and return data rows as dicts.

        Behaviour:
        * If *sheet_name* is ``None`` the first sheet is used.
        * Merged cells are resolved to the top-left cell's value.
        * Rows where every cell is ``None`` or empty are skipped.
        * The header row is auto-detected (see :meth:`detect_header_row`).

        Args:
            filepath: Path to the ``.xlsx`` file.
            schema: Import schema used for header validation.
            sheet_name: Optional sheet name to read.  Defaults to the first
                sheet.

        Returns:
            List of row dicts keyed by the header values.

        Raises:
            SchemaValidationError: If required columns are absent.
        """
        try:
            import openpyxl  # type: ignore
        except ImportError as exc:
            raise ImportError(
                "openpyxl is required for Excel parsing: pip install openpyxl"
            ) from exc

        wb = openpyxl.load_workbook(filepath, data_only=True)

        if sheet_name is not None:
            ws = wb[sheet_name]
        else:
            ws = wb.active

        # Resolve merged cells so every cell has a value
        self._unmerge_cells(ws)

        header_row_idx = self.detect_header_row(ws)
        all_rows = list(ws.iter_rows(values_only=True))

        if header_row_idx >= len(all_rows):
            return []

        raw_header = [
            str(cell).strip() if cell is not None else ""
            for cell in all_rows[header_row_idx]
        ]
        # Remove trailing empty header columns
        while raw_header and raw_header[-1] == "":
            raw_header.pop()

        missing = CsvParser().validate_header(raw_header, schema)
        if missing:
            raise SchemaValidationError(
                f"Required columns missing from Excel header: {missing}",
                missing_columns=missing,
            )

        rows: List[dict] = []
        for row_values in all_rows[header_row_idx + 1 :]:
            # Skip empty rows
            if not any(v is not None and str(v).strip() != "" for v in row_values):
                continue
            padded = list(row_values) + [None] * max(
                0, len(raw_header) - len(row_values)
            )
            row_dict = {
                raw_header[i]: (
                    str(padded[i]).strip() if padded[i] is not None else ""
                )
                for i in range(len(raw_header))
            }
            rows.append(row_dict)

        return rows

    def get_sheet_names(self, filepath: str) -> List[str]:
        """Return the names of all sheets in the workbook.

        Args:
            filepath: Path to the ``.xlsx`` file.

        Returns:
            Ordered list of sheet name strings.
        """
        try:
            import openpyxl  # type: ignore
        except ImportError as exc:
            raise ImportError(
                "openpyxl is required: pip install openpyxl"
            ) from exc
        wb = openpyxl.load_workbook(filepath, read_only=True)
        return wb.sheetnames

    def detect_header_row(self, sheet) -> int:
        """Scan the first *_HEADER_SCAN_ROWS* rows and return the index of the
        row most likely to be the header.

        A row is considered a candidate header when more than 50 % of its cells
        contain non-empty string values.

        Args:
            sheet: An openpyxl ``Worksheet`` object.

        Returns:
            0-based row index.  Falls back to ``0`` if no candidate found.
        """
        rows = list(sheet.iter_rows(values_only=True, max_row=_HEADER_SCAN_ROWS))
        for idx, row in enumerate(rows):
            if not row:
                continue
            non_empty_strings = sum(
                1
                for cell in row
                if cell is not None and isinstance(cell, str) and cell.strip() != ""
            )
            if len(row) > 0 and non_empty_strings / len(row) > _HEADER_DENSITY_THRESHOLD:
                return idx
        return 0

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _unmerge_cells(ws) -> None:
        """Expand merged cell ranges so every cell carries the top-left value.

        Modifies the worksheet in-place.
        """
        try:
            import openpyxl  # type: ignore
            from openpyxl.utils import range_boundaries  # type: ignore
        except ImportError:
            return

        # Make a copy because we may modify the set during iteration
        merged_ranges = list(ws.merged_cells.ranges)
        for merged_range in merged_ranges:
            min_col, min_row, max_col, max_row = range_boundaries(str(merged_range))
            top_left_value = ws.cell(row=min_row, column=min_col).value
            ws.unmerge_cells(str(merged_range))
            for row in range(min_row, max_row + 1):
                for col in range(min_col, max_col + 1):
                    ws.cell(row=row, column=col).value = top_left_value


# ---------------------------------------------------------------------------
# JsonParser
# ---------------------------------------------------------------------------


class JsonParser:
    """Parser for JSON array files and JSONL (newline-delimited JSON) files."""

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def parse(self, filepath: str, schema: ImportSchema) -> List[dict]:
        """Read a JSON or JSONL file and return a list of record dicts.

        The method first attempts to parse the file as a standard JSON array.
        If that fails it falls back to JSONL mode (one JSON object per line).
        Blank lines are ignored in JSONL mode.

        Args:
            filepath: Path to the source file.
            schema: Import schema (used for structural validation).

        Returns:
            List of ``{field: value}`` dicts.

        Raises:
            SchemaValidationError: If structural problems are found.
            ValueError: If neither JSON nor JSONL parsing succeeds.
        """
        encoding = CsvParser().detect_encoding(filepath)

        with open(filepath, encoding=encoding, errors="replace") as fh:
            content = fh.read().strip()

        # Try JSON array first
        if content.startswith("["):
            try:
                data = json.loads(content)
                errors = self.validate_structure(data, schema)
                if errors:
                    raise SchemaValidationError(
                        "; ".join(errors),
                        missing_columns=[],
                    )
                return data
            except json.JSONDecodeError:
                pass  # fall through to JSONL

        # Try JSONL
        records: List[dict] = []
        parse_errors: List[str] = []
        for lineno, line in enumerate(content.splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    records.append(obj)
                else:
                    parse_errors.append(
                        f"Line {lineno}: expected JSON object, got {type(obj).__name__}"
                    )
            except json.JSONDecodeError as exc:
                parse_errors.append(f"Line {lineno}: {exc}")

        if parse_errors:
            logger.warning("JSONL parse warnings: %s", parse_errors)

        return records

    def validate_structure(self, data: Any, schema: ImportSchema) -> List[str]:
        """Validate the top-level structure of parsed JSON data.

        Checks:
        * *data* must be a list.
        * Each element must be a dict.
        * Required columns must appear in at least one element.

        Args:
            data: The parsed Python object.
            schema: Import schema to validate against.

        Returns:
            List of error message strings (empty when valid).
        """
        errors: List[str] = []

        if not isinstance(data, list):
            errors.append(
                f"JSON root must be an array, got {type(data).__name__}"
            )
            return errors

        for idx, item in enumerate(data):
            if not isinstance(item, dict):
                errors.append(
                    f"Element {idx} is not a JSON object: {type(item).__name__}"
                )

        if errors:
            return errors

        if data:
            sample_keys = {k.lower() for k in data[0].keys()}
            for col in schema.columns:
                if col.required and col.name.lower() not in sample_keys:
                    errors.append(
                        f"Required column '{col.name}' not found in first JSON record"
                    )

        return errors


# ---------------------------------------------------------------------------
# SchemaValidator
# ---------------------------------------------------------------------------


class SchemaValidator:
    """Validates and coerces a raw row dict against an ImportSchema."""

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def validate_row(self, row: dict, schema: ImportSchema) -> ImportRow:
        """Validate a single raw row against *schema*.

        The raw *row* dict is coerced and checked for:
        * Missing required fields.
        * Values exceeding ``max_length``.
        * Values not matching the declared ``pattern``.

        Args:
            row: Raw ``{column_name: string_value}`` dict from the parser.
            schema: Import schema to validate against.

        Returns:
            An :class:`~importer.models.ImportRow` with ``parsed_data``
            populated on success, or ``errors`` populated on failure.
        """
        # Determine row_number from row meta if available
        row_number = int(row.get("__row_number__", 0))
        clean_row = {k: v for k, v in row.items() if not k.startswith("__")}

        coerced, warnings = self.coerce_types(clean_row, schema)
        errors: List[str] = list(warnings)

        # Check required fields
        for col_name in schema.required_columns():
            val = coerced.get(col_name)
            if val is None or (isinstance(val, str) and val.strip() == ""):
                errors.append(f"Required column '{col_name}' is missing or empty")

        # Per-column validation
        for col in schema.columns:
            val = coerced.get(col.name)
            if val is None:
                continue

            str_val = str(val)

            # max_length check (strings / emails only)
            if col.max_length is not None and isinstance(val, str):
                if len(val) > col.max_length:
                    errors.append(
                        f"Column '{col.name}': value length {len(val)} exceeds "
                        f"max_length {col.max_length}"
                    )

            # Pattern check
            if col.pattern is not None:
                if not re.fullmatch(col.pattern, str_val):
                    errors.append(
                        f"Column '{col.name}': value '{str_val}' does not match "
                        f"pattern '{col.pattern}'"
                    )

        return ImportRow(
            row_number=row_number,
            raw_data=clean_row,
            parsed_data=coerced,
            errors=errors,
        )

    def coerce_types(
        self, row: dict, schema: ImportSchema
    ) -> Tuple[dict, List[str]]:
        """Attempt to cast each field value to the type declared in *schema*.

        Type coercions performed:
        * ``INTEGER``: ``int(value)``
        * ``FLOAT``: ``float(value)``
        * ``BOOLEAN``: "true"/"yes"/"1" → True; "false"/"no"/"0" → False
        * ``DATE``: ISO-8601 date string → ``datetime.date``
        * ``DATETIME``: ISO-8601 datetime string → ``datetime.datetime``
        * ``STRING`` / ``EMAIL``: stripped string (no numeric cast)

        Args:
            row: Raw string-valued dict.
            schema: Import schema providing per-column type information.

        Returns:
            ``(coerced_row, coercion_warnings)`` where *coercion_warnings* is
            a list of non-fatal messages produced during coercion.
        """
        coerced: Dict[str, Any] = dict(row)
        warnings: List[str] = []

        for col in schema.columns:
            raw_val = row.get(col.name)
            if raw_val is None:
                continue

            str_val = str(raw_val).strip()

            if col.type == ColumnType.INTEGER:
                try:
                    coerced[col.name] = int(str_val)
                except ValueError:
                    try:
                        coerced[col.name] = int(float(str_val))
                        warnings.append(
                            f"Column '{col.name}': truncated float '{str_val}' to int"
                        )
                    except ValueError:
                        warnings.append(
                            f"Column '{col.name}': cannot coerce '{str_val}' to int"
                        )

            elif col.type == ColumnType.FLOAT:
                try:
                    coerced[col.name] = float(str_val)
                except ValueError:
                    warnings.append(
                        f"Column '{col.name}': cannot coerce '{str_val}' to float"
                    )

            elif col.type == ColumnType.BOOLEAN:
                lower = str_val.lower()
                if lower in {"true", "yes", "1", "on"}:
                    coerced[col.name] = True
                elif lower in {"false", "no", "0", "off"}:
                    coerced[col.name] = False
                else:
                    warnings.append(
                        f"Column '{col.name}': cannot coerce '{str_val}' to boolean"
                    )

            elif col.type == ColumnType.DATE:
                try:
                    coerced[col.name] = date.fromisoformat(str_val)
                except ValueError:
                    warnings.append(
                        f"Column '{col.name}': cannot parse '{str_val}' as date"
                    )

            elif col.type == ColumnType.DATETIME:
                try:
                    coerced[col.name] = datetime.fromisoformat(str_val)
                except ValueError:
                    warnings.append(
                        f"Column '{col.name}': cannot parse '{str_val}' as datetime"
                    )

            else:
                # STRING and EMAIL — just strip whitespace
                coerced[col.name] = str_val

        return coerced, warnings
