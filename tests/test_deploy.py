import asyncio
import os
from datetime import datetime, timedelta, timezone

import pytest

import deploy
import settings as settings_module
from services.epic_authorization_service import (
    GeminiErrorWatch,
    LoginReason,
    classify_login_error,
)
from settings import EpicAccount, load_settings
from test_settings import MANAGED_VARS


@pytest.fixture
def make_settings(monkeypatch):
    for name in MANAGED_VARS:
        monkeypatch.delenv(name, raising=False)

    def build(**env):
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        s = load_settings([])
        monkeypatch.setattr(settings_module, "settings", s)
        monkeypatch.setattr(settings_module, "SETTINGS_ERROR", None)
        return s

    return build


@pytest.fixture
def no_logs(monkeypatch):
    monkeypatch.setattr(deploy, "init_log", lambda **kw: None)
    monkeypatch.setattr(deploy, "_data_dirs", lambda: [])
    monkeypatch.setattr(deploy, "use_private_browser_dir", lambda: None)


def test_parse_args():
    assert deploy.parse_args([]).once is False
    assert deploy.parse_args(["--once"]).once is True
    assert deploy.parse_args(["--check"]).check is True
    assert deploy.parse_args(["--login"]).login == ""
    assert deploy.parse_args(["--login", "a@b.c"]).login == "a@b.c"
    with pytest.raises(SystemExit):
        deploy.parse_args(["--once", "--check"])


def test_missing_key_exits_2(make_settings, no_logs, capsys):
    make_settings(EPIC_EMAIL="a@x.com", EPIC_PASSWORD="pw-123456")
    assert deploy.main(["--once"]) == deploy.EXIT_CONFIG
    err = capsys.readouterr().err
    assert "GEMINI_API_KEY" in err and "Traceback" not in err


def test_settings_error_exits_2(make_settings, no_logs, monkeypatch, capsys):
    make_settings()
    monkeypatch.setattr(
        settings_module, "SETTINGS_ERROR", settings_module.ConfigError(["X: ожидается число"])
    )
    assert deploy.main([]) == deploy.EXIT_CONFIG
    assert "X: ожидается число" in capsys.readouterr().err


def test_bad_cron_checked_before_any_run(make_settings, no_logs, monkeypatch):
    make_settings(
        EPIC_EMAIL="a@x.com", EPIC_PASSWORD="pw", GEMINI_API_KEY="k" * 30, CRON_SCHEDULE="bad"
    )
    monkeypatch.setattr(deploy, "run_all_accounts", pytest.fail)
    assert deploy.main([]) == deploy.EXIT_CONFIG


def test_once_returns_run_exit_code(make_settings, no_logs, monkeypatch, tmp_path):
    make_settings(EPIC_EMAIL="a@x.com", EPIC_PASSWORD="pw", GEMINI_API_KEY="k" * 30)
    monkeypatch.setattr(deploy, "LAST_RUN_FILE", tmp_path / "last_run.json")

    async def fake_run(headless=None):
        return deploy.RunReport(accounts=[deploy.AccountReport(email="a***@x.com")])

    monkeypatch.setattr(deploy, "run_all_accounts", fake_run)
    assert deploy.main(["--once"]) == 1


def test_restart_guard_skips_immediate_run(make_settings, no_logs, monkeypatch, tmp_path):
    make_settings(
        EPIC_EMAIL="a@x.com",
        EPIC_PASSWORD="pw",
        GEMINI_API_KEY="k" * 30,
        ENABLE_APSCHEDULER="false",
    )
    assert deploy.RESTART_GUARD == timedelta(minutes=60)
    monkeypatch.setattr(deploy, "LAST_RUN_FILE", tmp_path / "last_run.json")
    deploy.write_last_run(datetime.now(timezone.utc) - timedelta(minutes=55))
    monkeypatch.setattr(deploy, "run_all_accounts", pytest.fail)
    assert deploy.main([]) == deploy.EXIT_OK

    # --once is never guarded: Actions and the Windows launcher rely on it
    calls = []

    async def fake_run(headless=None):
        calls.append(1)
        return deploy.RunReport()

    monkeypatch.setattr(deploy, "run_all_accounts", fake_run)
    assert deploy.main(["--once"]) == deploy.EXIT_OK
    assert calls == [1]

    # an hour later the immediate run goes ahead again
    deploy.write_last_run(datetime.now(timezone.utc) - timedelta(minutes=61))
    assert deploy.main([]) == deploy.EXIT_OK
    assert calls == [1, 1]


def test_last_run_age(tmp_path, monkeypatch):
    monkeypatch.setattr(deploy, "LAST_RUN_FILE", tmp_path / "last_run.json")
    assert deploy.last_run_age() is None
    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    deploy.write_last_run(now - timedelta(minutes=12))
    assert deploy.last_run_age(now) == timedelta(minutes=12)
    (tmp_path / "last_run.json").write_text("garbage")
    assert deploy.last_run_age(now) is None


def test_safe_summary_hides_secrets(make_settings):
    s = make_settings(
        EPIC_EMAIL="secret.person@gmail.com",
        EPIC_PASSWORD="EpicPass-777",
        EPIC_PROXY="http://puser:ProxyPass-888@proxy.example.com:3128",
        TELEGRAM_BOT_TOKEN="123456789:AAFakeTokenForTestsOnly_abcdefghijklmnop",
        TELEGRAM_CHAT_ID="42",
        MAIL_APP_PASSWORD="mail pass 999",
        GEMINI_API_KEY="AQ.FakeGeminiKey_abcdefghijklmnop",
    )
    text = "\n".join(deploy.safe_summary(s))
    for secret in (
        "secret.person",
        "EpicPass-777",
        "ProxyPass-888",
        "puser",
        "AAFake",
        "mailpass999",
        "FakeGemini",
    ):
        assert secret not in text, secret
    assert "se***@gmail.com" in text
    assert "http://proxy.example.com:3128" in text
    assert "Telegram: yes" in text and "mail codes: yes" in text and "TOTP: no" in text


def test_account_timeout_is_reported(make_settings, monkeypatch):
    s = make_settings(EPIC_EMAIL="a@x.com", EPIC_PASSWORD="pw")
    monkeypatch.setattr(
        settings_module, "settings", s.model_copy(update={"TASK_TIMEOUT_SECONDS": 0.2})
    )
    closed = []

    async def hang(account, report, headless, record_dir=None):
        try:
            await asyncio.sleep(30)
        finally:
            closed.append(True)

    monkeypatch.setattr(deploy, "_process_account", hang)
    report = asyncio.run(deploy.process_account(s.accounts[0], headless=True))
    assert report.logged_in is False
    assert "превышено время" in report.login_error
    assert closed == [True]


def test_account_exception_is_short_and_clean(make_settings, monkeypatch):
    from camoufox.exceptions import InvalidProxy

    s = make_settings(EPIC_EMAIL="a@x.com", EPIC_PASSWORD="pw")

    async def boom(account, report, headless, record_dir=None):
        raise InvalidProxy("Failed to connect to proxy: http://u:ProxyPass-888@h:1")

    monkeypatch.setattr(deploy, "_process_account", boom)
    report = asyncio.run(deploy.process_account(s.accounts[0], headless=True))
    assert "прокси" in report.login_error
    assert "ProxyPass-888" not in report.login_error


def test_run_until_stopped_cancels_work():
    async def scenario():
        stop = asyncio.Event()
        finished = []

        async def work():
            try:
                await asyncio.sleep(30)
            finally:
                finished.append("cleanup")

        asyncio.get_running_loop().call_later(0.1, stop.set)
        result = await deploy.run_until_stopped(stop, work())
        return result, finished

    result, finished = asyncio.run(scenario())
    assert result is None and finished == ["cleanup"]


def test_run_until_stopped_returns_result():
    async def scenario():
        async def work():
            return 7

        return await deploy.run_until_stopped(asyncio.Event(), work())

    assert asyncio.run(scenario()) == 7


def test_browser_options_pin_fingerprint(make_settings, monkeypatch, tmp_path):
    make_settings(EPIC_EMAIL="a@x.com", EPIC_PASSWORD="pw")
    monkeypatch.setattr(settings_module, "USER_DATA_DIR", tmp_path)
    account = EpicAccount(email="a@x.com", password="pw")
    headless = deploy.browser_options(account, headless=True)
    assert headless["os"] == "windows" and headless["no_viewport"] is True
    assert "Windows" in headless["fingerprint"].navigator.userAgent
    assert headless["fingerprint"].screen.outerWidth == 1920
    visible = deploy.browser_options(account, headless=False)
    assert visible["headless"] is False and visible["os"] == "windows"
    assert visible["fingerprint"] == headless["fingerprint"]
    assert visible["webgl_config"] == headless["webgl_config"]
    assert visible["config"] == headless["config"]


@pytest.mark.parametrize(
    "url, left",
    [
        ("https://accounts.epicgames.com/account/personal", True),
        ("https://www.epicgames.com/account/personal?lang=en", True),
        ("https://store.epicgames.com/en-US/", True),
        ("https://www.epicgames.com/id/login?lang=en-US", False),
        ("https://www.epicgames.com/id/login/mfa", False),
        ("https://www.epicgames.com/account/personal?sessionInvalidated=true", False),
        ("https://evil.io/?next=https://store.epicgames.com/", False),
        ("https://epicgames.com.evil.io/account", False),
        ("about:blank", False),
    ],
)
def test_login_page_left(url, left):
    from services.epic_authorization_service import login_page_left

    assert login_page_left(url) is left


@pytest.mark.parametrize("record", [False, True])
def test_record_video_reaches_browser_options(make_settings, monkeypatch, tmp_path, record):
    env = dict(EPIC_EMAIL="a@x.com", EPIC_PASSWORD="pw", GEMINI_API_KEY="k" * 39)
    if record:
        env["RECORD_VIDEO"] = "true"
    make_settings(**env)
    monkeypatch.setattr(settings_module, "USER_DATA_DIR", tmp_path / "user_data")
    monkeypatch.setattr(deploy, "RECORD_DIR", tmp_path / "record")
    monkeypatch.setattr(deploy, "LAST_RUN_FILE", tmp_path / "last_run.json")
    monkeypatch.setattr(deploy, "ensure_browser", lambda: None)
    monkeypatch.setattr(deploy, "ensure_ffmpeg", lambda: tmp_path / "ffmpeg")

    async def no_publish(report):
        return None

    monkeypatch.setattr(deploy, "publish_report", no_publish)
    seen = []

    async def fake_process(account, headless, record_dir=None):
        seen.append(deploy.browser_options(account, headless, record_dir))
        return deploy.AccountReport(email=account.masked_email, logged_in=True)

    monkeypatch.setattr(deploy, "process_account", fake_process)
    asyncio.run(deploy.run_all_accounts())

    options = seen[0]
    if not record:
        assert "record_video_dir" not in options and "record_video_size" not in options
        assert not (tmp_path / "record").exists()
        return
    run_dir = options["record_video_dir"]
    assert os.path.dirname(run_dir) == str(tmp_path / "record") and os.path.isdir(run_dir)
    assert options["record_video_size"] == {"width": 1920, "height": 1080}


@pytest.fixture
def pw_dir(monkeypatch, tmp_path):
    root = tmp_path / "ms-playwright"
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(root))
    return root


def test_ffmpeg_path_follows_playwright_registry(pw_dir):
    import json
    from pathlib import Path

    import playwright

    browsers_json = Path(playwright.__file__).parent / "driver" / "package" / "browsers.json"
    browsers = json.loads(browsers_json.read_text("utf-8"))
    revision = next(b["revision"] for b in browsers["browsers"] if b["name"] == "ffmpeg")
    path = deploy.ffmpeg_candidates()[0]
    assert path.parent == pw_dir / f"ffmpeg-{revision}"
    assert path.name in {"ffmpeg-win64.exe", "ffmpeg-mac", "ffmpeg-linux"}
    assert deploy.find_ffmpeg() is None


def test_ffmpeg_present_needs_no_install(pw_dir, monkeypatch):
    exe = deploy.ffmpeg_candidates()[0]
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"x")
    monkeypatch.setattr(deploy, "run_ffmpeg_install", pytest.fail)
    assert deploy.ensure_ffmpeg() == exe


def test_ffmpeg_missing_gets_installed(pw_dir, monkeypatch):
    calls = []

    def fake_install(timeout):
        calls.append(timeout)
        exe = deploy.ffmpeg_candidates()[0]
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"x")
        return 0, "ffmpeg downloaded"

    monkeypatch.setattr(deploy, "run_ffmpeg_install", fake_install)
    assert deploy.ensure_ffmpeg() == deploy.ffmpeg_candidates()[0]
    assert calls == [deploy.FFMPEG_INSTALL_TIMEOUT]


@pytest.mark.parametrize(
    "outcome, expected",
    [
        (
            (
                1,
                "Downloading FFmpeg\n\x1b[2mError: getaddrinfo ENOTFOUND cdn.playwright.dev\x1b[22m\n"
                "    at TCPConnectWrap.afterConnect (node:net:2083:16)\n"
                "Error: Download failure, code=1\n    at ChildProcess.emit (node:events:514:28)",
            ),
            r"кодом 1: Error: getaddrinfo ENOTFOUND cdn\.playwright\.dev$",
        ),
        ((0, "done"), "не найден"),
        ("timeout", "не скачался за 5 мин"),
        ("oserror", "не удалось запустить"),
    ],
)
def test_ffmpeg_install_failure_is_explained(pw_dir, monkeypatch, outcome, expected):
    import subprocess

    def fake_install(timeout):
        if outcome == "timeout":
            raise subprocess.TimeoutExpired("playwright", timeout)
        if outcome == "oserror":
            raise OSError("no python")
        return outcome

    monkeypatch.setattr(deploy, "run_ffmpeg_install", fake_install)
    with pytest.raises(deploy.FfmpegProblem, match=expected):
        deploy.ensure_ffmpeg()


def test_failed_ffmpeg_install_turns_recording_off(make_settings, monkeypatch, tmp_path):
    from notify import format_report_markdown, format_report_text

    make_settings(
        EPIC_EMAIL="a@x.com", EPIC_PASSWORD="pw", GEMINI_API_KEY="k" * 39, RECORD_VIDEO="true"
    )
    monkeypatch.setattr(settings_module, "USER_DATA_DIR", tmp_path / "user_data")
    monkeypatch.setattr(deploy, "RECORD_DIR", tmp_path / "record")
    monkeypatch.setattr(deploy, "LAST_RUN_FILE", tmp_path / "last_run.json")
    monkeypatch.setattr(deploy, "ensure_browser", lambda: None)

    def no_ffmpeg():
        raise deploy.FfmpegProblem("установка ffmpeg завершилась с кодом 1: offline")

    monkeypatch.setattr(deploy, "ensure_ffmpeg", no_ffmpeg)

    async def no_publish(report):
        return None

    monkeypatch.setattr(deploy, "publish_report", no_publish)
    seen = []

    async def fake_process(account, headless, record_dir=None):
        seen.append(deploy.browser_options(account, headless, record_dir))
        return deploy.AccountReport(email=account.masked_email, logged_in=True)

    monkeypatch.setattr(deploy, "process_account", fake_process)
    report = asyncio.run(deploy.run_all_accounts())

    assert len(seen) == 1 and "record_video_dir" not in seen[0]
    assert not (tmp_path / "record").exists()
    assert report.notes == ["видео не записано: установка ffmpeg завершилась с кодом 1: offline"]
    assert report.exit_code == 0
    assert format_report_text(report).count("видео не записано") == 1
    assert "видео не записано" in format_report_markdown(report)


def test_launch_failure_names_missing_ffmpeg(pw_dir):
    err = Exception(
        "BrowserType.launch_persistent_context: Connection closed while reading from the driver"
    )
    assert deploy.launch_failure({}, err) is None
    problem = deploy.launch_failure({"record_video_dir": "x"}, err)
    assert "ffmpeg" in str(problem) and "--fetch-browser" not in str(problem)
    assert "ffmpeg" in str(deploy.launch_failure({"record_video_dir": "x"}, None))
    # A proxy failure keeps its own wording.
    assert deploy.launch_failure({"record_video_dir": "x"}, Exception("proxy refused")) is None

    exe = deploy.ffmpeg_candidates()[0]
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"x")
    problem = str(deploy.launch_failure({"record_video_dir": "x"}, err))
    assert "RECORD_VIDEO" in problem and "Connection closed" in problem
    assert "--fetch-browser" not in problem


def test_browser_options_launch_windows_config(make_settings, monkeypatch, tmp_path):
    from camoufox import utils as camoufox_utils
    from camoufox.addons import DefaultAddons

    make_settings(EPIC_EMAIL="a@x.com", EPIC_PASSWORD="pw")
    monkeypatch.setattr(settings_module, "USER_DATA_DIR", tmp_path)
    # Keep the test off the installed browser and the network: these are the only steps
    # of launch_options that touch either.
    monkeypatch.setattr(camoufox_utils, "validate_config", lambda *a, **kw: None)
    offline = dict(
        ff_version=150,
        executable_path=tmp_path / "camoufox.exe",
        exclude_addons=[DefaultAddons.UBO],
    )
    account = EpicAccount(email="a@x.com", password="pw")
    configs = []
    for _ in range(2):
        opts = deploy.browser_options(account, headless=True)
        opts.pop("persistent_context")
        opts.pop("user_data_dir")
        launched = camoufox_utils.launch_options(**opts, **offline)
        configs.append(launched["env"])
    # Camoufox hands the final config to the browser through CAMOU_CONFIG_* variables.
    assert configs[0] == configs[1]
    blob = "".join(v for k, v in sorted(configs[0].items()) if k.startswith("CAMOU_CONFIG"))
    assert "Windows NT" in blob and "Macintosh" not in blob


@pytest.mark.parametrize(
    "code, reason",
    [
        ("errors.com.epicgames.account.invalid_account_credentials", LoginReason.WRONG_PASSWORD),
        ("errors.com.epicgames.accountportal.captcha_invalid", LoginReason.CAPTCHA),
        ("errors.com.epicgames.common.two_factor_authentication.required", None),
        ("errors.com.epicgames.accountportal.mfa_code_invalid", LoginReason.MFA_FAILED),
        ("errors.com.epicgames.account.account_locked", LoginReason.UNKNOWN),
    ],
)
def test_classify_login_error(code, reason):
    failure = classify_login_error(code)
    assert (failure.reason if failure else None) == reason


def test_gemini_watch():
    watch = GeminiErrorWatch()
    assert watch.failure() is None
    watch.feed("Retry request (1/3) - Exception: 429 RESOURCE_EXHAUSTED. {'error': ...}")
    assert watch.failure().reason == LoginReason.GEMINI_QUOTA
    watch = GeminiErrorWatch()
    watch.feed("400 INVALID_ARGUMENT. API key not valid. Please pass a valid API key.")
    assert watch.failure().reason == LoginReason.GEMINI_ERROR


def test_gemini_busy_is_named_only_after_the_captcha_fails():
    watch = GeminiErrorWatch()
    watch.feed("Retry request (1/3) - Exception: 503 UNAVAILABLE. The model is overloaded.")
    watch.feed("click at x=500 y=503 on the canvas")  # numbers alone are not errors
    assert watch.busy_hits == 1
    assert watch.failure() is None  # the solver keeps retrying, nothing to abort for
    final = watch.final_failure()
    assert final.reason == LoginReason.GEMINI_BUSY and final.retryable
    assert "перегружен" in final.message and "капча не решена" in final.message


@pytest.mark.parametrize(
    "code, text, kind",
    [
        (503, "503 UNAVAILABLE: The model is overloaded. Please try again later.", "busy"),
        (500, "500 INTERNAL: An internal error has occurred.", "busy"),
        (504, "504 DEADLINE_EXCEEDED", "busy"),
        (None, "This model is currently experiencing high demand", "busy"),
        (429, "429 RESOURCE_EXHAUSTED: quota", "quota"),
        (400, "400 INVALID_ARGUMENT: API key not valid. Please pass a valid API key.", "key"),
        (403, "403 PERMISSION_DENIED", "key"),
        (401, "401 UNAUTHENTICATED", "key"),
        (404, "404 NOT_FOUND: models/x is not found for API version v1beta", "model"),
        (400, "400 INVALID_ARGUMENT: bad schema", "other"),
        (None, "x=500 y=200", "other"),
    ],
)
def test_classify_gemini_error(code, text, kind):
    from services.epic_authorization_service import classify_gemini_error

    assert classify_gemini_error(code, text) == kind


@pytest.mark.parametrize(
    "answers, ok, calls, needle",
    [
        ([("ok", "ответ за 1.0 с")], True, 1, "ответ"),
        ([("busy", "503 UNAVAILABLE"), ("ok", "ответ за 2.0 с")], True, 2, "ответ"),
        ([("busy", "503 UNAVAILABLE")] * 3, None, 3, "перегружен"),
        ([("busy", "нет связи с Gemini: ConnectError")] * 3, None, 3, "не проверен"),
        ([("quota", "429 RESOURCE_EXHAUSTED")], None, 1, "квота"),
        ([("key", "400 INVALID_ARGUMENT: API key not valid")], False, 1, "отклонён"),
        ([("model", "404 NOT_FOUND")], False, 1, "GEMINI_MODEL"),
    ],
)
def test_check_gemini_retries_and_grades(monkeypatch, answers, ok, calls, needle):
    queue = list(answers)
    seen = []

    async def fake_probe(key, model):
        seen.append(model)
        return queue.pop(0)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(deploy, "_probe_gemini", fake_probe)
    monkeypatch.setattr(deploy.asyncio, "sleep", no_sleep)
    result, detail = asyncio.run(deploy.check_gemini_model("k", "m"))
    assert result is ok and len(seen) == calls and needle in detail


def test_check_exit_code_ignores_busy_gemini(make_settings, no_logs, monkeypatch, capsys):
    make_settings(EPIC_EMAIL="a@x.com", EPIC_PASSWORD="pw", GEMINI_API_KEY="k" * 39)

    async def busy(key, model):
        return None, "сервер Gemini сейчас перегружен"

    async def no_promotions():
        return []

    monkeypatch.setattr(deploy, "check_gemini_model", busy)
    pinned = "-".join(deploy.pinned_browser())
    monkeypatch.setattr(deploy, "browser_install_state", lambda: (pinned, True))
    monkeypatch.setattr("services.epic_games_service.get_promotions", no_promotions)
    code = asyncio.run(deploy.run_check())
    out = capsys.readouterr().out
    assert "⚠️ Gemini" in out
    assert code == deploy.EXIT_OK, out


def test_claim_captcha_failure_names_busy_gemini():
    from models import ClaimResult, ClaimStatus

    watch = GeminiErrorWatch()
    watch.feed("Exception: 503 UNAVAILABLE")
    results = [
        ClaimResult(title="A", url="", status=ClaimStatus.FAILED, detail="Не удалось пройти капчу"),
        ClaimResult(title="B", url="", status=ClaimStatus.CLAIMED),
    ]
    deploy.explain_captcha_failures(results, watch)
    assert "перегружен" in results[0].detail and results[1].detail == ""


def test_pinned_browser_file(tmp_path, monkeypatch):
    first = deploy.BROWSER_PIN_FILE.read_text("utf-8").splitlines()[0].strip()
    assert deploy.pinned_browser() == tuple(first.split("-", 1))
    sums = deploy.pinned_checksums()
    assert {"win.x86_64", "lin.x86_64", "mac.x86_64", "mac.arm64"} <= set(sums)

    pin = tmp_path / "camoufox-browser.txt"
    pin.write_bytes(b"\xef\xbb\xbf159.0-beta.43\r\n")
    monkeypatch.setattr(deploy, "BROWSER_PIN_FILE", pin)
    assert deploy.pinned_browser() == ("159.0", "beta.43")
    assert deploy.pinned_checksums() == {}
    pin.write_text("159.0-beta.43\nsha256 WIN.x86_64 " + "AB" * 32 + "\n\n")
    assert deploy.pinned_checksums() == {"win.x86_64": "ab" * 32}
    pin.write_text("159.0-beta.43\nsha256 win.x86_64 abc\n")
    with pytest.raises(deploy.BrowserProblem):
        deploy.pinned_checksums()
    pin.write_text("garbage")
    with pytest.raises(deploy.BrowserProblem):
        deploy.pinned_browser()


class FakeResponse:
    def __init__(self, chunks):
        self.chunks = chunks
        self.headers = {"content-length": str(sum(len(c) for c in chunks))}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        pass

    def iter_content(self, size):
        yield from self.chunks


def test_download_verified_checks_sha256_and_deadline(monkeypatch, tmp_path):
    import hashlib
    import time

    import requests

    payload = [b"camoufox-", b"archive"]
    good = hashlib.sha256(b"".join(payload)).hexdigest()
    seen = {}

    def fake_get(url, **kwargs):
        seen.update(kwargs)
        return FakeResponse(payload)

    monkeypatch.setattr(requests, "get", fake_get)
    with open(tmp_path / "ok.zip", "w+b") as f:
        deploy.download_verified(f, "https://x/a.zip", good, time.monotonic() + 60)
        assert f.read() == b"camoufox-archive"
    assert seen["timeout"] == deploy.DOWNLOAD_NETWORK_TIMEOUT and seen["stream"] is True

    with open(tmp_path / "bad.zip", "w+b") as f, pytest.raises(deploy.BrowserProblem) as info:
        deploy.download_verified(f, "https://x/a.zip", "0" * 64, time.monotonic() + 60)
    assert "контрольная сумма" in str(info.value)

    with open(tmp_path / "slow.zip", "w+b") as f, pytest.raises(deploy.BrowserProblem) as info:
        deploy.download_verified(f, "https://x/a.zip", good, time.monotonic() - 1)
    assert "не уложилась" in str(info.value)


def test_fetch_refuses_platform_without_checksum(monkeypatch, tmp_path):
    import requests
    from camoufox import pkgman

    pin = tmp_path / "camoufox-browser.txt"
    pin.write_text("159.0-beta.43\n")
    monkeypatch.setattr(deploy, "BROWSER_PIN_FILE", pin)
    monkeypatch.setattr(pkgman, "INSTALL_DIR", tmp_path / "browser")
    plain_get = requests.get
    monkeypatch.setattr(requests, "get", pytest.fail)
    with pytest.raises(deploy.BrowserProblem) as info:
        deploy.fetch_pinned_browser()
    assert "контрольной суммы" in str(info.value)
    assert requests.get is pytest.fail  # my timeout wrapper is removed again
    assert not (tmp_path / "browser").exists()
    monkeypatch.setattr(requests, "get", plain_get)


def test_fetch_browser_needs_no_settings(make_settings, no_logs, monkeypatch, capsys):
    make_settings()
    monkeypatch.setattr(settings_module, "SETTINGS_ERROR", settings_module.ConfigError(["broken"]))
    monkeypatch.setattr(deploy, "fetch_pinned_browser", lambda: "159.0-beta.43")
    assert deploy.main(["--fetch-browser"]) == deploy.EXIT_OK
    assert "159.0-beta.43" in capsys.readouterr().out


def test_browser_launches_from_its_own_folder(tmp_path, monkeypatch):
    """Camoufox finds its bundled fonts relative to the working directory."""
    from camoufox import pkgman

    browser_dir = tmp_path / "browser"
    browser_dir.mkdir()
    monkeypatch.setattr(pkgman, "INSTALL_DIR", browser_dir)
    seen = {}

    class FakeCamoufox:
        def __init__(self, **options):
            pass

        async def __aenter__(self):
            seen["cwd"] = os.getcwd()
            return "context"

        async def __aexit__(self, *exc):
            seen["closed"] = True

    monkeypatch.setattr("camoufox.AsyncCamoufox", FakeCamoufox)
    before = os.getcwd()

    async def scenario():
        async with deploy.BrowserSession({}) as ctx:
            assert ctx == "context"
            assert os.getcwd() == before

    asyncio.run(scenario())
    assert os.path.samefile(seen["cwd"], browser_dir)
    assert seen["closed"] and os.getcwd() == before


def test_browser_launch_timeout_is_readable(monkeypatch):
    class Hanging:
        def __init__(self, **options):
            pass

        async def __aenter__(self):
            await asyncio.sleep(30)

        async def __aexit__(self, *exc):
            pass

    monkeypatch.setattr("camoufox.AsyncCamoufox", Hanging)
    monkeypatch.setattr(deploy, "BROWSER_LAUNCH_TIMEOUT", 0.1)

    async def scenario():
        async with deploy.BrowserSession({}):
            pass

    with pytest.raises(deploy.BrowserProblem) as info:
        asyncio.run(scenario())
    assert "не запустился" in str(info.value)


def test_account_time_limit_keeps_the_games_already_done(make_settings, monkeypatch):
    import services.epic_authorization_service as auth_mod
    from models import ClaimResult, ClaimStatus, PromotionGame
    from services import epic_games_service as svc

    s = make_settings(EPIC_EMAIL="a@x.com", EPIC_PASSWORD="pw")
    monkeypatch.setattr(
        settings_module, "settings", s.model_copy(update={"TASK_TIMEOUT_SECONDS": 0.5})
    )
    games = [
        PromotionGame(title="Done Game", url="https://store.epicgames.com/en-US/p/done-game"),
        PromotionGame(title="Slow Game", url="https://store.epicgames.com/en-US/p/slow-game"),
    ]

    class Context:
        pages = [object()]

        async def new_page(self):
            return object()

    class Session:
        def __init__(self, options):
            pass

        async def __aenter__(self):
            return Context()

        async def __aexit__(self, *exc):
            return False

    class SignedIn:
        def __init__(self, page, account):
            self.failure = None

        async def invoke(self):
            return True

    class Agent(svc.EpicAgent):
        async def _ensure_logged_in(self):
            return None

        async def _claim_one(self, promo):
            if "slow" in promo.url:
                await asyncio.sleep(30)
            return ClaimResult(
                title=promo.title, url=promo.url, status=ClaimStatus.CLAIMED, detail="ok"
            )

    async def promotions():
        return games

    monkeypatch.setattr(deploy, "browser_options", lambda *a, **kw: {})
    monkeypatch.setattr(deploy, "BrowserSession", Session)
    monkeypatch.setattr(auth_mod, "EpicAuthorization", SignedIn)
    monkeypatch.setattr(svc, "EpicAgent", Agent)
    monkeypatch.setattr(svc, "get_promotions", promotions)

    report = asyncio.run(deploy.process_account(s.accounts[0], headless=True))
    assert report.logged_in
    done, cut = report.results
    assert (done.title, done.status) == ("Done Game", ClaimStatus.CLAIMED)
    assert (cut.title, cut.status) == ("Slow Game", ClaimStatus.FAILED)
    assert "TASK_TIMEOUT_SECONDS" in cut.detail
    assert "превышено время" in report.error
