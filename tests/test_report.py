import asyncio

import httpx
import pytest

import notify
from models import ClaimResult, ClaimStatus
from notify import (
    AccountReport,
    RunReport,
    format_report_markdown,
    format_report_text,
    send_telegram,
    write_step_summary,
)


def result(title, status, detail=""):
    return ClaimResult(
        title=title, url=f"https://store.epicgames.com/p/{title}", status=status, detail=detail
    )


def test_all_owned_is_quiet_and_ok():
    report = RunReport(
        accounts=[
            AccountReport(
                email="ma***@gmail.com", logged_in=True, results=[result("A", ClaimStatus.OWNED)]
            )
        ]
    )
    assert report.exit_code == 0
    assert report.should_notify is False


def test_claimed_notifies_with_exit_zero():
    report = RunReport(
        accounts=[
            AccountReport(
                email="ma***@gmail.com",
                logged_in=True,
                results=[
                    result("A", ClaimStatus.CLAIMED),
                    result("B", ClaimStatus.SKIPPED, "bundle"),
                ],
            )
        ]
    )
    assert report.exit_code == 0
    assert report.should_notify is True
    text = format_report_text(report)
    assert "🎉 A — забрана" in text
    assert "⏭️ B — пропущена (bundle)" in text


@pytest.mark.parametrize(
    "account",
    [
        AccountReport(
            email="x***@y.z", logged_in=False, login_error="неверный email или пароль Epic"
        ),
        AccountReport(
            email="x***@y.z", logged_in=True, results=[result("A", ClaimStatus.FAILED, "no button")]
        ),
        AccountReport(email="x***@y.z", logged_in=True, error="превышено время обработки аккаунта"),
    ],
)
def test_failures_give_exit_one_and_notify(account):
    report = RunReport(accounts=[account])
    assert report.exit_code == 1
    assert report.should_notify is True


def test_mixed_accounts_text_and_markdown():
    report = RunReport(
        accounts=[
            AccountReport(email="aa***@x.com", logged_in=True, results=[]),
            AccountReport(email="bb***@x.com", logged_in=False, login_error="капча не решена"),
        ]
    )
    text = format_report_text(report)
    assert "aa***@x.com — вход выполнен" in text
    assert "Новых бесплатных игр нет" in text
    assert "bb***@x.com — ❌ не вошёл: капча не решена" in text

    md = format_report_markdown(report)
    assert md.startswith("## Epic-Claimer")
    assert "### ❌ bb***@x.com: не вошёл" in md


def test_markdown_escapes_pipes():
    report = RunReport(
        accounts=[
            AccountReport(
                email="a***@x.com",
                logged_in=True,
                results=[result("Game | Deluxe", ClaimStatus.FAILED, "a|b")],
            )
        ]
    )
    md = format_report_markdown(report)
    assert "Game \\| Deluxe" in md and "a\\|b" in md


def test_step_summary_appends(tmp_path, monkeypatch):
    target = tmp_path / "summary.md"
    target.write_text("previous\n", "utf-8")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(target))
    report = RunReport(accounts=[AccountReport(email="a***@x.com", logged_in=True)])
    assert write_step_summary(report) is True
    content = target.read_text("utf-8")
    assert content.startswith("previous\n## Epic-Claimer")

    monkeypatch.delenv("GITHUB_STEP_SUMMARY")
    assert write_step_summary(report) is False


TOKEN = "123456789:AAFakeTokenForTestsOnly_abcdefghijklmnop"


def patch_transport(monkeypatch, handler):
    real = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(notify.httpx, "AsyncClient", factory)


def test_telegram_success(monkeypatch):
    seen = {}

    def handler(request):
        seen["json"] = request.read().decode()
        return httpx.Response(200, json={"ok": True, "result": {}})

    patch_transport(monkeypatch, handler)
    ok, reason = asyncio.run(send_telegram("hello", TOKEN, "42"))
    assert ok and reason == ""
    assert '"chat_id":"42"' in seen["json"].replace(" ", "")


def test_telegram_bad_chat_reports_reason_without_token(monkeypatch):
    patch_transport(
        monkeypatch,
        lambda r: httpx.Response(
            400, json={"ok": False, "description": "Bad Request: chat not found"}
        ),
    )
    ok, reason = asyncio.run(send_telegram("hello", TOKEN, "42"))
    assert not ok
    assert "chat not found" in reason and "TELEGRAM_CHAT_ID" in reason
    assert TOKEN not in reason


def test_telegram_network_error_hides_url(monkeypatch):
    def handler(request):
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    patch_transport(monkeypatch, handler)
    ok, reason = asyncio.run(send_telegram("hello", TOKEN, "42"))
    assert not ok
    assert "ConnectError" in reason and TOKEN not in reason and "AAFake" not in reason


def test_telegram_long_text_is_trimmed(monkeypatch):
    seen = {}

    def handler(request):
        seen["len"] = len(request.read().decode())
        return httpx.Response(200, json={"ok": True})

    patch_transport(monkeypatch, handler)
    ok, _ = asyncio.run(send_telegram("x" * 10000, TOKEN, "42"))
    assert ok and seen["len"] < 4200
