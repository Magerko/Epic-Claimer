"""What the claimer writes to disk for diagnostics, with and without DEBUG_SNAPSHOTS."""

import asyncio
from pathlib import Path

import pytest
from loguru import logger

from models import ClaimStatus
from services import epic_games_service as svc

SAMPLE = Path(__file__).parent / "fixtures" / "epic_pages" / "unsanitized_sample.html"
SECRETS = (
    "FAKEPURCHASETOKEN123",
    "FAKESESSIONBLOB",
    "FAKESESSION999",
    "FAKEACCOUNTID0000",
    "FAKEEXCHANGE777",
    "PirateCaptain42",
    "pirate.captain@example.com",
    "dataPreload",
)
PAGE_URL = "https://store.epicgames.com/p/game?lang=en-US"
CHECKOUT_URL = "https://store.epicgames.com/checkout?purchaseToken=FAKEPURCHASETOKEN123#/free"


@pytest.fixture
def sample() -> str:
    return SAMPLE.read_text(encoding="utf-8")


@pytest.fixture
def claim_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(svc, "SCREENSHOTS_DIR", tmp_path)
    monkeypatch.delenv(svc.DEBUG_SNAPSHOTS_ENV, raising=False)
    return tmp_path / "claim"


class FakeFrame:
    def __init__(self, url, html, name=""):
        self.url, self.name, self._html = url, name, html

    async def content(self):
        return self._html


class FakePage:
    def __init__(self, html):
        self.main_frame = FakeFrame(PAGE_URL, html)
        self.frames = [
            self.main_frame,
            FakeFrame(CHECKOUT_URL, html),
            FakeFrame(
                "https://newassets.hcaptcha.com/captcha/v1/x/hcaptcha.html#frame=challenge", "x"
            ),
        ]
        self.url = PAGE_URL

    async def screenshot(self, **_):
        return b"\x89PNG fake"

    async def content(self):
        return self.main_frame._html


def agent_for(html, debug=None):
    agent = svc.EpicAgent(FakePage(html), debug_snapshots=debug)
    agent._account_names.add("PirateCaptain42")
    agent._step(f"HTTP 200 GET {CHECKOUT_URL}")
    return agent


def written(folder: Path) -> list[Path]:
    return sorted(folder.glob("*")) if folder.exists() else []


def test_sanitize_removes_scripts_state_values_and_identity(sample):
    clean = svc.sanitize_html(sample, names=["PirateCaptain42"])
    for secret in SECRETS:
        assert secret not in clean, secret
    assert "<script" in clean and "talon.init" not in clean
    assert "pi***@example.com" in clean


def test_sanitize_keeps_what_selectors_need(sample):
    clean = svc.sanitize_html(sample, names=["PirateCaptain42"])
    for kept in (
        "_sidebarBuyButton_i0oc6_33",
        'data-testid="sidebar"',
        ">Get<",
        "Add to library",
        'id="talon_error_container_checkout_free_prod"',
        "locale=en-US",
        'type="hidden" id="purchaseToken"',
    ):
        assert kept in clean, kept


def test_sanitize_masks_registered_secrets(monkeypatch):
    monkeypatch.setattr(svc, "redact", lambda text: text.replace("hunter2pass", "***"))
    assert "hunter2pass" not in svc.sanitize_html("<p>hunter2pass</p>")


@pytest.mark.parametrize(
    "value, expected",
    [("", False), ("0", False), ("false", False), ("1", True), ("true", True), (" YES ", True)],
)
def test_flag_values(monkeypatch, value, expected):
    monkeypatch.setenv(svc.DEBUG_SNAPSHOTS_ENV, value)
    assert svc.debug_snapshots_enabled() is expected


@pytest.mark.parametrize("status", [ClaimStatus.CLAIMED, ClaimStatus.OWNED, ClaimStatus.SKIPPED])
def test_nothing_written_unless_failed(claim_dir, sample, status):
    agent = agent_for(sample)
    assert agent._debug_snapshots is False

    async def flow():
        for tag in ("product", "before-order", "ordered", "success"):
            await agent._dump("game", tag)

    asyncio.run(flow())
    agent._finish_snapshots("game", status)
    assert written(claim_dir) == []
    assert agent._pending == []


def test_failure_writes_sanitized_snapshots(claim_dir, sample):
    agent = agent_for(sample)

    async def flow():
        await agent._dump("game", "before-order")
        await agent._dump("game", "no-result")

    asyncio.run(flow())
    agent._finish_snapshots("game", ClaimStatus.FAILED)

    files = written(claim_dir)
    assert any(f.suffix == ".png" for f in files)
    assert any(f.name.endswith("-frame1.html") for f in files)
    assert not any("frame2" in f.name for f in files)
    assert any(f.name.endswith("-trace.txt") for f in files)
    for f in files:
        if f.suffix == ".png":
            continue
        text = f.read_text(encoding="utf-8")
        for secret in SECRETS:
            assert secret not in text, (f.name, secret)
    traces = [f.read_text(encoding="utf-8") for f in files if f.name.endswith("-trace.txt")]
    assert traces and all("purchaseToken=***" in t for t in traces)


def test_pending_snapshots_are_capped(claim_dir, sample):
    agent = agent_for(sample)

    async def flow():
        for i in range(svc.MAX_PENDING_SNAPSHOTS + 5):
            await agent._dump("game", f"step{i}")

    asyncio.run(flow())
    assert len(agent._pending) == svc.MAX_PENDING_SNAPSHOTS
    assert agent._pending[0].name.startswith("game-step0-")


def test_flag_writes_raw_snapshots_immediately_with_warning(claim_dir, sample, monkeypatch):
    monkeypatch.setenv(svc.DEBUG_SNAPSHOTS_ENV, "true")
    messages = []
    sink = logger.add(lambda m: messages.append(m.record["message"]), level="WARNING")
    try:
        agent = agent_for(sample)
    finally:
        logger.remove(sink)
    assert agent._debug_snapshots is True
    assert any("personal data" in m for m in messages)

    asyncio.run(agent._dump("game", "ordered"))
    files = written(claim_dir)
    page_html = [f for f in files if f.suffix == ".html" and "frame" not in f.name]
    assert len(page_html) == 1
    assert "FAKEPURCHASETOKEN123" in page_html[0].read_text(encoding="utf-8")

    agent._finish_snapshots("game", ClaimStatus.CLAIMED)
    assert written(claim_dir) == files


def test_account_picker_identity_is_masked():
    # The picker after "Get" names the saved account; such snapshots end up in Issues.
    picker = Path(__file__).parent / "fixtures" / "epic_pages" / "login_account_picker.html"
    html = picker.read_text("utf-8")
    assert "Player One" in html and "player@example.com" in html
    clean = svc.sanitize_html(html)
    assert "0123456789abcdef0123456789abcdef" not in clean
    assert "Player One" not in clean
    # Even the usual p***r@ mask gives away the first and last letters of a real address.
    assert "@example.com" not in clean
    assert "data-account-id" in clean and 'role="button"' in clean


def test_name_inside_an_address_does_not_break_the_email_mask():
    text = svc.sanitize_text("signed in as pavel.ivanov1990@example.com (Ivanov)", ["Ivanov"])
    assert "pavel" not in text and "1990" not in text and "Ivanov" not in text
    assert "@example.com" in text


def test_name_that_is_a_whole_address_is_hidden_completely():
    text = svc.sanitize_text("tile: player@example.com", ["player@example.com"])
    assert "player" not in text and "example.com" not in text
