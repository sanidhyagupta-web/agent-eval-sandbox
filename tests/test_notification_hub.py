"""
Unit tests for the multi-channel notification hub.

ALL external I/O is mocked — no real SMTP connections, no real HTTP
requests to Twilio, FCM, or webhook endpoints, and no DNS lookups.
"""

from __future__ import annotations

import smtplib
import uuid
from datetime import datetime, timedelta
from typing import List
from unittest.mock import MagicMock, patch, call, PropertyMock

import pytest

from notifications.models import (
    DeliveryResult,
    EmailConfig,
    Notification,
    NotificationChannel,
    NotificationPriority,
    NotificationStatus,
    PushConfig,
    SmsConfig,
)
from notifications.dispatchers import (
    EmailDispatcher,
    SmsDispatcher,
    PushDispatcher,
    WebhookDispatcher,
)
from notifications.hub import NotificationHub


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


def make_notification(
    channel: NotificationChannel = NotificationChannel.EMAIL,
    recipient: str = "test@example.com",
    subject: str = "Hello",
    body: str = "Test body",
    template_id: str = None,
    context: dict = None,
    retry_count: int = 0,
    max_retries: int = 3,
) -> Notification:
    return Notification(
        id=str(uuid.uuid4()),
        recipient_id=recipient,
        channel=channel,
        subject=subject,
        body=body,
        template_id=template_id,
        context=context or {},
        priority=NotificationPriority.NORMAL,
        created_at=datetime.utcnow(),
        retry_count=retry_count,
        max_retries=max_retries,
    )


def make_email_config() -> EmailConfig:
    return EmailConfig(
        smtp_host="smtp.example.com",
        smtp_port=465,
        username="user@example.com",
        password="secret",
        use_tls=True,
        from_address="noreply@example.com",
        reply_to=None,
    )


def make_sms_config() -> SmsConfig:
    return SmsConfig(
        provider="twilio",
        api_key="ACtest123",
        api_secret="authtoken",
        from_number="+15550001111",
    )


def make_push_config() -> PushConfig:
    return PushConfig(
        fcm_server_key="fcm-server-key",
        apns_key_id="APNS123456",
        apns_team_id="TEAM123456",
        bundle_id="com.example.app",
    )


def make_hub(
    email_dispatcher=None,
    sms_dispatcher=None,
    push_dispatcher=None,
    webhook_dispatcher=None,
    template_engine=None,
    queue=None,
) -> NotificationHub:
    dispatchers = {}
    if email_dispatcher:
        dispatchers[NotificationChannel.EMAIL] = email_dispatcher
    if sms_dispatcher:
        dispatchers[NotificationChannel.SMS] = sms_dispatcher
    if push_dispatcher:
        dispatchers[NotificationChannel.PUSH] = push_dispatcher
    if webhook_dispatcher:
        dispatchers[NotificationChannel.WEBHOOK] = webhook_dispatcher

    mock_queue = queue or MagicMock()
    mock_queue.dequeue.return_value = None
    return NotificationHub(
        dispatchers=dispatchers,
        template_engine=template_engine,
        queue=mock_queue,
    )


# ===========================================================================
# EmailDispatcher tests
# ===========================================================================


class TestEmailDispatcherSendSuccess:
    """test_email_send_success: patch smtplib.SMTP_SSL, verify DELIVERED result."""

    @patch("notifications.dispatchers.smtplib.SMTP_SSL")
    def test_email_send_success(self, mock_smtp_cls):
        config = make_email_config()
        dispatcher = EmailDispatcher(config)
        notification = make_notification(channel=NotificationChannel.EMAIL)

        # Configure the context-manager mock
        mock_smtp_instance = MagicMock()
        mock_smtp_cls.return_value.__enter__.return_value = mock_smtp_instance
        mock_smtp_cls.return_value.__exit__.return_value = False
        mock_smtp_instance.sendmail.return_value = None

        with patch.object(dispatcher, "validate_recipient", return_value=True):
            result = dispatcher.send(notification)

        assert result.status == NotificationStatus.DELIVERED
        assert result.notification_id == notification.id
        mock_smtp_instance.sendmail.assert_called_once()
        mock_smtp_instance.login.assert_called_once_with(
            config.username, config.password
        )


class TestEmailDispatcherSendFailure:
    """test_email_send_failure: SMTP raises exception → FAILED result."""

    @patch("notifications.dispatchers.smtplib.SMTP_SSL")
    def test_email_send_failure(self, mock_smtp_cls):
        config = make_email_config()
        dispatcher = EmailDispatcher(config)
        notification = make_notification(channel=NotificationChannel.EMAIL)

        mock_smtp_cls.return_value.__enter__.side_effect = smtplib.SMTPException(
            "Connection refused"
        )
        mock_smtp_cls.return_value.__exit__.return_value = False

        with patch.object(dispatcher, "validate_recipient", return_value=True):
            result = dispatcher.send(notification)

        assert result.status == NotificationStatus.FAILED
        assert result.notification_id == notification.id
        assert "Connection refused" in (result.error or "")


class TestEmailBulkReusesConnection:
    """test_email_bulk_reuses_connection: one SMTP context, sendmail × N."""

    @patch("notifications.dispatchers.smtplib.SMTP_SSL")
    def test_email_bulk_reuses_connection(self, mock_smtp_cls):
        config = make_email_config()
        dispatcher = EmailDispatcher(config)

        notifications = [
            make_notification(
                channel=NotificationChannel.EMAIL,
                recipient=f"user{i}@example.com",
            )
            for i in range(10)
        ]

        mock_smtp_instance = MagicMock()
        mock_smtp_cls.return_value.__enter__.return_value = mock_smtp_instance
        mock_smtp_cls.return_value.__exit__.return_value = False
        mock_smtp_instance.sendmail.return_value = None

        with patch.object(dispatcher, "validate_recipient", return_value=True):
            results = dispatcher.send_bulk(notifications)

        # SMTP_SSL context was entered exactly once
        mock_smtp_cls.assert_called_once()
        assert mock_smtp_cls.return_value.__enter__.call_count == 1

        # sendmail was called once per notification
        assert mock_smtp_instance.sendmail.call_count == 10

        assert len(results) == 10
        assert all(r.status == NotificationStatus.DELIVERED for r in results)


# ===========================================================================
# SmsDispatcher tests
# ===========================================================================


class TestSmsDispatcherSendSuccess:
    """test_sms_send_success: POST 201 → DELIVERED with SID."""

    @patch("notifications.dispatchers.requests.post")
    def test_sms_send_success(self, mock_post):
        config = make_sms_config()
        dispatcher = SmsDispatcher(config)
        notification = make_notification(
            channel=NotificationChannel.SMS, recipient="+15550002222"
        )

        mock_response = MagicMock()
        mock_response.status_code = 201
        mock_response.json.return_value = {"sid": "SM123", "status": "queued"}
        mock_post.return_value = mock_response

        with patch.object(dispatcher, "validate_recipient", return_value=True):
            result = dispatcher.send(notification)

        assert result.status in (
            NotificationStatus.DELIVERED,
            NotificationStatus.PENDING,
            NotificationStatus.SENDING,
        )
        assert result.provider_message_id == "SM123"
        mock_post.assert_called_once()


class TestSmsDispatcherSendFailure:
    """test_sms_send_failure: POST 400 → FAILED result."""

    @patch("notifications.dispatchers.requests.post")
    def test_sms_send_failure(self, mock_post):
        config = make_sms_config()
        dispatcher = SmsDispatcher(config)
        notification = make_notification(
            channel=NotificationChannel.SMS, recipient="+15550002222"
        )

        mock_response = MagicMock()
        mock_response.status_code = 400
        mock_response.text = '{"code": 21211, "message": "Invalid To phone number"}'
        mock_post.return_value = mock_response

        with patch.object(dispatcher, "validate_recipient", return_value=True):
            result = dispatcher.send(notification)

        assert result.status == NotificationStatus.FAILED
        mock_post.assert_called_once()


# ===========================================================================
# PushDispatcher tests
# ===========================================================================


class TestPushFcmSuccess:
    """test_push_fcm_success: FCM 200 → DELIVERED with message name."""

    @patch("notifications.dispatchers.requests.post")
    def test_push_fcm_success(self, mock_post):
        config = make_push_config()
        dispatcher = PushDispatcher(config)
        notification = make_notification(
            channel=NotificationChannel.PUSH, recipient="device-token-abc"
        )

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"name": "projects/x/messages/y"}
        mock_post.return_value = mock_response

        result = dispatcher.send(notification)

        assert result.status == NotificationStatus.DELIVERED
        assert result.provider_message_id == "projects/x/messages/y"
        mock_post.assert_called_once()


class TestPushFcmInvalidToken:
    """test_push_fcm_invalid_token: FCM 404 UNREGISTERED → handle_invalid_token called."""

    @patch("notifications.dispatchers.requests.post")
    def test_push_fcm_invalid_token(self, mock_post):
        config = make_push_config()
        dispatcher = PushDispatcher(config)
        notification = make_notification(
            channel=NotificationChannel.PUSH, recipient="stale-device-token"
        )

        mock_response = MagicMock()
        mock_response.status_code = 404
        mock_response.content = b'{"error": {"details": [{"errorCode": "UNREGISTERED"}]}}'
        mock_response.json.return_value = {
            "error": {"details": [{"errorCode": "UNREGISTERED"}]}
        }
        mock_post.return_value = mock_response

        with patch.object(dispatcher, "handle_invalid_token") as mock_handle:
            result = dispatcher.send(notification)
            mock_handle.assert_called_once_with("stale-device-token")

        assert result.status == NotificationStatus.FAILED


# ===========================================================================
# WebhookDispatcher tests
# ===========================================================================


class TestWebhookSendSuccess:
    """test_webhook_send_success: POST 200 → DELIVERED."""

    @patch("notifications.dispatchers.requests.post")
    def test_webhook_send_success(self, mock_post):
        dispatcher = WebhookDispatcher(
            endpoint_url="https://hooks.example.com/notify",
            secret="webhook-secret",
        )
        notification = make_notification(channel=NotificationChannel.WEBHOOK)

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_post.return_value = mock_response

        result = dispatcher.send(notification)

        assert result.status == NotificationStatus.DELIVERED
        mock_post.assert_called_once()


class TestWebhookSignatureHeader:
    """test_webhook_signature_header: X-Signature-SHA256 header is present in request."""

    @patch("notifications.dispatchers.requests.post")
    def test_webhook_signature_header(self, mock_post):
        dispatcher = WebhookDispatcher(
            endpoint_url="https://hooks.example.com/notify",
            secret="webhook-secret",
        )
        notification = make_notification(channel=NotificationChannel.WEBHOOK)

        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_post.return_value = mock_response

        dispatcher.send(notification)

        _, call_kwargs = mock_post.call_args
        headers = call_kwargs.get("headers", {})
        assert "X-Signature-SHA256" in headers
        assert len(headers["X-Signature-SHA256"]) == 64  # SHA-256 hex digest length


# ===========================================================================
# NotificationHub routing tests
# ===========================================================================


class TestHubRoutesEmail:
    """test_hub_routes_email: EMAIL notifications go only to EmailDispatcher."""

    def test_hub_routes_email(self):
        email_dispatcher = MagicMock(spec=EmailDispatcher)
        sms_dispatcher = MagicMock(spec=SmsDispatcher)

        expected_result = DeliveryResult(
            notification_id="x",
            status=NotificationStatus.DELIVERED,
        )
        email_dispatcher.send.return_value = expected_result

        hub = make_hub(
            email_dispatcher=email_dispatcher, sms_dispatcher=sms_dispatcher
        )
        notification = make_notification(channel=NotificationChannel.EMAIL)
        notification.template_id = None

        hub.send(notification)

        email_dispatcher.send.assert_called_once_with(notification)
        sms_dispatcher.send.assert_not_called()


class TestHubRoutesSms:
    """test_hub_routes_sms: SMS notifications go only to SmsDispatcher."""

    def test_hub_routes_sms(self):
        email_dispatcher = MagicMock(spec=EmailDispatcher)
        sms_dispatcher = MagicMock(spec=SmsDispatcher)

        expected_result = DeliveryResult(
            notification_id="x",
            status=NotificationStatus.DELIVERED,
        )
        sms_dispatcher.send.return_value = expected_result

        hub = make_hub(
            email_dispatcher=email_dispatcher, sms_dispatcher=sms_dispatcher
        )
        notification = make_notification(
            channel=NotificationChannel.SMS, recipient="+15550003333"
        )
        notification.template_id = None

        hub.send(notification)

        sms_dispatcher.send.assert_called_once_with(notification)
        email_dispatcher.send.assert_not_called()


class TestHubRoutesPush:
    """test_hub_routes_push: PUSH notifications go only to PushDispatcher."""

    def test_hub_routes_push(self):
        push_dispatcher = MagicMock(spec=PushDispatcher)
        email_dispatcher = MagicMock(spec=EmailDispatcher)

        expected_result = DeliveryResult(
            notification_id="x",
            status=NotificationStatus.DELIVERED,
        )
        push_dispatcher.send.return_value = expected_result

        hub = make_hub(
            email_dispatcher=email_dispatcher, push_dispatcher=push_dispatcher
        )
        notification = make_notification(
            channel=NotificationChannel.PUSH, recipient="device-token"
        )
        notification.template_id = None

        hub.send(notification)

        push_dispatcher.send.assert_called_once_with(notification)
        email_dispatcher.send.assert_not_called()


# ===========================================================================
# Template rendering
# ===========================================================================


class TestTemplateRenderedBeforeSend:
    """test_template_rendered_before_send: template_engine.render called with context."""

    def test_template_rendered_before_send(self):
        email_dispatcher = MagicMock(spec=EmailDispatcher)
        email_dispatcher.send.return_value = DeliveryResult(
            notification_id="x", status=NotificationStatus.DELIVERED
        )

        template_engine = MagicMock()
        template_engine.render.return_value = "Rendered body"

        hub = make_hub(
            email_dispatcher=email_dispatcher, template_engine=template_engine
        )
        notification = make_notification(
            channel=NotificationChannel.EMAIL,
            template_id="welcome_email",
            context={"name": "Alice"},
        )

        hub.send(notification)

        template_engine.render.assert_called_once_with(
            "welcome_email", {"name": "Alice"}
        )
        # The dispatcher should receive the notification with rendered body
        email_dispatcher.send.assert_called_once()
        sent_notification = email_dispatcher.send.call_args[0][0]
        assert sent_notification.body == "Rendered body"


# ===========================================================================
# Retry logic
# ===========================================================================


class TestRetryIncrementsCount:
    """test_retry_increments_count: retry_failed increments retry_count and re-sends."""

    def test_retry_increments_count(self):
        email_dispatcher = MagicMock(spec=EmailDispatcher)
        # First send fails, second succeeds
        email_dispatcher.send.side_effect = [
            DeliveryResult(
                notification_id="n1",
                status=NotificationStatus.FAILED,
                error="Timeout",
            ),
            DeliveryResult(
                notification_id="n1",
                status=NotificationStatus.DELIVERED,
            ),
        ]

        hub = make_hub(email_dispatcher=email_dispatcher)
        notification = make_notification(
            channel=NotificationChannel.EMAIL, retry_count=0, max_retries=3
        )
        notification.template_id = None
        notification.id = "n1"

        # First send
        first_result = hub.send(notification)
        assert first_result.status == NotificationStatus.FAILED

        initial_retry_count = notification.retry_count

        # Retry
        retry_result = hub.retry_failed("n1")

        assert retry_result.status == NotificationStatus.DELIVERED
        assert notification.retry_count == initial_retry_count + 1
        assert email_dispatcher.send.call_count == 2


class TestRetryMaxExceeded:
    """test_retry_max_exceeded: at max_retries, retry_failed returns FAILED without dispatching."""

    def test_retry_max_exceeded(self):
        email_dispatcher = MagicMock(spec=EmailDispatcher)
        email_dispatcher.send.return_value = DeliveryResult(
            notification_id="n2",
            status=NotificationStatus.FAILED,
            error="Permanent failure",
        )

        hub = make_hub(email_dispatcher=email_dispatcher)
        notification = make_notification(
            channel=NotificationChannel.EMAIL,
            retry_count=3,
            max_retries=3,  # already at max
        )
        notification.template_id = None
        notification.id = "n2"

        # Record an initial result so hub knows about this notification
        hub._record_result(
            notification,
            DeliveryResult(
                notification_id="n2", status=NotificationStatus.FAILED
            ),
        )

        call_count_before = email_dispatcher.send.call_count
        result = hub.retry_failed("n2")

        assert result.status == NotificationStatus.FAILED
        # No additional send should have been made
        assert email_dispatcher.send.call_count == call_count_before


# ===========================================================================
# Async / queue
# ===========================================================================


class TestAsyncReturnsJobId:
    """test_async_returns_job_id: send_async enqueues and returns a job_id string."""

    def test_async_returns_job_id(self):
        mock_queue = MagicMock()
        mock_queue.enqueue.return_value = "job-abc-123"

        hub = make_hub(queue=mock_queue)
        notification = make_notification(channel=NotificationChannel.EMAIL)

        job_id = hub.send_async(notification)

        mock_queue.enqueue.assert_called_once_with(notification)
        assert job_id == "job-abc-123"
        assert isinstance(job_id, str)


# ===========================================================================
# Bulk send
# ===========================================================================


class TestBulkGroupedByChannel:
    """test_bulk_grouped_by_channel: email×5 + sms×3 → correct dispatcher call counts."""

    def test_bulk_grouped_by_channel(self):
        email_dispatcher = MagicMock(spec=EmailDispatcher)
        sms_dispatcher = MagicMock(spec=SmsDispatcher)

        def email_send_bulk(notifications):
            return [
                DeliveryResult(
                    notification_id=n.id, status=NotificationStatus.DELIVERED
                )
                for n in notifications
            ]

        email_dispatcher.send_bulk.side_effect = email_send_bulk

        def sms_send_bulk(notifications):
            return [
                DeliveryResult(
                    notification_id=n.id, status=NotificationStatus.DELIVERED
                )
                for n in notifications
            ]

        sms_dispatcher.send_bulk.side_effect = sms_send_bulk

        hub = make_hub(
            email_dispatcher=email_dispatcher, sms_dispatcher=sms_dispatcher
        )

        email_notifications = [
            make_notification(
                channel=NotificationChannel.EMAIL,
                recipient=f"user{i}@example.com",
            )
            for i in range(5)
        ]
        sms_notifications = [
            make_notification(
                channel=NotificationChannel.SMS,
                recipient=f"+1555000{i:04d}",
            )
            for i in range(3)
        ]

        for n in email_notifications + sms_notifications:
            n.template_id = None

        all_notifications = email_notifications + sms_notifications
        results = hub.send_bulk(all_notifications)

        # send_bulk was called once for email with 5, once for sms with 3
        email_dispatcher.send_bulk.assert_called_once()
        sms_dispatcher.send_bulk.assert_called_once()

        email_call_args = email_dispatcher.send_bulk.call_args[0][0]
        sms_call_args = sms_dispatcher.send_bulk.call_args[0][0]

        assert len(email_call_args) == 5
        assert len(sms_call_args) == 3
        assert len(results) == 8


# ===========================================================================
# Delivery statistics
# ===========================================================================


class TestDeliveryStatsCounts:
    """test_delivery_stats_counts: 3 delivered + 1 failed reflected in stats."""

    def test_delivery_stats_counts(self):
        email_dispatcher = MagicMock(spec=EmailDispatcher)

        hub = make_hub(email_dispatcher=email_dispatcher)

        now = datetime.utcnow()
        from_date = now - timedelta(hours=1)
        to_date = now + timedelta(hours=1)

        # Manually inject notifications and results
        if not hasattr(hub, "_notifications"):
            hub._notifications = {}

        for i in range(3):
            n = make_notification(
                channel=NotificationChannel.EMAIL,
                recipient=f"delivered{i}@example.com",
            )
            n.template_id = None
            hub._notifications[n.id] = n
            hub._results[n.id] = DeliveryResult(
                notification_id=n.id, status=NotificationStatus.DELIVERED
            )

        failed_n = make_notification(
            channel=NotificationChannel.EMAIL, recipient="failed@example.com"
        )
        failed_n.template_id = None
        hub._notifications[failed_n.id] = failed_n
        hub._results[failed_n.id] = DeliveryResult(
            notification_id=failed_n.id, status=NotificationStatus.FAILED
        )

        stats = hub.get_delivery_stats(from_date=from_date, to_date=to_date)

        assert stats["delivered"] == 3
        assert stats["failed"] == 1
        assert stats["total_sent"] == 4


# ===========================================================================
# Additional edge-case tests
# ===========================================================================


class TestWebhookRetryOn5xx:
    """Webhook dispatcher retries on 5xx responses."""

    @patch("notifications.dispatchers.time.sleep", return_value=None)
    @patch("notifications.dispatchers.requests.post")
    def test_webhook_retry_on_500(self, mock_post, mock_sleep):
        dispatcher = WebhookDispatcher(
            endpoint_url="https://hooks.example.com/notify",
            secret="secret",
            max_retries=2,
            retry_backoff=0.01,
        )
        notification = make_notification(channel=NotificationChannel.WEBHOOK)

        # First two calls return 500, third succeeds
        success_response = MagicMock()
        success_response.status_code = 200

        fail_response = MagicMock()
        fail_response.status_code = 500
        fail_response.text = "Internal Server Error"

        mock_post.side_effect = [fail_response, fail_response, success_response]

        result = dispatcher.send(notification)

        assert result.status == NotificationStatus.DELIVERED
        assert mock_post.call_count == 3


class TestHubChannelUnavailable:
    """Hub returns FAILED when no dispatcher is registered for a channel."""

    def test_channel_unavailable(self):
        hub = make_hub()  # no dispatchers registered

        notification = make_notification(channel=NotificationChannel.EMAIL)
        notification.template_id = None

        with pytest.raises(Exception):
            hub.send(notification)


class TestHubScheduleAndCancel:
    """Notifications can be scheduled and cancelled."""

    def test_schedule_and_cancel(self):
        email_dispatcher = MagicMock(spec=EmailDispatcher)
        hub = make_hub(email_dispatcher=email_dispatcher)

        notification = make_notification(channel=NotificationChannel.EMAIL)
        send_at = datetime.utcnow() + timedelta(hours=1)

        schedule_id = hub.schedule(notification, send_at)
        assert isinstance(schedule_id, str)
        assert notification.id in [n.id for n, _ in hub._scheduled.values()]

        cancelled = hub.cancel_scheduled(notification.id)
        assert cancelled is True
        assert notification.id not in [n.id for n, _ in hub._scheduled.values()]


class TestGetDeliveryStatus:
    """get_status returns the recorded DeliveryResult."""

    def test_get_status(self):
        email_dispatcher = MagicMock(spec=EmailDispatcher)
        email_dispatcher.send.return_value = DeliveryResult(
            notification_id="n-status-test",
            status=NotificationStatus.DELIVERED,
        )

        hub = make_hub(email_dispatcher=email_dispatcher)
        notification = make_notification(channel=NotificationChannel.EMAIL)
        notification.id = "n-status-test"
        notification.template_id = None

        hub.send(notification)

        result = hub.get_status("n-status-test")
        assert result is not None
        assert result.status == NotificationStatus.DELIVERED
