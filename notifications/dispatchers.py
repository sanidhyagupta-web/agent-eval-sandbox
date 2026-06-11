"""
Dispatcher implementations for the multi-channel notification hub.

Each dispatcher is responsible for a single delivery channel and wraps
the low-level provider SDK / HTTP API calls so that the hub can remain
channel-agnostic.
"""

from __future__ import annotations

import hmac
import hashlib
import json
import logging
import smtplib
import ssl
import time
from abc import ABC, abstractmethod
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Dict, List, Optional

import requests

from .models import (
    DeliveryResult,
    EmailConfig,
    InvalidRecipientError,
    Notification,
    NotificationChannel,
    NotificationStatus,
    ProviderRateLimitError,
    PushConfig,
    SmsConfig,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Abstract base
# ---------------------------------------------------------------------------


class BaseDispatcher(ABC):
    """Contract that every channel dispatcher must satisfy."""

    @abstractmethod
    def send(self, notification: Notification) -> DeliveryResult:
        """Attempt to deliver *notification* and return the outcome."""

    @abstractmethod
    def get_delivery_status(self, provider_message_id: str) -> NotificationStatus:
        """Poll the upstream provider for the current delivery status."""

    def validate_recipient(self, recipient: str) -> bool:
        """Return True when *recipient* is a valid address for this channel.

        Subclasses should override this with channel-specific validation.
        The default implementation accepts any non-empty string.
        """
        return bool(recipient and recipient.strip())


# ---------------------------------------------------------------------------
# Email dispatcher
# ---------------------------------------------------------------------------


class EmailDispatcher(BaseDispatcher):
    """Delivers notifications via SMTP.

    Uses SMTP_SSL for encrypted connections.  Bulk sends reuse a single
    SMTP connection for efficiency.
    """

    def __init__(self, config: EmailConfig) -> None:
        self.config = config
        self._bounced_recipients: set[str] = set()

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def send(self, notification: Notification) -> DeliveryResult:
        """Send a single e-mail notification.

        Creates an SSL-wrapped SMTP connection, authenticates, sends the
        message, and returns a ``DeliveryResult`` with the SMTP message-ID
        as the provider reference.
        """
        if not self.validate_recipient(notification.recipient_id):
            return DeliveryResult(
                notification_id=notification.id,
                status=NotificationStatus.FAILED,
                error=f"Invalid recipient address: {notification.recipient_id}",
            )

        if notification.recipient_id in self._bounced_recipients:
            return DeliveryResult(
                notification_id=notification.id,
                status=NotificationStatus.BOUNCED,
                error="Recipient is on the bounce list.",
            )

        try:
            context = ssl.create_default_context()
            with smtplib.SMTP_SSL(
                self.config.smtp_host, self.config.smtp_port, context=context
            ) as smtp:
                smtp.login(self.config.username, self.config.password)
                msg = self._build_mime_message(notification)
                smtp.sendmail(
                    self.config.from_address,
                    notification.recipient_id,
                    msg.as_string(),
                )
                provider_message_id = msg.get("Message-ID") or str(id(msg))

            logger.info(
                "Email delivered to %s (msg-id=%s)",
                notification.recipient_id,
                provider_message_id,
            )
            return DeliveryResult(
                notification_id=notification.id,
                status=NotificationStatus.DELIVERED,
                provider_message_id=provider_message_id,
                delivered_at=datetime.utcnow(),
            )

        except smtplib.SMTPAuthenticationError as exc:
            logger.error("SMTP authentication failed: %s", exc)
            return DeliveryResult(
                notification_id=notification.id,
                status=NotificationStatus.FAILED,
                error=f"SMTP authentication error: {exc}",
            )
        except smtplib.SMTPRecipientsRefused as exc:
            logger.warning("Recipient refused by SMTP server: %s", exc)
            self._bounced_recipients.add(notification.recipient_id)
            return DeliveryResult(
                notification_id=notification.id,
                status=NotificationStatus.BOUNCED,
                error=f"Recipient refused: {exc}",
            )
        except smtplib.SMTPException as exc:
            logger.error("SMTP error while sending: %s", exc)
            return DeliveryResult(
                notification_id=notification.id,
                status=NotificationStatus.FAILED,
                error=str(exc),
            )
        except Exception as exc:  # pragma: no cover
            logger.exception("Unexpected error in EmailDispatcher.send")
            return DeliveryResult(
                notification_id=notification.id,
                status=NotificationStatus.FAILED,
                error=str(exc),
            )

    def send_bulk(self, notifications: List[Notification]) -> List[DeliveryResult]:
        """Send multiple notifications reusing a single SMTP connection.

        All messages in *notifications* are delivered sequentially over one
        SSL session, which avoids the overhead of repeated TLS handshakes.
        """
        results: List[DeliveryResult] = []

        if not notifications:
            return results

        try:
            context = ssl.create_default_context()
            with smtplib.SMTP_SSL(
                self.config.smtp_host, self.config.smtp_port, context=context
            ) as smtp:
                smtp.login(self.config.username, self.config.password)

                for notification in notifications:
                    if not self.validate_recipient(notification.recipient_id):
                        results.append(
                            DeliveryResult(
                                notification_id=notification.id,
                                status=NotificationStatus.FAILED,
                                error="Invalid recipient address",
                            )
                        )
                        continue

                    if notification.recipient_id in self._bounced_recipients:
                        results.append(
                            DeliveryResult(
                                notification_id=notification.id,
                                status=NotificationStatus.BOUNCED,
                                error="Recipient is on the bounce list.",
                            )
                        )
                        continue

                    try:
                        msg = self._build_mime_message(notification)
                        smtp.sendmail(
                            self.config.from_address,
                            notification.recipient_id,
                            msg.as_string(),
                        )
                        provider_message_id = msg.get("Message-ID") or str(id(msg))
                        results.append(
                            DeliveryResult(
                                notification_id=notification.id,
                                status=NotificationStatus.DELIVERED,
                                provider_message_id=provider_message_id,
                                delivered_at=datetime.utcnow(),
                            )
                        )
                    except smtplib.SMTPException as exc:
                        results.append(
                            DeliveryResult(
                                notification_id=notification.id,
                                status=NotificationStatus.FAILED,
                                error=str(exc),
                            )
                        )

        except smtplib.SMTPException as exc:
            logger.error("SMTP bulk-send session error: %s", exc)
            # All remaining notifications that were not processed yet are FAILED
            processed_ids = {r.notification_id for r in results}
            for notification in notifications:
                if notification.id not in processed_ids:
                    results.append(
                        DeliveryResult(
                            notification_id=notification.id,
                            status=NotificationStatus.FAILED,
                            error=f"SMTP session error: {exc}",
                        )
                    )

        return results

    def handle_bounce(self, bounce_data: dict) -> None:
        """Process an inbound bounce notification from the e-mail provider.

        *bounce_data* is expected to contain at minimum a ``"recipient"``
        key with the bounced e-mail address.
        """
        recipient = bounce_data.get("recipient") or bounce_data.get("email", "")
        if recipient:
            self._bounced_recipients.add(recipient)
            logger.info("Marked %s as bounced.", recipient)

    def validate_recipient(self, email: str) -> bool:
        """Validate *email* via format check and MX record DNS lookup.

        Returns False for obviously malformed addresses.  The DNS lookup
        is performed only when the basic format check passes.
        """
        if not email or "@" not in email:
            return False

        local, _, domain = email.partition("@")
        if not local or not domain or "." not in domain:
            return False

        try:
            import dns.resolver  # type: ignore

            dns.resolver.resolve(domain, "MX")
            return True
        except Exception:
            # If dns.resolver is not installed or resolution fails we fall
            # back to accepting the address (format-only check).
            return True

    def get_delivery_status(self, provider_message_id: str) -> NotificationStatus:
        """SMTP does not support post-delivery status checks natively.

        Returns DELIVERED as a best-effort response since the message was
        accepted by the relay if we have a message-ID.
        """
        return NotificationStatus.DELIVERED

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _build_mime_message(self, notification: Notification) -> MIMEMultipart:
        """Construct a MIMEMultipart e-mail message from *notification*."""
        msg = MIMEMultipart("alternative")
        msg["From"] = self.config.from_address
        msg["To"] = notification.recipient_id
        msg["Subject"] = notification.subject or "(no subject)"

        if self.config.reply_to:
            msg["Reply-To"] = self.config.reply_to

        import uuid as _uuid

        msg["Message-ID"] = f"<{_uuid.uuid4()}@{self.config.smtp_host}>"

        # Plain text fallback
        plain_part = MIMEText(notification.body, "plain", "utf-8")
        msg.attach(plain_part)

        # HTML part (wrap body in minimal HTML if not already)
        html_body = notification.body
        if not html_body.strip().startswith("<"):
            html_body = f"<html><body><p>{html_body}</p></body></html>"
        html_part = MIMEText(html_body, "html", "utf-8")
        msg.attach(html_part)

        return msg


# ---------------------------------------------------------------------------
# SMS dispatcher
# ---------------------------------------------------------------------------


class SmsDispatcher(BaseDispatcher):
    """Delivers notifications via the Twilio SMS API."""

    TWILIO_BASE_URL = "https://api.twilio.com/2010-04-01/Accounts"
    TWILIO_LOOKUP_URL = "https://lookups.twilio.com/v1/PhoneNumbers"

    _TWILIO_STATUS_MAP: Dict[str, NotificationStatus] = {
        "queued": NotificationStatus.PENDING,
        "sending": NotificationStatus.SENDING,
        "sent": NotificationStatus.SENDING,
        "delivered": NotificationStatus.DELIVERED,
        "undelivered": NotificationStatus.FAILED,
        "failed": NotificationStatus.FAILED,
    }

    def __init__(self, config: SmsConfig) -> None:
        self.config = config

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def send(self, notification: Notification) -> DeliveryResult:
        """Send an SMS via the Twilio Messages API.

        POSTs to ``/Accounts/{account_sid}/Messages.json`` and returns the
        Twilio SID as the provider message identifier.
        """
        if not self.validate_recipient(notification.recipient_id):
            return DeliveryResult(
                notification_id=notification.id,
                status=NotificationStatus.FAILED,
                error=f"Invalid phone number: {notification.recipient_id}",
            )

        url = f"{self.TWILIO_BASE_URL}/{self.config.api_key}/Messages.json"
        payload = {
            "From": self.config.from_number,
            "To": notification.recipient_id,
            "Body": notification.body,
        }

        try:
            response = requests.post(
                url,
                data=payload,
                auth=(self.config.api_key, self.config.api_secret),
                timeout=30,
            )

            if response.status_code == 429:
                retry_after = int(response.headers.get("Retry-After", 60))
                raise ProviderRateLimitError("twilio", retry_after=retry_after)

            if response.status_code not in (200, 201):
                error_body = response.text
                logger.error(
                    "Twilio returned %s: %s", response.status_code, error_body
                )
                return DeliveryResult(
                    notification_id=notification.id,
                    status=NotificationStatus.FAILED,
                    error=f"HTTP {response.status_code}: {error_body}",
                )

            data = response.json()
            sid = data.get("sid", "")
            twilio_status = data.get("status", "queued")
            status = self._TWILIO_STATUS_MAP.get(
                twilio_status, NotificationStatus.SENDING
            )

            return DeliveryResult(
                notification_id=notification.id,
                status=status,
                provider_message_id=sid,
                delivered_at=datetime.utcnow() if status == NotificationStatus.DELIVERED else None,
            )

        except ProviderRateLimitError:
            raise
        except requests.RequestException as exc:
            logger.error("Network error in SmsDispatcher.send: %s", exc)
            return DeliveryResult(
                notification_id=notification.id,
                status=NotificationStatus.FAILED,
                error=str(exc),
            )

    def get_delivery_status(self, sid: str) -> NotificationStatus:
        """Fetch the current delivery status of a Twilio message by *sid*."""
        url = f"{self.TWILIO_BASE_URL}/{self.config.api_key}/Messages/{sid}.json"
        try:
            response = requests.get(
                url,
                auth=(self.config.api_key, self.config.api_secret),
                timeout=30,
            )
            response.raise_for_status()
            data = response.json()
            twilio_status = data.get("status", "")
            return self._TWILIO_STATUS_MAP.get(twilio_status, NotificationStatus.PENDING)
        except requests.RequestException as exc:
            logger.error("Failed to get Twilio status for %s: %s", sid, exc)
            return NotificationStatus.PENDING

    def validate_recipient(self, phone: str) -> bool:
        """Validate a phone number using the Twilio Lookup API.

        Falls back to a basic E.164 format check if the API call fails.
        """
        if not phone:
            return False

        # Basic E.164 sanity: starts with +, followed by digits only
        cleaned = phone.strip()
        if not cleaned.startswith("+") or not cleaned[1:].isdigit():
            return False

        # Attempt Twilio Lookup for authoritative validation
        try:
            url = f"{self.TWILIO_LOOKUP_URL}/{cleaned}"
            response = requests.get(
                url,
                auth=(self.config.api_key, self.config.api_secret),
                timeout=10,
            )
            return response.status_code == 200
        except requests.RequestException:
            # Network error – accept the number based on format check
            return True

    def handle_delivery_receipt(self, payload: dict) -> None:
        """Process a Twilio status callback payload.

        Logs the updated status for the given SID.  In a production system
        this would update the persistence layer.
        """
        sid = payload.get("MessageSid", "")
        status = payload.get("MessageStatus", "")
        logger.info("Delivery receipt for SID %s: status=%s", sid, status)


# ---------------------------------------------------------------------------
# Push dispatcher
# ---------------------------------------------------------------------------


class PushDispatcher(BaseDispatcher):
    """Delivers push notifications via Firebase Cloud Messaging (FCM)."""

    FCM_SEND_URL = "https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"

    def __init__(self, config: PushConfig) -> None:
        self.config = config
        self._invalid_tokens: set[str] = set()
        # Derive project_id from the server key if possible; otherwise use a
        # placeholder that callers can override.
        self._project_id = "default_project"

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def send(self, notification: Notification) -> DeliveryResult:
        """Send a push notification to a specific device token via FCM.

        *notification.recipient_id* must be the device registration token.
        """
        device_token = notification.recipient_id

        if device_token in self._invalid_tokens:
            return DeliveryResult(
                notification_id=notification.id,
                status=NotificationStatus.SKIPPED,
                error="Device token is known-invalid.",
            )

        url = self.FCM_SEND_URL.format(project_id=self._project_id)
        headers = {
            "Authorization": f"Bearer {self.config.fcm_server_key}",
            "Content-Type": "application/json",
        }
        payload = self._build_fcm_payload(notification, device_token)

        try:
            response = requests.post(
                url,
                headers=headers,
                json=payload,
                timeout=30,
            )

            if response.status_code == 429:
                retry_after = int(response.headers.get("Retry-After", 60))
                raise ProviderRateLimitError("fcm", retry_after=retry_after)

            if response.status_code == 404:
                # Unregistered device token
                error_data = response.json() if response.content else {}
                error_code = (
                    error_data.get("error", {})
                    .get("details", [{}])[0]
                    .get("errorCode", "")
                )
                if error_code in ("UNREGISTERED", "INVALID_ARGUMENT"):
                    self.handle_invalid_token(device_token)
                return DeliveryResult(
                    notification_id=notification.id,
                    status=NotificationStatus.FAILED,
                    error=f"FCM 404: {error_code}",
                )

            if response.status_code not in (200, 201):
                return DeliveryResult(
                    notification_id=notification.id,
                    status=NotificationStatus.FAILED,
                    error=f"FCM HTTP {response.status_code}: {response.text}",
                )

            data = response.json()
            message_name = data.get("name", "")
            return DeliveryResult(
                notification_id=notification.id,
                status=NotificationStatus.DELIVERED,
                provider_message_id=message_name,
                delivered_at=datetime.utcnow(),
            )

        except ProviderRateLimitError:
            raise
        except requests.RequestException as exc:
            logger.error("Network error in PushDispatcher.send: %s", exc)
            return DeliveryResult(
                notification_id=notification.id,
                status=NotificationStatus.FAILED,
                error=str(exc),
            )

    def send_to_topic(self, topic: str, notification: Notification) -> DeliveryResult:
        """Broadcast a notification to all devices subscribed to *topic*."""
        url = self.FCM_SEND_URL.format(project_id=self._project_id)
        headers = {
            "Authorization": f"Bearer {self.config.fcm_server_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "message": {
                "topic": topic,
                "notification": {
                    "title": notification.subject or "",
                    "body": notification.body,
                },
            }
        }

        try:
            response = requests.post(url, headers=headers, json=payload, timeout=30)
            response.raise_for_status()
            data = response.json()
            return DeliveryResult(
                notification_id=notification.id,
                status=NotificationStatus.DELIVERED,
                provider_message_id=data.get("name", ""),
                delivered_at=datetime.utcnow(),
            )
        except requests.RequestException as exc:
            return DeliveryResult(
                notification_id=notification.id,
                status=NotificationStatus.FAILED,
                error=str(exc),
            )

    def get_delivery_status(self, message_id: str) -> NotificationStatus:
        """FCM v1 does not expose a post-send status endpoint.

        Returns DELIVERED as a best-effort response.
        """
        return NotificationStatus.DELIVERED

    def handle_invalid_token(self, device_token: str) -> None:
        """Mark *device_token* as invalid so future sends are skipped."""
        self._invalid_tokens.add(device_token)
        logger.info("Device token marked as invalid: %s", device_token)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _build_fcm_payload(
        self, notification: Notification, device_token: str
    ) -> dict:
        """Build the FCM v1 message payload dict."""
        return {
            "message": {
                "token": device_token,
                "notification": {
                    "title": notification.subject or "",
                    "body": notification.body,
                },
                "android": {
                    "priority": (
                        "high"
                        if notification.priority.value in ("high", "critical")
                        else "normal"
                    )
                },
                "apns": {
                    "payload": {
                        "aps": {
                            "alert": {
                                "title": notification.subject or "",
                                "body": notification.body,
                            },
                            "sound": "default",
                        }
                    }
                },
            }
        }


# ---------------------------------------------------------------------------
# Webhook dispatcher
# ---------------------------------------------------------------------------


class WebhookDispatcher(BaseDispatcher):
    """Delivers notifications by POSTing a signed JSON payload to a URL."""

    def __init__(
        self,
        endpoint_url: str,
        secret: str,
        timeout: int = 30,
        max_retries: int = 3,
        retry_backoff: float = 1.0,
    ) -> None:
        self.endpoint_url = endpoint_url
        self.secret = secret
        self.timeout = timeout
        self.max_retries = max_retries
        self.retry_backoff = retry_backoff

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def send(self, notification: Notification) -> DeliveryResult:
        """POST the notification as a signed JSON payload to ``endpoint_url``.

        Includes an ``X-Signature-SHA256`` HMAC header for payload
        verification.  Automatically retries on 5xx responses.
        """
        body = {
            "notification_id": notification.id,
            "recipient_id": notification.recipient_id,
            "channel": notification.channel.value,
            "subject": notification.subject,
            "body": notification.body,
            "priority": notification.priority.value,
            "created_at": notification.created_at.isoformat(),
        }
        raw_payload = json.dumps(body, sort_keys=True).encode("utf-8")
        signature = self._compute_signature(raw_payload)

        headers = {
            "Content-Type": "application/json",
            "X-Signature-SHA256": signature,
        }

        last_error: Optional[str] = None
        for attempt in range(self.max_retries + 1):
            try:
                response = requests.post(
                    self.endpoint_url,
                    data=raw_payload,
                    headers=headers,
                    timeout=self.timeout,
                )

                if response.status_code == 429:
                    retry_after = int(response.headers.get("Retry-After", 60))
                    raise ProviderRateLimitError("webhook", retry_after=retry_after)

                if response.status_code >= 500:
                    last_error = f"HTTP {response.status_code}: {response.text}"
                    if attempt < self.max_retries:
                        time.sleep(self.retry_backoff * (2 ** attempt))
                    continue

                if response.status_code >= 400:
                    return DeliveryResult(
                        notification_id=notification.id,
                        status=NotificationStatus.FAILED,
                        error=f"HTTP {response.status_code}: {response.text}",
                    )

                return DeliveryResult(
                    notification_id=notification.id,
                    status=NotificationStatus.DELIVERED,
                    provider_message_id=str(response.status_code),
                    delivered_at=datetime.utcnow(),
                )

            except ProviderRateLimitError:
                raise
            except requests.RequestException as exc:
                last_error = str(exc)
                if attempt < self.max_retries:
                    time.sleep(self.retry_backoff * (2 ** attempt))

        return DeliveryResult(
            notification_id=notification.id,
            status=NotificationStatus.FAILED,
            error=last_error or "Max retries exceeded",
        )

    def get_delivery_status(self, message_id: str) -> NotificationStatus:
        """Webhooks are fire-and-forget; no post-send status is available."""
        return NotificationStatus.DELIVERED

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _compute_signature(self, payload: bytes) -> str:
        """Return the HMAC-SHA256 hex digest of *payload* using ``self.secret``."""
        mac = hmac.new(
            self.secret.encode("utf-8"), msg=payload, digestmod=hashlib.sha256
        )
        return mac.hexdigest()
