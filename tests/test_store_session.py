"""Sign-in state and the claim step in a real headless Camoufox, against a fake Epic built from
saved pages: every request is answered from tests/fixtures/epic_pages, none reaches the
network. Skipped when no Camoufox build is installed (see test_login_markup).

The fake reproduces what a week-old profile showed on 2026-12-18: the old free-games page
says "signed in" while the store app that runs product pages and the checkout is a guest.
"""

import asyncio
import json
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from models import ClaimStatus, PromotionGame
from notify import AccountReport, RunReport
from services import epic_games_service as svc
from services.epic_authorization_service import EpicAuthorization
from settings import EpicAccount
from test_login_markup import _browser_dir, needs_browser

PAGES = Path(__file__).parent / "fixtures" / "epic_pages"
PRODUCT = "https://store.epicgames.com/en-US/p/some-game"
SIGN_IN = (
    "https://www.epicgames.com/id/login?lang=en-US&redirectUrl=https%3A%2F%2Fstore.epicgames.com"
)
PICKER = "https://www.epicgames.com/id/login/switch-account?lang=en-US"
GAME = PromotionGame(title="Some Game", url=PRODUCT)

# Records every click a page receives, so a test can tell whether the claimer touched it.
# A beacon outlives the navigation a submit button starts; a fetch would be cut off by it.
CLICK_SPY = """<script>
document.addEventListener('click', e => {
  const b = e.target.closest('button, [role=button]');
  navigator.sendBeacon('/__click?what=' + encodeURIComponent(b ? (b.id || b.textContent.trim()) : e.target.tagName));
}, true);
</script>"""
# Picking the saved account signs the store in and returns to it, as Epic's SSO does.
PICK_ACCOUNT = """<script>
const tile = document.querySelector('[data-account-id]');
tile.addEventListener('click', () => fetch('/__pick').then(() => {
  location.href = 'https://store.epicgames.com/en-US/free-games';
}));
</script>"""
TURNSTILE_BOX = """<script>
const host = document.querySelector("input[name='cf-turnstile-response']").parentElement;
host.style.cssText = 'display:block;width:300px;height:65px';
host.addEventListener('click', () => fetch('/__cf_pass').then(() => location.reload()));
</script>"""


def fixture(name: str) -> str:
    return (PAGES / name).read_text("utf-8")


def with_script(html: str, script: str) -> str:
    return html.replace("</body>", script + "</body>", 1)


def document(body: str) -> str:
    return f"<!DOCTYPE html><html><head><meta charset='utf-8'></head><body>{body}</body></html>"


def header(signed_in: bool) -> str:
    return fixture("store_header_signed_in.html" if signed_in else "store_header_guest.html")


class FakeEpic:
    def __init__(self, *, signed_in, owned=False, get_opens=SIGN_IN, cloudflare=False):
        self.signed_in = signed_in  # the store app of the product pages and the checkout
        self.owned = owned
        self.get_opens = get_opens
        self.cloudflare = cloudflare
        self.turnstile_box = False
        self.clicks: list[str] = []
        self.picks = 0

    def product(self) -> str:
        # A guest sees "Get" even for a game in the library (server, 2026-12-11..18).
        owned = self.owned and self.signed_in
        sidebar = fixture("product_sidebar_owned.html" if owned else "product_sidebar_get.html")
        script = (
            "<script>const b = document.querySelector(\"button[class*='_sidebarBuyButton_']\");"
            f"if (b) b.addEventListener('click', () => {{ location.href = {json.dumps(self.get_opens)}; }});"
            "</script>"
        )
        return document(header(self.signed_in) + sidebar + script)

    async def handle(self, route):
        parts = urlsplit(route.request.url)
        host, path = parts.hostname, parts.path

        async def page(html, status=200):
            await route.fulfill(status=status, content_type="text/html; charset=utf-8", body=html)

        if path == "/__click":
            self.clicks.append(parse_qs(parts.query).get("what", ["?"])[0])
            return await route.fulfill(status=204)
        if path == "/__pick":
            self.picks += 1
            self.signed_in = True
            return await route.fulfill(status=204)
        if path == "/__cf_pass":
            self.cloudflare = False
            return await route.fulfill(status=204)
        if host == "store.epicgames.com":
            if path.endswith("/free-games"):
                # The old store app renews its own token for a year and always says signed in.
                return await page(document(header(True)))
            if "/p/" in path:
                if self.cloudflare:
                    html = fixture("cloudflare_challenge.html")
                    if self.turnstile_box:
                        html = with_script(html, TURNSTILE_BOX)
                    return await page(html, status=403)
                return await page(self.product())
            if path.endswith("/login"):
                return await page(
                    document(f"<script>location.href = {json.dumps(PICKER)};</script>")
                )
            if path in ("/", "/en-US/", "/en-US"):
                return await page(document(header(self.signed_in)))
        if host == "www.epicgames.com" and path.startswith("/id/login/switch-account"):
            return await page(
                with_script(fixture("login_account_picker.html"), CLICK_SPY + PICK_ACCOUNT)
            )
        if host == "www.epicgames.com" and path.startswith("/id/login"):
            return await page(with_script(fixture("login_email_step.html"), CLICK_SPY))
        await route.abort()


def in_browser(epic: FakeEpic, scenario):
    async def main():
        from camoufox import AsyncCamoufox, pkgman

        default, cwd = pkgman.INSTALL_DIR, os.getcwd()
        pkgman.INSTALL_DIR = _browser_dir()
        os.chdir(pkgman.INSTALL_DIR)
        try:
            async with AsyncCamoufox(headless=True, i_know_what_im_doing=True) as browser:
                context = await browser.new_context()
                await context.route("**/*", epic.handle)
                return await scenario(await context.new_page())
        finally:
            os.chdir(cwd)
            pkgman.INSTALL_DIR = default

    return asyncio.run(main())


@pytest.fixture(autouse=True)
def quick_store(monkeypatch, tmp_path):
    class FakeSolver:
        def __init__(self, page, agent_config):
            page.on("response", self._task_handler)

        async def _task_handler(self, response):
            pass

    async def promotions():
        return [GAME]

    monkeypatch.setattr(svc, "get_promotions", promotions)
    monkeypatch.setattr(svc, "AgentV", FakeSolver)
    monkeypatch.setattr(svc, "SCREENSHOTS_DIR", tmp_path)
    monkeypatch.setattr(svc, "AGE_GATE_SETTLE_MS", 0)
    monkeypatch.setattr(svc, "CHECKOUT_READY_TIMEOUT", 5.0)
    monkeypatch.setattr(svc, "CTA_TIMEOUT", 3.0)
    monkeypatch.setattr(svc, "VERIFY_RETRY_DELAY", 0.0)
    monkeypatch.setattr(svc, "CLOUDFLARE_WAIT", 1.0, raising=False)


def claim(epic: FakeEpic, relogin_says=None, on_relogin=None):
    """Results of a claim run plus how many times it asked for a new sign-in."""
    calls = []

    async def relogin():
        calls.append(1)
        if on_relogin:
            on_relogin()
        return relogin_says

    async def scenario(page):
        agent = svc.EpicAgent(page)
        # Set after construction so the same test runs unchanged against older code.
        agent._relogin = relogin
        return await agent.collect_epic_games()

    return in_browser(epic, scenario), len(calls)


def signed_back_in(epic: FakeEpic):
    def apply():
        epic.signed_in = True

    return apply


def report_for(results) -> RunReport:
    return RunReport(
        accounts=[AccountReport(email="p***r@example.com", logged_in=True, results=results)]
    )


@needs_browser
def test_session_check_trusts_the_store_app_not_the_free_games_page():
    epic = FakeEpic(signed_in=False)
    auth_account = EpicAccount(email="player@example.com", password="pw-123456")

    async def scenario(page):
        return await EpicAuthorization(page, auth_account).is_logged_in()

    assert in_browser(epic, scenario) is False


@needs_browser
def test_guest_store_is_signed_in_through_the_saved_account():
    epic = FakeEpic(signed_in=False)
    auth_account = EpicAccount(email="player@example.com", password="pw-123456")

    async def scenario(page):
        return await EpicAuthorization(page, auth_account).invoke()

    assert in_browser(epic, scenario) is True
    assert epic.picks == 1
    assert epic.signed_in


@needs_browser
def test_guest_product_page_signs_in_again_and_retries_the_game():
    # The server case: a game already in the library shows "Get" to the guest.
    epic = FakeEpic(signed_in=False, owned=True)
    (result,), relogins = claim(epic, on_relogin=signed_back_in(epic))
    assert relogins == 1
    assert epic.clicks == []
    assert result.status is ClaimStatus.OWNED
    # "Already in the library" is no failure: exit code 0 and no notification.
    report = report_for([result])
    assert report.exit_code == 0 and not report.should_notify


@needs_browser
@pytest.mark.parametrize("opens", [SIGN_IN, PICKER], ids=["sign-in-form", "account-picker"])
def test_sign_in_page_after_get_is_never_clicked(opens):
    # The header still says signed in, but "Get" lands on Epic's sign-in pages.
    epic = FakeEpic(signed_in=True, owned=False, get_opens=opens)

    def relogin_done():
        epic.owned = True

    (result,), relogins = claim(epic, on_relogin=relogin_done)
    assert epic.clicks == []
    assert relogins == 1
    assert result.status is ClaimStatus.OWNED


@needs_browser
def test_guest_again_after_new_sign_in_is_reported_honestly():
    epic = FakeEpic(signed_in=False, owned=True)
    (result,), relogins = claim(epic)
    assert relogins == 1
    assert epic.clicks == []
    assert result.status is ClaimStatus.FAILED
    assert "вход не удержался" in result.detail.lower()


@needs_browser
def test_failed_new_sign_in_names_its_reason():
    epic = FakeEpic(signed_in=False, owned=True)
    (result,), relogins = claim(epic, relogin_says="капча не решена")
    assert relogins == 1
    assert epic.clicks == []
    assert result.status is ClaimStatus.FAILED
    assert "капча не решена" in result.detail


@needs_browser
def test_owned_game_with_a_live_session_is_not_a_failure():
    epic = FakeEpic(signed_in=True, owned=True)
    (result,), relogins = claim(epic)
    assert relogins == 0
    assert result.status is ClaimStatus.OWNED
    report = report_for([result])
    assert report.exit_code == 0 and not report.should_notify


@needs_browser
def test_cloudflare_check_is_named_and_retried():
    epic = FakeEpic(signed_in=True, cloudflare=True)
    (result,), relogins = claim(epic)
    assert result.status is ClaimStatus.FAILED
    assert "cloudflare" in result.detail.lower()
    assert "повтор" in result.detail.lower()
    assert relogins == 0


@needs_browser
def test_cloudflare_check_passed_with_one_click():
    epic = FakeEpic(signed_in=True, owned=True, cloudflare=True)
    epic.turnstile_box = True
    (result,), _ = claim(epic)
    assert not epic.cloudflare
    assert result.status is ClaimStatus.OWNED
