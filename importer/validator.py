"""
Record validation for the batch import pipeline.

RecordValidator provides schema-based validation, type coercion, constraint
checking, and duplicate detection. It is intentionally stateless (except for
the duplicate-key tracking set passed in by the caller) so the same instance
can be reused across all batches within a job.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Set, Tuple


# ---------------------------------------------------------------------------
# Type coercion helpers
# ---------------------------------------------------------------------------

_COERCE_MAP: Dict[str, type] = {
    "str": str,
    "string": str,
    "int": int,
    "integer": int,
    "float": float,
    "number": float,
    "bool": bool,
    "boolean": bool,
}


def _coerce(value: Any, type_name: str) -> Tuple[Any, bool]:
    """Attempt to coerce *value* to *type_name*.

    Returns (coerced_value, success).
    """
    target = _COERCE_MAP.get(type_name.lower())
    if target is None:
        return value, True  # unknown type — pass through
    try:
        if target is bool:
            if isinstance(value, str):
                if value.lower() in ("true", "1", "yes"):
                    return True, True
                if value.lower() in ("false", "0", "no"):
                    return False, True
                return value, False
            return bool(value), True
        return target(value), True
    except (ValueError, TypeError):
        return value, False


# ---------------------------------------------------------------------------
# Main validator class
# ---------------------------------------------------------------------------


class RecordValidator:
    """Validates and normalises individual import records against a schema dict.

    Schema format (all keys optional)::

        {
            "required": ["field_a", "field_b"],
            "types": {"field_a": "int", "field_b": "str"},
            "constraints": {
                "field_a": {"min": 0, "max": 999},
                "field_b": {"max_length": 100, "pattern": "^[A-Z]+$"}
            },
            "key_fields": ["field_a"],   # used for duplicate detection
        }
    """

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def validate(
        self, record: Dict, schema: Dict
    ) -> Tuple[bool, List[str]]:
        """Validate a single record against *schema*.

        Returns (is_valid, list_of_error_messages).
        """
        errors: List[str] = []

        required_errors = self.check_required_fields(
            record, schema.get("required", [])
        )
        errors.extend(required_errors)

        type_errors = self.check_field_types(record, schema.get("types", {}))
        errors.extend(type_errors)

        constraint_errors = self.check_constraints(
            record, schema.get("constraints", {})
        )
        errors.extend(constraint_errors)

        return len(errors) == 0, errors

    def validate_batch(
        self, records: List[Dict], schema: Dict
    ) -> List[Tuple[bool, List[str]]]:
        """Validate every record in *records* and return results in the same order.

        This is a thin loop over :meth:`validate`; callers that need to short-
        circuit on first failure should call :meth:`validate` directly.
        """
        return [self.validate(record, schema) for record in records]

    def check_required_fields(
        self, record: Dict, required: List[str]
    ) -> List[str]:
        """Return error messages for any required field that is missing or blank.

        A field is considered missing when it is absent from *record*, explicitly
        set to ``None``, or (for strings) an empty/whitespace-only value.
        """
        errors: List[str] = []
        for field in required:
            value = record.get(field)
            if value is None:
                errors.append(f"Required field '{field}' is missing.")
            elif isinstance(value, str) and value.strip() == "":
                errors.append(f"Required field '{field}' must not be blank.")
        return errors

    def check_field_types(
        self, record: Dict, type_map: Dict[str, str]
    ) -> List[str]:
        """Return error messages for fields that cannot be coerced to their declared type.

        Fields that are absent from *record* are skipped here (required-field
        checking is handled separately by :meth:`check_required_fields`).
        """
        errors: List[str] = []
        for field, expected_type in type_map.items():
            if field not in record or record[field] is None:
                continue  # absence handled by required check
            _, success = _coerce(record[field], expected_type)
            if not success:
                errors.append(
                    f"Field '{field}' cannot be coerced to type '{expected_type}' "
                    f"(got {record[field]!r})."
                )
        return errors

    def check_constraints(
        self, record: Dict, constraints: Dict[str, Dict]
    ) -> List[str]:
        """Evaluate per-field constraints such as min/max, max_length, and pattern.

        Supported constraint keys per field:

        * ``min`` / ``max`` — numeric range (compared after coercion to float).
        * ``max_length`` — maximum string length.
        * ``min_length`` — minimum string length.
        * ``pattern`` — regular expression the string value must fully match.
        * ``allowed`` — list of permitted values.
        """
        errors: List[str] = []
        for field, rules in constraints.items():
            value = record.get(field)
            if value is None:
                continue

            # Numeric range
            if "min" in rules or "max" in rules:
                try:
                    numeric = float(value)
                    if "min" in rules and numeric < rules["min"]:
                        errors.append(
                            f"Field '{field}' value {numeric} is below minimum {rules['min']}."
                        )
                    if "max" in rules and numeric > rules["max"]:
                        errors.append(
                            f"Field '{field}' value {numeric} exceeds maximum {rules['max']}."
                        )
                except (TypeError, ValueError):
                    pass  # type error already caught by check_field_types

            str_value = str(value)

            if "max_length" in rules and len(str_value) > rules["max_length"]:
                errors.append(
                    f"Field '{field}' length {len(str_value)} exceeds max_length {rules['max_length']}."
                )

            if "min_length" in rules and len(str_value) < rules["min_length"]:
                errors.append(
                    f"Field '{field}' length {len(str_value)} is below min_length {rules['min_length']}."
                )

            if "pattern" in rules:
                if not re.fullmatch(rules["pattern"], str_value):
                    errors.append(
                        f"Field '{field}' value {str_value!r} does not match "
                        f"pattern {rules['pattern']!r}."
                    )

            if "allowed" in rules and value not in rules["allowed"]:
                errors.append(
                    f"Field '{field}' value {value!r} is not in the allowed set "
                    f"{rules['allowed']}."
                )

        return errors

    def normalize_record(self, record: Dict, schema: Dict) -> Dict:
        """Return a copy of *record* with fields coerced to their declared types.

        Fields not listed in ``schema["types"]`` are passed through unchanged.
        Fields that fail coercion are also passed through unchanged (the caller
        is expected to have run :meth:`validate` first).
        """
        type_map: Dict[str, str] = schema.get("types", {})
        normalised: Dict = {}
        for key, value in record.items():
            if key in type_map and value is not None:
                coerced, success = _coerce(value, type_map[key])
                normalised[key] = coerced if success else value
            else:
                normalised[key] = value
        return normalised

    def detect_duplicate(
        self,
        record: Dict,
        existing_keys: Set[str],
        key_fields: List[str],
    ) -> bool:
        """Return True if the composite key derived from *key_fields* already exists.

        The composite key is a pipe-delimited string of the values for each key
        field (in order).  If *key_fields* is empty, duplicate detection is
        skipped and this method always returns False.

        Side effect: when the record is *not* a duplicate, its key is added to
        *existing_keys* so that subsequent records in the same batch can be
        checked against it.
        """
        if not key_fields:
            return False

        key = "|".join(str(record.get(f, "")) for f in key_fields)
        if key in existing_keys:
            return True

        existing_keys.add(key)
        return False
