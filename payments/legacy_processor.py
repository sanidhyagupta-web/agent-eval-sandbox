"""
Legacy payment processor — v1 monolithic implementation.

This module is the OLD system that is being replaced by payments/processor.py.
It is kept here for reference and to support any in-flight transactions that
were initiated before the migration cut-over date.

WARNING: Do NOT use this for new integrations.  It will be removed in a future
release once all historical TXN- transaction IDs have been migrated.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import random
import string
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

_LEGACY_GATEWAY_NAME = "legacy_stripe_v1"

_CARD_BRAND_MAP: Dict[str, str] = {
    "4": "Visa",
    "51": "Mastercard",
    "52": "Mastercard",
    "53": "Mastercard",
    "54": "Mastercard",
    "55": "Mastercard",
    "34": "Amex",
    "37": "Amex",
    "6011": "Discover",
    "65": "Discover",
    "35": "JCB",
}


def _detect_card_brand(card_number: str) -> str:
    """Detect the card brand from the PAN prefix (legacy heuristic)."""
    stripped = card_number.replace(" ", "").replace("-", "")
    for prefix in sorted(_CARD_BRAND_MAP.keys(), key=len, reverse=True):
        if stripped.startswith(prefix):
            return _CARD_BRAND_MAP[prefix]
    return "Unknown"


def _generate_legacy_txn_id() -> str:
    """Generate a TXN-XXXXXXXX identifier (old format)."""
    suffix = "".join(random.choices(string.ascii_uppercase + string.digits, k=8))
    return f"TXN-{suffix}"


def _generate_legacy_ref_id() -> str:
    """Generate a REF-XXXXXXXX refund identifier (old format)."""
    suffix = "".join(random.choices(string.ascii_uppercase + string.digits, k=8))
    return f"REF-{suffix}"


def _luhn_check(card_number: str) -> bool:
    """Basic Luhn algorithm check for card number validation."""
    digits = [int(d) for d in card_number.replace(" ", "").replace("-", "")]
    digits.reverse()
    total = 0
    for i, digit in enumerate(digits):
        if i % 2 == 1:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


# ---------------------------------------------------------------------------
# LegacyPaymentProcessor
# ---------------------------------------------------------------------------


class LegacyPaymentProcessor:
    """Monolithic payment processor backed by Stripe v1 (legacy).

    All methods return plain ``dict`` objects rather than typed dataclasses.
    Transaction IDs use the ``TXN-`` prefix; refund IDs use ``REF-``.

    This class is **deprecated**.  New code must use
    :class:`payments.processor.PaymentOrchestrator` instead.
    """

    # Simulated gateway webhook secret (SHA-1 based — legacy format)
    _WEBHOOK_SECRET = "legacy_webhook_secret_sha1"

    def __init__(self, api_key: str = "") -> None:
        self._api_key = api_key
        self._transactions: Dict[str, Dict[str, Any]] = {}
        self._refunds: Dict[str, Dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def charge_card(
        self,
        card_number: str,
        expiry: str,
        cvv: str,
        amount_cents: int,
        currency: str = "USD",
    ) -> Dict[str, Any]:
        """Charge a credit/debit card.

        Parameters
        ----------
        card_number:
            Full card PAN (never stored — only used for Luhn check and brand
            detection in the legacy system).
        expiry:
            Card expiry in MM/YY or MM/YYYY format.
        cvv:
            Card verification value (not stored).
        amount_cents:
            Charge amount in the smallest currency subunit (cents for USD).
        currency:
            ISO 4217 currency code; defaults to ``"USD"``.

        Returns
        -------
        dict
            ``{"status": "success"|"failed", "transaction_id": "TXN-...",
               "amount": amount_cents, "currency": currency,
               "gateway": "legacy_stripe_v1", "card_brand": brand}``
        """
        if amount_cents <= 0:
            logger.warning("charge_card called with non-positive amount %d", amount_cents)
            return {
                "status": "failed",
                "error": "invalid_amount",
                "gateway": _LEGACY_GATEWAY_NAME,
            }

        stripped = card_number.replace(" ", "").replace("-", "")
        if not stripped.isdigit() or not _luhn_check(stripped):
            return {
                "status": "failed",
                "error": "invalid_card_number",
                "gateway": _LEGACY_GATEWAY_NAME,
            }

        brand = _detect_card_brand(stripped)
        txn_id = _generate_legacy_txn_id()

        result: Dict[str, Any] = {
            "status": "success",
            "transaction_id": txn_id,
            "amount": amount_cents,
            "currency": currency.upper(),
            "gateway": _LEGACY_GATEWAY_NAME,
            "card_brand": brand,
            "created_at": datetime.utcnow().isoformat(),
            "last4": stripped[-4:],
        }
        self._transactions[txn_id] = result.copy()
        logger.info("Legacy charge successful: %s amount=%d %s", txn_id, amount_cents, currency)
        return result

    def refund(self, transaction_id: str, amount_cents: int) -> Dict[str, Any]:
        """Refund a previously captured transaction.

        Parameters
        ----------
        transaction_id:
            The ``TXN-`` prefixed ID returned by :meth:`charge_card`.
        amount_cents:
            Amount to refund (must not exceed original charge amount).

        Returns
        -------
        dict
            ``{"status": "refunded", "refund_id": "REF-...",
               "original_txn": transaction_id, "gateway": "legacy_stripe_v1"}``
        """
        if not transaction_id.startswith("TXN-"):
            return {
                "status": "failed",
                "error": "invalid_transaction_id_format",
                "gateway": _LEGACY_GATEWAY_NAME,
            }

        original = self._transactions.get(transaction_id)
        if original is None:
            return {
                "status": "failed",
                "error": "transaction_not_found",
                "gateway": _LEGACY_GATEWAY_NAME,
            }

        if amount_cents > original.get("amount", 0):
            return {
                "status": "failed",
                "error": "refund_exceeds_original_amount",
                "gateway": _LEGACY_GATEWAY_NAME,
            }

        ref_id = _generate_legacy_ref_id()
        refund_record: Dict[str, Any] = {
            "status": "refunded",
            "refund_id": ref_id,
            "original_txn": transaction_id,
            "gateway": _LEGACY_GATEWAY_NAME,
            "amount": amount_cents,
            "created_at": datetime.utcnow().isoformat(),
        }
        self._refunds[ref_id] = refund_record.copy()
        logger.info("Legacy refund successful: %s for txn %s", ref_id, transaction_id)
        return refund_record

    def get_transaction(self, transaction_id: str) -> Dict[str, Any]:
        """Retrieve a stored transaction record by its legacy TXN- ID.

        Returns a dict in the v1 format which includes an ``"event_type"``
        field used by the legacy webhook system.
        """
        record = self._transactions.get(transaction_id)
        if record is None:
            return {
                "status": "not_found",
                "transaction_id": transaction_id,
                "gateway": _LEGACY_GATEWAY_NAME,
            }

        return {
            **record,
            "event_type": "charge.succeeded",   # legacy v1 webhook-style field
            "gateway": _LEGACY_GATEWAY_NAME,
        }

    def process_webhook(self, payload: Dict[str, Any], signature: str) -> Dict[str, Any]:
        """Validate and parse a legacy v1 webhook payload.

        Legacy webhooks use HMAC-SHA1 via the ``X-Stripe-Signature-v1`` header
        and carry events in the ``"event_type"`` field (v1 event format).

        Parameters
        ----------
        payload:
            Decoded webhook body as a Python dict.
        signature:
            Value of the ``X-Stripe-Signature-v1`` header.

        Returns
        -------
        dict
            ``{"event_type": ..., "data": ..., "processed": True}``
        """
        import json

        raw_body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        expected_sig = hmac.new(
            self._WEBHOOK_SECRET.encode(),
            raw_body,
            hashlib.sha1,
        ).hexdigest()

        if not hmac.compare_digest(expected_sig, signature):
            logger.warning("Legacy webhook signature mismatch")
            return {
                "processed": False,
                "error": "signature_invalid",
                "gateway": _LEGACY_GATEWAY_NAME,
            }

        event_type = payload.get("event_type", "unknown")
        data = payload.get("data", {})

        logger.info("Processed legacy webhook event_type=%s", event_type)
        return {
            "event_type": event_type,
            "data": data,
            "processed": True,
            "gateway": _LEGACY_GATEWAY_NAME,
        }

    def void_authorization(self, auth_id: str) -> Dict[str, Any]:
        """Void a previously created authorisation hold.

        Parameters
        ----------
        auth_id:
            The ``TXN-`` prefixed authorisation ID.
        """
        if not auth_id.startswith("TXN-"):
            return {
                "status": "failed",
                "error": "invalid_auth_id_format",
                "gateway": _LEGACY_GATEWAY_NAME,
            }

        record = self._transactions.get(auth_id)
        if record is None:
            return {
                "status": "failed",
                "error": "authorization_not_found",
                "gateway": _LEGACY_GATEWAY_NAME,
            }

        self._transactions[auth_id]["status"] = "voided"
        logger.info("Legacy void successful for auth %s", auth_id)
        return {
            "status": "voided",
            "authorization_id": auth_id,
            "gateway": _LEGACY_GATEWAY_NAME,
            "voided_at": datetime.utcnow().isoformat(),
        }

    def list_transactions(
        self,
        from_date: str,
        to_date: str,
    ) -> List[Dict[str, Any]]:
        """List all stored transactions within a date range.

        Dates are ISO 8601 strings (``YYYY-MM-DD``).  All returned records
        use the legacy TXN- ID format.

        Returns
        -------
        list[dict]
            List of transaction dicts in legacy format.
        """
        try:
            from_dt = datetime.fromisoformat(from_date)
            to_dt = datetime.fromisoformat(to_date)
        except ValueError as exc:
            logger.error("Invalid date range: %s", exc)
            return []

        results: List[Dict[str, Any]] = []
        for txn_id, record in self._transactions.items():
            created_str = record.get("created_at", "")
            try:
                created_dt = datetime.fromisoformat(created_str)
            except (ValueError, TypeError):
                continue
            if from_dt <= created_dt <= to_dt:
                results.append({**record, "event_type": "charge.succeeded"})

        results.sort(key=lambda r: r.get("created_at", ""))
        return results
