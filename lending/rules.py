"""
Business rules constants and rule definitions.
These are the AUTHORITATIVE business rules defined by the compliance team.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import List, Optional


# ---------------------------------------------------------------------------
# Loan amount thresholds
# ---------------------------------------------------------------------------

# Loans at or below this may be auto-approved
AUTO_APPROVAL_MAX = Decimal("5000.00")

# All loans above $5000 require human review
MANUAL_REVIEW_REQUIRED_ABOVE = Decimal("5000.00")

# Additional underwriter sign-off required
HIGH_VALUE_THRESHOLD = Decimal("25000.00")

# Senior credit committee approval required
JUMBO_LOAN_THRESHOLD = Decimal("100000.00")


# ---------------------------------------------------------------------------
# Credit score thresholds
# ---------------------------------------------------------------------------

MIN_CREDIT_SCORE_AUTO = 680
MIN_CREDIT_SCORE_STANDARD = 620
SUBPRIME_THRESHOLD = 580


# ---------------------------------------------------------------------------
# Debt-to-income limits (as decimals)
# ---------------------------------------------------------------------------

# 43% max DTI for standard loans
MAX_DTI_STANDARD = Decimal("0.43")

# 50% max DTI for FHA loans
MAX_DTI_FHA = Decimal("0.50")

# 36% max DTI for jumbo loans
MAX_DTI_JUMBO = Decimal("0.36")


# ---------------------------------------------------------------------------
# Joint application rules
# ---------------------------------------------------------------------------

# Both applicants must be identity-verified
JOINT_APP_BOTH_VERIFIED = True

# Lower score weighted 30% in combined calculation
JOINT_APP_LOWER_SCORE_WEIGHT = Decimal("0.30")


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class LoanStatus(str, Enum):
    PENDING = "PENDING"
    AUTO_APPROVED = "AUTO_APPROVED"
    MANUAL_REVIEW = "MANUAL_REVIEW"
    UNDERWRITER_REVIEW = "UNDERWRITER_REVIEW"
    COMMITTEE_REVIEW = "COMMITTEE_REVIEW"
    APPROVED = "APPROVED"
    DECLINED = "DECLINED"
    CANCELLED = "CANCELLED"


class LoanType(str, Enum):
    PERSONAL = "PERSONAL"
    MORTGAGE = "MORTGAGE"
    AUTO = "AUTO"
    BUSINESS = "BUSINESS"
    STUDENT = "STUDENT"
    FHA = "FHA"


class EmploymentStatus(str, Enum):
    FULL_TIME = "FULL_TIME"
    PART_TIME = "PART_TIME"
    SELF_EMPLOYED = "SELF_EMPLOYED"
    CONTRACT = "CONTRACT"
    UNEMPLOYED = "UNEMPLOYED"
    RETIRED = "RETIRED"


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class LoanApplication:
    """Represents a single loan application submitted by an applicant."""

    id: str
    applicant_id: str
    co_applicant_id: Optional[str]
    loan_amount: Decimal
    loan_type: str
    purpose: str
    credit_score: int
    co_applicant_credit_score: Optional[int]
    monthly_income: Decimal
    monthly_debt: Decimal
    employment_status: str
    years_employed: float
    applicant_verified: bool
    co_applicant_verified: Optional[bool]
    property_value: Optional[Decimal]
    application_date: datetime

    def is_joint(self) -> bool:
        """Return True when a co-applicant is present."""
        return self.co_applicant_id is not None

    def is_fha(self) -> bool:
        return self.loan_type == LoanType.FHA

    def is_jumbo(self) -> bool:
        return self.loan_amount > JUMBO_LOAN_THRESHOLD

    def __post_init__(self) -> None:
        # Normalise loan_amount to Decimal
        if not isinstance(self.loan_amount, Decimal):
            self.loan_amount = Decimal(str(self.loan_amount))
        if self.monthly_income is not None and not isinstance(self.monthly_income, Decimal):
            self.monthly_income = Decimal(str(self.monthly_income))
        if self.monthly_debt is not None and not isinstance(self.monthly_debt, Decimal):
            self.monthly_debt = Decimal(str(self.monthly_debt))


@dataclass
class ApprovalDecision:
    """The outcome of evaluating a loan application."""

    application_id: str
    status: LoanStatus
    decision_reason: str
    required_actions: List[str] = field(default_factory=list)
    risk_score: float = 0.0
    reviewer_id: Optional[str] = None
    decided_at: datetime = field(default_factory=datetime.utcnow)


@dataclass
class BureauReport:
    """Simplified credit bureau pull result."""

    applicant_id: str
    score: int
    derogatory_marks: int = 0
    open_collections: int = 0
    bankruptcies: int = 0
    inquiries_last_6_months: int = 0
    pulled_at: datetime = field(default_factory=datetime.utcnow)


# ---------------------------------------------------------------------------
# Rule helper utilities
# ---------------------------------------------------------------------------


def get_max_dti_for_loan(loan_type: str) -> Decimal:
    """Return the applicable DTI ceiling for the given loan type."""
    if loan_type == LoanType.FHA:
        return MAX_DTI_FHA
    if loan_type == LoanType.MORTGAGE and True:  # placeholder for jumbo detection
        return MAX_DTI_JUMBO
    return MAX_DTI_STANDARD


def get_routing_label(loan_amount: Decimal) -> str:
    """
    Classify a loan amount into a review tier.

    Returns one of: "auto", "manual", "underwriter", "committee".
    """
    if loan_amount <= AUTO_APPROVAL_MAX:
        return "auto"
    elif loan_amount <= HIGH_VALUE_THRESHOLD:
        return "manual"
    elif loan_amount <= JUMBO_LOAN_THRESHOLD:
        return "underwriter"
    else:
        return "committee"


def requires_human_review(loan_amount: Decimal) -> bool:
    """Return True if compliance mandates a human reviewer for this amount."""
    return loan_amount > MANUAL_REVIEW_REQUIRED_ABOVE


def get_min_credit_score(routing: str) -> int:
    """Return the minimum acceptable credit score for the given routing tier."""
    if routing == "auto":
        return MIN_CREDIT_SCORE_AUTO
    return MIN_CREDIT_SCORE_STANDARD


def is_subprime(credit_score: int) -> bool:
    return credit_score < SUBPRIME_THRESHOLD
