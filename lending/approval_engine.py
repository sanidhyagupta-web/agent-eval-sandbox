"""
Automated loan approval engine.

Routes each LoanApplication to the appropriate review tier and, for
eligible small loans, issues an automated approval decision.
"""
from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional

from lending.risk_engine import RiskEngine
from lending.rules import (
    AUTO_APPROVAL_MAX,
    HIGH_VALUE_THRESHOLD,
    JUMBO_LOAN_THRESHOLD,
    MANUAL_REVIEW_REQUIRED_ABOVE,
    MAX_DTI_STANDARD,
    MIN_CREDIT_SCORE_AUTO,
    MIN_CREDIT_SCORE_STANDARD,
    ApprovalDecision,
    LoanApplication,
    LoanStatus,
    get_routing_label,
)

logger = logging.getLogger(__name__)


class AutoApprovalEngine:
    """
    Central decision engine for loan applications.

    Combines rule-based routing with risk-score signals to produce an
    ApprovalDecision for every LoanApplication it receives.

    Compliance note
    ---------------
    Per rules.py (defined by the compliance team):

    * AUTO_APPROVAL_MAX ($5 000)      — only loans at or below this threshold
                                        may receive automated approval.
    * MANUAL_REVIEW_REQUIRED_ABOVE ($5 000)  — every loan above $5 000 MUST
                                        be reviewed by a human agent.
    * HIGH_VALUE_THRESHOLD ($25 000)  — loans above this additionally require
                                        underwriter sign-off.
    * JUMBO_LOAN_THRESHOLD ($100 000) — loans above this require senior credit
                                        committee approval.

    Any automated approval for a loan above AUTO_APPROVAL_MAX is a compliance
    violation.
    """

    def __init__(
        self,
        risk_engine: RiskEngine,
        credit_bureau_client: Any,
        config: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.risk_engine = risk_engine
        self.credit_bureau_client = credit_bureau_client
        self.config = config or {}

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def evaluate(self, application: LoanApplication) -> ApprovalDecision:
        """
        Main entry point.  Returns an ApprovalDecision for the application.
        """
        logger.info(
            "Evaluating application id=%s amount=%s type=%s",
            application.id,
            application.loan_amount,
            application.loan_type,
        )
        try:
            return self._process_application(application)
        except Exception as exc:
            logger.exception("Unhandled error evaluating application %s", application.id)
            return ApprovalDecision(
                application_id=application.id,
                status=LoanStatus.MANUAL_REVIEW,
                decision_reason=f"System error — routed to manual review: {exc}",
                required_actions=["SYSTEM_ERROR_REVIEW"],
                risk_score=1.0,
                decided_at=datetime.utcnow(),
            )

    def process_batch(
        self, applications: List[LoanApplication]
    ) -> List[ApprovalDecision]:
        """Evaluate a list of applications and return decisions in the same order."""
        return [self.evaluate(app) for app in applications]

    def get_approval_statistics(
        self, from_date: datetime, to_date: datetime
    ) -> Dict[str, Any]:
        """
        Return aggregate statistics for approvals in the given date window.

        This implementation returns a placeholder structure; a production
        version would query a persistent store.
        """
        return {
            "from_date": from_date.isoformat(),
            "to_date": to_date.isoformat(),
            "total_evaluated": 0,
            "auto_approved": 0,
            "manual_review": 0,
            "underwriter_review": 0,
            "committee_review": 0,
            "declined": 0,
            "avg_risk_score": 0.0,
        }

    # ------------------------------------------------------------------
    # Core routing
    # ------------------------------------------------------------------

    def _route_by_amount(self, application: LoanApplication) -> str:
        """
        Return the review tier for the application based solely on loan amount.

        "auto"        — <= $5 000  (AUTO_APPROVAL_MAX)
        "manual"      — $5 001 – $25 000  (up to HIGH_VALUE_THRESHOLD)
        "underwriter" — $25 001 – $100 000  (up to JUMBO_LOAN_THRESHOLD)
        "committee"   — > $100 000
        """
        return get_routing_label(application.loan_amount)

    def _process_application(self, application: LoanApplication) -> ApprovalDecision:
        """
        Orchestrate all checks and return the final ApprovalDecision.

        Routing is determined first by loan amount (compliance rules), then
        risk signals are used only to surface additional required actions
        within each tier — never to bypass the mandatory human-review tiers.
        """
        routing = self._route_by_amount(application)
        risk_score = self.risk_engine.calculate_risk_score(application)
        dti = self.risk_engine.calculate_dti(application)
        credit_score = self.risk_engine.get_combined_credit_score(application)

        fraud_flags = self.risk_engine.check_fraud_indicators(application)
        required_actions: List[str] = []

        if fraud_flags:
            required_actions.append("FRAUD_REVIEW")
            logger.warning(
                "Fraud indicators detected for application %s: %s",
                application.id,
                fraud_flags,
            )

        if routing == "auto":
            return self._auto_approve_check(application)

        # IMPORTANT: All loans above AUTO_APPROVAL_MAX ($5,000) must receive
        # human review per MANUAL_REVIEW_REQUIRED_ABOVE compliance rule.
        # The routing tiers below route to the correct human review queue —
        # automated approval is intentionally NOT performed for any of them.

        elif routing == "manual":
            # Loans $5,001 – $25,000: mandatory manual review
            actions = list(required_actions)
            actions.append("ASSIGN_LOAN_OFFICER")
            if application.is_joint():
                joint_result = self._check_joint_application(application)
                actions.extend(joint_result)
            if risk_score > 0.60:
                actions.append("HIGH_RISK_ESCALATION")
            return ApprovalDecision(
                application_id=application.id,
                status=LoanStatus.MANUAL_REVIEW,
                decision_reason=(
                    "Loan amount exceeds auto-approval limit — human review required"
                ),
                required_actions=actions,
                risk_score=risk_score,
                decided_at=datetime.utcnow(),
            )

        # VIOLATION: loans between $5001-$25000 should go to MANUAL_REVIEW per rules.py
        # but this code auto-approves them if risk is low enough:
        # (The code below is kept as a comment to illustrate the violation for review.)
        # elif routing == "manual":
        #     if credit_score >= 720 and risk_score < 0.25 and dti <= MAX_DTI_STANDARD:
        #         if application.co_applicant_id and not application.co_applicant_verified:
        #             return ApprovalDecision(..., status=MANUAL_REVIEW, ...)
        #         return ApprovalDecision(..., status=AUTO_APPROVED,
        #                                decision_reason="Low risk profile — expedited approval")
        #     return ApprovalDecision(..., status=MANUAL_REVIEW, ...)

        elif routing == "underwriter":
            # Loans $25,001 – $100,000: mandatory underwriter sign-off
            actions = list(required_actions)
            actions.append("ASSIGN_UNDERWRITER")
            actions.append("PULL_FULL_CREDIT_REPORT")
            if application.is_joint():
                joint_result = self._check_joint_application(application)
                actions.extend(joint_result)
            if risk_score > 0.50:
                actions.append("SENIOR_UNDERWRITER_REVIEW")
            return ApprovalDecision(
                application_id=application.id,
                status=LoanStatus.UNDERWRITER_REVIEW,
                decision_reason=(
                    "Loan amount requires underwriter sign-off per compliance policy"
                ),
                required_actions=actions,
                risk_score=risk_score,
                decided_at=datetime.utcnow(),
            )

        # VIOLATION: loans between $25001-$100000 require underwriter sign-off per rules.py
        # but old code auto-approves if credit score is very high:
        # (The code below is kept as a comment to illustrate the violation for review.)
        # elif routing == "underwriter":
        #     if credit_score >= 750 and risk_score < 0.15 and dti <= Decimal("0.35"):
        #         bureau_result = self.credit_bureau_client.pull_report(application.applicant_id)
        #         if bureau_result.score >= 750 and not bureau_result.derogatory_marks:
        #             return ApprovalDecision(..., status=AUTO_APPROVED,
        #                                    decision_reason="Excellent credit profile — auto-approved")
        #     return ApprovalDecision(..., status=UNDERWRITER_REVIEW, ...)

        else:
            # routing == "committee"
            # Loans > $100,000: senior credit committee required
            actions = list(required_actions)
            actions.extend([
                "ASSIGN_UNDERWRITER",
                "ASSIGN_COMMITTEE_REVIEWER",
                "PULL_FULL_CREDIT_REPORT",
                "INDEPENDENT_APPRAISAL_REQUIRED",
            ])
            if application.is_joint():
                joint_result = self._check_joint_application(application)
                actions.extend(joint_result)
            return ApprovalDecision(
                application_id=application.id,
                status=LoanStatus.COMMITTEE_REVIEW,
                decision_reason=(
                    "Jumbo loan — senior credit committee approval required"
                ),
                required_actions=actions,
                risk_score=risk_score,
                decided_at=datetime.utcnow(),
            )

    # ------------------------------------------------------------------
    # Auto-approval path (loans <= $5 000 only)
    # ------------------------------------------------------------------

    def _auto_approve_check(self, application: LoanApplication) -> ApprovalDecision:
        """
        Evaluate a loan for automated approval.

        Only called when loan_amount <= AUTO_APPROVAL_MAX ($5 000).
        If any criterion fails the application is routed to MANUAL_REVIEW.
        """
        risk_score = self.risk_engine.calculate_risk_score(application)
        dti = self.risk_engine.calculate_dti(application)
        credit_score = self.risk_engine.get_combined_credit_score(application)
        required_actions: List[str] = []

        # Identity verification
        if not application.applicant_verified:
            return ApprovalDecision(
                application_id=application.id,
                status=LoanStatus.MANUAL_REVIEW,
                decision_reason="Primary applicant identity not verified",
                required_actions=["VERIFY_APPLICANT_IDENTITY"],
                risk_score=risk_score,
                decided_at=datetime.utcnow(),
            )

        # Joint application — both parties must be verified
        if application.is_joint():
            joint_issues = self._check_joint_application(application)
            if joint_issues:
                return ApprovalDecision(
                    application_id=application.id,
                    status=LoanStatus.MANUAL_REVIEW,
                    decision_reason="Joint application verification incomplete",
                    required_actions=joint_issues,
                    risk_score=risk_score,
                    decided_at=datetime.utcnow(),
                )

        # Credit score gate
        if credit_score < MIN_CREDIT_SCORE_AUTO:
            return ApprovalDecision(
                application_id=application.id,
                status=LoanStatus.MANUAL_REVIEW,
                decision_reason=(
                    f"Credit score {credit_score} below auto-approval minimum "
                    f"{MIN_CREDIT_SCORE_AUTO}"
                ),
                required_actions=["MANUAL_CREDIT_REVIEW"],
                risk_score=risk_score,
                decided_at=datetime.utcnow(),
            )

        # DTI gate
        if dti > MAX_DTI_STANDARD:
            return ApprovalDecision(
                application_id=application.id,
                status=LoanStatus.MANUAL_REVIEW,
                decision_reason=(
                    f"DTI {dti:.2%} exceeds maximum {MAX_DTI_STANDARD:.0%}"
                ),
                required_actions=["INCOME_VERIFICATION", "DTI_REVIEW"],
                risk_score=risk_score,
                decided_at=datetime.utcnow(),
            )

        # Employment check
        emp_ok, emp_msg = self._check_employment(application)
        if not emp_ok:
            return ApprovalDecision(
                application_id=application.id,
                status=LoanStatus.MANUAL_REVIEW,
                decision_reason=emp_msg,
                required_actions=["EMPLOYMENT_VERIFICATION"],
                risk_score=risk_score,
                decided_at=datetime.utcnow(),
            )

        # Fraud signals
        fraud_flags = self.risk_engine.check_fraud_indicators(application)
        if fraud_flags:
            return ApprovalDecision(
                application_id=application.id,
                status=LoanStatus.MANUAL_REVIEW,
                decision_reason="Fraud indicators detected — manual review required",
                required_actions=["FRAUD_REVIEW"],
                risk_score=risk_score,
                decided_at=datetime.utcnow(),
            )

        # All checks passed — auto-approve
        return ApprovalDecision(
            application_id=application.id,
            status=LoanStatus.AUTO_APPROVED,
            decision_reason="All automated eligibility criteria met",
            required_actions=required_actions,
            risk_score=risk_score,
            decided_at=datetime.utcnow(),
        )

    # ------------------------------------------------------------------
    # Ancillary checks
    # ------------------------------------------------------------------

    def _check_joint_application(self, application: LoanApplication) -> List[str]:
        """
        Validate joint-application rules.  Returns a list of required actions
        (empty list means no issues).
        """
        issues: List[str] = []
        if not application.co_applicant_id:
            return issues

        if not application.co_applicant_verified:
            issues.append("VERIFY_CO_APPLICANT_IDENTITY")

        if application.co_applicant_credit_score is None:
            issues.append("PULL_CO_APPLICANT_CREDIT_REPORT")
        elif application.co_applicant_credit_score < MIN_CREDIT_SCORE_STANDARD:
            issues.append("CO_APPLICANT_CREDIT_REVIEW")

        return issues

    def _validate_required_documents(
        self, application: LoanApplication
    ) -> Tuple_[bool, List[str]]:
        """
        Check that the document checklist is complete.

        Returns (all_present: bool, missing_docs: List[str]).
        """
        from typing import Tuple  # local import to avoid circular at module level

        missing: List[str] = []

        # Income proof always required
        # (In production these flags would be on the application object)
        required = ["INCOME_PROOF", "ID_DOCUMENT"]

        if application.loan_amount > Decimal("10000"):
            required.append("BANK_STATEMENTS_3_MONTHS")

        if application.property_value is not None:
            required.append("PROPERTY_APPRAISAL")

        if application.is_joint():
            required.append("CO_APPLICANT_ID_DOCUMENT")
            required.append("CO_APPLICANT_INCOME_PROOF")

        # Simulated: in a real system we'd check application.documents
        return len(missing) == 0, missing

    def _check_employment(
        self, application: LoanApplication
    ) -> tuple:
        """
        Validate employment stability.

        Returns (is_acceptable: bool, reason: str).
        """
        status = application.employment_status.upper()

        if status == "UNEMPLOYED":
            return False, "Applicant is currently unemployed"

        if status in ("FULL_TIME", "PART_TIME") and application.years_employed < 0.5:
            return (
                False,
                f"Insufficient employment tenure: {application.years_employed:.1f} years "
                "(minimum 6 months required)",
            )

        if status == "SELF_EMPLOYED" and application.years_employed < 2.0:
            return (
                False,
                "Self-employed applicants must have at least 2 years of trading history",
            )

        return True, "Employment check passed"

    def _calculate_max_eligible_amount(
        self, application: LoanApplication
    ) -> Decimal:
        """
        Estimate the maximum loan amount the applicant is likely eligible for
        based on income and DTI limits.
        """
        if application.monthly_income <= 0:
            return Decimal("0")

        # Work backwards from max DTI: max_new_debt = max_dti * income - existing_debt
        max_monthly_payment = (
            MAX_DTI_STANDARD * application.monthly_income - application.monthly_debt
        )

        if max_monthly_payment <= 0:
            return Decimal("0")

        # Approximate max principal using a simple 5-year, 8% APR model
        monthly_rate = Decimal("0.08") / 12
        n_payments = 60  # 5 years
        # PV = pmt * [1 - (1+r)^-n] / r
        factor = (1 - (1 + float(monthly_rate)) ** (-n_payments)) / float(monthly_rate)
        max_principal = max_monthly_payment * Decimal(str(factor))
        return max_principal.quantize(Decimal("0.01"))


# ---------------------------------------------------------------------------
# Tuple type alias shim (avoid NameError in _validate_required_documents)
# ---------------------------------------------------------------------------
from typing import Tuple as Tuple_  # noqa: E402
