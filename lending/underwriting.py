"""
Manual underwriting workflow service.

Handles queue management, workload distribution, and escalation paths
for loan applications that require human underwriter review.
"""
from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from lending.rules import (
    ApprovalDecision,
    LoanApplication,
    LoanStatus,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Domain types
# ---------------------------------------------------------------------------


class UnderwriterWorkItem:
    """A work item assigned to a specific underwriter."""

    def __init__(
        self,
        application: LoanApplication,
        underwriter_id: str,
        assigned_at: Optional[datetime] = None,
        priority: int = 5,
    ) -> None:
        self.item_id: str = str(uuid.uuid4())
        self.application = application
        self.underwriter_id = underwriter_id
        self.assigned_at: datetime = assigned_at or datetime.utcnow()
        self.priority: int = priority  # 1 (highest) – 10 (lowest)
        self.additional_docs_requested: List[str] = []
        self.notes: List[str] = []
        self.escalated: bool = False
        self.completed_at: Optional[datetime] = None

    def __repr__(self) -> str:
        return (
            f"<UnderwriterWorkItem item_id={self.item_id} "
            f"app={self.application.id} underwriter={self.underwriter_id}>"
        )


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class UnderwritingService:
    """
    Manages the underwriting queue and decision workflow.

    In production this would be backed by a persistent queue (e.g. a database
    table or a message broker).  Here we use in-memory structures so the class
    can be unit-tested without infrastructure.
    """

    def __init__(self) -> None:
        # Maps underwriter_id -> list of active work items
        self._queue: Dict[str, List[UnderwriterWorkItem]] = defaultdict(list)
        # Global index: item_id -> UnderwriterWorkItem
        self._items: Dict[str, UnderwriterWorkItem] = {}
        # Completed decisions
        self._decisions: List[ApprovalDecision] = []

    # ------------------------------------------------------------------
    # Queue management
    # ------------------------------------------------------------------

    def assign_to_underwriter(
        self,
        application: LoanApplication,
        underwriter_id: str,
        priority: int = 5,
    ) -> UnderwriterWorkItem:
        """
        Assign a loan application to a specific underwriter.

        Parameters
        ----------
        application:
            The loan application to assign.
        underwriter_id:
            Identifier of the underwriter receiving the assignment.
        priority:
            Integer priority 1 (urgent) – 10 (low).  Default 5 (normal).

        Returns
        -------
        UnderwriterWorkItem
            The newly created work item.
        """
        item = UnderwriterWorkItem(
            application=application,
            underwriter_id=underwriter_id,
            priority=priority,
        )
        self._queue[underwriter_id].append(item)
        self._items[item.item_id] = item

        logger.info(
            "Assigned application %s to underwriter %s (item_id=%s priority=%d)",
            application.id,
            underwriter_id,
            item.item_id,
            priority,
        )
        return item

    def auto_assign(
        self,
        application: LoanApplication,
        available_underwriters: List[str],
        priority: int = 5,
    ) -> UnderwriterWorkItem:
        """
        Assign to the underwriter with the smallest current queue.

        Raises ValueError if no underwriters are available.
        """
        if not available_underwriters:
            raise ValueError("No underwriters available for assignment")

        # Pick the underwriter with fewest active (non-completed) items
        target = min(
            available_underwriters,
            key=lambda uid: sum(
                1 for w in self._queue[uid] if w.completed_at is None
            ),
        )
        return self.assign_to_underwriter(application, target, priority)

    def get_queue(
        self,
        underwriter_id: Optional[str] = None,
        include_completed: bool = False,
    ) -> List[UnderwriterWorkItem]:
        """
        Return work items.

        If underwriter_id is given, return only that underwriter's items.
        Otherwise return all items across the service.
        Completed items are excluded by default.
        """
        if underwriter_id is not None:
            items = list(self._queue[underwriter_id])
        else:
            items = list(self._items.values())

        if not include_completed:
            items = [i for i in items if i.completed_at is None]

        # Sort: lower priority number first, then older assignments first
        items.sort(key=lambda w: (w.priority, w.assigned_at))
        return items

    def get_workload_by_underwriter(self) -> Dict[str, int]:
        """
        Return a mapping of underwriter_id -> number of open (not yet completed)
        work items.
        """
        return {
            uid: sum(1 for item in items if item.completed_at is None)
            for uid, items in self._queue.items()
        }

    # ------------------------------------------------------------------
    # Decision lifecycle
    # ------------------------------------------------------------------

    def submit_decision(
        self,
        item_id: str,
        reviewer_id: str,
        status: LoanStatus,
        decision_reason: str,
        required_actions: Optional[List[str]] = None,
        risk_score: float = 0.0,
    ) -> ApprovalDecision:
        """
        Record an underwriter's final decision for a work item.

        Parameters
        ----------
        item_id:
            The work item being decided.
        reviewer_id:
            The underwriter recording the decision.
        status:
            One of APPROVED, DECLINED, or an escalation status.
        decision_reason:
            Free-text explanation of the decision.
        required_actions:
            Any follow-up actions required before disbursement.
        risk_score:
            Underwriter's assessed risk score (0.0–1.0).

        Returns
        -------
        ApprovalDecision
        """
        item = self._get_item_or_raise(item_id)

        if item.underwriter_id != reviewer_id:
            raise PermissionError(
                f"Underwriter {reviewer_id} is not assigned to work item {item_id}"
            )

        decision = ApprovalDecision(
            application_id=item.application.id,
            status=status,
            decision_reason=decision_reason,
            required_actions=required_actions or [],
            risk_score=risk_score,
            reviewer_id=reviewer_id,
            decided_at=datetime.utcnow(),
        )

        item.completed_at = decision.decided_at
        self._decisions.append(decision)

        logger.info(
            "Decision submitted for application %s by %s: %s",
            item.application.id,
            reviewer_id,
            status,
        )
        return decision

    def request_additional_docs(
        self,
        item_id: str,
        requesting_underwriter_id: str,
        documents: List[str],
        note: Optional[str] = None,
    ) -> None:
        """
        Record a request for additional documents from the applicant.

        Parameters
        ----------
        item_id:
            Target work item.
        requesting_underwriter_id:
            Must match the assigned underwriter.
        documents:
            List of document type codes to request.
        note:
            Optional free-text note to attach.
        """
        item = self._get_item_or_raise(item_id)

        if item.underwriter_id != requesting_underwriter_id:
            raise PermissionError(
                f"Underwriter {requesting_underwriter_id} is not assigned to "
                f"work item {item_id}"
            )

        item.additional_docs_requested.extend(documents)
        if note:
            item.notes.append(f"[{datetime.utcnow().isoformat()}] {note}")

        logger.info(
            "Additional documents requested for application %s: %s",
            item.application.id,
            documents,
        )

    def escalate_to_committee(
        self,
        item_id: str,
        escalating_underwriter_id: str,
        reason: str,
    ) -> ApprovalDecision:
        """
        Escalate a work item from underwriter review to the credit committee.

        Returns an ApprovalDecision with status COMMITTEE_REVIEW.
        """
        item = self._get_item_or_raise(item_id)

        if item.underwriter_id != escalating_underwriter_id:
            raise PermissionError(
                f"Underwriter {escalating_underwriter_id} is not assigned to "
                f"work item {item_id}"
            )

        if item.escalated:
            raise ValueError(f"Work item {item_id} has already been escalated")

        item.escalated = True
        item.notes.append(
            f"[{datetime.utcnow().isoformat()}] Escalated to committee by "
            f"{escalating_underwriter_id}: {reason}"
        )

        decision = ApprovalDecision(
            application_id=item.application.id,
            status=LoanStatus.COMMITTEE_REVIEW,
            decision_reason=f"Escalated to credit committee: {reason}",
            required_actions=["COMMITTEE_REVIEW_REQUIRED"],
            reviewer_id=escalating_underwriter_id,
            decided_at=datetime.utcnow(),
        )

        # Mark work item complete — committee will handle a new item
        item.completed_at = decision.decided_at
        self._decisions.append(decision)

        logger.warning(
            "Application %s escalated to committee by %s. Reason: %s",
            item.application.id,
            escalating_underwriter_id,
            reason,
        )
        return decision

    # ------------------------------------------------------------------
    # Reporting
    # ------------------------------------------------------------------

    def get_decision_history(
        self,
        application_id: Optional[str] = None,
    ) -> List[ApprovalDecision]:
        """Return completed decisions, optionally filtered by application ID."""
        if application_id is not None:
            return [d for d in self._decisions if d.application_id == application_id]
        return list(self._decisions)

    def get_sla_breaches(self, max_hours: float = 48.0) -> List[UnderwriterWorkItem]:
        """
        Return open work items that have exceeded the SLA window.

        Parameters
        ----------
        max_hours:
            SLA threshold in hours.  Defaults to 48 hours.
        """
        now = datetime.utcnow()
        breaches = []
        for item in self._items.values():
            if item.completed_at is not None:
                continue
            age_hours = (now - item.assigned_at).total_seconds() / 3600
            if age_hours > max_hours:
                breaches.append(item)
        return sorted(breaches, key=lambda w: w.assigned_at)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _get_item_or_raise(self, item_id: str) -> UnderwriterWorkItem:
        item = self._items.get(item_id)
        if item is None:
            raise KeyError(f"Work item {item_id!r} not found")
        if item.completed_at is not None:
            raise ValueError(f"Work item {item_id} is already completed")
        return item
