"""
Risk scoring engine for loan applications.

Calculates a composite risk score (0.0 = no risk, 1.0 = maximum risk)
from credit, income, employment, and collateral signals.
"""
from __future__ import annotations

import logging
from decimal import Decimal, DivisionByZero, InvalidOperation
from typing import List, Optional, Tuple

from lending.rules import (
    JOINT_APP_LOWER_SCORE_WEIGHT,
    MAX_DTI_FHA,
    MAX_DTI_JUMBO,
    MAX_DTI_STANDARD,
    MIN_CREDIT_SCORE_AUTO,
    MIN_CREDIT_SCORE_STANDARD,
    SUBPRIME_THRESHOLD,
    LoanApplication,
    LoanType,
    is_subprime,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Weight constants for composite risk score
# ---------------------------------------------------------------------------

WEIGHT_CREDIT_SCORE = 0.40
WEIGHT_DTI = 0.30
WEIGHT_EMPLOYMENT = 0.15
WEIGHT_LTV = 0.15

# Credit score bands → component risk
_CREDIT_RISK_BANDS = [
    (800, 0.05),
    (750, 0.15),
    (720, 0.25),
    (680, 0.35),
    (650, 0.50),
    (620, 0.65),
    (580, 0.80),
    (0, 1.00),
]

# Employment status risk adjustments
_EMPLOYMENT_RISK = {
    "FULL_TIME": 0.10,
    "PART_TIME": 0.40,
    "SELF_EMPLOYED": 0.35,
    "CONTRACT": 0.45,
    "UNEMPLOYED": 0.95,
    "RETIRED": 0.20,
}


class RiskEngine:
    """
    Stateless engine that computes risk signals for a LoanApplication.

    All monetary values use Decimal arithmetic to avoid floating-point drift.
    """

    def calculate_risk_score(self, application: LoanApplication) -> float:
        """
        Return a composite risk score in [0.0, 1.0].

        Higher values indicate greater credit risk.

        Factors and weights:
            credit_score      — 40 %
            DTI ratio         — 30 %
            employment        — 15 %
            loan-to-value     — 15 %
        """
        credit_component = self._credit_score_risk(
            self.get_combined_credit_score(application)
        )
        dti_component = self._dti_risk(application)
        employment_component = self._employment_risk(application)
        ltv_component = self._ltv_risk(application)

        raw = (
            WEIGHT_CREDIT_SCORE * credit_component
            + WEIGHT_DTI * dti_component
            + WEIGHT_EMPLOYMENT * employment_component
            + WEIGHT_LTV * ltv_component
        )

        # Clamp to [0, 1]
        score = max(0.0, min(1.0, raw))
        logger.debug(
            "risk_score=%.4f credit=%.2f dti=%.2f emp=%.2f ltv=%.2f app_id=%s",
            score,
            credit_component,
            dti_component,
            employment_component,
            ltv_component,
            application.id,
        )
        return score

    # ------------------------------------------------------------------
    # Public helpers
    # ------------------------------------------------------------------

    def calculate_dti(self, application: LoanApplication) -> Decimal:
        """
        Return the debt-to-income ratio: monthly_debt / monthly_income.

        Returns Decimal("1.0") when income is zero to signal worst-case.
        """
        try:
            if application.monthly_income == 0:
                return Decimal("1.0")
            return (application.monthly_debt / application.monthly_income).quantize(
                Decimal("0.0001")
            )
        except (DivisionByZero, InvalidOperation):
            return Decimal("1.0")

    def calculate_ltv(
        self,
        loan_amount: Decimal,
        property_value: Optional[Decimal],
    ) -> Optional[Decimal]:
        """
        Return loan-to-value ratio, or None when no property is involved.
        """
        if property_value is None or property_value == 0:
            return None
        try:
            return (loan_amount / property_value).quantize(Decimal("0.0001"))
        except (DivisionByZero, InvalidOperation):
            return None

    def get_combined_credit_score(self, application: LoanApplication) -> int:
        """
        For joint applications blend primary (70 %) and co-applicant (30 %) scores.
        For single applicants return the primary score unchanged.
        """
        if (
            application.co_applicant_id is not None
            and application.co_applicant_credit_score is not None
        ):
            primary_weight = Decimal("1") - JOINT_APP_LOWER_SCORE_WEIGHT
            combined = (
                Decimal(application.credit_score) * primary_weight
                + Decimal(application.co_applicant_credit_score)
                * JOINT_APP_LOWER_SCORE_WEIGHT
            )
            return int(combined.to_integral_value())
        return application.credit_score

    def check_fraud_indicators(self, application: LoanApplication) -> List[str]:
        """
        Return a list of human-readable fraud indicator strings.
        An empty list means no indicators were detected.
        """
        indicators: List[str] = []

        # Income-to-loan ratio anomaly: loan > 10× monthly income
        if application.monthly_income > 0:
            ratio = application.loan_amount / application.monthly_income
            if ratio > 10:
                indicators.append(
                    f"Loan amount ({application.loan_amount}) is "
                    f"{ratio:.1f}× monthly income — unusual ratio"
                )

        # Extremely low DTI with high loan amount may indicate synthetic income
        dti = self.calculate_dti(application)
        if dti < Decimal("0.02") and application.loan_amount > Decimal("10000"):
            indicators.append(
                "DTI near-zero with substantial loan amount — verify income documents"
            )

        # Employment / income mismatch
        if (
            application.employment_status == "UNEMPLOYED"
            and application.monthly_income > Decimal("5000")
        ):
            indicators.append(
                "Unemployed status but high reported income — verify source"
            )

        # Co-applicant credit score suspiciously close to primary
        if (
            application.co_applicant_credit_score is not None
            and abs(application.credit_score - application.co_applicant_credit_score)
            < 5
        ):
            indicators.append(
                "Primary and co-applicant credit scores nearly identical — "
                "possible synthetic identity"
            )

        # Very new employment with large loan
        if (
            application.years_employed < 0.25
            and application.loan_amount > Decimal("20000")
        ):
            indicators.append(
                "Less than 3 months employed with large loan request"
            )

        return indicators

    def validate_income(
        self, application: LoanApplication
    ) -> Tuple[bool, str]:
        """
        Check income adequacy for the requested loan amount.

        Returns (is_valid, message).
        """
        if application.monthly_income <= 0:
            return False, "Monthly income must be positive"

        dti = self.calculate_dti(application)

        max_dti = MAX_DTI_STANDARD
        if application.loan_type == LoanType.FHA:
            max_dti = MAX_DTI_FHA
        elif application.loan_amount > Decimal("100000"):
            max_dti = MAX_DTI_JUMBO

        if dti > max_dti:
            return (
                False,
                f"DTI of {dti:.2%} exceeds maximum allowed {max_dti:.0%} "
                f"for {application.loan_type} loan",
            )

        # Minimum income floor: annual income must be at least loan × 0.15
        annual_income = application.monthly_income * 12
        min_income_required = application.loan_amount * Decimal("0.15")
        if annual_income < min_income_required:
            return (
                False,
                f"Annual income ${annual_income:,.2f} insufficient for "
                f"loan amount ${application.loan_amount:,.2f}",
            )

        return True, "Income validation passed"

    # ------------------------------------------------------------------
    # Private scoring sub-components
    # ------------------------------------------------------------------

    @staticmethod
    def _credit_score_risk(score: int) -> float:
        """Map a credit score to a 0–1 risk component."""
        for threshold, risk in _CREDIT_RISK_BANDS:
            if score >= threshold:
                return risk
        return 1.0

    def _dti_risk(self, application: LoanApplication) -> float:
        """Map DTI to a 0–1 risk component."""
        dti = float(self.calculate_dti(application))
        if dti <= 0.20:
            return 0.05
        elif dti <= 0.30:
            return 0.20
        elif dti <= 0.36:
            return 0.35
        elif dti <= 0.43:
            return 0.55
        elif dti <= 0.50:
            return 0.75
        else:
            return 1.00

    @staticmethod
    def _employment_risk(application: LoanApplication) -> float:
        """Map employment status + tenure to a 0–1 risk component."""
        base = _EMPLOYMENT_RISK.get(application.employment_status.upper(), 0.50)

        # Tenure discount: each year of stable employment reduces risk slightly
        if application.employment_status.upper() in ("FULL_TIME", "PART_TIME"):
            tenure_discount = min(0.20, application.years_employed * 0.02)
            base = max(0.05, base - tenure_discount)

        return base

    def _ltv_risk(self, application: LoanApplication) -> float:
        """Map LTV to a 0–1 risk component. Returns 0.5 when no collateral."""
        ltv = self.calculate_ltv(application.loan_amount, application.property_value)
        if ltv is None:
            return 0.50  # unsecured — moderate risk assumed
        ltv_f = float(ltv)
        if ltv_f <= 0.60:
            return 0.05
        elif ltv_f <= 0.75:
            return 0.15
        elif ltv_f <= 0.80:
            return 0.25
        elif ltv_f <= 0.90:
            return 0.55
        elif ltv_f <= 0.95:
            return 0.75
        else:
            return 1.00
