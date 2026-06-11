"""
Tests for the multi-format data import pipeline.

Only happy-path scenarios are covered here.  Error-path tests (empty files,
corrupted data, size limits, etc.) are out of scope for this module.
"""

from __future__ import annotations

import json
import os
import tempfile
from typing import List
from unittest.mock import MagicMock, call, patch

import pytest

from importer.models import (
    ColumnSchema,
    ColumnType,
    FileFormat,
    ImportSchema,
)
from importer.parsers import CsvParser, SchemaValidator
from importer.pipeline import ImportPipeline


# ---------------------------------------------------------------------------
# Shared helpers / fixtures
# ---------------------------------------------------------------------------


def _make_schema(
    columns: List[ColumnSchema] | None = None,
    allow_extra: bool = True,
) -> ImportSchema:
    """Return a minimal ImportSchema for testing."""
    if columns is None:
        columns = [
            ColumnSchema(name="id", type=ColumnType.INTEGER, required=True),
            ColumnSchema(name="name", type=ColumnType.STRING, required=True),
            ColumnSchema(name="email", type=ColumnType.EMAIL, required=False),
        ]
    return ImportSchema(
        name="test_schema",
        version="1.0",
        columns=columns,
        allow_extra_columns=allow_extra,
    )


def _make_loader() -> MagicMock:
    """Return a mock loader with a callable bulk_insert method."""
    loader = MagicMock()
    loader.bulk_insert = MagicMock(return_value=None)
    return loader


def _make_pipeline(
    schema: ImportSchema | None = None,
    loader=None,
    config: dict | None = None,
) -> ImportPipeline:
    """Return a configured ImportPipeline."""
    return ImportPipeline(
        schema=schema or _make_schema(),
        loader=loader or _make_loader(),
        config=config or {},
    )


def _write_tmp(content: str, suffix: str) -> str:
    """Write *content* to a named temp file and return its path."""
    fd, path = tempfile.mkstemp(suffix=suffix)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)
    return path


# ---------------------------------------------------------------------------
# test_csv_import_valid_50_rows
# ---------------------------------------------------------------------------


def test_csv_import_valid_50_rows():
    """A valid 50-row CSV should produce 50 success rows with 0 errors."""
    lines = ["id,name,email"]
    for i in range(1, 51):
        lines.append(f"{i},User {i},user{i}@example.com")
    path = _write_tmp("\n".join(lines), ".csv")

    try:
        loader = _make_loader()
        pipeline = _make_pipeline(loader=loader)
        result = pipeline.run(path)

        assert result.total_rows == 50
        assert result.success_rows == 50
        assert result.error_rows == 0
        assert result.errors == []
    finally:
        os.unlink(path)


# ---------------------------------------------------------------------------
# test_csv_with_semicolon_delimiter
# ---------------------------------------------------------------------------


def test_csv_with_semicolon_delimiter():
    """A CSV using semicolons as delimiters should be parsed correctly."""
    lines = ["id;name;email"]
    for i in range(1, 11):
        lines.append(f"{i};Person {i};p{i}@test.org")
    path = _write_tmp("\n".join(lines), ".csv")

    try:
        pipeline = _make_pipeline()
        result = pipeline.run(path)

        assert result.total_rows == 10
        assert result.success_rows == 10
        assert result.error_rows == 0
    finally:
        os.unlink(path)


# ---------------------------------------------------------------------------
# test_excel_import_valid
# ---------------------------------------------------------------------------


def test_excel_import_valid():
    """A valid in-memory .xlsx workbook should import all rows successfully."""
    pytest.importorskip("openpyxl")
    import openpyxl

    fd, path = tempfile.mkstemp(suffix=".xlsx")
    os.close(fd)

    try:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["id", "name", "email"])
        for i in range(1, 26):
            ws.append([i, f"User {i}", f"u{i}@example.com"])
        wb.save(path)

        loader = _make_loader()
        pipeline = _make_pipeline(loader=loader)
        result = pipeline.run(path)

        assert result.total_rows == 25
        assert result.success_rows == 25
        assert result.error_rows == 0
    finally:
        os.unlink(path)


# ---------------------------------------------------------------------------
# test_json_array_import
# ---------------------------------------------------------------------------


def test_json_array_import():
    """A JSON array of 20 objects should produce 20 imported rows."""
    records = [
        {"id": i, "name": f"Item {i}", "email": f"item{i}@json.io"}
        for i in range(1, 21)
    ]
    path = _write_tmp(json.dumps(records), ".json")

    try:
        pipeline = _make_pipeline()
        result = pipeline.run(path)

        assert result.total_rows == 20
        assert result.success_rows == 20
        assert result.error_rows == 0
    finally:
        os.unlink(path)


# ---------------------------------------------------------------------------
# test_jsonl_import
# ---------------------------------------------------------------------------


def test_jsonl_import():
    """A JSONL file with 15 lines should produce 15 imported rows."""
    lines = [
        json.dumps({"id": i, "name": f"Row {i}", "email": f"r{i}@jsonl.io"})
        for i in range(1, 16)
    ]
    path = _write_tmp("\n".join(lines), ".jsonl")

    try:
        pipeline = _make_pipeline()
        result = pipeline.run(path)

        assert result.total_rows == 15
        assert result.success_rows == 15
        assert result.error_rows == 0
    finally:
        os.unlink(path)


# ---------------------------------------------------------------------------
# test_schema_type_coercion
# ---------------------------------------------------------------------------


def test_schema_type_coercion():
    """String "42" in an INTEGER column should be coerced to int 42."""
    schema = _make_schema(
        columns=[
            ColumnSchema(name="id", type=ColumnType.INTEGER, required=True),
            ColumnSchema(name="name", type=ColumnType.STRING, required=True),
        ]
    )
    validator = SchemaValidator()
    raw_row = {"id": "42", "name": "Alice", "__row_number__": 2}
    import_row = validator.validate_row(raw_row, schema)

    assert import_row.is_valid, f"Unexpected errors: {import_row.errors}"
    assert import_row.parsed_data["id"] == 42
    assert isinstance(import_row.parsed_data["id"], int)


# ---------------------------------------------------------------------------
# test_dry_run_no_load
# ---------------------------------------------------------------------------


def test_dry_run_no_load():
    """dry_run should validate the file but never call loader.bulk_insert."""
    lines = ["id,name,email"] + [
        f"{i},Dry {i},dry{i}@run.com" for i in range(1, 11)
    ]
    path = _write_tmp("\n".join(lines), ".csv")

    try:
        loader = _make_loader()
        pipeline = _make_pipeline(loader=loader)
        result = pipeline.dry_run(path)

        loader.bulk_insert.assert_not_called()
        assert result.total_rows == 10
        assert result.success_rows == 10
    finally:
        os.unlink(path)


# ---------------------------------------------------------------------------
# test_batch_loading
# ---------------------------------------------------------------------------


def test_batch_loading():
    """1 200 rows should result in exactly 3 bulk_insert calls: 500, 500, 200."""
    lines = ["id,name,email"] + [
        f"{i},Batch {i},b{i}@batch.com" for i in range(1, 1201)
    ]
    path = _write_tmp("\n".join(lines), ".csv")

    try:
        loader = _make_loader()
        pipeline = _make_pipeline(
            loader=loader,
            config={"batch_size": 500},
        )
        result = pipeline.run(path)

        assert loader.bulk_insert.call_count == 3
        call_args = loader.bulk_insert.call_args_list
        assert len(call_args[0][0][0]) == 500
        assert len(call_args[1][0][0]) == 500
        assert len(call_args[2][0][0]) == 200
        assert result.success_rows == 1200
    finally:
        os.unlink(path)


# ---------------------------------------------------------------------------
# test_detect_csv_format
# ---------------------------------------------------------------------------


def test_detect_csv_format():
    """A file with a .csv extension should be detected as FileFormat.CSV."""
    path = _write_tmp("id,name\n1,Alice\n", ".csv")

    try:
        pipeline = _make_pipeline()
        fmt = pipeline.detect_format(path)
        assert fmt == FileFormat.CSV
    finally:
        os.unlink(path)


# ---------------------------------------------------------------------------
# test_required_column_missing
# ---------------------------------------------------------------------------


def test_required_column_missing():
    """A row that lacks a required column should produce an ImportRow with errors."""
    schema = _make_schema(
        columns=[
            ColumnSchema(name="id", type=ColumnType.INTEGER, required=True),
            ColumnSchema(name="name", type=ColumnType.STRING, required=True),
        ]
    )
    validator = SchemaValidator()

    # Row is missing the required "name" column
    raw_row = {"id": "7", "__row_number__": 3}
    import_row = validator.validate_row(raw_row, schema)

    assert not import_row.is_valid
    assert any("name" in err.lower() for err in import_row.errors), (
        f"Expected error mentioning 'name', got: {import_row.errors}"
    )
