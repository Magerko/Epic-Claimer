"""Run report: plain-text log summary, one Telegram message per run, GitHub step summary."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import List

import httpx
from loguru import logger

from models import ClaimResult, ClaimStatus
from utils import redact

TELEGRAM_LIMIT = 4000

STATUS_LABELS = {
    ClaimStatus.CLAIMED: ("🎉", "забрана"),
    ClaimStatus.OWNED: ("✅", "уже в библиотеке"),
    ClaimStatus.SKIPPED: ("⏭️", "пропущена"),
    ClaimStatus.FAILED: ("❌", "не удалось забрать"),
}


@dataclass
class AccountReport:
    email: str  # always masked
    logged_in: bool = False
    login_error: str = ""
    error: str = ""
    results: List[ClaimResult] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        return (
            not self.logged_in
            or bool(self.error)
            or any(r.status == ClaimStatus.FAILED for r in self.results)
        )

    @property
    def claimed(self) -> List[ClaimResult]:
        return [r for r in self.results if r.status == ClaimStatus.CLAIMED]


@dataclass
class RunReport:
    accounts: List[AccountReport] = field(default_factory=list)
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    finished_at: datetime | None = None
    notes: List[str] = field(default_factory=list)  # run-wide warnings, one line each

    @property
    def exit_code(self) -> int:
        return 1 if any(a.failed for a in self.accounts) else 0

    @property
    def should_notify(self) -> bool:
        return any(a.failed or a.claimed for a in self.accounts)


def _result_line(r: ClaimResult) -> str:
    icon, label = STATUS_LABELS.get(r.status, ("•", str(r.status)))
    line = f"{icon} {r.title} — {label}"
    if r.detail and r.status in (ClaimStatus.FAILED, ClaimStatus.SKIPPED):
        line += f" ({r.detail})"
    return line


def format_report_text(report: RunReport) -> str:
    lines = ["Epic-Claimer: итог прогона"]
    lines.extend(f"⚠️ {note}" for note in report.notes)
    for acc in report.accounts:
        lines.append("")
        if not acc.logged_in:
            lines.append(f"👤 {acc.email} — ❌ не вошёл: {acc.login_error or 'причина неизвестна'}")
            continue
        lines.append(f"👤 {acc.email} — вход выполнен")
        if acc.results:
            lines.extend(f"  {_result_line(r)}" for r in acc.results)
        elif not acc.error:
            lines.append("  Новых бесплатных игр нет")
        if acc.error:
            lines.append(f"  ❌ {acc.error}")
    if not report.accounts:
        lines.append("Аккаунты не обработаны")
    return redact("\n".join(lines))


def _md(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def format_report_markdown(report: RunReport) -> str:
    when = (report.finished_at or report.started_at).strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"## Epic-Claimer — итог прогона ({when})", ""]
    for note in report.notes:
        lines.extend([f"⚠️ {_md(note)}", ""])
    for acc in report.accounts:
        if not acc.logged_in:
            lines.append(f"### ❌ {acc.email}: не вошёл")
            lines.append("")
            lines.append(f"Причина: {_md(acc.login_error or 'неизвестна')}")
            lines.append("")
            continue
        lines.append(f"### {'❌' if acc.failed else '✅'} {acc.email}")
        lines.append("")
        if acc.results:
            lines.append("| Игра | Результат | Подробности |")
            lines.append("|---|---|---|")
            for r in acc.results:
                icon, label = STATUS_LABELS.get(r.status, ("•", str(r.status)))
                title = f"[{_md(r.title)}]({r.url})" if r.url else _md(r.title)
                lines.append(f"| {title} | {icon} {label} | {_md(r.detail)} |")
        elif not acc.error:
            lines.append("Новых бесплатных игр нет.")
        if acc.error:
            lines.append("")
            lines.append(f"Ошибка: {_md(acc.error)}")
        lines.append("")
    return redact("\n".join(lines).rstrip() + "\n")


def write_step_summary(report: RunReport, path: str | None = None) -> bool:
    target = path or os.environ.get("GITHUB_STEP_SUMMARY")
    if not target:
        return False
    try:
        with Path(target).open("a", encoding="utf-8") as f:
            f.write(format_report_markdown(report))
        return True
    except OSError as err:
        logger.warning(f"Could not write GITHUB_STEP_SUMMARY: {type(err).__name__}")
        return False


async def send_telegram(text: str, token: str, chat_id: str) -> tuple[bool, str]:
    """Return (ok, reason). The reason never contains the token."""
    text = redact(text)
    if len(text) > TELEGRAM_LIMIT:
        text = text[: TELEGRAM_LIMIT - 1] + "…"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
            )
    except httpx.HTTPError as err:
        # Exception text can include the request URL, so I report only the class.
        return False, f"сеть недоступна ({type(err).__name__})"

    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code == 200 and data.get("ok"):
        return True, ""
    description = redact(str(data.get("description") or "")) or f"HTTP {resp.status_code}"
    hints = {
        401: "неверный TELEGRAM_BOT_TOKEN",
        404: "неверный TELEGRAM_BOT_TOKEN",
        400: "проверьте TELEGRAM_CHAT_ID и что вы написали боту /start",
        403: "бот заблокирован или не добавлен в чат",
    }
    hint = hints.get(resp.status_code)
    return False, f"{description}" + (f" — {hint}" if hint else "")


async def notify(text: str) -> bool:
    from settings import settings

    if not settings.telegram_enabled:
        return False
    ok, reason = await send_telegram(
        text, settings.TELEGRAM_BOT_TOKEN.get_secret_value(), settings.TELEGRAM_CHAT_ID
    )
    if not ok:
        logger.warning(f"Telegram notification failed: {reason}")
    return ok


async def publish_report(report: RunReport) -> None:
    text = format_report_text(report)
    for line in text.splitlines():
        if line.strip():
            logger.info(line)
    if write_step_summary(report):
        logger.debug("Report appended to GITHUB_STEP_SUMMARY")
    if report.should_notify:
        await notify(text)
    else:
        logger.debug("Nothing claimed and nothing broken — Telegram stays quiet")
