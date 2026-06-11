"""
Notification models: enums, dataclasses, and custom exceptions
for the multi-channel notification hub.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, Optional


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class NotificationChannel(str, Enum):
    """Supported delivery channels."""

    EMAIL = "email"
    SMS = "sms"
    PUSH = "push"
    SLACK = "slack"
    WEBHOOK = "webhook"


class NotificationStatus(str, Enum):
    """Lifecycle statuses for a notification attempt."""

    PENDING = "pending"
    SENDING = "sending"
    DELIVERED = "delivered"
    FAILED = "failed"
    BOUNCED = "bounced"
    SKIPPED = "skipped"


class NotificationPriority(str, Enum):
    """Priority tiers that influence queue ordering and retry behaviour."""

    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    CRITICAL = "critical"


# ---------------------------------------------------------------------------
# Core dataclasses
# ---------------------------------------------------------------------------


@dataclass
class Notification:
    """Represents a single notification to be dispatched.

    Attributes
    ----------
    id:
        Unique identifier (auto-generated UUID4 if not supplied).
    recipient_id:
        Opaque identifier for the recipient – could be an email address,
        phone number, device token, or internal user ID depending on the
        channel.
    channel:
        The delivery channel to use.
    subject:
        Subject line (used for EMAIL and SLACK channels).
    body:
        Plain-text or HTML body of the notification.
    template_id:
        Optional reference to a stored template.  When set the hub will
        render the template with ``context`` before dispatching.
    context:
        Key/value pairs injected into the template renderer.
    priority:
        Influences queue ordering; CRITICAL notifications bypass throttling.
    created_at:
        UTC timestamp at which the notification was created.
    scheduled_at:
        If set, the notification will not be sent before this UTC timestamp.
    retry_count:
        Number of delivery attempts already made.
    max_retries:
        Maximum number of delivery attempts before the notification is
        permanently marked FAILED.
    """

    recipient_id: str
    channel: NotificationChannel
    body: str
    subject: Optional[str] = None
    template_id: Optional[str] = None
    context: Dict[str, Any] = field(default_factory=dict)
    priority: NotificationPriority = NotificationPriority.NORMAL
    created_at: datetime = field(default_factory=datetime.utcnow)
    scheduled_at: Optional[datetime] = None
    retry_count: int = 0
    max_retries: int = 3
    id: str = field(default_factory=lambda: str(uuid.uuid4()))

    def is_retryable(self) -> bool:
        """Return True when another delivery attempt is allowed."""
        return self.retry_count < self.max_retries

    def is_scheduled(self) -> bool:
        """Return True when the notification has a future send time."""
        return self.scheduled_at is not None

    def is_due(self) -> bool:
        """Return True when a scheduled notification is ready to send."""
        if self.scheduled_at is None:
            return True
        return datetime.utcnow() >= self.scheduled_at


@dataclass
class DeliveryResult:
    """Captures the outcome of a single dispatch attempt.

    Attributes
    ----------
    notification_id:
        ID of the parent ``Notification``.
    status:
        Final status after this attempt.
    provider_message_id:
        Identifier returned by the upstream provider (e.g. Twilio SID,
        FCM message name, SMTP Message-ID).
    error:
        Human-readable error description when status is FAILED or BOUNCED.
    delivered_at:
        UTC timestamp of confirmed delivery (if available from provider).
    cost_credits:
        Provider cost expressed as fractional credits for billing purposes.
    """

    notification_id: str
    status: NotificationStatus
    provider_message_id: Optional[str] = None
    error: Optional[str] = None
    delivered_at: Optional[datetime] = None
    cost_credits: float = 0.0

    @property
    def is_successful(self) -> bool:
        return self.status == NotificationStatus.DELIVERED

    @property
    def is_terminal(self) -> bool:
        return self.status in (
            NotificationStatus.DELIVERED,
            NotificationStatus.FAILED,
            NotificationStatus.BOUNCED,
            NotificationStatus.SKIPPED,
        )


# ---------------------------------------------------------------------------
# Provider configuration dataclasses
# ---------------------------------------------------------------------------


@dataclass
class EmailConfig:
    """SMTP configuration for the e-mail dispatcher.

    Attributes
    ----------
    smtp_host:
        Hostname of the SMTP relay (e.g. ``smtp.sendgrid.net``).
    smtp_port:
        TCP port; typically 465 for SMTP over SSL or 587 for STARTTLS.
    username:
        SMTP authentication username.
    password:
        SMTP authentication password or API key.
    use_tls:
        When True, an SSL/TLS-wrapped connection is used (SMTP_SSL).
        When False, a plain connection with optional STARTTLS is used.
    from_address:
        The RFC 5321 ``MAIL FROM`` address.
    reply_to:
        Optional ``Reply-To`` header value.
    """

    smtp_host: str
    smtp_port: int
    username: str
    password: str
    use_tls: bool
    from_address: str
    reply_to: Optional[str] = None


@dataclass
class SmsConfig:
    """Configuration for the SMS dispatcher (Twilio-compatible).

    Attributes
    ----------
    provider:
        Provider slug (``"twilio"`` is the only currently supported value).
    api_key:
        Account SID (Twilio) or API key for other providers.
    api_secret:
        Auth token (Twilio) or API secret for other providers.
    from_number:
        The E.164-formatted sender number or alphanumeric sender ID.
    """

    provider: str
    api_key: str
    api_secret: str
    from_number: str


@dataclass
class PushConfig:
    """Configuration for mobile push notifications (FCM + APNs).

    Attributes
    ----------
    fcm_server_key:
        OAuth 2.0 bearer token or legacy server key for Firebase Cloud
        Messaging.
    apns_key_id:
        10-character key ID from Apple Developer Console.
    apns_team_id:
        10-character Team ID from Apple Developer Console.
    bundle_id:
        iOS application bundle identifier (e.g. ``com.example.app``).
    """

    fcm_server_key: str
    apns_key_id: str
    apns_team_id: str
    bundle_id: str


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------


class NotificationError(Exception):
    """Base class for all notification-hub errors."""


class ChannelUnavailableError(NotificationError):
    """Raised when a channel has no registered dispatcher or is disabled."""

    def __init__(self, channel: NotificationChannel) -> None:
        super().__init__(f"Channel '{channel.value}' is unavailable or not configured.")
        self.channel = channel


class DeliveryFailedError(NotificationError):
    """Raised when a dispatcher cannot deliver a notification.

    Attributes
    ----------
    channel:
        The channel on which delivery was attempted.
    reason:
        Human-readable description of the failure.
    """

    def __init__(self, channel: NotificationChannel, reason: str) -> None:
        super().__init__(f"Delivery failed on channel '{channel.value}': {reason}")
        self.channel = channel
        self.reason = reason


class TemplateNotFoundError(NotificationError):
    """Raised when a template_id cannot be resolved by the template engine."""

    def __init__(self, template_id: str) -> None:
        super().__init__(f"Template '{template_id}' was not found.")
        self.template_id = template_id


class InvalidRecipientError(NotificationError):
    """Raised when recipient validation fails (bad email format, invalid phone, etc.)."""

    def __init__(self, recipient: str, reason: str = "") -> None:
        msg = f"Invalid recipient '{recipient}'"
        if reason:
            msg += f": {reason}"
        super().__init__(msg)
        self.recipient = recipient
        self.reason = reason


class ProviderRateLimitError(NotificationError):
    """Raised when an upstream provider returns a rate-limit response.

    Attributes
    ----------
    retry_after:
        Number of seconds to wait before retrying, if supplied by the
        provider.
    """

    def __init__(self, provider: str, retry_after: Optional[int] = None) -> None:
        msg = f"Rate limit hit for provider '{provider}'"
        if retry_after is not None:
            msg += f"; retry after {retry_after}s"
        super().__init__(msg)
        self.provider = provider
        self.retry_after = retry_after
