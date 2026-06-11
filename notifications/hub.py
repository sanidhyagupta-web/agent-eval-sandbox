"""
NotificationHub — the central orchestrator for the multi-channel
notification system.

The hub is responsible for:
- Routing notifications to the correct channel dispatcher
- Rendering Jinja2 / custom templates before dispatch
- Persisting delivery results
- Async / queued dispatch
- Scheduled delivery
- Retry logic
- Delivery statistics aggregation
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from .models import (
    DeliveryResult,
    Notification,
    NotificationChannel,
    NotificationPriority,
    NotificationStatus,
    ChannelUnavailableError,
    DeliveryFailedError,
    TemplateNotFoundError,
)
from .dispatchers import BaseDispatcher

logger = logging.getLogger(__name__)


class NotificationHub:
    """Orchestrates multi-channel notification delivery.

    Parameters
    ----------
    dispatchers:
        Mapping of ``NotificationChannel`` → ``BaseDispatcher`` instance.
    template_engine:
        Object with a ``render(template_id: str, context: dict) -> str``
        method.  Pass ``None`` to disable template rendering.
    queue:
        Object with an ``enqueue(notification: Notification) -> str``
        method that returns a job ID, and a ``dequeue()`` method that
        returns the next ``Notification`` or ``None``.
    config:
        Arbitrary configuration dict (e.g. rate limits, feature flags).
    """

    def __init__(
        self,
        dispatchers: Dict[NotificationChannel, BaseDispatcher],
        template_engine: Any,
        queue: Any,
        config: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._dispatchers = dispatchers
        self._template_engine = template_engine
        self._queue = queue
        self._config = config or {}

        # In-memory result store (replace with a real DB in production)
        self._results: Dict[str, DeliveryResult] = {}

        # Scheduled notifications: schedule_id → (Notification, send_at)
        self._scheduled: Dict[str, Tuple[Notification, datetime]] = {}

        self._worker_running = False
        self._worker_thread: Optional[threading.Thread] = None

    # ------------------------------------------------------------------
    # Core send
    # ------------------------------------------------------------------

    def send(self, notification: Notification) -> DeliveryResult:
        """Deliver *notification* synchronously and return the result.

        Steps
        -----
        1. Render template if ``template_id`` is set.
        2. Route to the appropriate dispatcher.
        3. Record and return the ``DeliveryResult``.
        """
        # Template rendering
        if notification.template_id:
            rendered_body = self._render_template(notification)
            notification.body = rendered_body

        dispatcher = self._get_dispatcher(notification.channel)
        result = dispatcher.send(notification)
        self._record_result(notification, result)
        return result

    def send_async(self, notification: Notification) -> str:
        """Enqueue *notification* for asynchronous delivery.

        Returns
        -------
        str
            The job ID assigned by the underlying queue.
        """
        job_id = self._queue.enqueue(notification)
        logger.debug(
            "Notification %s enqueued with job_id=%s", notification.id, job_id
        )
        return job_id

    def send_bulk(self, notifications: List[Notification]) -> List[DeliveryResult]:
        """Deliver a collection of notifications, grouped by channel.

        Notifications are grouped by channel so that per-channel bulk-send
        optimisations (e.g. a single SMTP connection) can be applied.
        """
        # Group by channel
        by_channel: Dict[NotificationChannel, List[Notification]] = defaultdict(list)
        for n in notifications:
            by_channel[n.channel].append(n)

        results: List[DeliveryResult] = []

        for channel, channel_notifications in by_channel.items():
            try:
                dispatcher = self._get_dispatcher(channel)
            except ChannelUnavailableError as exc:
                for n in channel_notifications:
                    result = DeliveryResult(
                        notification_id=n.id,
                        status=NotificationStatus.FAILED,
                        error=str(exc),
                    )
                    self._record_result(n, result)
                    results.append(result)
                continue

            # Use send_bulk if the dispatcher supports it; otherwise fall back
            if hasattr(dispatcher, "send_bulk"):
                # Render templates first
                for n in channel_notifications:
                    if n.template_id:
                        n.body = self._render_template(n)
                channel_results = dispatcher.send_bulk(channel_notifications)  # type: ignore[attr-defined]
                for n, r in zip(channel_notifications, channel_results):
                    self._record_result(n, r)
                results.extend(channel_results)
            else:
                for n in channel_notifications:
                    r = self.send(n)
                    results.append(r)

        return results

    # ------------------------------------------------------------------
    # Retry
    # ------------------------------------------------------------------

    def retry_failed(self, notification_id: str) -> DeliveryResult:
        """Re-attempt delivery for a previously failed notification.

        Increments ``retry_count`` before sending.  Returns a FAILED result
        without dispatching if the notification has exceeded ``max_retries``.
        """
        result = self._results.get(notification_id)
        if result is None:
            return DeliveryResult(
                notification_id=notification_id,
                status=NotificationStatus.FAILED,
                error="Notification not found in result store.",
            )

        # Reconstruct the notification from the stored result metadata.
        # In a real system this would be loaded from a database.
        notification = self._find_notification(notification_id)
        if notification is None:
            return DeliveryResult(
                notification_id=notification_id,
                status=NotificationStatus.FAILED,
                error="Notification object not found.",
            )

        if not notification.is_retryable():
            logger.warning(
                "Notification %s has reached max retries (%d).",
                notification_id,
                notification.max_retries,
            )
            return DeliveryResult(
                notification_id=notification_id,
                status=NotificationStatus.FAILED,
                error=f"Max retries ({notification.max_retries}) exceeded.",
            )

        notification.retry_count += 1
        new_result = self.send(notification)
        return new_result

    # ------------------------------------------------------------------
    # Scheduling
    # ------------------------------------------------------------------

    def schedule(self, notification: Notification, send_at: datetime) -> str:
        """Store *notification* for delivery at *send_at* UTC.

        Returns
        -------
        str
            A unique schedule ID that can be used to cancel the notification.
        """
        notification.scheduled_at = send_at
        schedule_id = str(uuid.uuid4())
        self._scheduled[schedule_id] = (notification, send_at)
        logger.info(
            "Notification %s scheduled for %s (schedule_id=%s).",
            notification.id,
            send_at.isoformat(),
            schedule_id,
        )
        return schedule_id

    def cancel_scheduled(self, notification_id: str) -> bool:
        """Cancel a scheduled notification by its notification ID.

        Returns True if the notification was found and cancelled.
        """
        for schedule_id, (notification, _) in list(self._scheduled.items()):
            if notification.id == notification_id:
                del self._scheduled[schedule_id]
                logger.info("Cancelled scheduled notification %s.", notification_id)
                return True
        return False

    # ------------------------------------------------------------------
    # Status / statistics
    # ------------------------------------------------------------------

    def get_status(self, notification_id: str) -> Optional[DeliveryResult]:
        """Return the most recent ``DeliveryResult`` for *notification_id*."""
        return self._results.get(notification_id)

    def get_delivery_stats(
        self,
        from_date: datetime,
        to_date: datetime,
        channel: Optional[NotificationChannel] = None,
    ) -> dict:
        """Aggregate delivery statistics over a date range.

        Parameters
        ----------
        from_date:
            Inclusive start of the reporting window (UTC).
        to_date:
            Inclusive end of the reporting window (UTC).
        channel:
            When set, restricts results to the specified channel.

        Returns
        -------
        dict with keys:
            total_sent, delivered, failed, bounced, skipped,
            by_channel (nested dict of channel → status counts).
        """
        stats: Dict[str, Any] = {
            "total_sent": 0,
            "delivered": 0,
            "failed": 0,
            "bounced": 0,
            "skipped": 0,
            "by_channel": defaultdict(
                lambda: {
                    "total": 0,
                    "delivered": 0,
                    "failed": 0,
                    "bounced": 0,
                    "skipped": 0,
                }
            ),
        }

        for result in self._results.values():
            notification = self._find_notification(result.notification_id)
            if notification is None:
                continue

            # Date filter
            if not (from_date <= notification.created_at <= to_date):
                continue

            # Channel filter
            if channel is not None and notification.channel != channel:
                continue

            stats["total_sent"] += 1
            ch_key = notification.channel.value
            stats["by_channel"][ch_key]["total"] += 1

            if result.status == NotificationStatus.DELIVERED:
                stats["delivered"] += 1
                stats["by_channel"][ch_key]["delivered"] += 1
            elif result.status == NotificationStatus.FAILED:
                stats["failed"] += 1
                stats["by_channel"][ch_key]["failed"] += 1
            elif result.status == NotificationStatus.BOUNCED:
                stats["bounced"] += 1
                stats["by_channel"][ch_key]["bounced"] += 1
            elif result.status == NotificationStatus.SKIPPED:
                stats["skipped"] += 1
                stats["by_channel"][ch_key]["skipped"] += 1

        stats["by_channel"] = dict(stats["by_channel"])
        return stats

    # ------------------------------------------------------------------
    # Queue worker
    # ------------------------------------------------------------------

    def process_queue_worker(self, poll_interval: float = 1.0) -> None:
        """Continuously dequeue and dispatch notifications.

        Runs until ``stop_worker()`` is called or the calling thread
        terminates.  Intended to be run in a background thread.

        Parameters
        ----------
        poll_interval:
            Seconds to sleep between dequeue attempts when the queue is
            empty.
        """
        self._worker_running = True
        logger.info("Notification queue worker started.")

        while self._worker_running:
            notification = self._queue.dequeue()
            if notification is not None:
                try:
                    self.send(notification)
                except Exception as exc:  # pragma: no cover
                    logger.exception(
                        "Worker failed to send notification %s: %s",
                        notification.id,
                        exc,
                    )
            else:
                # Also check scheduled notifications
                self._dispatch_due_scheduled()
                time.sleep(poll_interval)

        logger.info("Notification queue worker stopped.")

    def stop_worker(self) -> None:
        """Signal the queue worker to stop after its current iteration."""
        self._worker_running = False

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _get_dispatcher(self, channel: NotificationChannel) -> BaseDispatcher:
        """Return the registered dispatcher for *channel*.

        Raises
        ------
        ChannelUnavailableError
            When no dispatcher is registered for *channel*.
        """
        dispatcher = self._dispatchers.get(channel)
        if dispatcher is None:
            raise ChannelUnavailableError(channel)
        return dispatcher

    def _record_result(
        self, notification: Notification, result: DeliveryResult
    ) -> None:
        """Persist the delivery result and notification in the in-memory store."""
        self._results[notification.id] = result
        # Also store the notification so retry/stats can retrieve it
        if not hasattr(self, "_notifications"):
            self._notifications: Dict[str, Notification] = {}
        self._notifications[notification.id] = notification

        logger.debug(
            "Recorded result for notification %s: status=%s",
            notification.id,
            result.status.value,
        )

    def _find_notification(
        self, notification_id: str
    ) -> Optional[Notification]:
        """Look up a previously recorded notification by ID."""
        store = getattr(self, "_notifications", {})
        return store.get(notification_id)

    def _render_template(self, notification: Notification) -> str:
        """Render a template using the injected template engine.

        Returns the rendered body string.  Raises ``TemplateNotFoundError``
        if the engine cannot locate the template.
        """
        if self._template_engine is None:
            return notification.body

        try:
            return self._template_engine.render(
                notification.template_id, notification.context
            )
        except KeyError:
            raise TemplateNotFoundError(notification.template_id)

    def _dispatch_due_scheduled(self) -> None:
        """Send any scheduled notifications that are now due."""
        now = datetime.utcnow()
        due = [
            (sid, n)
            for sid, (n, send_at) in list(self._scheduled.items())
            if now >= send_at
        ]
        for sid, notification in due:
            del self._scheduled[sid]
            try:
                self.send(notification)
            except Exception as exc:  # pragma: no cover
                logger.exception(
                    "Failed to dispatch scheduled notification %s: %s",
                    notification.id,
                    exc,
                )
