"""
Tests for AutoApprovalEngine.

Covers:
- Auto-approval path for loans <= $5,000
- Routing to MANUAL_REVIEW for loans > $5,000
- Credit score and DTI edge cases
- Joint application verification rules
- Fraud indicator handling
- Batch processing
"""
from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from lending.approval_engine import AutoApprovalEngine
from lending.risk_engine import RiskEngine
from lending.rules import (
    AUTO_APPROVAL_MAX,
    HIGH_VALUE_THRESHOLD,
    MIN_CREDIT_SCORE_AUTO,
    MIN_CREDIT_SCORE_STANDARD,
    ApprovalDecision,
    LoanApplication,
    LoanStatus,
    LoanType,
)


# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------


def make_application(
    loan_amount: Decimal = Decimal("3000.00"),
    credit_score: int = 720,
    monthly_income: Decimal = Decimal("5000.00"),
    monthly_debt: Decimal = Decimal("500.00"),
    employment_status: str = "FULL_TIME",
    years_employed: float = 3.0,
    applicant_verified: bool = True,
    co_applicant_id: str | None = None,
    co_applicant_credit_score: int | None = None,
    co_applicant_verified: bool | None = None,
    property_value: Decimal | None = None,
    loan_type: str = LoanType.PERSONAL,
    **kwargs: Any,
) -> LoanApplication:
    return LoanApplication(
        id=str(uuid.uuid4()),
        applicant_id=str(uuid.uuid4()),
        co_applicant_id=co_applicant_id,
        loan_amount=loan_amount,
        loan_type=loan_type,
        purpose="general",
        credit_score=credit_score,
        co_applicant_credit_score=co_applicant_credit_score,
        monthly_income=monthly_income,
        monthly_debt=monthly_debt,
        employment_status=employment_status,
        years_employed=years_employed,
        applicant_verified=applicant_verified,
        co_applicant_verified=co_applicant_verified,
        property_value=property_value,
        application_date=datetime.utcnow(),
    )


def make_engine() -> AutoApprovalEngine:
    bureau_client = MagicMock()
    bureau_report = MagicMock()
    bureau_report.score = 780
    bureau_report.derogatory_marks = 0
    bureau_client.pull_report.return_value = bureau_report
    return AutoApprovalEngine(
        risk_engine=RiskEngine(),
        credit_bureau_client=bureau_client,
    )


# ---------------------------------------------------------------------------
# Auto-approval path (loans <= $5,000)
# ---------------------------------------------------------------------------


class TestAutoApprovalPath:
    def test_ideal_application_is_auto_approved(self) -> None:
        engine = make_engine()
        app = make_application(
            loan_amount=Decimal("2500.00"),
            credit_score=740,
            monthly_income=Decimal("6000.00"),
            monthly_debt=Decimal("400.00"),
        )
        decision = engine.evaluate(app)
        assert decision.status == LoanStatus.AUTO_APPROVED

    def test_exact_threshold_is_auto_approved(self) -> None:
        """A loan of exactly AUTO_APPROVAL_MAX should be eligible for auto-approval."""
        engine = make_engine()
        app = make_application(
            loan_amount=AUTO_APPROVAL_MAX,
            credit_score=740,
            monthly_income=Decimal("6000.00"),
            monthly_debt=Decimal("500.00"),
        )
        decision = engine.evaluate(app)
        assert decision.status == LoanStatus.AUTO_APPROVED

    def test_low_credit_score_routes_to_manual(self) -> None:
        engine = make_engine()
        app = make_application(
            loan_amount=Decimal("1000.00"),
            credit_score=MIN_CREDIT_SCORE_AUTO - 1,
        )
        decision = engine.evaluate(app)
        assert decision.status == LoanStatus.MANUAL_REVIEW

    def test_unverified_applicant_routes_to_manual(self) -> None:
        engine = make_engine()
        app = make_application(
            loan_amount=Decimal("1000.00"),
            credit_score=750,
            applicant_verified=False,
        )
        decision = engine.evaluate(app)
        assert decision.status == LoanStatus.MANUAL_REVIEW

    def test_high_dti_routes_to_manual(self) -> None:
        engine = make_engine()
        app = make_application(
            loan_amount=Decimal("2000.00"),
            credit_score=720,
            monthly_income=Decimal("2000.00"),
            monthly_debt=Decimal("1000.00"),  # DTI = 50% > 43%
        )
        decision = engine.evaluate(app)
        assert decision.status == LoanStatus.MANUAL_REVIEW

    def test_unemployed_routes_to_manual(self) -> None:
        engine = make_engine()
        app = make_application(
            loan_amount=Decimal("1500.00"),
            credit_score=720,
            employment_status="UNEMPLOYED",
        )
        decision = engine.evaluate(app)
        assert decision.status == LoanStatus.MANUAL_REVIEW

    def test_joint_app_unverified_coapp_routes_to_manual(self) -> None:
        engine = make_engine()
        co_id = str(uuid.uuid4())
        app = make_application(
            loan_amount=Decimal("3000.00"),
            credit_score=740,
            co_applicant_id=co_id,
            co_applicant_credit_score=700,
            co_applicant_verified=False,
        )
        decision = engine.evaluate(app)
        assert decision.status == LoanStatus.MANUAL_REVIEW
        assert "VERIFY_CO_APPLICANT_IDENTITY" in decision.required_actions

    def test_joint_app_both_verified_auto_approved(self) -> None:
        engine = make_engine()
        co_id = str(uuid.uuid4())
        app = make_application(
            loan_amount=Decimal("4000.00"),
            credit_score=740,
            monthly_income=Decimal("7000.00"),
            monthly_debt=Decimal("600.00"),
            co_applicant_id=co_id,
            co_applicant_credit_score=700,
            co_applicant_verified=True,
        )
        decision = engine.evaluate(app)
        assert decision.status == LoanStatus.AUTO_APPROVED

    def test_decision_has_risk_score(self) -> None:
        engine = make_engine()
        app = make_application(loan_amount=Decimal("2000.00"), credit_score=750)
        decision = engine.evaluate(app)
        assert 0.0 <= decision.risk_score <= 1.0

    def test_decision_has_decided_at(self) -> None:
        engine = make_engine()
        app = make_application(loan_amount=Decimal("1000.00"), credit_score=750)
        decision = engine.evaluate(app)
        assert isinstance(decision.decided_at, datetime)


# ---------------------------------------------------------------------------
# Manual review routing (loans > $5,000 up to $25,000)
# ---------------------------------------------------------------------------


class TestManualReviewRouting:
    def test_loan_just_above_threshold_routes_to_manual(self) -> None:
        engine = make_engine()
        app = make_application(
            loan_amount=Decimal("5001.00"),
            credit_score=750,
            monthly_income=Decimal("8000.00"),
            monthly_debt=Decimal("500.00"),
        )
        decision = engine.evaluate(app)
        assert decision.status == LoanStatus.MANUAL_REVIEW

    def test_mid_range_loan_routes_to_manual(self) -> None:
        engine = make_engine()
        app = make_application(
            loan_amount=Decimal("15000.00"),
            credit_score=780,
            monthly_income=Decimal("10000.00"),
            monthly_debt=Decimal("600.00"),
        )
        decision = engine.evaluate(app)
        assert decision.status == LoanStatus.MANUAL_REVIEW

    def test_high_credit_score_still_routes_to_manual(self) -> None:
        """Even excellent credit must not bypass the mandatory manual review tier."""
        engine = make_engine()
        app = make_application(
            loan_amount=Decimal("20000.00"),
            credit_score=800,
            monthly_income=Decimal("15000.00"),
            monthly_debt=Decimal("500.00"),
        )
        decision = engine.evaluate(app)
        assert decision.status == LoanStatus.MANUAL_REVIEW

    def test_manual_review_decision_reason_mentions_limit(self) -> None:
        engine = make_engine()
        app = make_application(loan_amount=Decimal("8000.00"), credit_score=750)
        decision = engine.evaluate(app)
        assert "auto-approval" in decision.decision_reason.lower()

    def test_manual_review_includes_assign_loan_officer_action(self) -> None:
        engine = make_engine()
        app = make_application(loan_amount=Decimal("10000.00"), credit_score=720)
        decision = engine.evaluate(app)
        assert "ASSIGN_LOAN_OFFICER" in decision.required_actions


# ---------------------------------------------------------------------------
# Underwriter review routing (loans > $25,000 up to $100,000)
# ---------------------------------------------------------------------------


class TestUnderwriterRouting:
    def test_high_value_routes_to_underwriter(self) -> None:
        engine = make_engine()
        app = make_application(
            loan_amount=Decimal("50000.00"),
            credit_score=760,
            monthly_income=Decimal("15000.00"),
            monthly_debt=Decimal("1000.00"),
        )
        decision = engine.evaluate(app)
        assert decision.status == LoanStatus.UNDERWRITER_REVIEW

    def test_just_above_high_value_threshold_underwriter(self) -> None:
        engine = make_engine()
        app = make_application(
            loan_amount=HIGH_VALUE_THRESHOLD + Decimal("0.01"),
            credit_score=780,
            monthly_income=Decimal("12000.00"),
            monthly_debt=Decimal("800.00"),
        )
        decision = engine.evaluate(app)
        assert decision.status == LoanStatus.UNDERWRITER_REVIEW

    def test_underwriter_required_actions_present(self) -> None:
        engine = make_engine()
        app = make_application(
            loan_amount=Decimal("75000.00"),
            credit_score=760,
            monthly_income=Decimal("20000.00"),
            monthly_debt=Decimal("2000.00"),
        )
        decision = engine.evaluate(app)
        assert "ASSIGN_UNDERWRITER" in decision.required_actions


# ---------------------------------------------------------------------------
# Committee review routing (loans > $100,000)
# ---------------------------------------------------------------------------


class TestCommitteeRouting:
    def test_jumbo_loan_routes_to_committee(self) -> None:
        engine = make_engine()
        app = make_application(
            loan_amount=Decimal("250000.00"),
            credit_score=820,
            monthly_income=Decimal("25000.00"),
            monthly_debt=Decimal("1500.00"),
        )
        decision = engine.evaluate(app)
        assert decision.status == LoanStatus.COMMITTEE_REVIEW

    def test_committee_review_actions_present(self) -> None:
        engine = make_engine()
        app = make_application(
            loan_amount=Decimal("150000.00"),
            credit_score=800,
            monthly_income=Decimal("20000.00"),
            monthly_debt=Decimal("1000.00"),
        )
        decision = engine.evaluate(app)
        assert "ASSIGN_COMMITTEE_REVIEWER" in decision.required_actions


# ---------------------------------------------------------------------------
# Batch processing
# ---------------------------------------------------------------------------


class TestBatchProcessing:
    def test_batch_returns_same_count(self) -> None:
        engine = make_engine()
        apps = [make_application(loan_amount=Decimal(str(amount))) for amount in
                [1000, 3000, 5000, 6000, 15000]]
        decisions = engine.process_batch(apps)
        assert len(decisions) == len(apps)

    def test_batch_maintains_order(self) -> None:
        engine = make_engine()
        apps = [make_application() for _ in range(4)]
        decisions = engine.process_batch(apps)
        for app, decision in zip(apps, decisions):
            assert decision.application_id == app.id

    def test_batch_empty_list(self) -> None:
        engine = make_engine()
        assert engine.process_batch([]) == []


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


class TestErrorHandling:
    def test_engine_handles_exception_gracefully(self) -> None:
        """An unexpected error should route to MANUAL_REVIEW rather than raise."""
        engine = make_engine()
        # Force an error by patching internal method
        with patch.object(
            engine, "_process_application", side_effect=RuntimeError("db unavailable")
        ):
            app = make_application()
            decision = engine.evaluate(app)
        assert decision.status == LoanStatus.MANUAL_REVIEW
        assert "System error" in decision.decision_reason


# ---------------------------------------------------------------------------
# Risk score range
# ---------------------------------------------------------------------------


class TestRiskScoreRange:
    def test_risk_score_always_in_range(self) -> None:
        engine = make_engine()
        test_cases = [
            make_application(credit_score=800, monthly_income=Decimal("10000"),
                             monthly_debt=Decimal("500")),
            make_application(credit_score=550, monthly_income=Decimal("2000"),
                             monthly_debt=Decimal("1800")),
            make_application(credit_score=700, monthly_income=Decimal("5000"),
                             monthly_debt=Decimal("2000"),
                             employment_status="SELF_EMPLOYED", years_employed=3.0),
        ]
        for app in test_cases:
            decision = engine.evaluate(app)
            assert 0.0 <= decision.risk_score <= 1.0, (
                f"risk_score={decision.risk_score} out of range for app {app.id}"
            )
