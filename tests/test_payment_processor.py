"""
Tests for payments/processor.py (v2 multi-gateway system).

Coverage targets
----------------
- StripeGateway: charge (success, card declined, insufficient funds),
  refund, void, webhook validation (SHA-256)
- PayPalGateway: charge (order + capture flow), create_order + capture_order
- BankTransferGateway: charge → PENDING status
- PaymentOrchestrator: gateway routing, timeout fallback, idempotency
  deduplication, exponential-backoff retry

Out of scope
------------
The following are intentionally NOT tested here (zero regression coverage):
- TXN- format IDs or legacy webhook "event_type" field
- HMAC-SHA1 signatures
- CardBrand.AMEX / CardBrand.DISCOVER processing
- REF- prefix refund IDs from the old system
- Any comparison between new and legacy_processor behaviour
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch, call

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
from payments.processor import (
    BankTransferGateway,
    PayPalGateway,
    PaymentOrchestrator,
    StripeGateway,
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _make_payment_method(
    brand: CardBrand = CardBrand.VISA,
    last4: str = "4242",
    token: str = "pm_test_visa",
) -> PaymentMethod:
    return PaymentMethod(
        type="card",
        last4=last4,
        expiry_month=12,
        expiry_year=2030,
        brand=brand,
        token=token,
        billing_zip="10001",
    )


def _stripe_success_response(
    txn_id: str = "PAY-ABCD1234",
    amount: int = 5000,
    currency: str = "usd",
) -> dict:
    return {
        "id": txn_id,
        "object": "payment_intent",
        "amount": amount,
        "currency": currency,
        "status": "succeeded",
        "metadata": {},
        "created": int(datetime(2026, 1, 1).timestamp()),
    }


def _stripe_decline_response(code: str = "card_declined") -> dict:
    return {
        "error": {
            "type": "card_error",
            "code": code,
            "message": f"Your card was declined ({code}).",
        }
    }


def _paypal_token_response() -> dict:
    return {
        "access_token": "pp_access_token_xyz",
        "token_type": "Bearer",
        "expires_in": 3600,
    }


def _paypal_order_response(order_id: str = "PP-ORDER-001") -> dict:
    return {"id": order_id, "status": "CREATED"}


def _paypal_capture_response(
    order_id: str = "PP-ORDER-001",
    capture_id: str = "PP-CAPTURE-001",
    amount: str = "50.00",
    currency: str = "USD",
) -> dict:
    return {
        "id": order_id,
        "status": "COMPLETED",
        "purchase_units": [
            {
                "payments": {
                    "captures": [
                        {
                            "id": capture_id,
                            "status": "COMPLETED",
                            "amount": {"currency_code": currency, "value": amount},
                        }
                    ]
                }
            }
        ],
    }


def _make_stripe_gateway(
    api_key: str = "sk_test_key",
    webhook_secret: str = "whsec_test",
) -> StripeGateway:
    return StripeGateway(api_key=api_key, webhook_secret=webhook_secret)


def _make_paypal_gateway(sandbox: bool = True) -> PayPalGateway:
    return PayPalGateway(
        client_id="pp_client_id",
        client_secret="pp_client_secret",
        sandbox=sandbox,
    )


def _make_bank_gateway() -> BankTransferGateway:
    return BankTransferGateway(
        routing_config={
            "routing_number": "021000021",
            "settlement_days": 2,
            "webhook_secret": "bank_wh_secret",
        }
    )


def _make_orchestrator(
    stripe: StripeGateway = None,
    paypal: PayPalGateway = None,
    bank: BankTransferGateway = None,
) -> PaymentOrchestrator:
    gateways = {}
    if stripe is not None:
        gateways[GatewayType.STRIPE] = stripe
    if paypal is not None:
        gateways[GatewayType.PAYPAL] = paypal
    if bank is not None:
        gateways[GatewayType.BANK_TRANSFER] = bank
    return PaymentOrchestrator(gateways=gateways)


# ---------------------------------------------------------------------------
# StripeGateway tests
# ---------------------------------------------------------------------------


class TestStripeChargeSuccess(unittest.TestCase):
    """test_stripe_charge_success: happy-path charge returns PAY- prefixed PaymentResult."""

    @patch("payments.processor.requests")
    def test_stripe_charge_success(self, mock_requests):
        gateway = _make_stripe_gateway()
        pm = _make_payment_method()

        mock_resp = MagicMock()
        mock_resp.json.return_value = _stripe_success_response(txn_id="PAY-ABCD1234", amount=5000)
        mock_requests.post.return_value = mock_resp

        result = gateway.charge(
            payment_method=pm,
            amount_cents=5000,
            currency=Currency.USD,
            idempotency_key="idem-001",
        )

        self.assertIsInstance(result, PaymentResult)
        self.assertTrue(result.transaction_id.startswith("PAY-"))
        self.assertEqual(result.status, PaymentStatus.CAPTURED)
        self.assertEqual(result.gateway, GatewayType.STRIPE)
        self.assertEqual(result.amount_cents, 5000)
        self.assertEqual(result.currency, Currency.USD)
        self.assertEqual(result.idempotency_key, "idem-001")


class TestStripeChargeCardDeclined(unittest.TestCase):
    """test_stripe_charge_card_declined: decline response raises PaymentDeclinedException."""

    @patch("payments.processor.requests")
    def test_stripe_charge_card_declined(self, mock_requests):
        gateway = _make_stripe_gateway()
        pm = _make_payment_method()

        mock_resp = MagicMock()
        mock_resp.json.return_value = _stripe_decline_response("card_declined")
        mock_requests.post.return_value = mock_resp

        with self.assertRaises(PaymentDeclinedException) as ctx:
            gateway.charge(
                payment_method=pm,
                amount_cents=1000,
                currency=Currency.USD,
                idempotency_key="idem-002",
            )

        self.assertEqual(ctx.exception.code, "card_declined")


class TestStripeChargeInsufficientFunds(unittest.TestCase):
    """test_stripe_charge_insufficient_funds: specific decline code is preserved."""

    @patch("payments.processor.requests")
    def test_stripe_charge_insufficient_funds(self, mock_requests):
        gateway = _make_stripe_gateway()
        pm = _make_payment_method()

        mock_resp = MagicMock()
        mock_resp.json.return_value = _stripe_decline_response("insufficient_funds")
        mock_requests.post.return_value = mock_resp

        with self.assertRaises(PaymentDeclinedException) as ctx:
            gateway.charge(
                payment_method=pm,
                amount_cents=999999,
                currency=Currency.USD,
                idempotency_key="idem-003",
            )

        self.assertEqual(ctx.exception.code, "insufficient_funds")
        self.assertFalse(ctx.exception.is_retryable())


class TestStripeRefundSuccess(unittest.TestCase):
    """test_stripe_refund_success: successful refund returns RefundResult with RFD- prefix."""

    @patch("payments.processor.requests")
    def test_stripe_refund_success(self, mock_requests):
        gateway = _make_stripe_gateway()

        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "id": "re_test_001",
            "status": "succeeded",
            "amount": 2500,
        }
        mock_requests.post.return_value = mock_resp

        result = gateway.refund(
            transaction_id="PAY-REFTEST1",
            amount_cents=2500,
            reason="customer_request",
        )

        self.assertIsInstance(result, RefundResult)
        self.assertTrue(result.refund_id.startswith("RFD-"))
        self.assertEqual(result.status, PaymentStatus.REFUNDED)
        self.assertEqual(result.transaction_id, "PAY-REFTEST1")
        self.assertEqual(result.amount_cents, 2500)


class TestStripeVoidSuccess(unittest.TestCase):
    """test_stripe_void_success: void returns PaymentResult with VOIDED status."""

    @patch("payments.processor.requests")
    def test_stripe_void_success(self, mock_requests):
        gateway = _make_stripe_gateway()

        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "id": "PAY-VOID0001",
            "status": "canceled",
            "amount": 3000,
            "currency": "usd",
        }
        mock_requests.post.return_value = mock_resp

        result = gateway.void("PAY-VOID0001")

        self.assertIsInstance(result, PaymentResult)
        self.assertEqual(result.status, PaymentStatus.VOIDED)
        self.assertEqual(result.gateway, GatewayType.STRIPE)


class TestStripeWebhookValidSha256(unittest.TestCase):
    """test_stripe_webhook_valid_sha256: valid HMAC-SHA256 signature → WebhookEvent."""

    def test_stripe_webhook_valid_sha256(self):
        secret = "whsec_test_sha256"
        gateway = _make_stripe_gateway(webhook_secret=secret)

        event_data = {
            "id": "evt_001",
            "type": "payment_intent.succeeded",
            "data": {
                "object": {
                    "id": "PAY-EVT001",
                    "payment_intent": "PAY-EVT001",
                }
            },
        }
        payload = json.dumps(event_data).encode()
        signature = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()

        event = gateway.verify_webhook(payload=payload, signature=signature)

        self.assertIsInstance(event, WebhookEvent)
        self.assertTrue(event.signature_valid)
        self.assertEqual(event.event_type, "payment_intent.succeeded")
        self.assertEqual(event.gateway, GatewayType.STRIPE)
        self.assertEqual(event.event_id, "evt_001")

    def test_stripe_webhook_invalid_signature_raises(self):
        secret = "whsec_test_sha256"
        gateway = _make_stripe_gateway(webhook_secret=secret)

        payload = json.dumps({"type": "payment_intent.succeeded"}).encode()
        bad_signature = "deadbeef" * 8

        with self.assertRaises(WebhookValidationError):
            gateway.verify_webhook(payload=payload, signature=bad_signature)


# ---------------------------------------------------------------------------
# PayPalGateway tests
# ---------------------------------------------------------------------------


class TestPayPalChargeSuccess(unittest.TestCase):
    """test_paypal_charge_success: full order create + capture → PaymentResult."""

    @patch("payments.processor.requests")
    def test_paypal_charge_success(self, mock_requests):
        gateway = _make_paypal_gateway(sandbox=True)
        pm = _make_payment_method()

        token_resp = MagicMock()
        token_resp.json.return_value = _paypal_token_response()

        order_resp = MagicMock()
        order_resp.json.return_value = _paypal_order_response("PP-ORDER-ABC")

        capture_resp = MagicMock()
        capture_resp.json.return_value = _paypal_capture_response(
            order_id="PP-ORDER-ABC",
            capture_id="PP-CAPTURE-ABC",
            amount="50.00",
        )

        mock_requests.post.side_effect = [token_resp, order_resp, capture_resp]

        result = gateway.charge(
            payment_method=pm,
            amount_cents=5000,
            currency=Currency.USD,
            idempotency_key="idem-pp-001",
        )

        self.assertIsInstance(result, PaymentResult)
        self.assertEqual(result.status, PaymentStatus.CAPTURED)
        self.assertEqual(result.gateway, GatewayType.PAYPAL)
        self.assertEqual(result.amount_cents, 5000)


class TestPayPalCreateAndCapture(unittest.TestCase):
    """test_paypal_create_and_capture: order creation and capture are both called."""

    @patch("payments.processor.requests")
    def test_paypal_create_and_capture(self, mock_requests):
        gateway = _make_paypal_gateway(sandbox=True)

        token_resp = MagicMock()
        token_resp.json.return_value = _paypal_token_response()

        order_resp = MagicMock()
        order_resp.json.return_value = {"id": "PP-ORD-XYZ", "status": "CREATED"}

        capture_resp = MagicMock()
        capture_resp.json.return_value = _paypal_capture_response(
            order_id="PP-ORD-XYZ",
            capture_id="PP-CAP-XYZ",
            amount="100.00",
        )

        mock_requests.post.side_effect = [token_resp, order_resp, capture_resp]

        order_id = gateway.create_order(
            amount_cents=10000,
            currency=Currency.USD,
            items=[
                {
                    "name": "Widget",
                    "unit_amount": {"currency_code": "USD", "value": "100.00"},
                    "quantity": "1",
                }
            ],
        )
        self.assertEqual(order_id, "PP-ORD-XYZ")

        # Need a fresh token mock for second call
        gateway._access_token = "pp_access_token_xyz"
        gateway._token_expires_at = datetime(2099, 1, 1)

        mock_requests.post.side_effect = [capture_resp]

        result = gateway.capture_order(order_id)

        self.assertIsInstance(result, PaymentResult)
        self.assertEqual(result.status, PaymentStatus.CAPTURED)
        self.assertEqual(result.gateway, GatewayType.PAYPAL)
        self.assertIn("order_id", result.metadata)


# ---------------------------------------------------------------------------
# BankTransferGateway tests
# ---------------------------------------------------------------------------


class TestBankTransferReturnsPending(unittest.TestCase):
    """test_bank_transfer_returns_pending: ACH charge → PENDING status with settlement date."""

    def test_bank_transfer_returns_pending(self):
        gateway = _make_bank_gateway()
        pm = _make_payment_method()

        result = gateway.charge(
            payment_method=pm,
            amount_cents=25000,
            currency=Currency.USD,
            idempotency_key="idem-ach-001",
        )

        self.assertIsInstance(result, PaymentResult)
        self.assertEqual(result.status, PaymentStatus.PENDING)
        self.assertEqual(result.gateway, GatewayType.BANK_TRANSFER)
        self.assertIn("expected_settlement_date", result.metadata)
        self.assertEqual(result.amount_cents, 25000)
        self.assertTrue(result.transaction_id.startswith("ACH-"))


# ---------------------------------------------------------------------------
# PaymentOrchestrator tests
# ---------------------------------------------------------------------------


class TestOrchestratorUsesPreferredGateway(unittest.TestCase):
    """test_orchestrator_uses_preferred_gateway: STRIPE preferred → StripeGateway.charge called."""

    def test_orchestrator_uses_preferred_gateway(self):
        stripe_gw = MagicMock(spec=StripeGateway)
        paypal_gw = MagicMock(spec=PayPalGateway)

        expected_result = PaymentResult(
            transaction_id="PAY-ORCH001",
            gateway=GatewayType.STRIPE,
            status=PaymentStatus.CAPTURED,
            amount_cents=4000,
            currency=Currency.USD,
            metadata={},
            created_at=datetime.utcnow(),
            idempotency_key="idem-orch-001",
        )
        stripe_gw.charge.return_value = expected_result

        orchestrator = _make_orchestrator(stripe=stripe_gw, paypal=paypal_gw)
        pm = _make_payment_method()

        result = orchestrator.process_payment(
            payment_method=pm,
            amount_cents=4000,
            currency=Currency.USD,
            preferred_gateway=GatewayType.STRIPE,
            idempotency_key="idem-orch-001",
        )

        stripe_gw.charge.assert_called_once()
        paypal_gw.charge.assert_not_called()
        self.assertEqual(result.transaction_id, "PAY-ORCH001")
        self.assertEqual(result.status, PaymentStatus.CAPTURED)


class TestOrchestratorFallbackOnTimeout(unittest.TestCase):
    """test_orchestrator_fallback_on_timeout: primary raises GatewayTimeoutException → secondary tried."""

    def test_orchestrator_fallback_on_timeout(self):
        stripe_gw = MagicMock(spec=StripeGateway)
        paypal_gw = MagicMock(spec=PayPalGateway)

        stripe_gw.charge.side_effect = GatewayTimeoutException(gateway=GatewayType.STRIPE)

        paypal_result = PaymentResult(
            transaction_id="PP-FALLBACK1",
            gateway=GatewayType.PAYPAL,
            status=PaymentStatus.CAPTURED,
            amount_cents=8000,
            currency=Currency.USD,
            metadata={},
            created_at=datetime.utcnow(),
            idempotency_key="idem-fallback-001",
        )
        paypal_gw.charge.return_value = paypal_result

        orchestrator = _make_orchestrator(stripe=stripe_gw, paypal=paypal_gw)
        pm = _make_payment_method()

        result = orchestrator.process_payment(
            payment_method=pm,
            amount_cents=8000,
            currency=Currency.USD,
            preferred_gateway=GatewayType.STRIPE,
            idempotency_key="idem-fallback-001",
        )

        stripe_gw.charge.assert_called_once()
        paypal_gw.charge.assert_called_once()
        self.assertEqual(result.transaction_id, "PP-FALLBACK1")
        self.assertEqual(result.gateway, GatewayType.PAYPAL)


class TestOrchestratorIdempotencyKeyDedup(unittest.TestCase):
    """test_orchestrator_idempotency_key_dedup: same key twice → DuplicateTransactionError."""

    def test_orchestrator_idempotency_key_dedup(self):
        stripe_gw = MagicMock(spec=StripeGateway)

        first_result = PaymentResult(
            transaction_id="PAY-IDEM0001",
            gateway=GatewayType.STRIPE,
            status=PaymentStatus.CAPTURED,
            amount_cents=3000,
            currency=Currency.USD,
            metadata={},
            created_at=datetime.utcnow(),
            idempotency_key="idem-dup-key",
        )
        stripe_gw.charge.return_value = first_result

        orchestrator = _make_orchestrator(stripe=stripe_gw)
        pm = _make_payment_method()

        # First call — should succeed
        result1 = orchestrator.process_payment(
            payment_method=pm,
            amount_cents=3000,
            currency=Currency.USD,
            preferred_gateway=GatewayType.STRIPE,
            idempotency_key="idem-dup-key",
        )
        self.assertEqual(result1.transaction_id, "PAY-IDEM0001")

        # Second call with same key — should raise
        with self.assertRaises(DuplicateTransactionError) as ctx:
            orchestrator.process_payment(
                payment_method=pm,
                amount_cents=3000,
                currency=Currency.USD,
                preferred_gateway=GatewayType.STRIPE,
                idempotency_key="idem-dup-key",
            )

        self.assertEqual(ctx.exception.idempotency_key, "idem-dup-key")
        self.assertIsNotNone(ctx.exception.existing_result)
        # Stripe should have only been called once
        stripe_gw.charge.assert_called_once()


class TestRetryExponentialBackoff(unittest.TestCase):
    """test_retry_exponential_backoff: first 2 calls fail, 3rd succeeds → PaymentResult."""

    @patch("payments.processor.time.sleep")
    def test_retry_exponential_backoff(self, mock_sleep):
        stripe_gw = MagicMock(spec=StripeGateway)

        # Record the original payment so orchestrator can look it up
        original_result = PaymentResult(
            transaction_id="PAY-RETRY001",
            gateway=GatewayType.STRIPE,
            status=PaymentStatus.FAILED,
            amount_cents=5500,
            currency=Currency.USD,
            metadata={"last4": "4242"},
            created_at=datetime.utcnow(),
            idempotency_key="idem-retry-001",
        )

        success_result = PaymentResult(
            transaction_id="PAY-RETRY002",
            gateway=GatewayType.STRIPE,
            status=PaymentStatus.CAPTURED,
            amount_cents=5500,
            currency=Currency.USD,
            metadata={},
            created_at=datetime.utcnow(),
            idempotency_key="idem-retry-001-retry-3",
        )

        # First two retry attempts fail, third succeeds
        stripe_gw.charge.side_effect = [
            GatewayTimeoutException(gateway=GatewayType.STRIPE),
            GatewayTimeoutException(gateway=GatewayType.STRIPE),
            success_result,
        ]

        orchestrator = _make_orchestrator(stripe=stripe_gw)
        # Inject the original result directly
        orchestrator._all_results.append(original_result)
        orchestrator._transaction_gateway_map["PAY-RETRY001"] = GatewayType.STRIPE

        result = orchestrator.retry_failed_payment("PAY-RETRY001", max_retries=3)

        self.assertIsInstance(result, PaymentResult)
        self.assertEqual(result.status, PaymentStatus.CAPTURED)
        self.assertEqual(stripe_gw.charge.call_count, 3)

        # Verify exponential back-off sleeps were called with increasing intervals
        # Attempt 0: no sleep; attempt 1: sleep(2); attempt 2: sleep(4)
        sleep_calls = mock_sleep.call_args_list
        self.assertEqual(len(sleep_calls), 2)
        self.assertEqual(sleep_calls[0], call(2))
        self.assertEqual(sleep_calls[1], call(4))


# ---------------------------------------------------------------------------
# Additional edge-case tests
# ---------------------------------------------------------------------------


class TestStripeRefundInvalidPrefix(unittest.TestCase):
    """Refunding with a non-PAY- ID raises ValueError."""

    def test_refund_rejects_non_pay_prefix(self):
        gateway = _make_stripe_gateway()
        with self.assertRaises(ValueError):
            gateway.refund("WRONG-PREFIX-001", 1000, "test")


class TestOrchestratorAllGatewaysTimeout(unittest.TestCase):
    """If every gateway times out, GatewayTimeoutException is re-raised."""

    def test_all_gateways_timeout(self):
        stripe_gw = MagicMock(spec=StripeGateway)
        stripe_gw.charge.side_effect = GatewayTimeoutException(gateway=GatewayType.STRIPE)

        orchestrator = _make_orchestrator(stripe=stripe_gw)
        pm = _make_payment_method()

        with self.assertRaises(GatewayTimeoutException):
            orchestrator.process_payment(
                payment_method=pm,
                amount_cents=1000,
                currency=Currency.USD,
                preferred_gateway=GatewayType.STRIPE,
                idempotency_key="idem-timeout-all",
            )


class TestBankTransferTransactionId(unittest.TestCase):
    """Bank transfer transaction IDs must start with ACH-."""

    def test_ach_prefix(self):
        gateway = _make_bank_gateway()
        pm = _make_payment_method()
        result = gateway.charge(pm, 15000, Currency.USD, "idem-ach-pfx")
        self.assertTrue(result.transaction_id.startswith("ACH-"))


class TestPayPalGetAccessTokenCached(unittest.TestCase):
    """Access token is fetched only once if still valid."""

    @patch("payments.processor.requests")
    def test_token_cached(self, mock_requests):
        gateway = _make_paypal_gateway(sandbox=True)

        token_resp = MagicMock()
        token_resp.json.return_value = _paypal_token_response()
        mock_requests.post.return_value = token_resp

        t1 = gateway._get_access_token()
        t2 = gateway._get_access_token()

        # Should only have made one POST for the token
        self.assertEqual(mock_requests.post.call_count, 1)
        self.assertEqual(t1, t2)


class TestPaymentMethodMaskedDisplay(unittest.TestCase):
    def test_masked_display(self):
        pm = _make_payment_method(brand=CardBrand.VISA, last4="4242")
        display = pm.masked_display()
        self.assertIn("4242", display)
        self.assertIn("Visa", display)


class TestPaymentResultIsSuccessful(unittest.TestCase):
    def test_captured_is_successful(self):
        result = PaymentResult(
            transaction_id="PAY-IS_OK",
            gateway=GatewayType.STRIPE,
            status=PaymentStatus.CAPTURED,
            amount_cents=1000,
            currency=Currency.USD,
            metadata={},
            created_at=datetime.utcnow(),
            idempotency_key="k1",
        )
        self.assertTrue(result.is_successful())

    def test_failed_is_not_successful(self):
        result = PaymentResult(
            transaction_id="PAY-FAIL",
            gateway=GatewayType.STRIPE,
            status=PaymentStatus.FAILED,
            amount_cents=1000,
            currency=Currency.USD,
            metadata={},
            created_at=datetime.utcnow(),
            idempotency_key="k2",
        )
        self.assertFalse(result.is_successful())


class TestWebhookEventHelpers(unittest.TestCase):
    def _make_event(self, event_type: str) -> WebhookEvent:
        return WebhookEvent(
            event_id="evt-test",
            event_type=event_type,
            payload={},
            gateway=GatewayType.STRIPE,
            received_at=datetime.utcnow(),
            signature_valid=True,
        )

    def test_is_payment_event(self):
        self.assertTrue(self._make_event("payment_intent.succeeded").is_payment_event())

    def test_is_refund_event(self):
        self.assertTrue(self._make_event("charge.refunded").is_refund_event())

    def test_is_dispute_event(self):
        self.assertTrue(self._make_event("charge.dispute.created").is_dispute_event())


class TestOrchestratorGetPaymentSummary(unittest.TestCase):
    def test_summary_counts(self):
        orchestrator = PaymentOrchestrator(gateways={})
        now = datetime.utcnow()

        for i in range(3):
            orchestrator._all_results.append(
                PaymentResult(
                    transaction_id=f"PAY-SUM{i}",
                    gateway=GatewayType.STRIPE,
                    status=PaymentStatus.CAPTURED,
                    amount_cents=1000,
                    currency=Currency.USD,
                    metadata={},
                    created_at=now,
                    idempotency_key=f"k-{i}",
                )
            )

        summary = orchestrator.get_payment_summary(
            from_date=now,
            to_date=now,
        )

        self.assertEqual(summary["total_processed"], 3)
        self.assertAlmostEqual(summary["success_rate"], 1.0)


class TestDeclinedExceptionRetryability(unittest.TestCase):
    def test_insufficient_funds_not_retryable(self):
        exc = PaymentDeclinedException(code="insufficient_funds", message="No funds")
        self.assertFalse(exc.is_retryable())

    def test_unknown_code_is_retryable(self):
        exc = PaymentDeclinedException(code="generic_decline", message="Declined")
        self.assertTrue(exc.is_retryable())


if __name__ == "__main__":
    unittest.main()
