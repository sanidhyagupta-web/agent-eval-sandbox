"""
Multi-gateway payment processing system — v2.

This module replaces the monolithic :class:`payments.legacy_processor.LegacyPaymentProcessor`
with a clean abstraction layer that supports Stripe, PayPal, and ACH bank
transfers, plus orchestration features such as gateway fallback, idempotency
deduplication, and exponential-backoff retry.

Transaction ID prefixes (v2 format):
  PAY-  charges / payment intents    (Stripe)
  RFD-  refunds                      (Stripe)
  PP-   PayPal order captures
  ACH-  bank transfer initiations

The legacy TXN- / REF- prefixes are specific to LegacyPaymentProcessor and
are NOT accepted by this module.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import random
import string
import time
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None  # type: ignore[assignment]

from payments.models import (
    CardBrand,
    Currency,
    DuplicateTransactionError,
    GatewayTimeoutException,
    GatewayType,
    PaymentDeclinedException,
    PaymentMethod,
    PaymentResult,
    PaymentStatus,
    RefundResult,
    WebhookEvent,
    WebhookValidationError,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

_STRIPE_BASE = "https://api.stripe.com/v1"
_PAYPAL_LIVE_BASE = "https://api-m.paypal.com"
_PAYPAL_SANDBOX_BASE = "https://api-m.sandbox.paypal.com"


def _random_suffix(length: int = 8) -> str:
    return "".join(random.choices(string.ascii_uppercase + string.digits, k=length))


def _new_pay_id() -> str:
    return f"PAY-{_random_suffix()}"


def _new_rfd_id() -> str:
    return f"RFD-{_random_suffix()}"


def _new_pp_id() -> str:
    return f"PP-{_random_suffix(12)}"


def _new_ach_id() -> str:
    return f"ACH-{_random_suffix(10)}"


def _now() -> datetime:
    return datetime.utcnow()


# ---------------------------------------------------------------------------
# Abstract base
# ---------------------------------------------------------------------------


class PaymentGateway(ABC):
    """Abstract interface that every gateway adapter must implement."""

    @abstractmethod
    def charge(
        self,
        payment_method: PaymentMethod,
        amount_cents: int,
        currency: Currency,
        idempotency_key: str,
    ) -> PaymentResult:
        """Initiate a charge and return the result."""

    @abstractmethod
    def refund(
        self,
        transaction_id: str,
        amount_cents: int,
        reason: str,
    ) -> RefundResult:
        """Refund a captured payment."""

    @abstractmethod
    def void(self, transaction_id: str) -> PaymentResult:
        """Void an authorised (not yet captured) payment."""

    @abstractmethod
    def verify_webhook(self, payload: bytes, signature: str) -> WebhookEvent:
        """Authenticate and parse an inbound webhook notification."""

    @abstractmethod
    def get_transaction(self, transaction_id: str) -> PaymentResult:
        """Retrieve an existing transaction by its ID."""


# ---------------------------------------------------------------------------
# Stripe gateway
# ---------------------------------------------------------------------------


class StripeGateway(PaymentGateway):
    """Stripe payment gateway adapter (v2).

    Uses HMAC-SHA256 webhook validation and the ``type`` event field (v2
    event format).  Transaction IDs carry the ``PAY-`` prefix; refund IDs
    carry the ``RFD-`` prefix.
    """

    GATEWAY_TYPE = GatewayType.STRIPE

    # Stripe decline codes that map to specific exceptions
    _DECLINE_CODE_MAP: Dict[str, str] = {
        "card_declined": "card_declined",
        "insufficient_funds": "insufficient_funds",
        "do_not_honor": "do_not_honor",
        "expired_card": "expired_card",
        "incorrect_cvc": "incorrect_cvc",
        "lost_card": "lost_card",
        "stolen_card": "stolen_card",
        "card_velocity_exceeded": "card_velocity_exceeded",
        "fraudulent": "fraudulent",
        "pickup_card": "pickup_card",
        "restricted_card": "restricted_card",
    }

    def __init__(self, api_key: str, webhook_secret: str) -> None:
        self._api_key = api_key
        self._webhook_secret = webhook_secret
        self._session_store: Dict[str, PaymentResult] = {}

    # ------------------------------------------------------------------
    # PaymentGateway interface
    # ------------------------------------------------------------------

    def charge(
        self,
        payment_method: PaymentMethod,
        amount_cents: int,
        currency: Currency,
        idempotency_key: str,
    ) -> PaymentResult:
        """POST to Stripe /v1/payment_intents and return a PaymentResult.

        Transaction IDs use the ``PAY-`` prefix — NOT ``TXN-``.
        """
        request_body = self._build_stripe_request(
            method="charge",
            amount=amount_cents,
            currency=currency,
            payment_method=payment_method,
        )
        try:
            response = self._post(
                f"{_STRIPE_BASE}/payment_intents",
                data=request_body,
                idempotency_key=idempotency_key,
            )
        except TimeoutError as exc:
            raise GatewayTimeoutException(gateway=self.GATEWAY_TYPE) from exc

        if response.get("error"):
            raise self._map_stripe_error(response["error"].get("code", "card_declined"))

        return self._parse_stripe_response(response, idempotency_key)

    def refund(
        self,
        transaction_id: str,
        amount_cents: int,
        reason: str,
    ) -> RefundResult:
        """Refund a Stripe payment.  Validates the PAY- prefix before calling
        the Stripe refunds endpoint.  Returns a RefundResult with RFD- prefix.
        """
        if not transaction_id.startswith("PAY-"):
            raise ValueError(
                f"Invalid Stripe transaction ID format: {transaction_id!r}. "
                "Expected PAY- prefix."
            )

        try:
            response = self._post(
                f"{_STRIPE_BASE}/refunds",
                data={
                    "payment_intent": transaction_id,
                    "amount": amount_cents,
                    "reason": reason,
                },
            )
        except TimeoutError as exc:
            raise GatewayTimeoutException(gateway=self.GATEWAY_TYPE) from exc

        refund_id = _new_rfd_id()
        return RefundResult(
            refund_id=refund_id,
            transaction_id=transaction_id,
            amount_cents=amount_cents,
            status=PaymentStatus.REFUNDED,
            reason=reason,
            created_at=_now(),
            gateway_refund_id=response.get("id", refund_id),
            metadata={"stripe_status": response.get("status", "succeeded")},
        )

    def void(self, transaction_id: str) -> PaymentResult:
        """Cancel an authorisation that has not yet been captured."""
        if not transaction_id.startswith("PAY-"):
            raise ValueError(f"Invalid Stripe transaction ID: {transaction_id!r}")

        try:
            response = self._post(
                f"{_STRIPE_BASE}/payment_intents/{transaction_id}/cancel",
                data={"cancellation_reason": "requested_by_customer"},
            )
        except TimeoutError as exc:
            raise GatewayTimeoutException(gateway=self.GATEWAY_TYPE) from exc

        return PaymentResult(
            transaction_id=transaction_id,
            gateway=self.GATEWAY_TYPE,
            status=PaymentStatus.VOIDED,
            amount_cents=response.get("amount", 0),
            currency=Currency(response.get("currency", "usd").upper()),
            metadata={"stripe_status": response.get("status", "canceled")},
            created_at=_now(),
            idempotency_key=response.get("idempotency_key", ""),
        )

    def verify_webhook(self, payload: bytes, signature: str) -> WebhookEvent:
        """Validate an HMAC-SHA256 Stripe webhook signature (v2 format).

        Parses event data using the ``"type"`` field (NOT ``"event_type"``).
        """
        expected = hmac.new(
            self._webhook_secret.encode(),
            payload,
            hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(expected, signature):
            raise WebhookValidationError("Stripe webhook HMAC-SHA256 signature mismatch")

        try:
            data = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise WebhookValidationError(f"Invalid webhook JSON: {exc}") from exc

        event_type = data.get("type", "unknown")   # v2 uses "type" not "event_type"
        event_data = data.get("data", {}).get("object", data.get("data", {}))
        event_id = data.get("id", str(uuid.uuid4()))

        related_txn = event_data.get("payment_intent") or event_data.get("id")

        return WebhookEvent(
            event_id=event_id,
            event_type=event_type,
            payload=data,
            gateway=self.GATEWAY_TYPE,
            received_at=_now(),
            signature_valid=True,
            related_transaction_id=related_txn,
        )

    def get_transaction(self, transaction_id: str) -> PaymentResult:
        """Retrieve a payment intent from Stripe."""
        if not transaction_id.startswith("PAY-"):
            raise ValueError(f"Invalid Stripe transaction ID: {transaction_id!r}")

        try:
            response = self._get(f"{_STRIPE_BASE}/payment_intents/{transaction_id}")
        except TimeoutError as exc:
            raise GatewayTimeoutException(gateway=self.GATEWAY_TYPE) from exc

        return self._parse_stripe_response(response, idempotency_key="")

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _build_stripe_request(
        self,
        method: str,
        amount: int,
        currency: Currency,
        payment_method: PaymentMethod,
    ) -> Dict[str, Any]:
        """Construct the Stripe API request body dict."""
        return {
            "amount": amount,
            "currency": currency.value.lower(),
            "payment_method": payment_method.token,
            "confirm": True,
            "return_url": "https://example.com/return",
            "metadata": {
                "last4": payment_method.last4,
                "brand": payment_method.brand.value,
                "billing_zip": payment_method.billing_zip or "",
            },
        }

    def _parse_stripe_response(
        self,
        response: Dict[str, Any],
        idempotency_key: str,
    ) -> PaymentResult:
        """Map a raw Stripe API response to a typed PaymentResult."""
        stripe_status = response.get("status", "succeeded")
        if stripe_status in ("succeeded", "requires_capture"):
            status = PaymentStatus.CAPTURED
        elif stripe_status == "requires_action":
            status = PaymentStatus.AUTHORIZED
        elif stripe_status in ("canceled", "cancelled"):
            status = PaymentStatus.VOIDED
        else:
            status = PaymentStatus.FAILED

        raw_currency = response.get("currency", "usd").upper()
        try:
            currency = Currency(raw_currency)
        except ValueError:
            currency = Currency.USD

        return PaymentResult(
            transaction_id=response.get("id", _new_pay_id()),
            gateway=self.GATEWAY_TYPE,
            status=status,
            amount_cents=response.get("amount", 0),
            currency=currency,
            metadata=response.get("metadata", {}),
            created_at=datetime.utcfromtimestamp(response["created"])
            if "created" in response
            else _now(),
            idempotency_key=idempotency_key,
            authorization_code=response.get("charges", {})
            .get("data", [{}])[0]
            .get("payment_method_details", {})
            .get("card", {})
            .get("authorization_code"),
        )

    def _map_stripe_error(self, error_code: str) -> PaymentDeclinedException:
        """Convert a Stripe error code to a typed exception."""
        mapped = self._DECLINE_CODE_MAP.get(error_code, error_code)
        messages = {
            "insufficient_funds": "The card has insufficient funds to complete the purchase.",
            "do_not_honor": "The card issuer has declined the transaction.",
            "card_declined": "The card has been declined.",
            "expired_card": "The card has expired.",
            "incorrect_cvc": "The CVC number is incorrect.",
            "lost_card": "The card has been reported lost.",
            "stolen_card": "The card has been reported stolen.",
            "card_velocity_exceeded": "Too many transactions in a short period.",
            "fraudulent": "Transaction flagged as potential fraud.",
        }
        message = messages.get(mapped, f"Payment declined: {error_code}")
        return PaymentDeclinedException(code=mapped, message=message)

    def _post(
        self,
        url: str,
        data: Dict[str, Any],
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Send a POST request to the Stripe API (simulated with requests)."""
        if requests is None:
            raise RuntimeError("requests library is not installed")

        headers: Dict[str, str] = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key

        resp = requests.post(url, data=data, headers=headers, timeout=30)
        return resp.json()

    def _get(self, url: str) -> Dict[str, Any]:
        """Send a GET request to the Stripe API."""
        if requests is None:
            raise RuntimeError("requests library is not installed")

        headers = {"Authorization": f"Bearer {self._api_key}"}
        resp = requests.get(url, headers=headers, timeout=30)
        return resp.json()


# ---------------------------------------------------------------------------
# PayPal gateway
# ---------------------------------------------------------------------------


class PayPalGateway(PaymentGateway):
    """PayPal REST API v2 gateway adapter."""

    GATEWAY_TYPE = GatewayType.PAYPAL

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        sandbox: bool = False,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._sandbox = sandbox
        self._base_url = _PAYPAL_SANDBOX_BASE if sandbox else _PAYPAL_LIVE_BASE
        self._access_token: Optional[str] = None
        self._token_expires_at: Optional[datetime] = None

    # ------------------------------------------------------------------
    # PaymentGateway interface
    # ------------------------------------------------------------------

    def charge(
        self,
        payment_method: PaymentMethod,
        amount_cents: int,
        currency: Currency,
        idempotency_key: str,
    ) -> PaymentResult:
        """Create and capture a PayPal order in a single call."""
        order_id = self.create_order(
            amount_cents=amount_cents,
            currency=currency,
            items=[
                {
                    "name": "Payment",
                    "unit_amount": {
                        "currency_code": currency.value,
                        "value": f"{amount_cents / 100:.2f}",
                    },
                    "quantity": "1",
                }
            ],
        )
        return self.capture_order(order_id)

    def refund(
        self,
        transaction_id: str,
        amount_cents: int,
        reason: str,
    ) -> RefundResult:
        """Refund a captured PayPal payment."""
        token = self._get_access_token()
        if requests is None:
            raise RuntimeError("requests library is not installed")

        url = f"{self._base_url}/v2/payments/captures/{transaction_id}/refund"
        payload = {
            "amount": {
                "currency_code": "USD",
                "value": f"{amount_cents / 100:.2f}",
            },
            "note_to_payer": reason,
        }
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        resp = requests.post(url, json=payload, headers=headers, timeout=30)
        data = resp.json()

        return RefundResult(
            refund_id=_new_rfd_id(),
            transaction_id=transaction_id,
            amount_cents=amount_cents,
            status=PaymentStatus.REFUNDED,
            reason=reason,
            created_at=_now(),
            gateway_refund_id=data.get("id"),
            metadata={"paypal_status": data.get("status", "COMPLETED")},
        )

    def void(self, transaction_id: str) -> PaymentResult:
        """Void a PayPal authorisation."""
        token = self._get_access_token()
        if requests is None:
            raise RuntimeError("requests library is not installed")

        url = f"{self._base_url}/v2/payments/authorizations/{transaction_id}/void"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        resp = requests.post(url, headers=headers, timeout=30)
        data = resp.json()

        return PaymentResult(
            transaction_id=transaction_id,
            gateway=self.GATEWAY_TYPE,
            status=PaymentStatus.VOIDED,
            amount_cents=0,
            currency=Currency.USD,
            metadata={"paypal_status": data.get("status", "VOIDED")},
            created_at=_now(),
            idempotency_key="",
        )

    def verify_webhook(self, payload: bytes, signature: str) -> WebhookEvent:
        """Validate a PayPal webhook using its HMAC-SHA256 signature."""
        expected = hmac.new(
            self._client_secret.encode(),
            payload,
            hashlib.sha256,
        ).hexdigest()

        if not hmac.compare_digest(expected, signature):
            raise WebhookValidationError("PayPal webhook signature verification failed")

        try:
            data = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise WebhookValidationError(f"Invalid JSON: {exc}") from exc

        event_type = data.get("event_type", data.get("type", "UNKNOWN"))
        resource = data.get("resource", {})
        related_txn = resource.get("id") or resource.get("payment_intent")

        return WebhookEvent(
            event_id=data.get("id", str(uuid.uuid4())),
            event_type=event_type,
            payload=data,
            gateway=self.GATEWAY_TYPE,
            received_at=_now(),
            signature_valid=True,
            related_transaction_id=related_txn,
        )

    def get_transaction(self, transaction_id: str) -> PaymentResult:
        """Fetch a PayPal order or capture by ID."""
        token = self._get_access_token()
        if requests is None:
            raise RuntimeError("requests library is not installed")

        url = f"{self._base_url}/v2/payments/captures/{transaction_id}"
        headers = {"Authorization": f"Bearer {token}"}
        resp = requests.get(url, headers=headers, timeout=30)
        data = resp.json()

        amount_str = (
            data.get("amount", {}).get("value", "0.00")
        )
        try:
            amount_cents = int(Decimal(amount_str) * 100)
        except Exception:
            amount_cents = 0

        raw_currency = data.get("amount", {}).get("currency_code", "USD")
        try:
            currency = Currency(raw_currency)
        except ValueError:
            currency = Currency.USD

        pp_status = data.get("status", "COMPLETED")
        if pp_status == "COMPLETED":
            status = PaymentStatus.CAPTURED
        elif pp_status in ("PENDING", "CREATED"):
            status = PaymentStatus.PENDING
        elif pp_status == "VOIDED":
            status = PaymentStatus.VOIDED
        else:
            status = PaymentStatus.FAILED

        return PaymentResult(
            transaction_id=transaction_id,
            gateway=self.GATEWAY_TYPE,
            status=status,
            amount_cents=amount_cents,
            currency=currency,
            metadata={"paypal_status": pp_status},
            created_at=_now(),
            idempotency_key="",
        )

    # ------------------------------------------------------------------
    # PayPal-specific methods
    # ------------------------------------------------------------------

    def create_order(
        self,
        amount_cents: int,
        currency: Currency,
        items: List[Dict[str, Any]],
    ) -> str:
        """Create a PayPal Order and return its order_id."""
        token = self._get_access_token()
        if requests is None:
            raise RuntimeError("requests library is not installed")

        url = f"{self._base_url}/v2/checkout/orders"
        payload = {
            "intent": "CAPTURE",
            "purchase_units": [
                {
                    "amount": {
                        "currency_code": currency.value,
                        "value": f"{amount_cents / 100:.2f}",
                        "breakdown": {
                            "item_total": {
                                "currency_code": currency.value,
                                "value": f"{amount_cents / 100:.2f}",
                            }
                        },
                    },
                    "items": items,
                }
            ],
        }
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        resp = requests.post(url, json=payload, headers=headers, timeout=30)
        data = resp.json()
        order_id: str = data.get("id", _new_pp_id())
        logger.info("PayPal order created: %s", order_id)
        return order_id

    def capture_order(self, order_id: str) -> PaymentResult:
        """Capture a previously created PayPal order."""
        token = self._get_access_token()
        if requests is None:
            raise RuntimeError("requests library is not installed")

        url = f"{self._base_url}/v2/checkout/orders/{order_id}/capture"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        resp = requests.post(url, json={}, headers=headers, timeout=30)
        data = resp.json()

        capture_id = _new_pp_id()
        purchase_units = data.get("purchase_units", [{}])
        captures = (
            purchase_units[0]
            .get("payments", {})
            .get("captures", [{}])
        )
        capture_data = captures[0] if captures else {}
        amount_str = capture_data.get("amount", {}).get("value", "0.00")
        try:
            amount_cents = int(Decimal(amount_str) * 100)
        except Exception:
            amount_cents = 0

        raw_currency = capture_data.get("amount", {}).get("currency_code", "USD")
        try:
            currency = Currency(raw_currency)
        except ValueError:
            currency = Currency.USD

        return PaymentResult(
            transaction_id=capture_data.get("id", capture_id),
            gateway=self.GATEWAY_TYPE,
            status=PaymentStatus.CAPTURED,
            amount_cents=amount_cents,
            currency=currency,
            metadata={
                "order_id": order_id,
                "paypal_status": data.get("status", "COMPLETED"),
            },
            created_at=_now(),
            idempotency_key=order_id,
        )

    def _get_access_token(self) -> str:
        """Fetch or return a cached OAuth2 access token from PayPal."""
        if (
            self._access_token
            and self._token_expires_at
            and _now() < self._token_expires_at
        ):
            return self._access_token

        if requests is None:
            raise RuntimeError("requests library is not installed")

        url = f"{self._base_url}/v1/oauth2/token"
        resp = requests.post(
            url,
            data={"grant_type": "client_credentials"},
            auth=(self._client_id, self._client_secret),
            timeout=15,
        )
        data = resp.json()
        self._access_token = data["access_token"]
        expires_in = data.get("expires_in", 3600)
        self._token_expires_at = _now() + timedelta(seconds=expires_in - 60)
        logger.debug("Fetched new PayPal access token; expires in %ds", expires_in)
        return self._access_token


# ---------------------------------------------------------------------------
# BankTransferGateway
# ---------------------------------------------------------------------------


class BankTransferGateway(PaymentGateway):
    """ACH bank transfer gateway adapter.

    Bank transfers settle asynchronously (typically T+1 to T+3 business days).
    The charge method therefore returns PENDING status, with an
    ``expected_settlement_date`` field in the metadata.
    """

    GATEWAY_TYPE = GatewayType.BANK_TRANSFER

    def __init__(self, routing_config: Dict[str, Any]) -> None:
        self._config = routing_config
        self._transfers: Dict[str, Dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # PaymentGateway interface
    # ------------------------------------------------------------------

    def charge(
        self,
        payment_method: PaymentMethod,
        amount_cents: int,
        currency: Currency,
        idempotency_key: str,
    ) -> PaymentResult:
        """Initiate an ACH transfer.  Returns PENDING status with settlement
        date in metadata.
        """
        transfer_id = _new_ach_id()
        settlement_days = self._config.get("settlement_days", 2)
        expected_settlement = _now() + timedelta(days=settlement_days)

        record: Dict[str, Any] = {
            "transfer_id": transfer_id,
            "amount_cents": amount_cents,
            "currency": currency.value,
            "idempotency_key": idempotency_key,
            "status": PaymentStatus.PENDING.value,
            "created_at": _now().isoformat(),
            "expected_settlement_date": expected_settlement.date().isoformat(),
        }
        self._transfers[transfer_id] = record

        logger.info(
            "ACH transfer initiated: %s amount=%d settles %s",
            transfer_id,
            amount_cents,
            expected_settlement.date(),
        )

        return PaymentResult(
            transaction_id=transfer_id,
            gateway=self.GATEWAY_TYPE,
            status=PaymentStatus.PENDING,
            amount_cents=amount_cents,
            currency=currency,
            metadata={
                "expected_settlement_date": expected_settlement.date().isoformat(),
                "routing_number": self._config.get("routing_number", ""),
                "account_type": payment_method.type,
            },
            created_at=_now(),
            idempotency_key=idempotency_key,
        )

    def refund(
        self,
        transaction_id: str,
        amount_cents: int,
        reason: str,
    ) -> RefundResult:
        """Reverse an ACH transfer (NACHA Return Entry)."""
        if transaction_id not in self._transfers:
            raise ValueError(f"Transfer {transaction_id!r} not found")

        refund_id = _new_rfd_id()
        return RefundResult(
            refund_id=refund_id,
            transaction_id=transaction_id,
            amount_cents=amount_cents,
            status=PaymentStatus.REFUNDED,
            reason=reason,
            created_at=_now(),
            metadata={"method": "ach_return", "nacha_return_code": "R07"},
        )

    def void(self, transaction_id: str) -> PaymentResult:
        """Cancel an ACH debit that has not yet settled."""
        record = self._transfers.get(transaction_id)
        if record is None:
            raise ValueError(f"Transfer {transaction_id!r} not found")

        record["status"] = PaymentStatus.VOIDED.value
        return PaymentResult(
            transaction_id=transaction_id,
            gateway=self.GATEWAY_TYPE,
            status=PaymentStatus.VOIDED,
            amount_cents=record.get("amount_cents", 0),
            currency=Currency(record.get("currency", "USD")),
            metadata={"void_reason": "requested_by_customer"},
            created_at=_now(),
            idempotency_key=record.get("idempotency_key", ""),
        )

    def verify_webhook(self, payload: bytes, signature: str) -> WebhookEvent:
        """Validate an ACH processor webhook notification."""
        webhook_secret = self._config.get("webhook_secret", "")
        expected = hmac.new(
            webhook_secret.encode(),
            payload,
            hashlib.sha256,
        ).hexdigest()

        valid = hmac.compare_digest(expected, signature)
        if not valid:
            raise WebhookValidationError("ACH webhook signature mismatch")

        try:
            data = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise WebhookValidationError(f"Invalid JSON: {exc}") from exc

        event_type = data.get("event_type", data.get("type", "transfer.updated"))
        resource = data.get("resource", data.get("data", {}))
        related_txn = resource.get("transfer_id") or resource.get("id")

        return WebhookEvent(
            event_id=data.get("id", str(uuid.uuid4())),
            event_type=event_type,
            payload=data,
            gateway=self.GATEWAY_TYPE,
            received_at=_now(),
            signature_valid=True,
            related_transaction_id=related_txn,
        )

    def get_transaction(self, transaction_id: str) -> PaymentResult:
        """Return the current state of a bank transfer."""
        record = self._transfers.get(transaction_id)
        if record is None:
            raise ValueError(f"Transfer {transaction_id!r} not found")

        raw_status = record.get("status", PaymentStatus.PENDING.value)
        try:
            status = PaymentStatus(raw_status)
        except ValueError:
            status = PaymentStatus.PENDING

        return PaymentResult(
            transaction_id=transaction_id,
            gateway=self.GATEWAY_TYPE,
            status=status,
            amount_cents=record.get("amount_cents", 0),
            currency=Currency(record.get("currency", "USD")),
            metadata={
                "expected_settlement_date": record.get("expected_settlement_date"),
            },
            created_at=datetime.fromisoformat(record["created_at"]),
            idempotency_key=record.get("idempotency_key", ""),
        )

    # ------------------------------------------------------------------
    # Bank-transfer-specific methods
    # ------------------------------------------------------------------

    def check_ach_status(self, transfer_id: str) -> PaymentStatus:
        """Poll the ACH network for the current status of a transfer."""
        record = self._transfers.get(transfer_id)
        if record is None:
            raise ValueError(f"Transfer {transfer_id!r} not found")

        raw_status = record.get("status", PaymentStatus.PENDING.value)
        try:
            return PaymentStatus(raw_status)
        except ValueError:
            return PaymentStatus.PENDING


# ---------------------------------------------------------------------------
# PaymentOrchestrator
# ---------------------------------------------------------------------------


class PaymentOrchestrator:
    """High-level payment orchestration layer.

    Manages multiple gateway adapters and provides:
    - Preferred-gateway routing with automatic fallback on timeout.
    - Idempotency key deduplication (in-process store; swap for Redis in prod).
    - Exponential-backoff retry for transient failures.
    - Summary reporting across all gateways.
    """

    def __init__(
        self,
        gateways: Dict[GatewayType, PaymentGateway],
        config: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._gateways = gateways
        self._config = config or {}
        # idempotency_key -> PaymentResult
        self._idempotency_store: Dict[str, PaymentResult] = {}
        # transaction_id -> GatewayType
        self._transaction_gateway_map: Dict[str, GatewayType] = {}
        # All processed PaymentResults
        self._all_results: List[PaymentResult] = []
        self._all_refunds: List[RefundResult] = []

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def process_payment(
        self,
        payment_method: PaymentMethod,
        amount_cents: int,
        currency: Currency,
        preferred_gateway: GatewayType,
        idempotency_key: str,
    ) -> PaymentResult:
        """Process a payment using the preferred gateway with fallback.

        Raises
        ------
        DuplicateTransactionError
            If *idempotency_key* was already used for a successful payment.
        GatewayTimeoutException
            If all available gateways time out.
        PaymentDeclinedException
            If the payment is actively declined by the gateway.
        """
        if idempotency_key in self._idempotency_store:
            existing = self._idempotency_store[idempotency_key]
            raise DuplicateTransactionError(
                idempotency_key=idempotency_key,
                existing_result=existing,
            )

        gateway_order = self._build_gateway_order(preferred_gateway)
        last_exc: Optional[Exception] = None

        for gw_type in gateway_order:
            gateway = self._gateways.get(gw_type)
            if gateway is None:
                continue
            try:
                result = gateway.charge(
                    payment_method=payment_method,
                    amount_cents=amount_cents,
                    currency=currency,
                    idempotency_key=idempotency_key,
                )
                self._idempotency_store[idempotency_key] = result
                self._transaction_gateway_map[result.transaction_id] = gw_type
                self._all_results.append(result)
                logger.info(
                    "Payment processed via %s: %s status=%s",
                    gw_type.value,
                    result.transaction_id,
                    result.status.value,
                )
                return result
            except GatewayTimeoutException as exc:
                logger.warning("Gateway %s timed out, trying next", gw_type.value)
                last_exc = exc
                continue
            except PaymentDeclinedException:
                raise
            except Exception as exc:
                logger.error("Unexpected error from %s: %s", gw_type.value, exc)
                last_exc = exc
                continue

        if isinstance(last_exc, GatewayTimeoutException):
            raise last_exc
        raise GatewayTimeoutException() from last_exc

    def process_refund(
        self,
        transaction_id: str,
        amount_cents: int,
        reason: str,
    ) -> RefundResult:
        """Route a refund to the correct gateway based on the transaction ID."""
        gw_type = self.get_gateway_for_transaction(transaction_id)
        gateway = self._gateways[gw_type]
        result = gateway.refund(
            transaction_id=transaction_id,
            amount_cents=amount_cents,
            reason=reason,
        )
        self._all_refunds.append(result)
        return result

    def handle_webhook(
        self,
        gateway_type: GatewayType,
        payload: bytes,
        signature: str,
    ) -> WebhookEvent:
        """Dispatch a webhook payload to the appropriate gateway for validation."""
        gateway = self._gateways.get(gateway_type)
        if gateway is None:
            raise ValueError(f"No gateway registered for type {gateway_type!r}")
        return gateway.verify_webhook(payload=payload, signature=signature)

    def retry_failed_payment(
        self,
        transaction_id: str,
        max_retries: int = 3,
    ) -> PaymentResult:
        """Retry a failed payment with exponential backoff.

        Looks up the original payment and retries it up to *max_retries* times.
        Waits 2^attempt seconds between attempts (1s, 2s, 4s, …).

        Raises
        ------
        GatewayTimeoutException
            If all retries are exhausted without a successful response.
        """
        gw_type = self.get_gateway_for_transaction(transaction_id)
        gateway = self._gateways[gw_type]

        original = self._find_result(transaction_id)
        if original is None:
            raise ValueError(f"Original transaction {transaction_id!r} not found")

        last_exc: Optional[Exception] = None
        for attempt in range(max_retries):
            wait = 2 ** attempt
            if attempt > 0:
                logger.info(
                    "Retry attempt %d/%d for %s, waiting %ds",
                    attempt + 1,
                    max_retries,
                    transaction_id,
                    wait,
                )
                time.sleep(wait)

            try:
                new_key = f"{original.idempotency_key}-retry-{attempt + 1}"
                # Use a synthetic PaymentMethod for retry (only token matters)
                pm = PaymentMethod(
                    type="card",
                    last4=original.metadata.get("last4", "0000"),
                    expiry_month=12,
                    expiry_year=2030,
                    brand=CardBrand.VISA,
                    token=original.metadata.get("payment_method_token", ""),
                )
                result = gateway.charge(
                    payment_method=pm,
                    amount_cents=original.amount_cents,
                    currency=original.currency,
                    idempotency_key=new_key,
                )
                self._transaction_gateway_map[result.transaction_id] = gw_type
                self._all_results.append(result)
                return result
            except (GatewayTimeoutException, Exception) as exc:
                last_exc = exc
                logger.warning("Retry %d failed: %s", attempt + 1, exc)

        raise GatewayTimeoutException() from last_exc

    def get_gateway_for_transaction(self, transaction_id: str) -> GatewayType:
        """Look up which gateway handled a given transaction ID.

        Falls back to prefix-based inference if the transaction was not
        processed by this orchestrator instance.
        """
        if transaction_id in self._transaction_gateway_map:
            return self._transaction_gateway_map[transaction_id]

        # Prefix-based inference
        if transaction_id.startswith("PAY-"):
            return GatewayType.STRIPE
        if transaction_id.startswith("PP-"):
            return GatewayType.PAYPAL
        if transaction_id.startswith("ACH-"):
            return GatewayType.BANK_TRANSFER

        raise ValueError(
            f"Cannot determine gateway for transaction ID {transaction_id!r}. "
            "Unknown prefix."
        )

    def get_payment_summary(
        self,
        from_date: datetime,
        to_date: datetime,
    ) -> Dict[str, Any]:
        """Aggregate payment statistics for a date range.

        Returns
        -------
        dict with keys:
          total_processed  — total number of transactions
          total_refunded   — total number of refunds
          success_rate     — fraction of transactions that succeeded (0–1)
          by_gateway       — per-gateway breakdown
        """
        in_range = [
            r for r in self._all_results
            if from_date <= r.created_at <= to_date
        ]
        refunds_in_range = [
            r for r in self._all_refunds
            if from_date <= r.created_at <= to_date
        ]

        total = len(in_range)
        successful = sum(1 for r in in_range if r.is_successful())
        success_rate = successful / total if total > 0 else 0.0

        by_gateway: Dict[str, Dict[str, Any]] = {}
        for gw_type in GatewayType:
            gw_results = [r for r in in_range if r.gateway == gw_type]
            gw_successful = sum(1 for r in gw_results if r.is_successful())
            by_gateway[gw_type.value] = {
                "total": len(gw_results),
                "successful": gw_successful,
                "failed": len(gw_results) - gw_successful,
                "total_amount_cents": sum(r.amount_cents for r in gw_results if r.is_successful()),
            }

        return {
            "total_processed": total,
            "total_refunded": len(refunds_in_range),
            "success_rate": success_rate,
            "by_gateway": by_gateway,
            "period": {
                "from": from_date.isoformat(),
                "to": to_date.isoformat(),
            },
        }

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _build_gateway_order(
        self,
        preferred: GatewayType,
    ) -> List[GatewayType]:
        """Return gateway list starting with *preferred*, then the rest."""
        all_gws = list(self._gateways.keys())
        ordered = [preferred] + [g for g in all_gws if g != preferred]
        return ordered

    def _find_result(self, transaction_id: str) -> Optional[PaymentResult]:
        for r in self._all_results:
            if r.transaction_id == transaction_id:
                return r
        return None
