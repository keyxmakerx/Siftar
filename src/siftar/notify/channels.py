"""The three ways to send: email, a JSON webhook and an ntfy-compatible push.

Each channel reads where it sends at send time, from the secrets folder
(webhook and push) or the account (email), so changing a file takes effect
without a restart, and nothing is cached. Addresses, URLs and tokens are
never logged, stored or returned: only a salted fingerprint of them is kept,
to tell whether a passed test was of the same destination.

Every failure becomes a :class:`SendCode`. Logs get the channel, the code and
counts.
"""

from __future__ import annotations

import enum
import hashlib
import hmac
import json
import secrets as _secrets
import sqlite3
from dataclasses import dataclass
from typing import Any

import httpx

from .. import safelog
from ..auth import mail
from ..auth import store as auth_store
from ..config import Config, UrlPolicyError, check_instance_url
from ..db import kv_get, kv_set, tx
from ..safelog import Event, Level
from ..secrets import SecretMissing, SecretStore
from .words import Message, render

NOTIFY_SENT = Event("notify.sent")
NOTIFY_FAILED = Event("notify.failed", Level.WARNING)

SALT_KV = "notify.salt"
USER_AGENT = "Siftar-notify"
SIGNATURE_HEADER = "X-Siftar-Signature"

# For tests: an httpx transport (an HTTP sink) used instead of the network.
TRANSPORT: httpx.BaseTransport | None = None


class Channel(enum.StrEnum):
    EMAIL = "email"
    WEBHOOK = "webhook"
    PUSH = "push"


class SendCode(enum.StrEnum):
    OK = "ok"
    NOT_SET_UP = "not_set_up"
    NO_EMAIL = "no_email"  # the account has no address (Settings > Security)
    SECRET_MISSING = "secret_missing"  # noqa: S105 - a code, not a secret
    URL_POLICY = "url_policy"  # plain http to a public host
    MAIL_FAILED = "mail_failed"
    REDIRECT = "redirect"  # redirects are not followed
    HTTP_4XX = "http_4xx"
    HTTP_5XX = "http_5xx"
    TIMEOUT = "timeout"
    NETWORK = "network"


class SendFailed(Exception):
    def __init__(self, code: SendCode) -> None:
        self.code = code
        super().__init__(code.value)


@dataclass(frozen=True)
class Destination:
    """Where a channel sends. Never logged, stored or shown."""

    channel: Channel
    to: str  # an address or a URL
    secret: str | None = None  # the webhook signing secret or the push token


def available(cfg: Config, channel: Channel) -> bool:
    """Set up in the settings file (it may still fail to read)."""
    n = cfg.notify
    if channel is Channel.EMAIL:
        return cfg.mail.configured
    if channel is Channel.WEBHOOK:
        return n.webhook_url_file is not None
    return n.push_url_file is not None


def _store(cfg: Config) -> SecretStore:
    return SecretStore(cfg.siftar.secrets_dir)


def _url(cfg: Config, name: str) -> str:
    url = _store(cfg).read(name)
    try:
        check_instance_url(url)
    except UrlPolicyError:
        raise SendFailed(SendCode.URL_POLICY) from None
    return url


def destination(conn: sqlite3.Connection, cfg: Config, channel: Channel) -> Destination:
    """Read where ``channel`` sends now. Raises SendFailed."""
    if not available(cfg, channel):
        raise SendFailed(SendCode.NOT_SET_UP)
    n = cfg.notify
    try:
        if channel is Channel.EMAIL:
            to = auth_store.account_email(conn)
            if not to:
                raise SendFailed(SendCode.NO_EMAIL)
            return Destination(channel, to, f"{cfg.mail.host}|{cfg.mail.from_address}")
        if channel is Channel.WEBHOOK:
            assert n.webhook_url_file is not None
            sec = _store(cfg).read(n.webhook_secret_file) if n.webhook_secret_file else None
            return Destination(channel, _url(cfg, n.webhook_url_file), sec)
        assert n.push_url_file is not None
        tok = _store(cfg).read(n.push_token_file) if n.push_token_file else None
        return Destination(channel, _url(cfg, n.push_url_file), tok)
    except SecretMissing:
        raise SendFailed(SendCode.SECRET_MISSING) from None


def _salt(conn: sqlite3.Connection) -> bytes:
    s = kv_get(conn, SALT_KV)
    if s is None:
        with tx(conn):
            s = kv_get(conn, SALT_KV)
            if s is None:
                s = _secrets.token_hex(16)
                kv_set(conn, SALT_KV, s)
    return bytes.fromhex(s)


def fingerprint(conn: sqlite3.Connection, dest: Destination) -> str:
    """A salted hash of the destination, to bind a test to what it tested."""
    raw = "\0".join([dest.channel.value, dest.to, dest.secret or ""]).encode()
    return hmac.new(_salt(conn), raw, hashlib.sha256).hexdigest()[:32]


def payload(msg: Message, text: str, at: str) -> dict[str, Any]:
    """The webhook's JSON body: codes and counts, the shared text, the link."""
    return {
        "source": "siftar",
        "kind": msg.kind,
        "title": msg.title,
        "waiting": [{"code": c.value, "count": n} for c, n in msg.waiting.items()],
        "resolved": [{"code": c.value, "count": n} for c, n in msg.resolved.items()],
        "text": text,
        "link": msg.link,
        "at": at,
    }


def _http(cfg: Config) -> httpx.Client:
    return httpx.Client(
        timeout=httpx.Timeout(cfg.notify.timeout_s),
        follow_redirects=False,
        transport=TRANSPORT,
        headers={"User-Agent": USER_AGENT},
    )


def _post(cfg: Config, url: str, content: bytes, headers: dict[str, str]) -> None:
    try:
        with _http(cfg) as client:
            r = client.post(url, content=content, headers=headers)
    except httpx.TimeoutException:
        raise SendFailed(SendCode.TIMEOUT) from None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        # ValueError: a header that isn't plain ASCII (a token with odd characters).
        raise SendFailed(SendCode.NETWORK) from None
    if 300 <= r.status_code < 400:
        raise SendFailed(SendCode.REDIRECT)
    if r.status_code >= 500:
        raise SendFailed(SendCode.HTTP_5XX)
    if r.status_code >= 400:
        raise SendFailed(SendCode.HTTP_4XX)


def send(cfg: Config, dest: Destination, msg: Message, at: str) -> None:
    """Send one message. Raises SendFailed; logs codes and counts only."""
    n = cfg.notify
    text = render(msg, minutes=n.server_down_minutes, percent=n.disk_percent)
    try:
        if dest.channel is Channel.EMAIL:
            try:
                mail.send(cfg, dest.to, msg.title, text)
            except mail.MailFailed:
                raise SendFailed(SendCode.MAIL_FAILED) from None
        elif dest.channel is Channel.WEBHOOK:
            body = json.dumps(payload(msg, text, at), sort_keys=True).encode()
            headers = {"Content-Type": "application/json"}
            if dest.secret:
                sig = hmac.new(dest.secret.encode(), body, hashlib.sha256).hexdigest()
                headers[SIGNATURE_HEADER] = f"sha256={sig}"
            _post(cfg, dest.to, body, headers)
        else:
            # ntfy's headers. Others that take a plain-text POST ignore them.
            headers = {
                "Content-Type": "text/plain; charset=utf-8",
                "Title": msg.title,
                "Tags": "warning" if msg.waiting else "white_check_mark",
                "Priority": "default",
            }
            if msg.link:
                headers["Click"] = msg.link
            if dest.secret:
                headers["Authorization"] = f"Bearer {dest.secret}"
            _post(cfg, dest.to, text.encode(), headers)
    except SendFailed as exc:
        safelog.emit(
            NOTIFY_FAILED,
            channel=dest.channel,
            code=exc.code,
            waiting=sum(msg.waiting.values()),
        )
        raise
    safelog.emit(
        NOTIFY_SENT,
        channel=dest.channel,
        waiting=sum(msg.waiting.values()),
        resolved=sum(msg.resolved.values()),
    )
