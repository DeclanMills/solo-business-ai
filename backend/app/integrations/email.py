"""Transactional email (buyer delivery emails).

* ``console``: logs the full email (including the download link) to the API
  log instead of sending it. For local testing; nothing leaves your machine.
* ``resend``: sends through the Resend API with an ``Idempotency-Key`` so a
  retried delivery never emails the buyer twice.
"""

import logging
from dataclasses import dataclass

import httpx

from app.config import Settings

log = logging.getLogger("solo.email")


class EmailError(RuntimeError):
    pass


@dataclass(frozen=True)
class EmailMessage:
    to: str
    subject: str
    html: str
    text: str


@dataclass(frozen=True)
class SendResult:
    provider: str
    message_id: str | None


class ConsoleEmailSender:
    provider = "console"

    def __init__(self) -> None:
        self.outbox: list[EmailMessage] = []

    def send(self, message: EmailMessage, *, idempotency_key: str) -> SendResult:
        self.outbox.append(message)
        log.warning(
            "EMAIL (console mode, not sent) to=%s subject=%r key=%s\n%s",
            message.to, message.subject, idempotency_key, message.text,
        )
        return SendResult(provider="console", message_id=None)


class ResendEmailSender:
    provider = "resend"

    def __init__(self, *, api_key: str, sender: str, reply_to: str | None,
                 api_base: str = "https://api.resend.com",
                 transport: httpx.BaseTransport | None = None) -> None:
        self._key = api_key
        self._from = sender
        self._reply_to = reply_to
        self._base = api_base.rstrip("/")
        self._transport = transport

    def send(self, message: EmailMessage, *, idempotency_key: str) -> SendResult:
        body: dict = {
            "from": self._from,
            "to": [message.to],
            "subject": message.subject,
            "html": message.html,
            "text": message.text,
        }
        if self._reply_to:
            body["reply_to"] = self._reply_to
        try:
            with httpx.Client(timeout=30.0, transport=self._transport) as c:
                r = c.post(
                    f"{self._base}/emails",
                    json=body,
                    headers={
                        "Authorization": f"Bearer {self._key}",
                        "Idempotency-Key": idempotency_key[:256],
                    },
                )
        except httpx.HTTPError as exc:
            raise EmailError(f"Could not reach Resend: {exc.__class__.__name__}") from None
        if r.status_code >= 400:
            try:
                detail = r.json().get("message", "")
            except ValueError:
                detail = ""
            raise EmailError(f"Resend rejected the email ({r.status_code}) {detail}".strip())
        return SendResult(provider="resend", message_id=r.json().get("id"))


_override = None


def set_email_override(sender) -> None:
    """Tests only: force a specific sender."""
    global _override
    _override = sender


def get_email_sender(settings: Settings):
    if _override is not None:
        return _override
    if settings.email_provider == "resend":
        if settings.resend_api_key is None or not settings.email_from:
            raise EmailError("Resend is not configured (RESEND_API_KEY, EMAIL_FROM).")
        return ResendEmailSender(
            api_key=settings.resend_api_key.get_secret_value(),
            sender=settings.email_from,
            reply_to=settings.email_reply_to,
            api_base=settings.resend_api_base,
        )
    return ConsoleEmailSender()
