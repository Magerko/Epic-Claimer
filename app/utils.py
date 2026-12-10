"""Logging setup, masking of personal data and scrubbing of secrets from any text."""

from __future__ import annotations

import html
import json
import logging
import os
import re
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Iterable
from urllib.parse import quote, quote_plus
from zoneinfo import ZoneInfo

from loguru import logger

_secrets: dict[str, str] = {}
_patterns: list[tuple[re.Pattern, str]] = []
_secrets_lock = threading.Lock()

# Greedy up to the last "@" before the path: a password may contain "@" itself,
# and the user part may be empty (http://:password@host).
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)[^\s/?#]*@")
_TELEGRAM_TOKEN = re.compile(r"(?<!\d)\d{6,12}:[A-Za-z0-9_-]{30,}")
_GOOGLE_KEY = re.compile(r"\b(?:AIza[0-9A-Za-z_\-]{30,}|AQ\.[0-9A-Za-z_\-.]{20,})")


LAUNCHER_ENV = "EPIC_CLAIMER_LAUNCHER"
_DIRECT_COMMANDS = {
    "check": "uv run app/deploy.py --check",
    "login": "uv run app/deploy.py --login",
}


def launcher_command() -> str | None:
    """How the user started us when it was the launcher ("start.bat", "bash start.sh")."""
    return os.environ.get(LAUNCHER_ENV, "").strip() or None


def command_hint(action: str) -> str | None:
    """The command to suggest for check / login / setup, in the form the user can type."""
    if launcher := launcher_command():
        return f"{launcher} {action}"
    return _DIRECT_COMMANDS.get(action)


def mask_email(email: str | None) -> str:
    """ma***@gmail.com — enough to tell accounts apart in logs."""
    if not email:
        return ""
    email = email.strip()
    if "@" not in email:
        return email[:2] + "***"
    local, _, domain = email.rpartition("@")
    return f"{local[:2]}***@{domain}"


MIN_SECRET_LENGTH = 3


def _secret_forms(value: str) -> set[str]:
    # A password reaches logs not only as typed: page dumps and API errors carry it
    # JSON-, HTML- or URL-escaped.
    forms = {
        value,
        json.dumps(value)[1:-1],
        json.dumps(value, ensure_ascii=False)[1:-1],
        html.escape(value, quote=True),
        html.escape(value, quote=False),
        quote(value, safe=""),
        quote_plus(value, safe=""),
    }
    return {f for f in forms if f}


def register_secret(value: str | None, replacement: str = "***") -> None:
    """Remember a value that must never appear in logs, notifications or reports."""
    if not value or len(value) < MIN_SECRET_LENGTH:
        return
    with _secrets_lock:
        for form in _secret_forms(value):
            _secrets[form] = replacement
        _patterns.clear()


def _secret_patterns() -> list[tuple[re.Pattern, str]]:
    with _secrets_lock:
        if not _patterns and _secrets:
            for secret, replacement in sorted(
                _secrets.items(), key=lambda kv: len(kv[0]), reverse=True
            ):
                # Mail providers ignore case in addresses, so the log may spell one
                # differently from the settings.
                flags = re.I if "@" in secret or "%40" in secret else 0
                _patterns.append((re.compile(re.escape(secret), flags), replacement))
        return list(_patterns)


def redact(text) -> str:
    if text is None:
        return ""
    text = str(text)
    if not text:
        return text
    text = _URL_USERINFO.sub(r"\1***:***@", text)
    text = _TELEGRAM_TOKEN.sub("***", text)
    text = _GOOGLE_KEY.sub("***", text)
    for pattern, replacement in _secret_patterns():
        text = pattern.sub(lambda _m, r=replacement: r, text)
    return text


_BROWSER_LOGS = re.compile(r"\n\s*(?:Browser logs:|Call log:)[\s\S]*")


def strip_browser_logs(text: str) -> str:
    """Playwright appends the whole browser stderr (paths, profile, pids) or a call log to
    its errors; I keep the error itself."""
    return _BROWSER_LOGS.sub(" [browser log omitted]", text)


def short_error(err: BaseException, limit: int = 300) -> str:
    text = redact(strip_browser_logs(f"{type(err).__name__}: {err}".strip()))
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _scrub_record(record) -> None:
    message = record["message"]
    exc = record["exception"]
    if exc is not None and exc.type is not None:
        # I render the traceback myself so the exception text goes through redact() too.
        tb = "".join(traceback.format_exception(exc.type, exc.value, exc.traceback))
        message = f"{message}\n{tb.rstrip()}"
        record["exception"] = None
    if record["level"].no >= logging.WARNING:
        message = strip_browser_logs(message)
    record["message"] = redact(message)


def init_log(*, level: str | None = None, tz: str | None = None, **sink_channel):
    # Make stdout tolerant of unicode (emojis, ×, non-ASCII) on legacy Windows
    # consoles, where the default cp1251/cp1252 codec would crash the log handler.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (AttributeError, ValueError):
            pass

    try:
        log_tz = ZoneInfo(tz or os.getenv("SCHEDULE_TIMEZONE", "UTC"))
    except Exception:
        log_tz = ZoneInfo("UTC")

    def patch(record):
        record["time"] = record["time"].astimezone(log_tz)
        _scrub_record(record)

    log_level = (level or os.getenv("LOG_LEVEL", "DEBUG")).upper()

    persistent_format = (
        "<g>{time:YYYY-MM-DD HH:mm:ss}</g> | "
        "<lvl>{level}</lvl>    | "
        "<c><u>{name}</u></c>:{function}:{line} | "
        "{message} - "
        "{extra}"
    )
    stdout_format = (
        "<g>{time:YYYY-MM-DD HH:mm:ss}</g> | "
        "<lvl>{level:<8}</lvl>    | "
        "<c>{name}</c>:<c>{function}</c>:<c>{line}</c> | "
        "<n>{message}</n>"
    )

    logger.remove()
    logger.configure(patcher=patch)
    logger.add(
        sink=sys.stdout,
        colorize=None,
        level=log_level,
        format=stdout_format,
        diagnose=False,
        backtrace=False,
    )
    common = dict(encoding="utf8", diagnose=False, backtrace=False, enqueue=False)
    if sink_channel.get("error"):
        logger.add(
            sink=sink_channel["error"],
            level="ERROR",
            rotation="5 MB",
            retention="14 days",
            **common,
        )
    if sink_channel.get("runtime"):
        logger.add(
            sink=sink_channel["runtime"],
            level="TRACE",
            rotation="5 MB",
            retention="14 days",
            **common,
        )
    if sink_channel.get("serialize"):
        logger.add(
            sink=sink_channel["serialize"],
            level="DEBUG",
            format=persistent_format,
            serialize=True,
            rotation="10 MB",
            retention="14 days",
            **common,
        )

    # httpx logs full request URLs at INFO, and the Telegram URL carries the bot token.
    for name in ("httpx", "httpcore", "google_genai", "urllib3"):
        logging.getLogger(name).setLevel(logging.WARNING)
    return logger


def prune_old_files(dirs: Iterable[Path], days: int = 14, now: float | None = None) -> int:
    """Delete files older than `days` under each dir, then drop the empty folders left behind."""
    cutoff = (now or time.time()) - days * 86400
    removed = 0
    for root in dirs:
        root = Path(root)
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
                elif path.is_dir() and not any(path.iterdir()):
                    path.rmdir()
            except OSError:
                continue
    return removed
