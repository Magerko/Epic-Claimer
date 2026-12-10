"""Second-factor codes for Epic sign-in: TOTP from a shared secret or a code from an e-mail."""

from __future__ import annotations

import asyncio
import base64
import binascii
import email
import html
import imaplib
import re
import socket
import ssl
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime

import pyotp
from loguru import logger

from settings import MailConfig, normalize_totp_secret

TOTP_PERIOD = 30
TOTP_MIN_REMAINING = 3

MAIL_POLL_INTERVAL = 5
MAIL_WAIT_TIMEOUT = 120
IMAP_TIMEOUT = 20
# Mail server clock vs. my clock: accept letters dated slightly before the form was sent.
MAIL_CLOCK_SKEW = timedelta(seconds=30)

SENDER_DOMAIN = "epicgames.com"


class MfaError(Exception):
    """A second-factor problem with a user-facing Russian message."""


# ---------------------------------------------------------------- TOTP


def is_valid_totp_secret(secret: str | None) -> bool:
    if not secret:
        return False
    s = normalize_totp_secret(secret)
    if len(s) < 16:
        return False
    try:
        base64.b32decode(s + "=" * (-len(s) % 8), casefold=True)
    except (binascii.Error, ValueError):
        return False
    return True


def totp_code(secret: str, at: float | None = None) -> str:
    return pyotp.TOTP(normalize_totp_secret(secret), interval=TOTP_PERIOD).at(
        int(at if at is not None else time.time())
    )


def totp_seconds_left(at: float | None = None) -> float:
    now = at if at is not None else time.time()
    return TOTP_PERIOD - (now % TOTP_PERIOD)


async def fresh_totp_code(secret: str) -> str:
    """A code with enough validity left to be typed and submitted."""
    left = totp_seconds_left()
    if left < TOTP_MIN_REMAINING:
        logger.debug(f"TOTP window ends in {left:.1f}s, waiting for the next one")
        await asyncio.sleep(left + 0.5)
    return totp_code(secret)


# ---------------------------------------------------------------- e-mail parsing

_CODE_RE = re.compile(r"(?<![\w#/.\-+])(\d{6})(?![\w%])")
_SPLIT_CODE_RE = re.compile(r"(?<![\w#/.\-+])(\d{3})[ \-](\d{3})(?![\w%]|[ \-]\d)")
_KEYWORDS = re.compile(
    r"(?i)code|код|código|codice|kod|コード|코드|验证码|代码|驗證碼|verif|security|sicherheit|"
    r"безопас|подтвержд|two[- ]factor|2fa|sign[- ]?in|вход"
)
_TAGS_DROP = re.compile(r"(?is)<!--.*?-->|<(style|script|head|title)\b.*?</\1\s*>")
_TAG = re.compile(r"(?s)<[^>]+>")
_BLOCK_TAG = re.compile(r"(?i)<\s*(br|/p|/div|/td|/tr|/h\d|/li|/table)\b[^>]*>")


def html_to_text(raw: str) -> str:
    text = _TAGS_DROP.sub(" ", raw)
    text = _BLOCK_TAG.sub("\n", text)
    text = _TAG.sub(" ", text)
    text = html.unescape(text).replace(" ", " ")
    return re.sub(r"[ \t\r\f\v]+", " ", text)


def _looks_like_html(text: str) -> bool:
    return bool(re.search(r"(?i)<\s*(html|body|div|table|p|br|span|td)\b", text))


def extract_code(subject: str | None, body: str | None) -> str | None:
    """Pull a standalone six-digit code out of an Epic security e-mail.

    The subject wins when it carries a code. In the body I prefer a number near a word like
    "code"/"код", then a number set apart on its own line, then the only number present.
    """
    subject = html.unescape(subject or "").replace(" ", " ")
    if m := _CODE_RE.search(subject):
        return m.group(1)

    body = body or ""
    text = html_to_text(body) if _looks_like_html(body) else html.unescape(body)
    text = text.replace(" ", " ")

    candidates: list[tuple[int, int, str]] = []

    def consider(m: re.Match, code: str) -> None:
        line_start = text.rfind("\n", 0, m.start()) + 1
        line_end = text.find("\n", m.end())
        line = text[line_start : line_end if line_end != -1 else len(text)].strip()
        window = text[max(0, m.start() - 120) : m.end() + 40]
        score = 0
        if line == m.group(0):
            score += 3
        if _KEYWORDS.search(window):
            score += 2
        candidates.append((score, -m.start(), code))

    for m in _CODE_RE.finditer(text):
        consider(m, m.group(1))
    for m in _SPLIT_CODE_RE.finditer(text):
        # "739 012" is a code only when something marks it as one; otherwise it is noise.
        if _KEYWORDS.search(text[max(0, m.start() - 120) : m.end() + 40]):
            consider(m, m.group(1) + m.group(2))

    if not candidates:
        return None

    candidates.sort(reverse=True)
    best_score, _, best = candidates[0]
    if best_score > 0 or len({c for _, _, c in candidates}) == 1:
        return best
    return None


def _decode(value: str | None) -> str:
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def message_text(msg: Message) -> str:
    """Concatenate the text/plain and text/html parts of a message."""
    parts: list[str] = []
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_maintype() != "text":
            continue
        if part.get("Content-Disposition", "").lower().startswith("attachment"):
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        charset = part.get_content_charset() or "utf-8"
        try:
            parts.append(payload.decode(charset, errors="replace"))
        except LookupError:
            parts.append(payload.decode("utf-8", errors="replace"))
    return "\n".join(parts)


def is_epic_sender(from_header: str | None) -> bool:
    addr = parseaddr(_decode(from_header or ""))[1].lower()
    domain = addr.rpartition("@")[2]
    return domain == SENDER_DOMAIN or domain.endswith("." + SENDER_DOMAIN)


_AUTH_RESULT = re.compile(r"\b(dkim)=(\w+)(.*?)(?=\s(?:dkim|spf|dmarc|arc|bimi|auth)=|;|$)", re.S)


def _is_epic_domain(domain: str) -> bool:
    domain = domain.lower().strip().lstrip("@").rstrip(".")
    return domain == SENDER_DOMAIN or domain.endswith("." + SENDER_DOMAIN)


def passes_dkim(msg: Message) -> bool:
    """False when the receiving server says no valid epicgames.com DKIM signature was found.

    Only the topmost Authentication-Results counts: that one is added by the mailbox's own
    server, the ones below could come from the sender. No header at all (not every provider
    adds one) keeps the old From-only behaviour.
    """
    results = msg.get_all("Authentication-Results")
    if not results:
        return True
    text = " ".join(str(results[0]).split())
    for m in _AUTH_RESULT.finditer(text):
        if m.group(2).lower() != "pass":
            continue
        signer = re.search(r"header\.[id]=@?([\w.-]+)", m.group(3))
        if signer and _is_epic_domain(signer.group(1)):
            return True
    return False


def code_from_message(msg: Message) -> str | None:
    return extract_code(_decode(msg.get("Subject")), message_text(msg))


# ---------------------------------------------------------------- IMAP


@dataclass
class MailCode:
    code: str
    received_at: datetime


def imap_ssl_context() -> ssl.SSLContext:
    # Without an explicit context imaplib uses ssl._create_stdlib_context, which skips
    # certificate and host checks: a spoofed Wi-Fi could then read the app password.
    return ssl.create_default_context()


def _imap_connect(cfg: MailConfig) -> imaplib.IMAP4_SSL:
    conn = imaplib.IMAP4_SSL(
        cfg.host, cfg.port, ssl_context=imap_ssl_context(), timeout=IMAP_TIMEOUT
    )
    try:
        conn.login(cfg.user, cfg.password)
    except imaplib.IMAP4.error:
        try:
            conn.logout()
        except Exception:
            pass
        raise MfaError(
            f"почта {cfg.masked_user}: вход по IMAP отклонён — проверьте MAIL_USER и "
            "MAIL_APP_PASSWORD (для Gmail нужен пароль приложения, а не обычный пароль) "
            "и что IMAP включён"
        ) from None
    return conn


def _imap_error(cfg: MailConfig, err: Exception) -> MfaError:
    if isinstance(err, MfaError):
        return err
    if isinstance(err, (socket.timeout, TimeoutError)):
        return MfaError(f"почтовый сервер {cfg.host} не ответил вовремя")
    if isinstance(err, ssl.SSLCertVerificationError):
        return MfaError(
            f"сертификат почтового сервера {cfg.host} не прошёл проверку — "
            "соединение прервано (подмена сети или неверный MAIL_IMAP_HOST)"
        )
    if isinstance(err, (socket.gaierror, ConnectionError, OSError)):
        return MfaError(f"нет соединения с почтовым сервером {cfg.host}:{cfg.port}")
    return MfaError(f"ошибка IMAP ({type(err).__name__})")


def check_mailbox(cfg: MailConfig) -> None:
    """Log in and open INBOX read-only; raise MfaError with the reason otherwise."""
    try:
        conn = _imap_connect(cfg)
        try:
            status, _ = conn.select("INBOX", readonly=True)
            if status != "OK":
                raise MfaError(f"почта {cfg.masked_user}: не удалось открыть «Входящие»")
        finally:
            try:
                conn.logout()
            except Exception:
                pass
    except Exception as err:
        raise _imap_error(cfg, err) from None


def _internal_date(meta: bytes) -> datetime | None:
    m = re.search(rb'INTERNALDATE "([^"]+)"', meta)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1).decode(), "%d-%b-%Y %H:%M:%S %z")
    except ValueError:
        return None


def fetch_latest_code(cfg: MailConfig, since: datetime, exclude: set[str] | None = None):
    """The code from the newest Epic letter received after `since`, or None. Read-only."""
    exclude = exclude or set()
    threshold = since - MAIL_CLOCK_SKEW
    try:
        conn = _imap_connect(cfg)
        try:
            status, _ = conn.select("INBOX", readonly=True)
            if status != "OK":
                raise MfaError(f"почта {cfg.masked_user}: не удалось открыть «Входящие»")
            day = (threshold - timedelta(days=1)).strftime("%d-%b-%Y")
            status, data = conn.search(None, "FROM", f'"{SENDER_DOMAIN}"', "SINCE", day)
            if status != "OK" or not data or not data[0]:
                return None
            ids = data[0].split()[-15:]

            found: list[MailCode] = []
            for msg_id in reversed(ids):
                status, payload = conn.fetch(msg_id, "(INTERNALDATE BODY.PEEK[])")
                if status != "OK" or not payload:
                    continue
                meta, raw = None, None
                for item in payload:
                    if isinstance(item, tuple) and len(item) == 2:
                        meta, raw = item
                        break
                if raw is None:
                    continue
                msg = email.message_from_bytes(raw)
                if not is_epic_sender(msg.get("From")):
                    continue
                if not passes_dkim(msg):
                    logger.warning("Skipped a letter that claims to be from Epic but fails DKIM")
                    continue
                received = _internal_date(meta or b"")
                if received is None:
                    try:
                        received = parsedate_to_datetime(msg.get("Date"))
                    except (TypeError, ValueError):
                        continue
                if received.tzinfo is None:
                    received = received.replace(tzinfo=timezone.utc)
                if received < threshold:
                    continue
                code = code_from_message(msg)
                if code and code not in exclude:
                    found.append(MailCode(code=code, received_at=received))
            if not found:
                return None
            return max(found, key=lambda c: c.received_at)
        finally:
            try:
                conn.logout()
            except Exception:
                pass
    except Exception as err:
        raise _imap_error(cfg, err) from None


async def wait_for_mail_code(
    cfg: MailConfig,
    since: datetime,
    *,
    timeout: float = MAIL_WAIT_TIMEOUT,
    interval: float = MAIL_POLL_INTERVAL,
    exclude: set[str] | None = None,
) -> str:
    deadline = time.monotonic() + timeout
    attempt = 0
    while True:
        attempt += 1
        try:
            found = await asyncio.wait_for(
                asyncio.to_thread(fetch_latest_code, cfg, since, exclude), IMAP_TIMEOUT * 3
            )
        except asyncio.TimeoutError:
            found = None
            logger.warning("IMAP poll timed out")
        if found:
            logger.debug(f"Got an e-mail code after {attempt} poll(s)")
            return found.code
        if time.monotonic() + interval > deadline:
            raise MfaError(
                f"письмо с кодом от Epic не пришло в {cfg.masked_user} за {int(timeout)} с "
                "(проверьте папку «Спам» и что код приходит именно на этот ящик)"
            )
        await asyncio.sleep(interval)
