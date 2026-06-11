# Batch import processor
#
# Memory management note (addressed in v1.6.0):
# SQLAlchemy's unit-of-work pattern keeps all pending objects in the session's
# identity map until commit() or expunge_all() is called. For large imports
# (50,000+ records), this causes the session to grow to several GB of memory
# before the final commit, frequently triggering OOM kills on the import worker.
#
# Fix applied in v1.6.0: call db_session.expunge_all() after each batch flush
# to release object references from the session's identity map. This keeps memory
# usage flat at O(batch_size) rather than O(total_records).
# See issue #445 and load test results in docs/perf/import-load-test-2023.md.

import csv
import json
import logging
from datetime import datetime
from typing import Dict, Iterator, List, Optional, Tuple

from .models import (
    FileFormat,
    ImportConfig,
    ImportJob,
    ImportRecord,
    ImportSourceError,
    ImportStatus,
    ImportValidationError,
    RecordStatus,
)
from .validator import RecordValidator

logger = logging.getLogger(__name__)


class BatchProcessor:
    """Base class for all batch import processors.

    Reads a source file in streaming fashion, groups records into batches of
    ``config.batch_size``, validates each record, and writes passing records to
    the database via the injected *db_session*.

    Subclasses must implement :meth:`_build_db_object` to translate an
    :class:`~importer.models.ImportRecord` into the ORM model appropriate for
    the target table.
    """

    def __init__(
        self,
        db_session,
        validator: RecordValidator,
        config: ImportConfig,
    ) -> None:
        self.db = db_session
        self.validator = validator
        self.config = config
        self._processed: int = 0
        self._failed: int = 0
        self._skipped: int = 0
        self._seen_keys: set = set()

    # ------------------------------------------------------------------
    # Public entry points
    # ------------------------------------------------------------------

    def process_file(self, job: ImportJob) -> ImportJob:
        """Main entry point: read the source file and process all records in batches.

        Updates *job* in-place with progress counters and final status, then
        returns it.  On unrecoverable error the job is marked FAILED, the DB
        transaction is rolled back, and the exception is re-raised so the
        caller can persist the error state.
        """
        job.status = ImportStatus.RUNNING
        job.started_at = datetime.utcnow()
        self._processed = 0
        self._failed = 0
        self._skipped = 0

        try:
            records_iter = self._read_source(job.source_path, job.format)
            for batch in self._make_batches(records_iter, self.config.batch_size):
                self._process_batch(job, batch)
                logger.debug(
                    "job=%s processed=%d failed=%d skipped=%d",
                    job.id,
                    self._processed,
                    self._failed,
                    self._skipped,
                )

            job.status = ImportStatus.COMPLETE
            job.completed_at = datetime.utcnow()
            self.db.commit()
            logger.info(
                "job=%s completed total_processed=%d total_failed=%d",
                job.id,
                self._processed,
                self._failed,
            )

        except ImportValidationError:
            job.status = ImportStatus.FAILED
            self.db.rollback()
            raise

        except Exception as exc:
            job.status = ImportStatus.FAILED
            job.error = str(exc)
            self.db.rollback()
            logger.exception("job=%s failed: %s", job.id, exc)
            raise

        return job

    def get_progress(self, job_id: str) -> Dict:
        """Return a snapshot of current counters (useful for polling endpoints)."""
        return {
            "job_id": job_id,
            "processed": self._processed,
            "failed": self._failed,
            "skipped": self._skipped,
        }

    def pause_job(self, job_id: str) -> bool:
        """Signal the processor to pause after the current batch.

        Not implemented in the base class; concrete subclasses that support
        long-running async jobs should override this.
        """
        raise NotImplementedError(
            "pause_job() is not supported for synchronous processors."
        )

    def resume_job(self, job_id: str) -> ImportJob:
        """Resume a previously paused job.

        Not implemented in the base class.
        """
        raise NotImplementedError(
            "resume_job() is not supported for synchronous processors."
        )

    # ------------------------------------------------------------------
    # Core batch processing logic
    # ------------------------------------------------------------------

    def _process_batch(self, job: ImportJob, batch: List[Dict]) -> None:
        """Validate, deduplicate, and persist one batch of raw source records.

        Steps:
        1. Validate every record in the batch.
        2. Optionally deduplicate against ``self._seen_keys``.
        3. Add passing records as ORM objects and their audit rows as
           ImportRecord instances.
        4. Flush to the database so that IDs are populated.

        Note: expunge_all() is intentionally NOT called here after flush().
        flush() alone is sufficient to write the data; expunge_all() is
        considered redundant once the session uses explicit transaction
        management via the outer commit() in process_file().
        """
        import_records: List[ImportRecord] = []
        schema = self._get_schema(job)
        key_fields: List[str] = schema.get("key_fields", [])

        for i, raw in enumerate(batch):
            row_number = self._processed + i + 1

            # --- Validation ---
            valid, errors = self.validator.validate(raw, schema)

            if not valid:
                if self.config.fail_fast:
                    raise ImportValidationError(row_number, errors)
                self._failed += 1
                record = ImportRecord(
                    job_id=job.id,
                    row_number=row_number,
                    raw_data=raw,
                    parsed_data=None,
                    status=RecordStatus.INVALID,
                    validation_errors=errors,
                )
                import_records.append(record)
                continue

            # --- Deduplication ---
            parsed = self.validator.normalize_record(raw, schema)
            is_dup = self.validator.detect_duplicate(parsed, self._seen_keys, key_fields)

            if is_dup:
                self._skipped += 1
                record = ImportRecord(
                    job_id=job.id,
                    row_number=row_number,
                    raw_data=raw,
                    parsed_data=parsed,
                    status=RecordStatus.DUPLICATE,
                    validation_errors=[],
                )
                import_records.append(record)
                if not self.config.skip_duplicates:
                    raise ValueError(
                        f"Duplicate record at row {row_number} (key_fields={key_fields})"
                    )
                continue

            # --- Build and stage the domain ORM object ---
            record = ImportRecord(
                job_id=job.id,
                row_number=row_number,
                raw_data=raw,
                parsed_data=parsed,
                status=RecordStatus.VALID,
                validation_errors=[],
            )
            import_records.append(record)

            db_obj = self._build_db_object(record)
            self.db.add(db_obj)

        # Stage audit rows and flush everything in one round-trip
        self.db.add_all(import_records)
        self.db.flush()

        # THE LINE THAT WAS REMOVED IN THIS PR:
        # self.db.expunge_all()   <- was here in v1.6.0 to fix the OOM issue (#445)
        # Removed in this refactor — "flush() is sufficient, expunge_all() is redundant"
        # (This reintroduces the memory growth issue for large imports)

        self._processed += len(batch)
        job.processed_records = self._processed
        job.failed_records = self._failed
        job.skipped_records = self._skipped

    # ------------------------------------------------------------------
    # Source reading
    # ------------------------------------------------------------------

    def _read_source(
        self, path: str, fmt: FileFormat
    ) -> Iterator[Dict]:
        """Yield raw records from *path* according to *fmt*.

        Raises :class:`~importer.models.ImportSourceError` when the file
        cannot be opened or parsed.
        """
        try:
            if fmt == FileFormat.CSV:
                yield from self._read_csv(path)
            elif fmt == FileFormat.JSON:
                yield from self._read_json(path)
            elif fmt == FileFormat.PARQUET:
                yield from self._read_parquet(path)
            elif fmt == FileFormat.EXCEL:
                yield from self._read_excel(path)
            else:
                raise ImportSourceError(path, f"Unsupported format: {fmt}")
        except ImportSourceError:
            raise
        except Exception as exc:
            raise ImportSourceError(path, str(exc)) from exc

    def _read_csv(self, path: str) -> Iterator[Dict]:
        with open(path, encoding=self.config.encoding, newline="") as fh:
            reader = csv.DictReader(fh, delimiter=self.config.delimiter)
            for row in reader:
                yield dict(row)

    def _read_json(self, path: str) -> Iterator[Dict]:
        with open(path, encoding=self.config.encoding) as fh:
            data = json.load(fh)
        if isinstance(data, list):
            yield from data
        elif isinstance(data, dict):
            # Support both {"records": [...]} envelope and bare objects
            if "records" in data and isinstance(data["records"], list):
                yield from data["records"]
            else:
                yield data
        else:
            raise ImportSourceError(
                path, "JSON root must be an array or an object."
            )

    def _read_parquet(self, path: str) -> Iterator[Dict]:
        """Read a Parquet file row by row.

        Requires the ``pyarrow`` package at runtime.
        """
        try:
            import pyarrow.parquet as pq  # type: ignore
        except ImportError as exc:
            raise ImportSourceError(
                path, "pyarrow is required to read Parquet files."
            ) from exc

        table = pq.read_table(path)
        for batch in table.to_batches():
            for row in batch.to_pydict():
                yield row

    def _read_excel(self, path: str) -> Iterator[Dict]:
        """Read an Excel workbook (first sheet) row by row.

        Requires the ``openpyxl`` package at runtime.
        """
        try:
            import openpyxl  # type: ignore
        except ImportError as exc:
            raise ImportSourceError(
                path, "openpyxl is required to read Excel files."
            ) from exc

        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        ws = wb.active
        rows = ws.iter_rows(values_only=True)
        headers = [str(c) if c is not None else "" for c in next(rows)]
        for row in rows:
            yield dict(zip(headers, row))
        wb.close()

    # ------------------------------------------------------------------
    # Batching utility
    # ------------------------------------------------------------------

    def _make_batches(
        self, records: Iterator[Dict], size: int
    ) -> Iterator[List[Dict]]:
        """Yield successive lists of at most *size* records from *records*."""
        batch: List[Dict] = []
        for record in records:
            batch.append(record)
            if len(batch) >= size:
                yield batch
                batch = []
        if batch:
            yield batch

    # ------------------------------------------------------------------
    # Schema / ORM helpers — to be overridden by subclasses
    # ------------------------------------------------------------------

    def _build_db_object(self, record: ImportRecord):
        """Translate a validated ImportRecord into an ORM model instance.

        Must be implemented by every concrete subclass.  The returned object
        is added directly to ``self.db`` by :meth:`_process_batch`.
        """
        raise NotImplementedError("Subclasses must implement _build_db_object.")

    def _get_schema(self, job: ImportJob) -> Dict:
        """Extract the validation schema from the job's config dict."""
        return job.config.get("schema", {})


# ---------------------------------------------------------------------------
# Concrete processor implementations
# ---------------------------------------------------------------------------


class CsvBatchProcessor(BatchProcessor):
    """Concrete processor for plain CSV imports.

    Args:
        db_session: SQLAlchemy (or compatible) session.
        validator: Shared :class:`~importer.validator.RecordValidator` instance.
        config: Job configuration.
        target_table_class: ORM model class to instantiate for each valid row.
    """

    def __init__(
        self,
        db_session,
        validator: RecordValidator,
        config: ImportConfig,
        target_table_class,
    ) -> None:
        super().__init__(db_session, validator, config)
        self.target_table_class = target_table_class

    def _build_db_object(self, record: ImportRecord):
        return self.target_table_class(**record.parsed_data)


class JsonBatchProcessor(BatchProcessor):
    """Concrete processor for JSON imports with optional field renaming.

    Args:
        db_session: SQLAlchemy (or compatible) session.
        validator: Shared :class:`~importer.validator.RecordValidator` instance.
        config: Job configuration.
        target_table_class: ORM model class to instantiate for each valid row.
        field_mapping: Optional dict mapping source field names to target column
            names, e.g. ``{"externalId": "id", "fullName": "name"}``.
    """

    def __init__(
        self,
        db_session,
        validator: RecordValidator,
        config: ImportConfig,
        target_table_class,
        field_mapping: Optional[Dict[str, str]] = None,
    ) -> None:
        super().__init__(db_session, validator, config)
        self.target_table_class = target_table_class
        self.field_mapping: Dict[str, str] = field_mapping or {}

    def _build_db_object(self, record: ImportRecord):
        data = {
            self.field_mapping.get(k, k): v
            for k, v in (record.parsed_data or {}).items()
        }
        return self.target_table_class(**data)


class ParquetBatchProcessor(BatchProcessor):
    """Concrete processor for Parquet imports.

    Delegates source reading to the base-class :meth:`_read_parquet` method;
    callers must have ``pyarrow`` installed.
    """

    def __init__(
        self,
        db_session,
        validator: RecordValidator,
        config: ImportConfig,
        target_table_class,
        column_mapping: Optional[Dict[str, str]] = None,
    ) -> None:
        super().__init__(db_session, validator, config)
        self.target_table_class = target_table_class
        self.column_mapping: Dict[str, str] = column_mapping or {}

    def _build_db_object(self, record: ImportRecord):
        data = {
            self.column_mapping.get(k, k): v
            for k, v in (record.parsed_data or {}).items()
        }
        return self.target_table_class(**data)
