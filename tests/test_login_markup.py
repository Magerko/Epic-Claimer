"""The sign-in step detector on real Epic markup, in a real (headless) Camoufox.

Visibility is computed by the browser's layout and styles, so a fake page cannot stand in for
it. Skipped when no Camoufox build is installed; EPIC_CLAIMER_TEST_BROWSER points at one
kept outside the default cache.
"""

import asyncio
import os
from pathlib import Path

import pytest

from services.epic_authorization_service import first_shown, form_step

PAGES = Path(__file__).parent / "fixtures" / "epic_pages"


def _browser_dir():
    from camoufox import pkgman

    default = pkgman.INSTALL_DIR
    if custom := os.environ.get("EPIC_CLAIMER_TEST_BROWSER"):
        pkgman.INSTALL_DIR = Path(custom)
    try:
        return Path(pkgman.INSTALL_DIR) if Path(pkgman.launch_path()).is_file() else None
    except Exception:
        return None
    finally:
        pkgman.INSTALL_DIR = default


async def _on_page(html: str, probe):
    from camoufox import AsyncCamoufox, pkgman

    default, cwd = pkgman.INSTALL_DIR, os.getcwd()
    pkgman.INSTALL_DIR = _browser_dir()
    os.chdir(pkgman.INSTALL_DIR)
    try:
        async with AsyncCamoufox(headless=True, i_know_what_im_doing=True) as browser:
            page = await browser.new_page()
            await page.set_content(html)
            return await probe(page)
    finally:
        os.chdir(cwd)
        pkgman.INSTALL_DIR = default


needs_browser = pytest.mark.skipif(_browser_dir() is None, reason="Camoufox is not installed")


@needs_browser
def test_email_step_with_hidden_password_is_email():
    html = (PAGES / "login_email_step.html").read_text("utf-8")

    async def probe(page):
        hidden = page.locator("#password")
        return (
            await form_step(page),
            await hidden.is_visible(),
            await first_shown(page, ("#password",)),
            await first_shown(page, ("#continue",)) is not None,
        )

    step, playwright_visible, shown_password, button = asyncio.run(_on_page(html, probe))
    assert step == "email"
    # The trap itself: Playwright calls the parked autofill field visible.
    assert playwright_visible is True
    assert shown_password is None
    assert button is True


@needs_browser
def test_password_step_with_readonly_email_is_password():
    html = (PAGES / "login_password_step.html").read_text("utf-8")

    async def probe(page):
        return (
            await form_step(page),
            await first_shown(page, ("#email",)) is not None,
            await first_shown(page, ("#email",), editable=True),
            await first_shown(page, ("#sign-in",)) is not None,
        )

    step, email_shown, email_editable, button = asyncio.run(_on_page(html, probe))
    assert step == "password"
    assert email_shown is True and email_editable is None
    assert button is True


@needs_browser
def test_incorrect_response_banner_is_read():
    from services.epic_authorization_service import EpicAuthorization
    from settings import EpicAccount

    account = EpicAccount(email="player@example.com", password="pw")

    async def probe(page):
        auth = EpicAuthorization(page, account)
        refused = await auth._form_banner()
        await page.set_content((PAGES / "login_email_step.html").read_text("utf-8"))
        clean = await auth._form_banner()
        return refused, clean

    refused, clean = asyncio.run(
        _on_page((PAGES / "login_incorrect_response.html").read_text("utf-8"), probe)
    )
    assert refused == ("Incorrect response. Please refresh the page.", True)
    assert clean is None


@needs_browser
def test_detector_states_on_simple_forms():
    def form(*fields):
        return "<form>" + "".join(fields) + "<button type=submit>Go</button></form>"

    email = '<input id="email" type="email">'
    email_locked = '<input id="email" type="email" readonly value="x">'
    password = '<input id="password" type="password">'
    cases = {
        form(email): "email",
        form(email_locked, password): "password",
        form(email, password): "password",
        form(email, f'<div style="opacity:0">{password}</div>'): "email",
        form(f'<div style="display:none">{email}</div>'): "loading",
        "<p>Loading…</p>": "loading",
    }

    async def probe(page):
        found = {}
        for html, _ in cases.items():
            await page.set_content(html)
            found[html] = await form_step(page)
        return found

    assert asyncio.run(_on_page("", probe)) == cases
