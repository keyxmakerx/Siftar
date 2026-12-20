"""Outgoing mail for "Forgot password" links (and a test mail).

Only the web service sends mail, and only to the SMTP host in ``[mail]``. A
message holds a fixed text and, for a reset, the link: no username, no library
content, no counts. Messages are built with ``email.message.EmailMessage``, so
no value can add a header. Logs get the event and the exception's type only.
"""

from __future__ import annotations

import smtplib
import ssl
from email.message import EmailMessage

from ..config import Config
from ..safelog import Event, Level, emit, exc_fields
from ..secrets import SecretMissing, SecretStore

MAIL_SENT = Event("mail.sent")
MAIL_FAILED = Event("mail.failed", Level.WARNING)

RESET_SUBJECT = "Reset your Siftar password"
TEST_SUBJECT = "Siftar test email"


class MailFailed(Exception):
    """The message could not be handed to the SMTP server."""


def reset_body(link: str, minutes: int) -> str:
    return (
        "Someone asked to reset the password for Siftar.\n\n"
        f"To choose a new password, open this link within {minutes} minutes:\n\n"
        f"{link}\n\n"
        "The link works once. Your passkey or authenticator app is still needed\n"
        "when you sign in afterwards.\n\n"
        "If this wasn't you, ignore this email. Nothing has changed.\n"
    )


TEST_BODY = (
    "This is a test email from Siftar.\n\n"
    "If you can read it, Siftar can send you password reset links.\n"
)


def _password(cfg: Config) -> str | None:
    if not cfg.mail.username:
        return None
    return SecretStore(cfg.siftar.secrets_dir).read(cfg.mail.password_file)


def send(cfg: Config, to: str, subject: str, body: str) -> None:
    """Send one plain-text message. Raises MailFailed."""
    m = cfg.mail
    if not m.configured or m.host is None or m.from_address is None:
        raise MailFailed()
    msg = EmailMessage()
    msg["From"] = m.from_address
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    try:
        password = _password(cfg)
        ctx = ssl.create_default_context()
        smtp: smtplib.SMTP
        if m.security == "tls":
            smtp = smtplib.SMTP_SSL(m.host, m.port, timeout=m.timeout_s, context=ctx)
        else:
            smtp = smtplib.SMTP(m.host, m.port, timeout=m.timeout_s)
        with smtp:
            if m.security == "starttls":
                smtp.starttls(context=ctx)
            if m.username and password is not None:
                smtp.login(m.username, password)
            smtp.send_message(msg)
    except (OSError, smtplib.SMTPException, SecretMissing, ValueError) as exc:
        emit(MAIL_FAILED, **exc_fields(exc))
        raise MailFailed() from None
    emit(MAIL_SENT)


def send_reset(cfg: Config, to: str, link: str, minutes: int) -> None:
    """For a background task: send the reset link, never raise."""
    try:
        send(cfg, to, RESET_SUBJECT, reset_body(link, minutes))
    except MailFailed:
        pass
