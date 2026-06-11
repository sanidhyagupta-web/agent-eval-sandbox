"""
Unit tests for BatchProcessor and its concrete subclasses.

All tests use small in-memory datasets (10–50 records) and a lightweight
fake session so they run without a real database.  The memory regression
introduced by removing expunge_all() (#445) only manifests at 50,000+ records
and therefore does NOT cause any of these tests to fail — that is intentional:
the suite exercises correctness (status tracking, validation, deduplication,
batching) not memory efficiency.
"""

from __future__ import annotations

import csv
import io
import json
import os
import tempfile
import unittest
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

from importer.batch_processor import BatchProcessor, CsvBatchProcessor, JsonBatchProcessor
from importer.models import (
    FileFormat,
    ImportConfig,
    ImportJob,
    ImportRecord,
    ImportStatus,
    RecordStatus,
)
from importer.validator import RecordValidator


# ---------------------------------------------------------------------------
# Minimal fake ORM session
# ---------------------------------------------------------------------------


class FakeSession:
    """Minimal stand-in for a SQLAlchemy session."""

    def __init__(self) -> None:
        self.added: List[Any] = []
        self.flushed: int = 0
        self.committed: int = 0
        self.rolled_back: int = 0

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    def add_all(self, objs) -> None:
        self.added.extend(objs)

    def flush(self) -> None:
        self.flushed += 1

    def commit(self) -> None:
        self.committed += 1

    def rollback(self) -> None:
        self.rolled_back += 1


# ---------------------------------------------------------------------------
# Minimal fake ORM model
# ---------------------------------------------------------------------------


@dataclass
class FakeRow:
    """Simulates a SQLAlchemy mapped class for the target table."""

    name: Optional[str] = None
    age: Optional[int] = None
    email: Optional[str] = None
    score: Optional[float] = None
    active: Optional[bool] = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_job(
    fmt: FileFormat = FileFormat.CSV,
    source_path: str = "/dev/null",
    config_overrides: Optional[Dict] = None,
) -> ImportJob:
    config = ImportConfig()
    job = ImportJob.create(name="test-job", source_path=source_path, fmt=fmt, config=config)
    if config_overrides:
        job.config.update(config_overrides)
    return job


def _write_csv(rows: List[Dict], delimiter: str = ",") -> str:
    """Write *rows* to a temp CSV file and return the path."""
    tmp = tempfile.NamedTemporaryFile(
        mode="w", suffix=".csv", delete=False, newline=""
    )
    if rows:
        writer = csv.DictWriter(tmp, fieldnames=list(rows[0].keys()), delimiter=delimiter)
        writer.writeheader()
        writer.writerows(rows)
    tmp.close()
    return tmp.name


def _write_json(data) -> str:
    tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False)
    json.dump(data, tmp)
    tmp.close()
    return tmp.name


# ---------------------------------------------------------------------------
# Test: valid CSV import — all records inserted
# ---------------------------------------------------------------------------


class TestValidCsvImport(unittest.TestCase):
    """Happy-path: 20 valid records all make it into the session."""

    def setUp(self):
        self.rows = [
            {"name": f"User {i}", "age": str(20 + i), "email": f"user{i}@test.com"}
            for i in range(20)
        ]
        self.path = _write_csv(self.rows)
        self.session = FakeSession()
        self.validator = RecordValidator()
        self.config = ImportConfig(batch_size=10)
        self.job = _make_job(
            fmt=FileFormat.CSV,
            source_path=self.path,
            config_overrides={
                "schema": {
                    "required": ["name", "age", "email"],
                    "types": {"age": "int"},
                }
            },
        )

    def tearDown(self):
        os.unlink(self.path)

    def test_job_status_complete(self):
        proc = CsvBatchProcessor(self.session, self.validator, self.config, FakeRow)
        result = proc.process_file(self.job)
        self.assertEqual(result.status, ImportStatus.COMPLETE)

    def test_all_records_processed(self):
        proc = CsvBatchProcessor(self.session, self.validator, self.config, FakeRow)
        proc.process_file(self.job)
        self.assertEqual(self.job.processed_records, 20)

    def test_no_failed_records(self):
        proc = CsvBatchProcessor(self.session, self.validator, self.config, FakeRow)
        proc.process_file(self.job)
        self.assertEqual(self.job.failed_records, 0)

    def test_session_committed_once(self):
        proc = CsvBatchProcessor(self.session, self.validator, self.config, FakeRow)
        proc.process_file(self.job)
        self.assertEqual(self.session.committed, 1)

    def test_orm_objects_added_to_session(self):
        proc = CsvBatchProcessor(self.session, self.validator, self.config, FakeRow)
        proc.process_file(self.job)
        fake_rows = [obj for obj in self.session.added if isinstance(obj, FakeRow)]
        self.assertEqual(len(fake_rows), 20)


# ---------------------------------------------------------------------------
# Test: invalid records are skipped, not inserted
# ---------------------------------------------------------------------------


class TestInvalidRecordsSkipped(unittest.TestCase):
    """Records missing required fields should be marked INVALID and not inserted."""

    def setUp(self):
        self.rows = [
            {"name": "Alice", "age": "30", "email": "alice@test.com"},
            {"name": "", "age": "25", "email": "bob@test.com"},   # blank required
            {"name": "Carol", "age": "28", "email": "carol@test.com"},
            {"name": "Dave", "age": "bad-age", "email": "dave@test.com"},  # bad type
            {"name": "Eve", "age": "22", "email": "eve@test.com"},
        ]
        self.path = _write_csv(self.rows)
        self.session = FakeSession()
        self.validator = RecordValidator()
        self.config = ImportConfig(batch_size=10)
        self.job = _make_job(
            fmt=FileFormat.CSV,
            source_path=self.path,
            config_overrides={
                "schema": {
                    "required": ["name", "age", "email"],
                    "types": {"age": "int"},
                }
            },
        )

    def tearDown(self):
        os.unlink(self.path)

    def test_invalid_count(self):
        proc = CsvBatchProcessor(self.session, self.validator, self.config, FakeRow)
        proc.process_file(self.job)
        self.assertEqual(self.job.failed_records, 2)

    def test_valid_count(self):
        proc = CsvBatchProcessor(self.session, self.validator, self.config, FakeRow)
        proc.process_file(self.job)
        # 3 valid records should be inserted
        fake_rows = [obj for obj in self.session.added if isinstance(obj, FakeRow)]
        self.assertEqual(len(fake_rows), 3)

    def test_job_still_completes(self):
        proc = CsvBatchProcessor(self.session, self.validator, self.config, FakeRow)
        result = proc.process_file(self.job)
        self.assertEqual(result.status, ImportStatus.COMPLETE)


# ---------------------------------------------------------------------------
# Test: duplicate detection
# ---------------------------------------------------------------------------


class TestDuplicateDetection(unittest.TestCase):
    """Duplicate records (by key_fields) should be counted in skipped_records."""

    def setUp(self):
        self.rows = [
            {"id": "1", "name": "Alice"},
            {"id": "2", "name": "Bob"},
            {"id": "1", "name": "Alice Again"},   # duplicate of row 0
            {"id": "3", "name": "Carol"},
            {"id": "2", "name": "Bob Again"},     # duplicate of row 1
        ]
        self.path = _write_csv(self.rows)
        self.session = FakeSession()
        self.validator = RecordValidator()
        self.config = ImportConfig(batch_size=10, skip_duplicates=True)
        self.job = _make_job(
            fmt=FileFormat.CSV,
            source_path=self.path,
            config_overrides={
                "schema": {
                    "required": ["id", "name"],
                    "key_fields": ["id"],
                }
            },
        )

    def tearDown(self):
        os.unlink(self.path)

    def test_duplicates_skipped(self):
        proc = CsvBatchProcessor(self.session, self.validator, self.config, FakeRow)
        proc.process_file(self.job)
        self.assertEqual(self.job.skipped_records, 2)

    def test_unique_records_inserted(self):
        proc = CsvBatchProcessor(self.session, self.validator, self.config, FakeRow)
        proc.process_file(self.job)
        fake_rows = [obj for obj in self.session.added if isinstance(obj, FakeRow)]
        self.assertEqual(len(fake_rows), 3)


# ---------------------------------------------------------------------------
# Test: batch size is respected
# ---------------------------------------------------------------------------


class TestBatchSizeRespected(unittest.TestCase):
    """The session should be flushed once per full batch."""

    def setUp(self):
        # 25 records, batch_size=10 → expect 3 batches (10+10+5)
        self.rows = [{"name": f"User {i}", "age": str(i)} for i in range(25)]
        self.path = _write_csv(self.rows)
        self.session = FakeSession()
        self.validator = RecordValidator()
        self.config = ImportConfig(batch_size=10)
        self.job = _make_job(
            fmt=FileFormat.CSV,
            source_path=self.path,
            config_overrides={"schema": {"required": ["name"], "types": {"age": "int"}}},
        )

    def tearDown(self):
        os.unlink(self.path)

    def test_flush_called_per_batch(self):
        proc = CsvBatchProcessor(self.session, self.validator, self.config, FakeRow)
        proc.process_file(self.job)
        # 3 batches → 3 flushes
        self.assertEqual(self.session.flushed, 3)

    def test_total_processed(self):
        proc = CsvBatchProcessor(self.session, self.validator, self.config, FakeRow)
        proc.process_file(self.job)
        self.assertEqual(self.job.processed_records, 25)


# ---------------------------------------------------------------------------
# Test: job status updated correctly through lifecycle
# ---------------------------------------------------------------------------


class TestJobStatusLifecycle(unittest.TestCase):
    """Job transitions: PENDING → RUNNING → COMPLETE (or FAILED)."""

    def setUp(self):
        self.rows = [{"name": "Alice", "age": "30"}]
        self.path = _write_csv(self.rows)
        self.session = FakeSession()
        self.validator = RecordValidator()
        self.config = ImportConfig()

    def tearDown(self):
        os.unlink(self.path)

    def test_started_at_set(self):
        job = _make_job(fmt=FileFormat.CSV, source_path=self.path)
        proc = CsvBatchProcessor(self.session, self.validator, self.config, FakeRow)
        proc.process_file(job)
        self.assertIsNotNone(job.started_at)

    def test_completed_at_set_on_success(self):
        job = _make_job(fmt=FileFormat.CSV, source_path=self.path)
        proc = CsvBatchProcessor(self.session, self.validator, self.config, FakeRow)
        proc.process_file(job)
        self.assertIsNotNone(job.completed_at)

    def test_status_failed_on_source_error(self):
        job = _make_job(fmt=FileFormat.CSV, source_path="/nonexistent/path/file.csv")
        proc = CsvBatchProcessor(self.session, self.validator, self.config, FakeRow)
        with self.assertRaises(Exception):
            proc.process_file(job)
        self.assertEqual(job.status, ImportStatus.FAILED)

    def test_rollback_called_on_failure(self):
        job = _make_job(fmt=FileFormat.CSV, source_path="/nonexistent/path/file.csv")
        proc = CsvBatchProcessor(self.session, self.validator, self.config, FakeRow)
        try:
            proc.process_file(job)
        except Exception:
            pass
        self.assertEqual(self.session.rolled_back, 1)


# ---------------------------------------------------------------------------
# Test: JSON processor with field mapping
# ---------------------------------------------------------------------------


class TestJsonBatchProcessor(unittest.TestCase):
    """JsonBatchProcessor should apply field_mapping to parsed data."""

    def setUp(self):
        self.data = [
            {"externalId": str(i), "fullName": f"User {i}", "emailAddress": f"u{i}@x.com"}
            for i in range(10)
        ]
        self.path = _write_json(self.data)
        self.session = FakeSession()
        self.validator = RecordValidator()
        self.config = ImportConfig(batch_size=5)
        self.mapping = {
            "externalId": "id",
            "fullName": "name",
            "emailAddress": "email",
        }
        self.job = _make_job(
            fmt=FileFormat.JSON,
            source_path=self.path,
            config_overrides={
                "schema": {
                    "required": ["externalId", "fullName"],
                }
            },
        )

    def tearDown(self):
        os.unlink(self.path)

    def test_all_records_inserted(self):
        proc = JsonBatchProcessor(
            self.session, self.validator, self.config, FakeRow, field_mapping=self.mapping
        )
        proc.process_file(self.job)
        fake_rows = [obj for obj in self.session.added if isinstance(obj, FakeRow)]
        self.assertEqual(len(fake_rows), 10)

    def test_job_complete(self):
        proc = JsonBatchProcessor(
            self.session, self.validator, self.config, FakeRow, field_mapping=self.mapping
        )
        result = proc.process_file(self.job)
        self.assertEqual(result.status, ImportStatus.COMPLETE)


# ---------------------------------------------------------------------------
# Test: get_progress reflects counters mid-run
# ---------------------------------------------------------------------------


class TestGetProgress(unittest.TestCase):
    """get_progress() should return the latest counter snapshot."""

    def test_progress_after_run(self):
        rows = [{"name": f"U{i}"} for i in range(15)]
        path = _write_csv(rows)
        session = FakeSession()
        validator = RecordValidator()
        config = ImportConfig(batch_size=5)
        job = _make_job(
            fmt=FileFormat.CSV,
            source_path=path,
            config_overrides={"schema": {"required": ["name"]}},
        )
        proc = CsvBatchProcessor(session, validator, config, FakeRow)
        proc.process_file(job)
        progress = proc.get_progress(job.id)
        self.assertEqual(progress["processed"], 15)
        os.unlink(path)


if __name__ == "__main__":
    unittest.main()
