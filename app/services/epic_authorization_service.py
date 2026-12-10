"""Epic Games sign-in: reuse a cached session when present, otherwise log in, solve the
hCaptcha challenge and pass the second factor (TOTP or a code from e-mail)."""

from __future__ import annotations

import asyncio
import re
import time
from contextlib import suppress
from datetime import datetime, timezone
from enum import Enum
from urllib.parse import urlsplit

from hcaptcha_challenger.agent import AgentV
from hcaptcha_challenger.models import ChallengeSignal
from loguru import logger
from playwright.async_api import Page, Response, expect
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from services.mfa import MfaError, fresh_totp_code, wait_for_mail_code
from settings import SCREENSHOTS_DIR, EpicAccount, settings
from utils import redact, short_error

URL_CLAIM = "https://store.epicgames.com/en-US/free-games"
URL_LOGIN_POINT = (
    "https://www.epicgames.com/account/personal?lang=en-US&productName=egs&sessionInvalidated=true"
)
# The store keeps its own session: signing in on epicgames.com is not enough until the store
# runs this SSO hop, which ends on a "continue as <account>" page when a session exists.
URL_STORE_SIGNIN = "https://store.epicgames.com/login?lang=en-US&state=%2Fen-US%2Ffree-games"
ACCOUNT_TILE = 'div[role="button"][data-account-id]'
STORE_SSO_TIMEOUT = 40

# AgentV retries a failed challenge recursively and without a bound when
# RETRY_ON_FAILURE=true, so the login owns the outer limit.
LOGIN_CAPTCHA_TIMEOUT = 240
LOGIN_OUTCOME_TIMEOUT = LOGIN_CAPTCHA_TIMEOUT + 60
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


GEMINI_BUSY_MESSAGE = (
    "сервер Gemini перегружен (503 UNAVAILABLE), капча не решена — ключ не отклонён, "
    "попробуйте позже"
)
GEMINI_QUOTA_MESSAGE = (
    "исчерпана квота Gemini (429 RESOURCE_EXHAUSTED) — подождите сутки, смените модель "
    "(GEMINI_MODEL) или войдите вручную: deploy.py --login"
)

_GEMINI_KEY = re.compile(
    r"API_KEY_INVALID|API key not valid|API key expired|PERMISSION_DENIED|UNAUTHENTICATED"
)
_GEMINI_MODEL = re.compile(
    r"is not found for API version|NOT_FOUND|not supported for generateContent"
)
_GEMINI_QUOTA = re.compile(r"RESOURCE_EXHAUSTED|exceeded your current quota|\b429\b")
# A bare "500" also turns up in coordinates and sizes in the solver's log, so I want the
# status name right after the code.
_GEMINI_BUSY = re.compile(
    r"\b50[0234][ .:]+(?:[A-Z_]{4,}|Service|Bad Gateway)|UNAVAILABLE|overloaded|high demand"
    r"|DEADLINE_EXCEEDED"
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
        "аутентификатор), либо войдите вручную: deploy.py --login"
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
    def __init__(self, reason: LoginReason, detail: str = ""):
        self.reason = reason
        self.detail = redact(detail)
        super().__init__(self.message)

    @property
    def message(self) -> str:
        base = LOGIN_MESSAGES[self.reason]
        return f"{base}: {self.detail}" if self.detail else base

    @property
    def retryable(self) -> bool:
        return self.reason in RETRYABLE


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

    def final_failure(self) -> LoginFailure | None:
        """The reason for an unsolved captcha; a busy server is only an explanation, so the
        solver keeps retrying through it and I name it once the captcha has failed."""
        if failure := self.failure():
            return failure
        if self.busy_hits:
            return LoginFailure(LoginReason.GEMINI_BUSY)
        return None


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


class EpicAuthorization:

    def __init__(self, page: Page, account: EpicAccount):
        self.page = page
        self.account = account
        self.failure: LoginFailure | None = None

        self._is_login_success_signal: asyncio.Queue = asyncio.Queue()
        self._is_refresh_csrf_signal: asyncio.Queue = asyncio.Queue()
        self._login_error: dict | None = None
        self._mfa_accepted = False
        self._password_accepted = False

    async def _on_response_anything(self, r: Response):
        if r.request.method != "POST" or "talon" in r.url:
            return

        if "/id/api/" in r.url:
            path = re.sub(r"[0-9a-f]{32}", "<id>", r.url.split("?")[0].split("/id/api")[-1])
            logger.debug(f"Epic API POST {path} -> {r.status}")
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
        """Click through the optional prompts Epic shows right after sign-in (the
        security check, the "set up 2FA" offer, etc.) until the account page settles.

        #login-reminder-prompt-setup-tfa-skip is the button that declines the 2FA setup.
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

    async def _screenshot(self, tag: str) -> None:
        # The account pages show name, e-mail and country; I never keep pictures of them.
        if "/account" in self.page.url:
            return
        with suppress(Exception):
            sr = SCREENSHOTS_DIR.joinpath("authorization")
            sr.mkdir(parents=True, exist_ok=True)
            await self.page.screenshot(path=sr.joinpath(f"{tag}-{int(time.time())}.png"))

    async def _save_mfa_snapshot(self, tag: str) -> None:
        """Keep the 2FA form markup so a changed layout can be fixed without a live account."""
        with suppress(Exception):
            sr = SCREENSHOTS_DIR.joinpath("authorization")
            sr.mkdir(parents=True, exist_ok=True)
            html = await self.page.evaluate("""() => {
                    const el = document.querySelector('form') || document.body;
                    return location.href.split('?')[0] + '\\n' + el.outerHTML;
                }""")
            sr.joinpath(f"{tag}-{int(time.time())}.html").write_text(redact(html), "utf-8")
            await self._screenshot(tag)

    async def _first_visible(self, selectors, timeout: float = 0.3):
        for selector in selectors:
            loc = self.page.locator(selector).first
            with suppress(Exception):
                if await loc.is_visible(timeout=timeout * 1000):
                    return loc
        return None

    async def _mfa_form_visible(self) -> bool:
        if "/id/login/mfa" in self.page.url:
            return True
        return await self._first_visible(MFA_INPUT_SELECTORS[:2]) is not None

    async def _await_outcome(self, captcha: asyncio.Task, watch: GeminiErrorWatch) -> str:
        """Wait until the sign-in form resolves: "success", "mfa" or a LoginFailure."""
        deadline = time.monotonic() + LOGIN_OUTCOME_TIMEOUT
        captcha_done_at: float | None = None
        success_seen_at: float | None = None
        accepted_at: float | None = None
        while True:
            if self._login_error:
                failure = classify_login_error(str(self._login_error.get("errorCode")))
                if failure is None:
                    return "mfa"
                raise failure
            if await self._mfa_form_visible():
                return "mfa"
            if login_page_left(self.page.url):
                return "success"
            if self._password_accepted:
                # A plain 200 from /id/api/login means no 2FA step follows (that one
                # answers 403 with an errorCode); the redirect may still be on its way.
                accepted_at = accepted_at or time.monotonic()
                if time.monotonic() - accepted_at > 3:
                    logger.debug(f"Password accepted; page is at {url_for_log(self.page.url)}")
                    return "success"
            if not self._is_login_success_signal.empty():
                # The analytics call can land just before Epic asks for a 2FA code, so
                # I give the 2FA step a few seconds to show up before trusting it.
                success_seen_at = success_seen_at or time.monotonic()
                if time.monotonic() - success_seen_at > 5:
                    return "success"

            if early := watch.failure():
                if early.reason != LoginReason.GEMINI_QUOTA or watch.quota_hits >= 3:
                    raise early

            if captcha.done():
                captcha_done_at = captcha_done_at or time.monotonic()
                signal = None if captcha.cancelled() or captcha.exception() else captcha.result()
                # Give Epic a moment to react before I call an unsolved challenge a failure.
                if signal != ChallengeSignal.SUCCESS and time.monotonic() - captcha_done_at > 15:
                    logger.debug(f"Captcha unsolved; page is at {url_for_log(self.page.url)}")
                    if isinstance(captcha.exception(), asyncio.TimeoutError):
                        raise watch.final_failure() or LoginFailure(
                            LoginReason.CAPTCHA, f"решатель не уложился в {LOGIN_CAPTCHA_TIMEOUT} с"
                        )
                    raise watch.final_failure() or LoginFailure(LoginReason.CAPTCHA)

            if time.monotonic() > deadline:
                raise watch.final_failure() or LoginFailure(
                    LoginReason.TIMEOUT, f"нет ответа Epic за {LOGIN_OUTCOME_TIMEOUT} с"
                )
            await asyncio.sleep(0.5)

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

    async def _login(self) -> None:
        self._login_error = None
        self._password_accepted = False
        while not self._is_login_success_signal.empty():
            self._is_login_success_signal.get_nowait()

        agent = AgentV(page=self.page, agent_config=settings)
        logger.debug(f"Login with email {self.account.masked_email}")

        captcha: asyncio.Task | None = None
        with GeminiErrorWatch() as watch:
            try:
                await self.page.goto(URL_LOGIN_POINT, wait_until="domcontentloaded")

                email_input = self.page.locator("#email")
                await email_input.wait_for(state="visible", timeout=30000)
                await email_input.clear()
                await email_input.type(self.account.email)
                await self.page.click("#continue")

                password_input = self.page.locator("#password")
                await password_input.wait_for(state="visible", timeout=30000)
                await password_input.clear()
                await password_input.type(self.account.password.get_secret_value())

                submitted_at = datetime.now(timezone.utc)
                # Submitting arms the hCaptcha listener, which the agent then solves
                await self.page.click("#sign-in")
                captcha = asyncio.create_task(
                    asyncio.wait_for(agent.wait_for_challenge(), LOGIN_CAPTCHA_TIMEOUT)
                )

                outcome = await self._await_outcome(captcha, watch)
                if outcome == "mfa":
                    if not captcha.done():
                        captcha.cancel()
                    await self._complete_mfa(submitted_at)
            except LoginFailure as failure:
                await self._screenshot(f"login-{failure.reason.value}")
                raise
            except asyncio.CancelledError:
                raise
            except Exception as err:
                await self._screenshot("login-error")
                logger.debug(f"Login crashed: {short_error(err)}")
                if isinstance(err, PlaywrightTimeoutError):
                    detail = "страница входа Epic не загрузилась или изменилась"
                else:
                    detail = short_error(err, 160).splitlines()[0]
                raise LoginFailure(LoginReason.UNKNOWN, detail) from None
            finally:
                if captcha and not captcha.done():
                    captcha.cancel()
                if captcha:
                    # The solver often crashes when Epic shows no challenge at all; I only
                    # collect its outcome so asyncio does not print it as unhandled.
                    with suppress(BaseException):
                        await captcha

        logger.success("Login success")
        try:
            await asyncio.wait_for(self._dismiss_post_login_prompts(), timeout=60)
        except Exception as err:
            # The session already exists; the optional prompts are not worth failing for.
            logger.debug(f"Post-login prompts not fully dismissed: {short_error(err)}")

    async def is_logged_in(self) -> bool:
        await self.page.goto(URL_CLAIM, wait_until="domcontentloaded")
        return await read_login_state(self.page) == "true"

    async def sync_store_session(self) -> bool:
        """Carry a live epicgames.com session over to the store without typing anything.

        Returns False as soon as Epic shows a real sign-in form: that needs a full login.
        """
        try:
            await self.page.goto(URL_STORE_SIGNIN, wait_until="domcontentloaded")
            clicked = False
            deadline = time.monotonic() + STORE_SSO_TIMEOUT
            while time.monotonic() < deadline:
                url = self.page.url
                if "store.epicgames.com" in url and "/login" not in url:
                    break
                if "/id/login/switch-account" in url and not clicked:
                    tile = self.page.locator(ACCOUNT_TILE).first
                    with suppress(Exception):
                        await tile.wait_for(state="visible", timeout=5000)
                        await tile.click()
                        clicked = True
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
