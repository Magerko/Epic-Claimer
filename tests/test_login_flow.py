"""The sign-in loop against a scripted fake of Epic's pages: a visible hCaptcha may show up
before the password, after it, or not at all, and an unsolved one must be named as such."""

import asyncio

import pytest
from hcaptcha_challenger.models import ChallengeSignal

import services.epic_authorization_service as auth_mod
from services import captcha as captcha_mod
from services.captcha import CaptchaRounds, plural_attempts, reset_solver_queues
from services.epic_authorization_service import (
    EpicAuthorization,
    GeminiErrorWatch,
    LoginFailure,
    LoginReason,
)
from settings import EpicAccount
from utils import strip_browser_logs

STORE = "https://store.epicgames.com/en-US/"
LOGIN = "https://www.epicgames.com/id/login?lang=en-US"
MFA = "https://www.epicgames.com/id/login/mfa?lang=en-US"
HOME = "https://www.epicgames.com/account/personal?lang=en-US&sessionInvalidated=true"
VANISH = "vanish"


class FastConfig:
    EXECUTION_TIMEOUT = 0.5
    RESPONSE_TIMEOUT = 0.5

    def model_copy(self, update=None):
        return self


class FakeEpic:
    """Epic's sign-in pages as a small state machine.

    `captcha_at` is "email", "password" or None: after which submit the challenge shows.
    `answers` are what the solver gets back per round; a pass hides the challenge.
    """

    def __init__(self, captcha_at=None, answers=(), stuck=False, refuse=0):
        self.url = LOGIN
        self.form = None if stuck else "email"
        forms = (captcha_at,) if isinstance(captcha_at, str) else tuple(captcha_at or ())
        self.captcha_first = forms
        self.captcha_at = set(forms)
        self.after_password = None
        self.captcha_shown = False
        self.answers = list(answers)
        self.after_captcha = None
        # How many solved challenges Epic itself refuses with "Incorrect response".
        self.refuse = refuse
        self.banner = None
        self.dead = False
        self.actions = []
        self.listeners = []

    def submit(self, form):
        self.actions.append(form)
        nxt = "password" if form == "email" else "done"
        self.banner = None
        if self.dead or form in self.captcha_at:
            # A dead form only ever leads to another challenge (cloud run 4).
            self.captcha_shown, self.form, self.after_captcha = True, None, nxt
            self.captcha_at.discard(form)
        else:
            self._go(nxt)

    def _go(self, nxt):
        if callable(nxt):
            self.form = None
            nxt()
        elif nxt == "done" and self.after_password:
            self.form = None
            self.after_password()
        elif nxt == "done":
            self.form, self.url = None, STORE
        else:
            self.form = nxt

    async def wait_for_timeout(self, ms):
        return None

    def on_answer(self):
        pass

    def answer(self):
        self.actions.append("captcha")
        self.on_answer()
        signal = self.answers.pop(0) if self.answers else ChallengeSignal.FAILURE
        if signal == VANISH:
            self.captcha_shown = False
            return signal
        if signal == ChallengeSignal.SUCCESS:
            self.captcha_shown = False
            if self.dead or self.refuse:
                self.refuse = max(0, self.refuse - 1)
                self.dead, self.form = True, "email"
                self.banner = ("Incorrect response. Please refresh the page.", True)
            else:
                self._go(self.after_captcha)
        # A wrong answer leaves the overlay up with a new task in it.
        return signal

    async def goto(self, url, **kwargs):
        self.actions.append("reload")
        self.url, self.form, self.banner, self.dead = LOGIN, "email", None, False
        self.captcha_shown, self.captcha_at = False, set(self.captcha_first)

    def remove_listener(self, event, handler):
        self.listeners.append((event, handler))


class FakeAgent:
    def __init__(self, epic):
        self.epic = epic
        self._captcha_response_queue = asyncio.Queue()
        self._captcha_payload_queue = asyncio.Queue()
        self._task_handler = object()

    async def wait_for_challenge(self):
        signal = self.epic.answer()
        if signal == VANISH:
            # The frame closes by itself and the solver is left waiting; when the round is
            # called off, the challenge comes back, as it did on the 2FA step in cloud run 5.
            try:
                await asyncio.sleep(30)
            finally:
                self.epic.captcha_shown = True
        return signal


def make_auth(monkeypatch, epic, rounds=3):
    page = epic
    auth = EpicAuthorization(page, EpicAccount(email="p@x.com", password="pw-123456"))

    async def visible(_page):
        return epic.captcha_shown

    async def editable(selector):
        return epic.form == selector.lstrip("#") and not epic.captcha_shown

    async def no_mfa():
        return False

    async def submit_email():
        epic.submit("email")

    async def submit_password():
        epic.submit("password")

    async def no_snapshot(*a, **kw):
        return None

    async def banner():
        return epic.banner

    monkeypatch.setattr(auth_mod, "challenge_visible", visible)
    monkeypatch.setattr(auth_mod, "LOGIN_POLL", 0)
    monkeypatch.setattr(auth_mod, "LOGIN_BASE_TIMEOUT", 5)
    monkeypatch.setattr(auth_mod, "LOGIN_IDLE_TIMEOUT", 0.3)
    monkeypatch.setattr(captcha_mod, "BUDGET_SLACK", 0)
    auth._editable = editable
    auth._mfa_form_visible = no_mfa
    auth._submit_email = submit_email
    auth._submit_password = submit_password
    auth._save_snapshot = no_snapshot
    auth._form_banner = banner
    monkeypatch.setattr(auth_mod, "CAPTCHA_RETRY_PAUSE", 0)

    auth._reset_attempt()
    auth._captcha = CaptchaRounds(page, FastConfig(), rounds)
    auth._captcha.agent = FakeAgent(epic)
    return auth


def run_flow(auth, watch=None):
    async def scenario():
        await auth._sign_in_flow(watch or GeminiErrorWatch())

    asyncio.run(scenario())


def test_no_captcha(monkeypatch):
    epic = FakeEpic()
    auth = make_auth(monkeypatch, epic)
    run_flow(auth)
    assert epic.actions == ["email", "password"]
    assert auth._captcha.total == 0


def test_accepted_code_ends_sign_in_on_session_invalidated_page(monkeypatch):
    # Live run 2026-12-10: after the e-mail code Epic returned to the ?sessionInvalidated=true
    # page the flow started from, and the loop waited out its idle timeout there.
    epic = FakeEpic()
    auth = make_auth(monkeypatch, epic)
    home = "https://www.epicgames.com/account/personal?lang=en-US&sessionInvalidated=true"

    def submit_password():
        epic.actions.append("password")
        epic.form, epic.url = None, "https://www.epicgames.com/id/login/mfa?lang=en-US"
        auth._login_error = {
            "errorCode": "errors.com.epicgames.common.two_factor_authentication.required"
        }

    async def complete_mfa(_submitted_at):
        epic.actions.append("code")
        auth._login_error, auth._mfa_accepted, epic.url = None, True, home

    async def submit():
        submit_password()

    auth._submit_password = submit
    auth._complete_mfa = complete_mfa
    run_flow(auth)
    assert epic.actions == ["email", "password", "code"]


def test_captcha_before_password(monkeypatch):
    # From datacenter addresses Epic shows "One more step" right after the e-mail.
    epic = FakeEpic(captcha_at="email", answers=[ChallengeSignal.SUCCESS])
    auth = make_auth(monkeypatch, epic)
    run_flow(auth)
    assert epic.actions == ["email", "captcha", "password"]
    assert epic.url == STORE


def test_captcha_after_password(monkeypatch):
    epic = FakeEpic(captcha_at="password", answers=[ChallengeSignal.SUCCESS])
    auth = make_auth(monkeypatch, epic)
    run_flow(auth)
    # Solving the challenge lets Epic carry on by itself: no second password submit.
    assert epic.actions == ["email", "password", "captcha"]


def test_wrong_answer_goes_on_from_a_fresh_page(monkeypatch):
    epic = FakeEpic(captcha_at="email", answers=[ChallengeSignal.FAILURE, ChallengeSignal.SUCCESS])
    auth = make_auth(monkeypatch, epic)
    run_flow(auth)
    assert epic.actions == ["email", "captcha", "reload", "email", "captcha", "password"]
    assert epic.url == STORE


def test_incorrect_response_banner_reloads_instead_of_resubmitting(monkeypatch):
    # Cloud run 4: hCaptcha passed the answer, Epic showed "Incorrect response. Please
    # refresh the page." and every later Continue on that form led to a wasted challenge.
    epic = FakeEpic(captcha_at="email", answers=[ChallengeSignal.SUCCESS] * 2, refuse=1)
    auth = make_auth(monkeypatch, epic)
    run_flow(auth)
    assert epic.actions == ["email", "captcha", "reload", "email", "captcha", "password"]
    assert epic.url == STORE


def test_refused_every_time_names_epic_not_gemini(monkeypatch):
    epic = FakeEpic(captcha_at="email", answers=[ChallengeSignal.SUCCESS] * 9, refuse=9)
    auth = make_auth(monkeypatch, epic)
    watch = GeminiErrorWatch()
    # 503s the solver got through by retrying are no reason for the failure.
    epic.on_answer = lambda: watch.feed("Retry request (1/3) - 503 UNAVAILABLE. high demand")
    with pytest.raises(LoginFailure) as info:
        run_flow(auth, watch)
    failure = info.value
    assert epic.actions.count("reload") == auth_mod.MAX_PAGE_RELOADS
    assert epic.actions.count("captcha") == auth_mod.MAX_PAGE_RELOADS + 1
    assert failure.reason == LoginReason.CAPTCHA and failure.retryable is False
    assert failure.message == (
        "Epic не принял решённую капчу (Incorrect response. Please refresh the page.) "
        "(капча: решено 4 из 4; перезагрузок страницы: 3)"
    )
    assert "Gemini" not in failure.message and "password" not in epic.actions


def test_captcha_never_solved(monkeypatch):
    epic = FakeEpic(captcha_at="email", answers=[ChallengeSignal.FAILURE] * 9)
    auth = make_auth(monkeypatch, epic)
    with pytest.raises(LoginFailure) as info:
        run_flow(auth)
    failure = info.value
    assert epic.actions.count("captcha") == 4 and epic.actions.count("reload") == 3
    assert failure.reason == LoginReason.CAPTCHA and failure.retryable is False
    assert failure.message == (
        "капча не решена — hCaptcha не принял ответ Gemini (неверный ответ) "
        "(капча: решено 0 из 4; перезагрузок страницы: 3)"
    )


def test_unsolved_because_gemini_busy_in_that_round(monkeypatch):
    epic = FakeEpic(captcha_at="email", answers=[ChallengeSignal.EXECUTION_TIMEOUT] * 9)
    auth = make_auth(monkeypatch, epic)
    watch = GeminiErrorWatch()
    epic.on_answer = lambda: watch.feed("Retry request (3/3) - 503 UNAVAILABLE. high demand")
    with pytest.raises(LoginFailure) as info:
        run_flow(auth, watch)
    assert info.value.reason == LoginReason.GEMINI_BUSY
    assert info.value.message.startswith("сервер Gemini перегружен (503 UNAVAILABLE)")


def test_busy_before_a_round_is_not_blamed(monkeypatch):
    epic = FakeEpic(captcha_at="email", answers=[ChallengeSignal.FAILURE] * 9)
    auth = make_auth(monkeypatch, epic)
    watch = GeminiErrorWatch()
    watch.feed("Retry request (2/3) - Exception: 503 UNAVAILABLE. high demand")
    with pytest.raises(LoginFailure) as info:
        run_flow(auth, watch)
    assert info.value.reason == LoginReason.CAPTCHA
    assert "hCaptcha не принял" in info.value.message


def test_only_failures_in_a_row_spend_the_budget():
    epic = FakeEpic()
    rounds = CaptchaRounds(epic, FastConfig(), 3)
    rounds.agent = FakeAgent(epic)
    epic.captcha_shown = True
    epic.answers = [
        ChallengeSignal.SUCCESS,
        ChallengeSignal.SUCCESS,
        ChallengeSignal.FAILURE,
        ChallengeSignal.FAILURE,
        ChallengeSignal.SUCCESS,
        ChallengeSignal.FAILURE,
        ChallengeSignal.FAILURE,
    ]

    async def play():
        for _ in range(len(epic.answers)):
            epic.captcha_shown = True
            await rounds.solve()

    asyncio.run(play())
    assert rounds.total == 7 and rounds.solved == 3
    assert rounds.failures == 2 and not rounds.exhausted
    rounds.failures = 3
    assert rounds.exhausted
    rounds.new_page()
    assert rounds.failures == 0 and rounds.total == 7


def test_two_solved_rounds_then_2fa_with_a_vanishing_challenge(monkeypatch):
    # Cloud run 5: captchas at the e-mail and the password were both accepted, then one
    # opened and closed on the 2FA step and the old round counter ended the sign-in there.
    epic = FakeEpic(
        captcha_at=("email", "password"),
        answers=[ChallengeSignal.SUCCESS, ChallengeSignal.SUCCESS, VANISH],
    )
    auth = make_auth(monkeypatch, epic)
    monkeypatch.setattr(auth_mod, "CAPTCHA_GONE_AFTER", 0)
    # Long enough for the round to notice the frame is gone before its own time runs out.
    monkeypatch.setattr(FastConfig, "EXECUTION_TIMEOUT", 5)

    def to_2fa():
        epic.url = MFA
        auth._login_error = {
            "errorCode": "errors.com.epicgames.common.two_factor_authentication.required"
        }

    def code_accepted():
        epic.url, auth._mfa_accepted = HOME, True

    epic.after_password = to_2fa

    async def complete_mfa(_submitted_at):
        epic.actions.append("code")
        auth._login_error = None
        # The code goes in and Epic puts a challenge over the 2FA form.
        epic.captcha_shown, epic.after_captcha = True, code_accepted
        epic.answers.append(ChallengeSignal.SUCCESS)
        failure = await auth._await_mfa_result()
        assert failure is None

    auth._complete_mfa = complete_mfa
    run_flow(auth)
    assert epic.actions == ["email", "captcha", "password", "captcha", "code", "captcha", "captcha"]
    assert auth._captcha.outcomes == ["solved", "solved", "gone", "solved"]
    assert auth._reloads == 0


def test_challenge_over_the_2fa_form_is_not_taken_for_moved_on(monkeypatch):
    epic = FakeEpic()
    auth = make_auth(monkeypatch, epic)
    epic.url, epic.captcha_shown = MFA, True

    async def mfa_visible():
        return True

    auth._mfa_form_visible = mfa_visible
    assert asyncio.run(auth._past_captcha()) is False


def test_round_ceiling_per_attempt(monkeypatch):
    epic = FakeEpic(captcha_at="email")
    auth = make_auth(monkeypatch, epic)
    auth._captcha.outcomes = ["solved"] * auth_mod.MAX_CAPTCHA_ROUNDS
    epic.submit("email")
    with pytest.raises(LoginFailure) as info:
        run_flow(auth)
    assert info.value.message.startswith(
        f"Epic показал капчу {auth_mod.MAX_CAPTCHA_ROUNDS} раз за одну попытку входа"
    )


def test_solver_retry_error_on_503_counts_as_busy():
    watch = GeminiErrorWatch()
    watch.feed(
        "ChallengeException - type=image_label_multi_select "
        "err=RetryError(<Future at 0x7e97404e0f50 state=finished raised ServerError>)"
    )
    assert watch.busy_hits == 1


def test_rejected_key_stops_at_once(monkeypatch):
    epic = FakeEpic(captcha_at="email")
    auth = make_auth(monkeypatch, epic)
    watch = GeminiErrorWatch()
    watch.feed("400 INVALID_ARGUMENT. API key not valid.")
    with pytest.raises(LoginFailure) as info:
        run_flow(auth, watch)
    assert info.value.reason == LoginReason.GEMINI_ERROR
    assert "captcha" not in epic.actions


def test_page_that_never_loads_times_out(monkeypatch):
    epic = FakeEpic(stuck=True)
    auth = make_auth(monkeypatch, epic)
    with pytest.raises(LoginFailure) as info:
        run_flow(auth)
    assert info.value.reason == LoginReason.UNKNOWN
    assert "не отвечает" in info.value.message and epic.actions == []


def test_flow_deadline(monkeypatch):
    # The e-mail form keeps coming back (Epic ignores the submit): the flow gives up
    # instead of typing forever.
    epic = FakeEpic()
    auth = make_auth(monkeypatch, epic)

    async def ignored():
        epic.actions.append("email")

    auth._submit_email = ignored
    monkeypatch.setattr(auth_mod, "RESUBMIT_AFTER", 0)
    monkeypatch.setattr(auth_mod, "LOGIN_BASE_TIMEOUT", 0.3)
    monkeypatch.setattr(FastConfig, "EXECUTION_TIMEOUT", 0)
    monkeypatch.setattr(FastConfig, "RESPONSE_TIMEOUT", 0)
    with pytest.raises(LoginFailure) as info:
        run_flow(auth)
    assert epic.actions.count("email") == auth_mod.MAX_SUBMITS
    assert info.value.reason in (LoginReason.UNKNOWN, LoginReason.TIMEOUT)


def test_detach_removes_solver_listener():
    epic = FakeEpic()
    rounds = CaptchaRounds(epic, FastConfig(), 3)
    agent = FakeAgent(epic)
    rounds.agent = agent
    rounds.detach()
    assert epic.listeners == [("response", agent._task_handler)]
    assert rounds.agent is None


def test_reset_solver_queues_keeps_newest_payload():
    agent = FakeAgent(FakeEpic())
    agent._captcha_response_queue.put_nowait("old pass")
    for item in ("old", "older", "newest"):
        agent._captcha_payload_queue.put_nowait(item)
    assert reset_solver_queues(agent) == 3
    assert agent._captcha_response_queue.empty()
    assert agent._captcha_payload_queue.get_nowait() == "newest"


@pytest.mark.parametrize(
    "n, text", [(1, "1 попытку"), (2, "2 попытки"), (3, "3 попытки"), (5, "5 попыток")]
)
def test_plural_attempts(n, text):
    assert plural_attempts(n) == text


def test_browser_logs_are_cut():
    err = (
        "Page.evaluate: Target page, context or browser has been closed\n"
        "Browser logs:\n\n<launching> /home/runner/.cache/camoufox/camoufox-bin -profile x\n"
    )
    assert strip_browser_logs(err) == (
        "Page.evaluate: Target page, context or browser has been closed [browser log omitted]"
    )
    assert "Call log" not in strip_browser_logs("Timeout\nCall log:\n  - waiting for #sign-in")


class SnapshotPage:
    url = "https://www.epicgames.com/id/login?state=SECRETSTATE&lang=en-US"

    def __init__(self):
        self.main_frame = object()
        self.frames = [self.main_frame]

    async def screenshot(self, path=None, timeout=None):
        return b"png"

    async def goto(self, url, **kwargs):
        return None

    async def content(self):
        return (
            "<html><body><h1>One more step</h1>"
            '<input id="email" value="player.one@example.com">'
            '<input id="password" type="password" value="pw-123456">'
            "<script>var token='abc'</script>"
            "<p>Signed in as player.one@example.com</p></body></html>"
        )


def test_failure_snapshot_is_sanitized(monkeypatch, tmp_path):
    monkeypatch.setattr(auth_mod, "SCREENSHOTS_DIR", tmp_path)
    page = SnapshotPage()
    auth = EpicAuthorization(
        page, EpicAccount(email="player.one@example.com", password="pw-123456")
    )
    asyncio.run(auth._save_snapshot("login-captcha"))
    auth._finish_snapshots(failed=True)
    files = sorted(p.name.rsplit(".", 1)[1] for p in (tmp_path / "authorization").iterdir())
    assert files == ["html", "png"]
    html = next((tmp_path / "authorization").glob("*.html")).read_text("utf-8")
    assert "One more step" in html
    for leaked in ("player.one", "pw-123456", "SECRETSTATE", "token='abc'"):
        assert leaked not in html, leaked


class NoSolver:
    def __init__(self, *args, **kwargs):
        pass

    def attach(self):
        pass

    def detach(self):
        pass


def run_login(monkeypatch, tmp_path, outcome, debug=False):
    """_login() with a scripted flow that passes through captcha and 2FA steps."""
    monkeypatch.setattr(auth_mod, "SCREENSHOTS_DIR", tmp_path)
    monkeypatch.setattr(auth_mod, "CaptchaRounds", NoSolver)
    if debug:
        monkeypatch.setenv("DEBUG_SNAPSHOTS", "true")
    else:
        monkeypatch.delenv("DEBUG_SNAPSHOTS", raising=False)
    auth = EpicAuthorization(SnapshotPage(), EpicAccount(email="p@x.com", password="pw"))

    async def flow(_watch):
        for tag in ("captcha1", "captcha2", "mfa-form", "captcha3", "reload1"):
            await auth._save_snapshot(tag)
        if outcome == "fail":
            raise LoginFailure(LoginReason.CAPTCHA, text="Epic не принял решённую капчу")

    async def no_prompts():
        return None

    auth._sign_in_flow = flow
    auth._dismiss_post_login_prompts = no_prompts
    if outcome == "fail":
        with pytest.raises(LoginFailure):
            asyncio.run(auth._login())
    else:
        asyncio.run(auth._login())
    folder = tmp_path / "authorization"
    if not folder.exists():
        return []
    return sorted({p.name.split("-")[0] for p in folder.iterdir()})


def test_successful_sign_in_leaves_no_snapshots(monkeypatch, tmp_path):
    assert run_login(monkeypatch, tmp_path, "ok") == []


def test_failed_sign_in_keeps_last_state_and_last_captcha(monkeypatch, tmp_path):
    assert run_login(monkeypatch, tmp_path, "fail") == ["captcha3", "login"]
    assert len(list((tmp_path / "authorization").glob("*.png"))) == 2


def test_debug_snapshots_write_every_step(monkeypatch, tmp_path):
    assert run_login(monkeypatch, tmp_path, "ok", debug=True) == [
        "captcha1",
        "captcha2",
        "captcha3",
        "mfa",
        "reload1",
    ]


def test_enable_thinking_gives_lite_a_thinking_level():
    from google.genai import types
    from hcaptcha_challenger.models import THINKING_LEVEL_MODELS
    from hcaptcha_challenger.tools.internal.providers.gemini import GeminiProvider

    from services.captcha import enable_thinking

    before = list(THINKING_LEVEL_MODELS)
    try:
        added = enable_thinking(["gemini-3.5-flash-lite", "gemini-2.5-flash", None])
        assert added == (["gemini-3.5-flash-lite"] if "gemini-3.5-flash-lite" not in before else [])
        assert enable_thinking(["gemini-3.5-flash-lite"]) == []  # idempotent
        config = types.GenerateContentConfig()
        GeminiProvider(api_key="k", model="gemini-3.5-flash-lite")._set_thinking_config(config)
        assert config.thinking_config.thinking_level == types.ThinkingLevel.HIGH
    finally:
        THINKING_LEVEL_MODELS[:] = before


def test_account_page_without_a_form_ends_the_sign_in(monkeypatch):
    # Reported from Actions: with the account session still alive Epic opened the account
    # page instead of the form, and the flow gave up "page not responding" after 60 s.
    epic = FakeEpic(stuck=True)
    epic.url = "https://accounts.epicgames.com/account/personal?lang=en-US&sessionInvalidated=true"
    auth = make_auth(monkeypatch, epic)
    monkeypatch.setattr(auth_mod, "ACCOUNT_PAGE_GRACE", 0.05, raising=False)
    monkeypatch.setattr(auth_mod, "LOGIN_IDLE_TIMEOUT", 0.3)
    # The account page confirms a live session by refreshing its CSRF token.
    auth._is_refresh_csrf_signal.put_nowait({"success": True})
    run_flow(auth)
    assert epic.actions == []


def test_slow_account_page_without_a_session_is_not_a_sign_in(monkeypatch):
    # The sign-in starts on this very address; a slow redirect to the form (or Cloudflare's
    # "Just a moment") must not be taken for a live session.
    epic = FakeEpic(stuck=True)
    epic.url = auth_mod.URL_LOGIN_POINT
    auth = make_auth(monkeypatch, epic)
    monkeypatch.setattr(auth_mod, "ACCOUNT_PAGE_GRACE", 0.05, raising=False)
    monkeypatch.setattr(auth_mod, "LOGIN_IDLE_TIMEOUT", 0.3)
    with pytest.raises(LoginFailure, match="не отвечает"):
        run_flow(auth)


def test_sign_in_page_that_never_loads_still_times_out(monkeypatch):
    epic = FakeEpic(stuck=True)
    auth = make_auth(monkeypatch, epic)
    monkeypatch.setattr(auth_mod, "ACCOUNT_PAGE_GRACE", 0.05, raising=False)
    with pytest.raises(LoginFailure, match="не отвечает"):
        run_flow(auth)
