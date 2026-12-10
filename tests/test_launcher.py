import io
import plistlib
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath as P
from zoneinfo import ZoneInfo

import pytest
from dotenv import dotenv_values
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

import autostart
import launcher

HARD_PASSWORDS = [
    "simple",
    "pa#ss word",
    "it's \"quoted\"",
    "dollar$ and ${HOME} and $${X}",
    "back\\slash\\\\ and \\n",
    "пароль-Ёж 🙂 #не комментарий",
    "trailing#",
    "a=b=c",
    "  inner  spaces  ",
    "x${EPIC_CLAIMER_LITERAL_DOLLAR:-$}y",
    "`backtick` & | < > ; ( )",
    "%PATH% !bang!",
]


def _expected(value):
    return value.strip()


@pytest.mark.parametrize("password", HARD_PASSWORDS)
def test_env_round_trip_dotenv(tmp_path, password, monkeypatch):
    monkeypatch.setenv("HOME", "SHOULD-NOT-LEAK")
    path = tmp_path / ".env"
    launcher.write_env(path, {"EPIC_EMAIL": "a@b.c", "EPIC_PASSWORD": password})
    assert dotenv_values(path, encoding="utf-8-sig")["EPIC_PASSWORD"] == password
    assert launcher.read_env(path)["EPIC_PASSWORD"] == password


@pytest.mark.parametrize("password", HARD_PASSWORDS)
def test_env_round_trip_pydantic_settings(tmp_path, password):
    class S(BaseSettings):
        model_config = SettingsConfigDict(
            env_file=str(tmp_path / ".env"), env_file_encoding="utf-8-sig", extra="ignore"
        )
        EPIC_PASSWORD: SecretStr
        GEMINI_API_KEY: SecretStr

    launcher.write_env(
        tmp_path / ".env", {"EPIC_PASSWORD": password, "GEMINI_API_KEY": "AIza-" + password}
    )
    s = S()
    assert s.EPIC_PASSWORD.get_secret_value() == password
    assert s.GEMINI_API_KEY.get_secret_value() == "AIza-" + password


def test_env_reads_bom_and_rejects_newline(tmp_path):
    path = tmp_path / ".env"
    path.write_bytes(b"\xef\xbb\xbfEPIC_EMAIL=x@y.z\n")
    assert launcher.read_env(path) == {"EPIC_EMAIL": "x@y.z"}
    with pytest.raises(ValueError):
        launcher.dotenv_quote("a\nb")


@pytest.mark.skipif(launcher.IS_WINDOWS, reason="POSIX permissions")
def test_env_mode_600(tmp_path):
    launcher.write_env(tmp_path / ".env", {"A": "b"})
    assert (tmp_path / ".env").stat().st_mode & 0o777 == 0o600


def test_masking():
    assert launcher.mask_secret("AIzaSecretKey") == "********"
    assert launcher.mask_secret("") == ""
    assert launcher.mask_email("player@example.com") == "pl****@example.com"
    assert launcher.mask_email("a@b.c") == "a*@b.c"
    assert launcher.mask_value("EPIC_PASSWORD", "hunter2") == "********"
    assert launcher.mask_value("TELEGRAM_CHAT_ID", "12345") == "12345"


def test_default_home_per_platform(monkeypatch):
    env = {"LOCALAPPDATA": r"C:\Users\x\AppData\Local"}
    assert launcher.default_home("win32", env) == Path(env["LOCALAPPDATA"]) / "Epic-Claimer"
    assert launcher.default_home("linux", {"XDG_DATA_HOME": "/x"}) == Path("/x/epic-claimer")
    mac = launcher.default_home("darwin", {})
    assert mac.parts[-3:] == ("Library", "Application Support", "Epic-Claimer")
    monkeypatch.setenv("EPIC_CLAIMER_HOME", "/custom")
    assert launcher.resolve_home(None) == Path("/custom").resolve()


def _feed(monkeypatch, answers):
    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(answers) + "\n"))


def test_wizard_totp_and_telegram(monkeypatch, capsys):
    _feed(
        monkeypatch,
        [
            "me@example.com",
            "p#ss ${w}ord",
            "AIzaFAKEKEY",
            "2",
            "abc1 0000",  # digits 0, 1 are not base32
            "8989",
            "jbsw y3dp ehpk 3pxp",
            "12345:TOKEN",
            "777",
        ],
    )
    values = launcher.run_wizard({})
    out = capsys.readouterr().out
    assert values["EPIC_EMAIL"] == "me@example.com"
    assert values["EPIC_PASSWORD"] == "p#ss ${w}ord"
    assert values["EPIC_TOTP_SECRET"] == "JBSWY3DPEHPK3PXP"
    assert values["TELEGRAM_CHAT_ID"] == "777"
    for secret in ("p#ss", "AIzaFAKEKEY", "JBSWY3DP", "12345:TOKEN"):
        assert secret not in out


def test_wizard_mail_2fa_for_non_gmail(monkeypatch):
    _feed(
        monkeypatch,
        ["me@example.com", "pw", "AIzaK", "3", "abcd efgh ijkl mnop", "box@gmail.com", ""],
    )
    values = launcher.run_wizard({})
    assert values["MAIL_APP_PASSWORD"] == "abcdefghijklmnop"
    assert values["MAIL_USER"] == "box@gmail.com"
    assert "TELEGRAM_BOT_TOKEN" not in values and "EPIC_TOTP_SECRET" not in values


def test_wizard_rerun_keeps_values_on_enter(monkeypatch, capsys):
    old = {
        "EPIC_EMAIL": "me@gmail.com",
        "EPIC_PASSWORD": "oldpw",
        "GEMINI_API_KEY": "AIzaOLD",
        "MAIL_APP_PASSWORD": "abcdefghijklmnop",
        "TELEGRAM_BOT_TOKEN": "1:T",
        "TELEGRAM_CHAT_ID": "9",
        "CUSTOM": "keep",
    }
    _feed(monkeypatch, ["", "", "", "", "", "", ""])
    values = launcher.run_wizard(old)
    out = capsys.readouterr().out
    assert values == old
    assert "me*@gmail.com" in out and "oldpw" not in out and "abcdefghijklmnop" not in out


def test_wizard_clear_telegram_with_dash(monkeypatch):
    old = {
        "EPIC_EMAIL": "a@b.c",
        "EPIC_PASSWORD": "x",
        "GEMINI_API_KEY": "AIza",
        "TELEGRAM_BOT_TOKEN": "1:T",
        "TELEGRAM_CHAT_ID": "9",
    }
    _feed(monkeypatch, ["", "", "", "", "-"])
    values = launcher.run_wizard(old)
    assert "TELEGRAM_BOT_TOKEN" not in values and "TELEGRAM_CHAT_ID" not in values


def test_is_configured():
    assert not launcher.is_configured({"EPIC_EMAIL": "a@b.c"})
    assert launcher.is_configured({"EPIC_EMAIL": "a", "EPIC_PASSWORD": "b", "GEMINI_API_KEY": "c"})


# ---------------------------------------------------------------- browser


def test_browser_already_present_skips_fetch():
    calls = []
    assert launcher.ensure_browser(check=lambda: True, runner=lambda cmd: calls.append(cmd) or 0)
    assert calls == []


def test_browser_missing_runs_fetch_once_and_rechecks(capsys):
    state = {"ready": False}
    calls = []

    def runner(cmd):
        calls.append(cmd)
        state["ready"] = True
        return 0

    assert launcher.ensure_browser(check=lambda: state["ready"], runner=runner)
    assert len(calls) == 1
    assert "1,3 ГБ" in capsys.readouterr().out


def test_browser_fetch_failure():
    assert not launcher.ensure_browser(check=lambda: False, runner=lambda cmd: 1)


def test_browser_fetch_command_uses_pinned_flag():
    assert launcher.browser_fetch_command()[-2:] == [str(launcher.DEPLOY), "--fetch-browser"]


# ---------------------------------------------------------------- autostart

JOB = autostart.Job(
    python=P("/home/u/my data/venv/bin/python"),
    script=P("/srv/Epic Claimer/app/launcher.py"),
    home=P("/home/u/my data"),
    workdir=P("/srv/Epic Claimer"),
)
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


def test_local_times_conversion():
    msk = ZoneInfo("Europe/Moscow")  # UTC+3
    assert autostart.local_times(now=NOW, tz=msk) == [(7, 10), (19, 10)]
    assert autostart.local_times(now=NOW, tz=timezone.utc) == [(4, 10), (16, 10)]
    ny = ZoneInfo("America/New_York")  # UTC-5 in December
    assert autostart.local_times(now=NOW, tz=ny) == [(11, 10), (23, 10)]
    india = ZoneInfo("Asia/Kolkata")  # UTC+5:30
    assert autostart.local_times(now=NOW, tz=india) == [(9, 40), (21, 40)]
    summer = datetime(2026, 7, 1, tzinfo=timezone.utc)
    assert autostart.local_times(now=summer, tz=ny) == [(0, 10), (12, 10)]


def test_next_run():
    msk = ZoneInfo("Europe/Moscow")
    now = datetime(2026, 12, 10, 20, 0, tzinfo=msk)
    assert autostart.next_run([(7, 10), (19, 10)], now) == datetime(2026, 12, 11, 7, 10, tzinfo=msk)


def test_windows_spec():
    ps = autostart.powershell_command(autostart.WINDOWS_REGISTER_PS)
    assert ps[:4] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy"]
    assert ps[-2] == "-EncodedCommand" and ps[-1].isascii()
    for flag in (
        "-StartWhenAvailable",
        "-Hidden",
        "-AllowStartIfOnBatteries",
        "Register-ScheduledTask",
    ):
        assert flag in autostart.WINDOWS_REGISTER_PS
    job = autostart.Job(
        python=Path(r"E:\x y\venv\Scripts\python.exe"),
        script=Path(r"C:\Users\Я\Рабочий стол\Epic-Claimer\app\launcher.py"),
        home=Path(r"C:\Users\Я\AppData\Local\Epic-Claimer"),
        workdir=Path(r"C:\Users\Я\Рабочий стол\Epic-Claimer"),
    )
    env = autostart.windows_env(job, [(7, 10), (19, 10)], name="T")
    assert env["EC_TIMES"] == "07:10,19:10" and env["EC_TASK"] == "T"
    assert env["EC_ARGS"].endswith("run --quiet")
    assert '"C:\\Users\\Я\\Рабочий стол\\Epic-Claimer\\app\\launcher.py"' in env["EC_ARGS"]


def test_systemd_units():
    service = autostart.systemd_service_text(JOB)
    assert (
        'ExecStart="/home/u/my data/venv/bin/python" "/srv/Epic Claimer/app/launcher.py"' in service
    )
    assert '"--home" "/home/u/my data" "run" "--quiet"' in service
    assert 'Environment="EPIC_CLAIMER_HOME=/home/u/my data"' in service
    timer = autostart.systemd_timer_text()
    assert "OnCalendar=*-*-* 16:10:00 UTC" in timer and "OnCalendar=*-*-* 04:10:00 UTC" in timer
    assert "Persistent=true" in timer and "WantedBy=timers.target" in timer


def test_cron_lines_and_merge():
    lines = autostart.cron_lines(JOB, [(7, 10), (19, 10)])
    assert lines[0].startswith("10 7 * * * cd '/srv/Epic Claimer' && ")
    assert "'/home/u/my data/venv/bin/python'" in lines[0] and lines[1].startswith("10 19 ")
    merged = autostart.merge_crontab("MAILTO=x\n" + lines[0] + "\n", lines)
    assert merged.count(autostart.CRON_MARK) == 2 and merged.startswith("MAILTO=x\n")
    assert autostart.strip_crontab(merged) == "MAILTO=x\n"
    assert autostart.strip_crontab(lines[0] + "\n") == ""


def test_launchd_plist():
    data = plistlib.loads(autostart.launchd_plist(JOB, [(7, 10), (19, 10)], P("/tmp/log")))
    assert data["Label"] == "com.epic-claimer"
    assert data["ProgramArguments"][-2:] == ["run", "--quiet"]
    assert data["StartCalendarInterval"] == [{"Hour": 7, "Minute": 10}, {"Hour": 19, "Minute": 10}]
    assert data["EnvironmentVariables"]["EPIC_CLAIMER_HOME"] == "/home/u/my data"


def test_main_ctrl_c(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("EPIC_CLAIMER_HOME", str(tmp_path))

    def boom(args, home):
        raise KeyboardInterrupt

    monkeypatch.setattr(launcher, "dispatch", boom)
    monkeypatch.setattr(launcher, "setup_console", lambda: None)
    assert launcher.main(["check"]) == 130
    assert "Остановлено" in capsys.readouterr().out


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("EPIC_CLAIMER_HOME", "EPIC_CLAIMER_ALIVE", "EPIC_CLAIMER_PAUSE", "XDG_DATA_HOME"):
        monkeypatch.delenv(name, raising=False)


def test_secret_prompt_warns_when_input_is_visible(monkeypatch, capsys):
    _feed(monkeypatch, ["s3cret"])
    assert launcher.ask_secret("Пароль") == "s3cret"
    out = capsys.readouterr().out
    assert "будет виден на экране" in out and "s3cret" not in out


def test_secret_prompt_hidden_on_tty(monkeypatch, capsys):
    class Tty(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr("sys.stdin", Tty())
    monkeypatch.setattr(launcher.getpass, "getpass", lambda prompt: "s3cret")
    assert launcher.ask_secret("Пароль") == "s3cret"
    assert "виден" not in capsys.readouterr().out
