"""Epic Games sign-in: reuse a cached session when present, otherwise log in, solve the
hCaptcha challenge and pass the second factor (TOTP or a code from e-mail)."""

from __future__ import annotations

import asyncio
import re
import time
from contextlib import suppress
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

from loguru import logger
from playwright.async_api import Page, Response, expect
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from services import captcha
from services.captcha import CaptchaRounds, challenge_visible
from services.mfa import MfaError, fresh_totp_code, wait_for_mail_code
from settings import SCREENSHOTS_DIR, EpicAccount, settings
from utils import command_hint, redact, short_error

URL_CLAIM = "https://store.epicgames.com/en-US/free-games"
# The store runs two apps. /free-games is the old one: it renews its own token with a cookie
# that lives a year and says "signed in" long after the account session (about 8 h) is gone.
# The home and product pages are the new one, which signs in through the account session, so
# a guest there is a guest at checkout too (probed 2026-12-18 on a week-old profile).
URL_SESSION_CHECK = "https://store.epicgames.com/en-US/"
URL_LOGIN_POINT = (
    "https://www.epicgames.com/account/personal?lang=en-US&productName=egs&sessionInvalidated=true"
)
# The store keeps its own session: signing in on epicgames.com is not enough until the store
# runs this SSO hop, which ends on a "continue as <account>" page when a session exists.
URL_STORE_SIGNIN = "https://store.epicgames.com/login?lang=en-US&state=%2Fen-US%2Ffree-games"
ACCOUNT_TILE = 'div[role="button"][data-account-id]'
STORE_SSO_TIMEOUT = 40
TILE_CLICKS = 3
TILE_RECLICK_AFTER = 8
# With the account session alive Epic opens the account page instead of the sign-in form.
ACCOUNT_PAGE_GRACE = 10

# Epic may show hCaptcha after the e-mail, the password or the 2FA code (from datacenter
# addresses, right after the e-mail), so I loop over page states instead of fixed clicks.
# Failed rounds in a row on one page; solved or vanished rounds cost nothing.
LOGIN_CAPTCHA_FAILURES = 3
# A ceiling on all rounds of one sign-in attempt, so a page that keeps asking ends somewhere.
MAX_CAPTCHA_ROUNDS = 10
LOGIN_POLL = 0.5
# Nothing recognisable on the page for this long means Epic changed the page or hangs.
LOGIN_IDLE_TIMEOUT = 60
# The flow limit is this plus the captcha rounds' own budgets.
LOGIN_BASE_TIMEOUT = 180
# A form still shown this long after I submitted it (with no captcha in between) is resubmitted.
RESUBMIT_AFTER = 20
MAX_SUBMITS = 3
CAPTCHA_GONE_AFTER = 4
CAPTCHA_RETRY_PAUSE = 2
SUCCESS_GRACE_PASSWORD = 3
SUCCESS_GRACE_ANALYTICS = 5
MFA_FORM_TIMEOUT = 30
MFA_RESULT_TIMEOUT = 45
MAX_LOGIN_ATTEMPTS = 2

MFA_INPUT_SELECTORS = (
    'input[name="code-input-0"]',
    'input[autocomplete="one-time-code"]',
    'input[name="code"]',
    "input#code",
    'form input[inputmode="numeric"]',
)
MFA_SUBMIT_SELECTORS = (
    'button[type="submit"]',
    "#continue",
    "button#submit",
)
MAX_PAGE_RELOADS = 3
EXHAUSTED = "exhausted"
STALE_FORM = re.compile(r"(?i)refresh the page|incorrect response|reload")

EMAIL_SUBMIT_SELECTORS = ("#continue", 'form button[type="submit"]')
PASSWORD_SUBMIT_SELECTORS = ("#sign-in", 'form button[type="submit"]')

STEP_NAMES = {
    "start": "открытие страницы входа",
    "loading": "загрузка страницы",
    "email": "ввод почты",
    "password": "ввод пароля",
    "captcha": "капча",
    "mfa": "код подтверждения",
    "error": "ответ Epic на вход",
    "success": "вход выполнен",
}

# Playwright's is_visible() is true for anything with a box, and Epic's e-mail step carries a
# password input for autofill parked at left:-9999px, 1x1, opacity 0. So "shown" here means
# a person could see and use it.
SHOWN_JS = """(el, needEditable) => {
  const r = el.getBoundingClientRect();
  if (r.width < 4 || r.height < 4 || r.right <= 0 || r.bottom <= 0) return false;
  for (let e = el; e; e = e.parentElement) {
    const s = getComputedStyle(e);
    if (s.display === 'none' || s.visibility === 'hidden' || s.visibility === 'collapse') return false;
    if (parseFloat(s.opacity) < 0.1) return false;
  }
  if (needEditable && (el.disabled || el.readOnly || el.getAttribute('aria-disabled') === 'true'))
    return false;
  return true;
}"""
SHOWN_SCAN_LIMIT = 5


async def form_step(page: Page, ready=None) -> str:
    """ "password", "email" or "loading" for the sign-in form as a person sees it."""

    async def shown_editable(selector: str) -> bool:
        return await first_shown(page, (selector,), editable=True) is not None

    ready = ready or shown_editable
    if await ready("#password"):
        return "password"
    if await ready("#email"):
        return "email"
    return "loading"


async def first_shown(page: Page, selectors, *, editable: bool = False):
    """The first element matching any selector that a person would see (and could type in)."""
    for selector in selectors:
        loc = page.locator(selector)
        with suppress(Exception):
            count = min(await loc.count(), SHOWN_SCAN_LIMIT)
            for i in range(count):
                item = loc.nth(i)
                if await item.evaluate(SHOWN_JS, editable, timeout=1000):
                    return item
    return None


GEMINI_BUSY_MESSAGE = (
    "сервер Gemini перегружен (503 UNAVAILABLE), капча не решена — ключ не отклонён, "
    "попробуйте позже"
)
GEMINI_QUOTA_MESSAGE = (
    "исчерпана квота Gemini (429 RESOURCE_EXHAUSTED) — подождите сутки, смените модель "
    f"(GEMINI_MODEL) или войдите вручную: {command_hint('login')}"
)

_GEMINI_KEY = re.compile(
    r"API_KEY_INVALID|API key not valid|API key expired|PERMISSION_DENIED|UNAUTHENTICATED"
)
_GEMINI_MODEL = re.compile(
    r"is not found for API version|NOT_FOUND|not supported for generateContent"
)
_GEMINI_QUOTA = re.compile(r"RESOURCE_EXHAUSTED|exceeded your current quota|\b429\b")
# A bare "500" also appears in coordinates and sizes in the solver's log, so I require the
# status name right after the code.
_GEMINI_BUSY = re.compile(
    r"\b50[0234][ .:]+(?:[A-Z_]{4,}|Service|Bad Gateway)|UNAVAILABLE|overloaded|high demand"
    r"|DEADLINE_EXCEEDED"
    # The solver's own retries ran out on 503s: tenacity reports only the error class.
    r"|RetryError\(<Future[^>]*raised ServerError"
)


def classify_gemini_error(code: int | None, text: str = "") -> str:
    """ "key", "model", "quota", "busy" (temporary, worth a retry) or "other"."""
    if code in (401, 403) or _GEMINI_KEY.search(text):
        return "key"
    if code == 404 or _GEMINI_MODEL.search(text):
        return "model"
    if code == 429 or _GEMINI_QUOTA.search(text):
        return "quota"
    if code in (500, 502, 503, 504) or _GEMINI_BUSY.search(text):
        return "busy"
    return "other"


class LoginReason(str, Enum):
    WRONG_PASSWORD = "wrong_password"
    CAPTCHA = "captcha"
    GEMINI_QUOTA = "gemini_quota"
    GEMINI_BUSY = "gemini_busy"
    GEMINI_ERROR = "gemini_error"
    MFA_NOT_CONFIGURED = "mfa_not_configured"
    MFA_FAILED = "mfa_failed"
    TIMEOUT = "timeout"
    UNKNOWN = "unknown"


LOGIN_MESSAGES = {
    LoginReason.WRONG_PASSWORD: "неверный email или пароль Epic",
    LoginReason.CAPTCHA: "капча не решена",
    LoginReason.GEMINI_QUOTA: GEMINI_QUOTA_MESSAGE,
    LoginReason.GEMINI_BUSY: GEMINI_BUSY_MESSAGE,
    LoginReason.GEMINI_ERROR: "ошибка Gemini",
    LoginReason.MFA_NOT_CONFIGURED: (
        "Epic запросил код двухэтапной проверки (2FA), но способ его получения не настроен: "
        "задайте MAIL_APP_PASSWORD (код из письма) или EPIC_TOTP_SECRET (приложение-"
        f"аутентификатор), либо войдите вручную: {command_hint('login')}"
    ),
    LoginReason.MFA_FAILED: "не удалось пройти двухэтапную проверку (2FA)",
    LoginReason.TIMEOUT: "вход не завершился вовремя",
    LoginReason.UNKNOWN: "вход не удался",
}

RETRYABLE = {
    LoginReason.CAPTCHA,
    LoginReason.GEMINI_BUSY,
    LoginReason.TIMEOUT,
    LoginReason.UNKNOWN,
}


class LoginFailure(Exception):
    def __init__(
        self,
        reason: LoginReason,
        detail: str = "",
        *,
        text: str | None = None,
        retry: bool | None = None,
    ):
        self.reason = reason
        self.detail = redact(detail)
        # `text` replaces the stock wording when the detail already says it all.
        self._text = redact(text) if text else None
        self._retry = retry
        super().__init__(self.message)

    @property
    def message(self) -> str:
        if self._text:
            return self._text
        base = LOGIN_MESSAGES[self.reason]
        return f"{base}: {self.detail}" if self.detail else base

    @property
    def retryable(self) -> bool:
        return self.reason in RETRYABLE if self._retry is None else self._retry


def classify_login_error(code: str) -> LoginFailure | None:
    """Map Epic's errorCode from /id/api/login; None means "this is the 2FA step"."""
    low = code.lower()
    if "two_factor" in low or ("mfa" in low and "invalid" not in low):
        return None
    if "credentials" in low or "invalid_account" in low or "password" in low:
        return LoginFailure(LoginReason.WRONG_PASSWORD)
    if "captcha" in low:
        return LoginFailure(LoginReason.CAPTCHA, "Epic отклонил решение капчи")
    if "mfa" in low or "code" in low:
        return LoginFailure(LoginReason.MFA_FAILED, f"Epic не принял код ({code})")
    if "locked" in low or "disabled" in low or "banned" in low:
        return LoginFailure(LoginReason.UNKNOWN, f"аккаунт заблокирован Epic ({code})")
    return LoginFailure(LoginReason.UNKNOWN, f"Epic вернул ошибку {code}")


class GeminiErrorWatch:
    """Listens to hcaptcha-challenger's log: it swallows Gemini errors and keeps retrying,
    so the log is the only place where a 429 or a bad key becomes visible."""

    def __init__(self):
        self.quota_hits = 0
        self.busy_hits = 0
        self.key_invalid = False
        self.model_missing = False
        self._sink_id: int | None = None

    def feed(self, text: str) -> None:
        kind = classify_gemini_error(None, text)
        if kind == "quota":
            self.quota_hits += 1
        elif kind == "key":
            self.key_invalid = True
        elif kind == "model":
            self.model_missing = True
        elif kind == "busy":
            self.busy_hits += 1

    def _sink(self, message) -> None:
        record = message.record
        if not record["name"] or not record["name"].startswith("hcaptcha_challenger"):
            return
        text = record["message"]
        if record["exception"] is not None and record["exception"].value is not None:
            text += f" {record['exception'].value}"
        self.feed(text)

    def __enter__(self):
        self._sink_id = logger.add(self._sink, level="DEBUG", format="{message}", catch=True)
        return self

    def __exit__(self, *exc):
        if self._sink_id is not None:
            with suppress(ValueError):
                logger.remove(self._sink_id)
        return False

    def failure(self) -> LoginFailure | None:
        if self.key_invalid:
            return LoginFailure(
                LoginReason.GEMINI_ERROR, "ключ GEMINI_API_KEY отклонён — проверьте его"
            )
        if self.model_missing:
            return LoginFailure(
                LoginReason.GEMINI_ERROR,
                f"модель {settings.GEMINI_MODEL} недоступна — смените GEMINI_MODEL",
            )
        if self.quota_hits:
            return LoginFailure(LoginReason.GEMINI_QUOTA)
        return None

    def reason(self) -> tuple[LoginReason, str] | None:
        """What Gemini said while the solver worked, in a few words for the run report."""
        if self.key_invalid:
            return LoginReason.GEMINI_ERROR, "Gemini отклонил ключ GEMINI_API_KEY"
        if self.model_missing:
            return LoginReason.GEMINI_ERROR, f"модель {settings.GEMINI_MODEL} недоступна"
        if self.quota_hits:
            return LoginReason.GEMINI_QUOTA, "исчерпана квота Gemini (429)"
        if self.busy_hits:
            return (
                LoginReason.GEMINI_BUSY,
                "сервер Gemini перегружен (503), ключ не отклонён — попробуйте позже",
            )
        return None

    def final_failure(self) -> LoginFailure | None:
        """The reason for an unsolved captcha; a busy server is only an explanation, so the
        solver keeps retrying through it and I name it once the captcha has failed."""
        if failure := self.failure():
            return failure
        if self.busy_hits:
            return LoginFailure(LoginReason.GEMINI_BUSY)
        return None


class LoginSnapshot(NamedTuple):
    name: str
    png: bytes | None
    html: str


def url_for_log(url: str) -> str:
    return re.sub(r"[0-9a-f]{32}", "<id>", url.split("?")[0].split("#")[0])


def login_page_left(url: str) -> bool:
    """True once the browser is on an Epic page other than the sign-in flow."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if host != "epicgames.com" and not host.endswith(".epicgames.com"):
        return False
    if "sessionInvalidated" in parts.query:
        return False
    return not parts.path.startswith("/id/") and parts.path != "/id"


def on_account_page(url: str) -> bool:
    parts = urlsplit(url)
    return parts.hostname in ("www.epicgames.com", "accounts.epicgames.com") and (
        parts.path.startswith("/account/")
    )


async def read_login_state(page: Page, timeout: float = 20) -> str | None:
    """isloggedin of the store header: "true", "false" or None when the header is missing."""
    nav = page.locator("egs-navigation").first
    with suppress(Exception):
        await nav.wait_for(state="attached", timeout=timeout * 1000)
    deadline = time.monotonic() + 10
    state = None
    while True:
        with suppress(Exception):
            state = await nav.get_attribute("isloggedin", timeout=2000)
        if state in ("true", "false") or time.monotonic() > deadline:
            return state
        await asyncio.sleep(0.5)


async def store_logged_in(page: Page) -> bool:
    """True when the store app that runs the checkout sees a signed-in user."""
    await page.goto(URL_SESSION_CHECK, wait_until="domcontentloaded")
    return await read_login_state(page) == "true"


class EpicAuthorization:

    def __init__(self, page: Page, account: EpicAccount):
        self.page = page
        self.account = account
        self.failure: LoginFailure | None = None

        self._is_login_success_signal: asyncio.Queue = asyncio.Queue()
        self._is_refresh_csrf_signal: asyncio.Queue = asyncio.Queue()
        self._session_was_alive = False
        self._login_error: dict | None = None
        self._mfa_accepted = False
        self._password_accepted = False
        self._accepted_at: float | None = None
        self._analytics_at: float | None = None
        self._submits: dict[str, list[float]] = {}
        self._step = "start"
        self._reloads = 0
        self._last_problem = ""
        self._problem_kind = ""
        self._banner: tuple[str, bool] | None = None
        self._captcha_finished_at = 0.0
        self._captcha_hidden_at: float | None = None
        self._captcha: CaptchaRounds | None = None
        self._watch: GeminiErrorWatch | None = None
        self._pending_snapshots: dict[str, LoginSnapshot] = {}

    async def _on_response_anything(self, r: Response):
        if r.request.method != "POST":
            return
        if "talon" in r.url:
            # Talon runs the captcha for Epic; its answers show where a token got refused.
            logger.debug(f"Talon POST {url_for_log(r.url)} -> {r.status}")
            return

        if "/id/api/" in r.url:
            path = re.sub(r"[0-9a-f]{32}", "<id>", r.url.split("?")[0].split("/id/api")[-1])
            logger.debug(f"Epic API POST {path} -> {r.status}")
            if r.status >= 400 and "/id/api/login" not in r.url:
                with suppress(Exception):
                    body = await r.json()
                    if code := body.get("errorCode"):
                        logger.debug(f"Epic API {path} errorCode: {redact(str(code))[:120]}")
        if "/id/api/login/mfa" in r.url and r.ok:
            self._mfa_accepted = True
        if r.url.split("?")[0].endswith("/id/api/login") and r.status == 200:
            self._password_accepted = True
        with suppress(Exception):
            result = await r.json()
            if "/id/api/login" in r.url and result.get("errorCode"):
                logger.warning(f"Login error: {result.get('errorCode')}")
                self._login_error = result
            elif "/id/api/analytics" in r.url and result.get("accountId"):
                self._is_login_success_signal.put_nowait(result)
            elif "/account/v2/refresh-csrf" in r.url and result.get("success") is True:
                self._is_refresh_csrf_signal.put_nowait(result)

    async def _dismiss_post_login_prompts(self):
        """Click through the optional prompts Epic shows after sign-in until the page settles.

        #login-reminder-prompt-setup-tfa-skip declines the "set up 2FA" offer.
        """
        await self.page.goto("https://www.epicgames.com/account/personal", wait_until="networkidle")

        buttons = ["#link-success", "#login-reminder-prompt-setup-tfa-skip", "#yes"]
        while self._is_refresh_csrf_signal.empty() and buttons:
            await self.page.wait_for_timeout(500)
            for selector in buttons.copy():
                with suppress(Exception):
                    button = self.page.locator(selector)
                    await expect(button).to_be_visible(timeout=1000)
                    await button.click(timeout=1000)
                    buttons.remove(selector)

    async def _save_snapshot(self, tag: str, keep_frames: bool = False) -> None:
        """Screenshot plus cleaned markup of the page, for runs nobody watched (Actions).

        I keep it in memory and write only the last state and the last captcha round, and only
        if the sign-in fails: the password step shows the e-mail on the screenshot. With
        DEBUG_SNAPSHOTS=true every step is written at once.

        Account pages show name, e-mail and country, so I never keep those. The HTML goes
        through the claim flow's cleaner: scripts, form values, URL tokens and e-mail addresses
        are removed, layout and visible text stay.
        """
        if "/account" in urlsplit(self.page.url).path:
            return
        from services.epic_games_service import debug_snapshots_enabled

        try:
            snapshot = await self._capture(tag, keep_frames)
        except Exception as err:
            logger.debug(f"Cannot take sign-in snapshot: {short_error(err)}")
            return
        if debug_snapshots_enabled():
            self._write_snapshot(snapshot)
            return
        if tag.startswith("captcha"):
            self._pending_snapshots["captcha"] = snapshot
        self._pending_snapshots["last"] = snapshot

    async def _capture(self, tag: str, keep_frames: bool) -> LoginSnapshot:
        from services.epic_games_service import sanitize_html, sanitize_text

        names = [self.account.email.partition("@")[0]]
        png = None
        with suppress(Exception):
            png = await self.page.screenshot(timeout=15000)
        parts = [sanitize_text(f"<!-- page: {self.page.url} -->", names)]
        with suppress(Exception):
            html = await asyncio.wait_for(self.page.content(), timeout=10)
            parts.append(sanitize_html(html, names))
        for i, frame in enumerate(list(self.page.frames)):
            if frame is self.page.main_frame:
                continue
            parts.append(sanitize_text(f"<!-- frame {i}: {frame.url} -->", names))
            # hCaptcha frames are a large static bundle; the task text is all I need.
            if "hcaptcha" in (frame.url or "") and not keep_frames:
                continue
            with suppress(Exception):
                html = await asyncio.wait_for(frame.content(), timeout=5)
                parts.append(sanitize_html(html, names))
        name = f"{tag}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        return LoginSnapshot(name=name, png=png, html="\n".join(parts))

    @staticmethod
    def _write_snapshot(snapshot: LoginSnapshot) -> None:
        try:
            folder = SCREENSHOTS_DIR.joinpath("authorization")
            folder.mkdir(parents=True, exist_ok=True)
            base = folder.joinpath(snapshot.name)
            if snapshot.png:
                Path(f"{base}.png").write_bytes(snapshot.png)
            Path(f"{base}.html").write_text(snapshot.html, encoding="utf-8")
            logger.debug(f"Saved sign-in snapshot {base.name}.png/.html")
        except Exception as err:
            logger.debug(f"Cannot save sign-in snapshot: {short_error(err)}")

    def _finish_snapshots(self, *, failed: bool) -> None:
        pending, self._pending_snapshots = self._pending_snapshots, {}
        if not failed:
            return
        kept: list[LoginSnapshot] = []
        for snapshot in (pending.get("captcha"), pending.get("last")):
            if snapshot is not None and all(snapshot is not k for k in kept):
                kept.append(snapshot)
        for snapshot in kept:
            self._write_snapshot(snapshot)
        if kept:
            logger.warning(
                f"Saved {len(kept)} sanitized sign-in snapshot(s) to "
                f"{SCREENSHOTS_DIR.joinpath('authorization')}"
            )

    async def _screenshot(self, tag: str) -> None:
        await self._save_snapshot(tag)

    async def _save_mfa_snapshot(self, tag: str) -> None:
        """Keep the 2FA form markup so a changed layout can be fixed without a live account."""
        await self._save_snapshot(tag)

    async def _first_visible(self, selectors, timeout: float = 0.3):
        return await first_shown(self.page, selectors)

    async def _mfa_form_visible(self) -> bool:
        if "/id/login/mfa" in self.page.url:
            return True
        return await first_shown(self.page, MFA_INPUT_SELECTORS[:2], editable=True) is not None

    async def _editable(self, selector: str) -> bool:
        return await first_shown(self.page, (selector,), editable=True) is not None

    async def _login_state(self) -> str:
        """What the sign-in page wants from me right now.

        "error", "captcha", "mfa", "success", "stale" (Epic wants the page reloaded),
        "password", "email" or "loading".
        """
        if self._login_error:
            return "error"
        if await challenge_visible(self.page):
            return "captcha"
        if await self._mfa_form_visible():
            return "mfa"
        if login_page_left(self.page.url):
            return "success"
        if self._mfa_accepted and "/id/login" not in self.page.url:
            # Epic sends a fresh sign-in back to the ?sessionInvalidated=true page it started
            # from, which login_page_left() rightly distrusts; the accepted code settles it.
            return "success"
        now = time.monotonic()
        if self._password_accepted:
            # A plain 200 from /id/api/login means no 2FA step follows (that one answers
            # 403 with an errorCode); the redirect may still be on its way.
            self._accepted_at = self._accepted_at or now
            if now - self._accepted_at > SUCCESS_GRACE_PASSWORD:
                logger.debug(f"Password accepted; page is at {url_for_log(self.page.url)}")
                return "success"
        if not self._is_login_success_signal.empty():
            # The analytics call can land just before Epic asks for a 2FA code, so I give
            # the 2FA step a few seconds to show up before trusting it.
            self._analytics_at = self._analytics_at or now
            if now - self._analytics_at > SUCCESS_GRACE_ANALYTICS:
                return "success"
        self._banner = await self._form_banner()
        if self._banner and self._banner[1]:
            return "stale"
        return await form_step(self.page, self._editable)

    def _may_submit(self, form: str) -> bool:
        sent = self._submits.get(form, [])
        if not sent:
            return True
        now = time.monotonic()
        quiet_since = max(sent[-1], self._captcha_finished_at)
        return len(sent) < MAX_SUBMITS and now - quiet_since > RESUBMIT_AFTER

    async def _press_submit(self, selectors) -> None:
        button = await first_shown(self.page, selectors)
        if button is None:
            # The form is there but its button is not: Enter submits it all the same.
            await self.page.keyboard.press("Enter")
            return
        await button.click(timeout=10000)

    async def _submit_email(self) -> None:
        field = await first_shown(self.page, ("#email",), editable=True)
        if field is None:
            return
        await field.clear()
        await field.type(self.account.email)
        await self._press_submit(EMAIL_SUBMIT_SELECTORS)

    async def _submit_password(self) -> None:
        # Some layouts ask for both on one form; an editable e-mail is filled in first.
        if email := await first_shown(self.page, ("#email",), editable=True):
            await email.clear()
            await email.type(self.account.email)
        field = await first_shown(self.page, ("#password",), editable=True)
        if field is None:
            return
        await field.clear()
        await field.type(self.account.password.get_secret_value())
        await self._press_submit(PASSWORD_SUBMIT_SELECTORS)

    async def _past_captcha(self) -> bool:
        # The 2FA form is no sign of being past it: Epic puts the challenge on top of that
        # very form once the code is sent, and taking it for "moved on" ended a live round
        # 1.5 s in (cloud run 5).
        if self._login_error or login_page_left(self.page.url):
            return True
        if await challenge_visible(self.page):
            self._captcha_hidden_at = None
            return False
        # The frame can blink between two tasks of one challenge; gone means gone for a while.
        now = time.monotonic()
        self._captcha_hidden_at = self._captcha_hidden_at or now
        return now - self._captcha_hidden_at > CAPTCHA_GONE_AFTER

    async def _form_banner(self) -> tuple[str, bool] | None:
        """(text, the page must be reloaded) for an error Epic shows on the sign-in page.

        Epic's own alert (#form-error) says "Incorrect response. Please refresh the page."
        when it refuses a captcha token, and after that the form is dead: Continue only
        brings up another challenge whose answer is refused as well (cloud run 4). Talon,
        the layer that runs hCaptcha for Epic, has its own "TRY AGAIN" error box.
        """
        for selector, stale in (
            ("#form-error-message", None),
            ('[id^="talon_error_message"]', True),
        ):
            if node := await first_shown(self.page, (selector,)):
                with suppress(Exception):
                    text = " ".join((await node.inner_text(timeout=1000)).split())[:200]
                    if text and "{{" not in text:
                        return text, stale if stale is not None else bool(STALE_FORM.search(text))
        return None

    def _give_up(self, prefix: str = "") -> LoginFailure:
        """The final failure for a sign-in the captcha side did not let through.

        It names the last real problem; Gemini 503s the solver got past by retrying do not
        count. I do not retry: another attempt would repeat the same reloads.
        """
        rounds = self._captcha.total
        facts = [f"капча: решено {self._captcha.solved} из {rounds}"] if rounds else []
        if self._reloads:
            facts.append(f"перезагрузок страницы: {self._reloads}")
        what = self._last_problem or "капча не пройдена"
        if prefix:
            what = f"{prefix}: {what}"
        text = f"{what} ({'; '.join(facts)})" if facts else what
        reason = LoginReason.GEMINI_BUSY if self._problem_kind == "busy" else LoginReason.CAPTCHA
        return LoginFailure(reason, text=text, retry=False)

    def _note_problem(self, text: str, kind: str = "captcha") -> None:
        self._last_problem, self._problem_kind = text, kind
        logger.info(f"Sign-in setback: {text}")

    async def _solve_visible_captcha(self, watch: GeminiErrorWatch) -> str:
        if early := watch.failure():
            # A rejected key or a missing model will not get better with another round.
            if early.reason == LoginReason.GEMINI_ERROR or watch.quota_hits >= 3:
                raise early
        if self._captcha.exhausted:
            # The last failure already said why; this only marks the end of the budget.
            logger.info(f"{self._captcha.failures} captcha rounds failed in a row")
            return EXHAUSTED
        if self._captcha.total >= MAX_CAPTCHA_ROUNDS:
            self._note_problem(
                f"Epic показал капчу {self._captcha.total} раз за одну попытку входа "
                "и продолжает её показывать"
            )
            return EXHAUSTED
        await self._save_snapshot(f"captcha{self._captcha.total + 1}", keep_frames=True)
        self._captcha_hidden_at = None
        busy_before = watch.busy_hits
        outcome = await self._captcha.solve(moved_on=self._past_captcha)
        self._captcha_finished_at = time.monotonic()
        if outcome in (captcha.TIMEOUT, captcha.ERROR) and watch.busy_hits > busy_before:
            self._note_problem(GEMINI_BUSY_MESSAGE, "busy")
        elif outcome in captcha.OUTCOME_TEXT:
            text = captcha.OUTCOME_TEXT[outcome]
            if outcome == captcha.ERROR and self._captcha.last_error:
                text = f"{text}: {self._captcha.last_error}"
            self._note_problem(f"капча не решена — {text}")
        return outcome

    async def _reload_login(self, why: str) -> None:
        """Start the sign-in over on a fresh page: a new talon session, a new challenge."""
        if self._reloads >= MAX_PAGE_RELOADS:
            raise self._give_up()
        self._reloads += 1
        logger.info(f"Reloading the sign-in page ({self._reloads}/{MAX_PAGE_RELOADS}): {why}")
        await self._save_snapshot(f"reload{self._reloads}")
        self._login_error = None
        self._password_accepted = False
        self._accepted_at = None
        self._submits = {}
        self._captcha_finished_at = 0.0
        self._captcha.new_page()
        await self.page.goto(URL_LOGIN_POINT, wait_until="domcontentloaded")

    async def _sign_in_flow(self, watch: GeminiErrorWatch) -> None:
        # Per page load; the account's TASK_TIMEOUT_SECONDS bounds the whole thing.
        limit = LOGIN_BASE_TIMEOUT + self._captcha.max_failures * self._captcha.round_budget
        deadline = time.monotonic() + limit
        last_state, changed_at = None, time.monotonic()
        submitted_at = datetime.now(timezone.utc)
        mfa_done = False

        async def reload(why: str) -> None:
            nonlocal deadline, last_state, changed_at, mfa_done
            await self._reload_login(why)
            deadline = time.monotonic() + limit
            last_state, changed_at, mfa_done = None, time.monotonic(), False

        while True:
            state = await self._login_state()
            self._step = state
            now = time.monotonic()
            if state != last_state:
                logger.debug(f"Sign-in state: {state} ({url_for_log(self.page.url)})")
                last_state, changed_at = state, now

            if state == "success":
                return
            if state == "stale":
                banner = self._banner[0]
                if self._captcha.outcomes and self._captcha.outcomes[-1] == captcha.SOLVED:
                    self._note_problem(f"Epic не принял решённую капчу ({banner})", "epic")
                else:
                    self._note_problem(f"Epic просит обновить страницу входа ({banner})", "epic")
                await reload(banner)
                continue
            if state == "error":
                code = str(self._login_error.get("errorCode"))
                failure = classify_login_error(code)
                if failure is not None:
                    raise failure
                if mfa_done:
                    raise LoginFailure(LoginReason.MFA_FAILED, f"Epic не принял код ({code})")
                await self._complete_mfa(submitted_at)
                mfa_done = True
            elif state == "captcha":
                outcome = await self._solve_visible_captcha(watch)
                if outcome == EXHAUSTED:
                    raise self._give_up()
                if outcome not in (captcha.SOLVED, captcha.GONE):
                    # After a refused answer talon keeps the old session and shows a new
                    # task in place; the only pass that followed one (cloud run 4) was then
                    # refused by Epic, so I go on from a fresh page instead.
                    await reload(f"captcha round {outcome}")
                    continue
                deadline = max(deadline, time.monotonic() + LOGIN_IDLE_TIMEOUT)
                changed_at = time.monotonic()
            elif state == "mfa" and not mfa_done:
                await self._complete_mfa(submitted_at)
                mfa_done = True
            elif state == "password" and self._may_submit("password"):
                submitted_at = datetime.now(timezone.utc)
                self._submits.setdefault("password", []).append(now)
                await self._submit_password()
            elif state == "email" and self._may_submit("email"):
                self._submits.setdefault("email", []).append(now)
                await self._submit_email()
            elif (
                state in ("email", "password") and len(self._submits.get(state, [])) >= MAX_SUBMITS
            ):
                if now - self._submits[state][-1] > RESUBMIT_AFTER:
                    said = f": «{self._banner[0]}»" if self._banner else ""
                    raise LoginFailure(
                        LoginReason.UNKNOWN,
                        f"Epic снова показывает форму ({state}) после {MAX_SUBMITS} отправок{said}",
                    )

            now = time.monotonic()
            if now > deadline:
                if early := watch.failure():
                    raise early
                if self._last_problem:
                    raise self._give_up(f"вход не завершился за {int(limit)} с")
                raise LoginFailure(
                    LoginReason.TIMEOUT, f"вход не завершился за {int(limit)} с (шаг: {state})"
                )
            if (
                state == "loading"
                and now - changed_at > ACCOUNT_PAGE_GRACE
                and on_account_page(self.page.url)
                and not self._is_refresh_csrf_signal.empty()
            ):
                # The sign-in itself starts on an account page, so the time alone proves
                # nothing; the page refreshing its CSRF token does need a live session.
                logger.debug("Epic shows the account page of a live session, no form")
                self._session_was_alive = True
                return
            if state == "loading" and now - changed_at > LOGIN_IDLE_TIMEOUT:
                raise LoginFailure(
                    LoginReason.UNKNOWN,
                    f"страница входа Epic не отвечает {LOGIN_IDLE_TIMEOUT} с "
                    f"({url_for_log(self.page.url)})",
                )
            await asyncio.sleep(LOGIN_POLL)

    def _mfa_hint(self) -> str | None:
        meta = (self._login_error or {}).get("metadata") or {}
        text = f"{meta} {self._login_error or ''}".lower()
        if "email" in text:
            return "email"
        if "authenticator" in text or "totp" in text:
            return "authenticator"
        return None

    async def _type_code(self, field, code: str) -> None:
        with suppress(Exception):
            for i in range(6):
                cell = self.page.locator(f'input[name="code-input-{i}"]')
                if await cell.count():
                    await cell.first.fill("")
        await field.click()
        with suppress(Exception):
            await field.fill("")
        await self.page.keyboard.type(code, delay=150)
        await self.page.wait_for_timeout(500)
        if button := await self._first_visible(MFA_SUBMIT_SELECTORS, timeout=1):
            with suppress(Exception):
                if await button.is_enabled():
                    await button.click(timeout=3000)

    async def _await_mfa_result(self) -> LoginFailure | None:
        """None once Epic has taken the code and moved off the sign-in pages.

        Leaving the page early aborts the sign-in, so I wait for Epic's own redirect
        rather than for the analytics call, which fires before the code is even checked.
        """
        deadline = time.monotonic() + MFA_RESULT_TIMEOUT
        accepted_at: float | None = None
        while time.monotonic() < deadline:
            if self._captcha is not None and await challenge_visible(self.page):
                try:
                    outcome = await self._solve_visible_captcha(self._watch or GeminiErrorWatch())
                except LoginFailure as failure:
                    return failure
                if outcome == EXHAUSTED:
                    return self._give_up()
                if outcome in captcha.FAILED:
                    # Reloading here would throw away the code; hCaptcha puts up the next
                    # task in place, it just needs a moment.
                    await asyncio.sleep(CAPTCHA_RETRY_PAUSE)
                deadline = time.monotonic() + MFA_RESULT_TIMEOUT
                continue
            if (banner := await self._form_banner()) and banner[1]:
                self._note_problem(f"Epic не принял решённую капчу на шаге кода ({banner[0]})")
                return LoginFailure(LoginReason.CAPTCHA, text=self._last_problem)
            if self._login_error:
                code = str(self._login_error.get("errorCode"))
                return classify_login_error(code) or LoginFailure(
                    LoginReason.MFA_FAILED, f"Epic не принял код ({code})"
                )
            url = self.page.url
            if "epicgames.com" in url and "/id/login" not in url:
                await self.page.wait_for_timeout(2000)
                return None
            if self._mfa_accepted:
                accepted_at = accepted_at or time.monotonic()
                if time.monotonic() - accepted_at > 20:
                    logger.debug("Epic accepted the code but did not redirect; going on")
                    return None
            await asyncio.sleep(0.5)
        return LoginFailure(LoginReason.MFA_FAILED, "Epic не ответил после ввода кода")

    async def _complete_mfa(self, submitted_at: datetime) -> None:
        totp = settings.totp_for(self.account)
        mail = settings.mail_for(self.account)
        hint = self._mfa_hint()
        logger.info(f"Epic asks for a 2FA code (hint={hint or 'unknown'})")

        if hint == "email" and mail:
            method = "mail"
        elif hint == "authenticator" and totp:
            method = "totp"
        elif totp:
            method = "totp"
        elif mail:
            method = "mail"
        else:
            await self._save_mfa_snapshot("mfa-not-configured")
            raise LoginFailure(LoginReason.MFA_NOT_CONFIGURED)

        field = None
        deadline = time.monotonic() + MFA_FORM_TIMEOUT
        while field is None and time.monotonic() < deadline:
            field = await self._first_visible(MFA_INPUT_SELECTORS)
            if field is None:
                await asyncio.sleep(0.5)
        await self._save_mfa_snapshot("mfa-form")
        if field is None:
            raise LoginFailure(
                LoginReason.MFA_FAILED,
                "форма ввода кода не распознана (снимок страницы сохранён в "
                "volumes/screenshots/authorization)",
            )

        used: set[str] = set()
        for attempt in range(2):
            self._login_error = None
            self._mfa_accepted = False
            try:
                if method == "totp":
                    code = await fresh_totp_code(totp)
                    if code in used:
                        await asyncio.sleep(31)
                        code = await fresh_totp_code(totp)
                else:
                    logger.debug(f"Waiting for the Epic code e-mail in {mail.masked_user}")
                    code = await wait_for_mail_code(mail, submitted_at, exclude=used)
            except MfaError as err:
                raise LoginFailure(LoginReason.MFA_FAILED, str(err)) from None
            used.add(code)

            await self._type_code(field, code)
            failure = await self._await_mfa_result()
            if failure is None:
                logger.success(f"2FA passed via {method}")
                return
            if attempt == 0 and method == "totp" and failure.reason == LoginReason.MFA_FAILED:
                logger.warning("Epic rejected the TOTP code, retrying with the next one")
                continue
            raise failure

    def _reset_attempt(self) -> None:
        self._login_error = None
        self._password_accepted = False
        self._accepted_at = None
        self._analytics_at = None
        self._submits = {}
        self._step = "start"
        self._reloads = 0
        self._last_problem = ""
        self._problem_kind = ""
        self._banner = None
        self._captcha_finished_at = 0.0
        self._session_was_alive = False
        while not self._is_login_success_signal.empty():
            self._is_login_success_signal.get_nowait()
        while not self._is_refresh_csrf_signal.empty():
            self._is_refresh_csrf_signal.get_nowait()

    async def _login(self) -> None:
        self._reset_attempt()
        self._captcha = CaptchaRounds(self.page, settings, LOGIN_CAPTCHA_FAILURES)
        logger.debug(f"Login with email {self.account.masked_email}")

        with GeminiErrorWatch() as watch:
            self._watch = watch
            try:
                self._captcha.attach()
                await self.page.goto(URL_LOGIN_POINT, wait_until="domcontentloaded")
                await self._sign_in_flow(watch)
            except LoginFailure as failure:
                await self._save_snapshot(f"login-{failure.reason.value}")
                self._finish_snapshots(failed=True)
                raise
            except asyncio.CancelledError:
                raise
            except Exception as err:
                await self._save_snapshot("login-error")
                self._finish_snapshots(failed=True)
                logger.debug(f"Login crashed at step {self._step}: {short_error(err, 500)}")
                where = f"шаг: {STEP_NAMES.get(self._step, self._step)}"
                if isinstance(err, PlaywrightTimeoutError):
                    detail = f"страница Epic не ответила вовремя ({where})"
                else:
                    detail = f"сбой на странице входа ({type(err).__name__}, {where}), подробности в логе"
                raise LoginFailure(LoginReason.UNKNOWN, detail) from None
            finally:
                self._captcha.detach()
                self._watch = None
                # A sign-in that worked (or was cancelled) leaves nothing on disk.
                self._finish_snapshots(failed=False)

        if self._session_was_alive:
            logger.info("The Epic account session is alive; nothing to type in")
            return
        logger.success("Login success")
        try:
            await asyncio.wait_for(self._dismiss_post_login_prompts(), timeout=60)
        except Exception as err:
            # The session already exists; the optional prompts are not worth failing for.
            logger.debug(f"Post-login prompts not fully dismissed: {short_error(err)}")

    async def is_logged_in(self) -> bool:
        return await store_logged_in(self.page)

    async def sync_store_session(self) -> bool:
        """Carry a live epicgames.com session over to the store without typing anything.

        Returns False as soon as Epic shows a real sign-in form: that needs a full login.
        """
        try:
            await self.page.goto(URL_STORE_SIGNIN, wait_until="domcontentloaded")
            clicks, clicked_at = 0, 0.0
            deadline = time.monotonic() + STORE_SSO_TIMEOUT
            while time.monotonic() < deadline:
                url = self.page.url
                if "store.epicgames.com" in url and "/login" not in url:
                    break
                if "/id/login/switch-account" in url:
                    # In one Actions run the picker stayed up after the click, so I click
                    # again instead of waiting out the whole timeout.
                    if clicks < TILE_CLICKS and time.monotonic() - clicked_at > TILE_RECLICK_AFTER:
                        tile = self.page.locator(ACCOUNT_TILE).first
                        with suppress(Exception):
                            await tile.wait_for(state="visible", timeout=5000)
                            await tile.click()
                            clicks, clicked_at = clicks + 1, time.monotonic()
                            logger.debug(f"Store SSO: picked the saved account ({clicks})")
                elif await self._first_visible(("#email", "#password")):
                    logger.debug("Store SSO needs a full sign-in")
                    return False
                await asyncio.sleep(1)
            return await self.is_logged_in()
        except Exception as err:
            logger.debug(f"Store SSO failed: {short_error(err)}")
            return False

    async def invoke(self) -> bool:
        self.page.on("response", self._on_response_anything)
        self.failure = None

        if await self.is_logged_in():
            logger.success("Epic Games is already logged in")
            return True
        logger.info("The store shows a guest; signing it in again")
        return await self.restore_session()

    async def restore_session(self) -> bool:
        """Sign the store in again: through the account session if it lives, else in full."""
        self.failure = None
        if await self.sync_store_session():
            logger.success("Store session restored from the Epic account session")
            return True

        for attempt in range(1, MAX_LOGIN_ATTEMPTS + 1):
            try:
                await self._login()
            except LoginFailure as failure:
                self.failure = failure
                logger.warning(f"Login attempt {attempt} failed: {failure.message}")
                if not failure.retryable:
                    return False
                # A sign-in Epic accepted but I misread must not be typed in again: the
                # form then comes back read-only and the retry only burns an attempt.
                if await self.is_logged_in() or await self.sync_store_session():
                    logger.success("Signed in after all; the failed check was a false alarm")
                    self.failure = None
                    return True
                continue

            if await self.is_logged_in() or await self.sync_store_session():
                self.failure = None
                return True
            self.failure = LoginFailure(LoginReason.UNKNOWN, "после входа магазин не видит сессию")
            logger.warning(f"Login attempt {attempt}: store still shows a guest session")
        return False


async def wait_for_manual_login(page: Page, timeout: float = 600) -> bool:
    """Leave the user alone on Epic's sign-in page and wait for a store session to appear.

    I start from the store's own sign-in link so Epic sends the user back with the store
    session already set up.
    """
    await page.goto(URL_STORE_SIGNIN, wait_until="domcontentloaded")
    context = page.context
    deadline = time.monotonic() + timeout
    nudged: set[int] = set()
    while time.monotonic() < deadline:
        await asyncio.sleep(2)
        try:
            pages = [p for p in context.pages if not p.is_closed()]
        except Exception:
            return False
        if not pages:
            return False
        for p in pages:
            url = p.url
            if "store.epicgames.com" in url and "/login" not in url:
                with suppress(Exception):
                    state = await p.locator("egs-navigation").first.get_attribute(
                        "isloggedin", timeout=1000
                    )
                    if state == "true":
                        return True
            elif "/id/login/switch-account" in url:
                with suppress(Exception):
                    await p.locator(ACCOUNT_TILE).first.click(timeout=2000)
            elif "epicgames.com" in url and "/id/" not in url and id(p) not in nudged:
                # Signed in but landed outside the store: let the store pick the session up.
                nudged.add(id(p))
                with suppress(Exception):
                    await p.goto(URL_STORE_SIGNIN, wait_until="domcontentloaded")
    return False
