from pathlib import Path

import pytest

import settings as settings_module
from settings import (
    DEFAULT_GEMINI_MODEL,
    GEMINI_ROLE_FIELDS,
    EpicAccount,
    ProxyError,
    env_files,
    load_settings,
    parse_proxy,
)

MANAGED_VARS = [
    "EPIC_EMAIL",
    "EPIC_PASSWORD",
    "EPIC_ACCOUNTS",
    "EPIC_TOTP_SECRET",
    "EPIC_PROXY",
    "MAIL_USER",
    "MAIL_APP_PASSWORD",
    "MAIL_IMAP_HOST",
    "MAIL_IMAP_PORT",
    "GEMINI_API_KEY",
    "GEMINI_MODEL",
    "HEADLESS",
    "RECORD_VIDEO",
    "ENABLE_APSCHEDULER",
    "CRON_SCHEDULE",
    "SCHEDULE_TIMEZONE",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "TASK_TIMEOUT_SECONDS",
    *GEMINI_ROLE_FIELDS,
]


@pytest.fixture
def clean_env(monkeypatch):
    for name in MANAGED_VARS:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def write_env(path: Path, text: str, bom: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))
    return path


def test_env_files_order(tmp_path):
    files = env_files(repo_root=tmp_path / "repo", home=tmp_path / "home")
    assert files == (
        tmp_path / "repo" / "docker" / ".env",
        tmp_path / "repo" / ".env",
        tmp_path / "home" / ".env",
    )
    assert env_files(repo_root=tmp_path, home=None) == (
        tmp_path / "docker" / ".env",
        tmp_path / ".env",
    )


def test_env_priority_and_bom(clean_env, tmp_path):
    docker = write_env(
        tmp_path / "docker.env",
        "EPIC_EMAIL=docker@example.com\nEPIC_PASSWORD=p1\nCRON_SCHEDULE=1 1 * * *\n"
        "SCHEDULE_TIMEZONE=Europe/Moscow\nTELEGRAM_CHAT_ID=1\n",
    )
    root = write_env(
        tmp_path / "root.env", "EPIC_EMAIL=root@example.com\nCRON_SCHEDULE=2 2 * * *\n"
    )
    home = write_env(tmp_path / "home.env", "CRON_SCHEDULE=3 3 * * *\n", bom=True)
    clean_env.setenv("SCHEDULE_TIMEZONE", "UTC")

    s = load_settings([docker, root, home])

    assert s.EPIC_EMAIL == "root@example.com"
    assert s.CRON_SCHEDULE == "3 3 * * *"  # BOM did not break the first key
    assert s.SCHEDULE_TIMEZONE == "UTC"  # real environment beats every file
    assert s.TELEGRAM_CHAT_ID == "1"


def test_defaults(clean_env):
    s = load_settings([])
    assert s.CRON_SCHEDULE == "10 4,16 * * *"
    assert s.HEADLESS is True
    assert s.RECORD_VIDEO is False
    assert s.MAIL_IMAP_HOST == "imap.gmail.com"
    assert s.MAIL_IMAP_PORT == 993
    assert s.TASK_TIMEOUT_SECONDS == 900


def test_missing_key_is_a_problem_not_an_exception(clean_env):
    clean_env.setenv("EPIC_EMAIL", "a@example.com")
    clean_env.setenv("EPIC_PASSWORD", "secret-pass")
    s = load_settings([])
    problems = s.problems()
    assert any("GEMINI_API_KEY" in p for p in problems)
    assert s.problems(need_gemini=False) == []


def test_no_accounts_problem(clean_env):
    clean_env.setenv("GEMINI_API_KEY", "k" * 20)
    problems = load_settings([]).problems()
    assert len(problems) == 1 and "EPIC_EMAIL" in problems[0]


def test_gemini_model_applies_to_every_role(clean_env):
    clean_env.setenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    s = load_settings([])
    for name in GEMINI_ROLE_FIELDS:
        assert getattr(s, name) == "gemini-3.5-flash-lite"
    assert s.gemini_models == ["gemini-3.5-flash-lite"]


def test_role_override_and_default(clean_env):
    clean_env.setenv("IMAGE_CLASSIFIER_MODEL", "gemini-3.8-flash")
    s = load_settings([])
    assert s.IMAGE_CLASSIFIER_MODEL == "gemini-3.8-flash"
    assert s.CHALLENGE_CLASSIFIER_MODEL == DEFAULT_GEMINI_MODEL
    assert s.gemini_models == [DEFAULT_GEMINI_MODEL, "gemini-3.8-flash"]


def test_retired_models_never_used(clean_env, tmp_path):
    old_template = write_env(
        tmp_path / "old.env",
        "".join(f"{name}=gemini-2.5-flash\n" for name in GEMINI_ROLE_FIELDS)
        + "SPATIAL_PATH_REASONER_MODEL=gemini-2.5-pro\n",
    )
    s = load_settings([old_template])
    for name in GEMINI_ROLE_FIELDS:
        assert not getattr(s, name).startswith("gemini-2.5-"), name
    assert len(s.replaced_models) == 4

    s = load_settings([])
    for name in GEMINI_ROLE_FIELDS:
        assert getattr(s, name) == DEFAULT_GEMINI_MODEL


def test_placeholder_settings_have_no_dead_models():
    s = settings_module.EpicSettings.model_construct()
    for name in GEMINI_ROLE_FIELDS:
        assert getattr(s, name) == DEFAULT_GEMINI_MODEL


def test_single_account_with_totp_and_mail(clean_env):
    clean_env.setenv("EPIC_EMAIL", " me@gmail.com ")
    clean_env.setenv("EPIC_PASSWORD", "pw")
    clean_env.setenv("EPIC_TOTP_SECRET", "jbsw y3dp ehpk 3pxp")
    clean_env.setenv("MAIL_APP_PASSWORD", "abcd efgh ijkl mnop")
    s = load_settings([])
    (account,) = s.accounts
    assert account.email == "me@gmail.com"
    assert s.totp_for(account) == "JBSWY3DPEHPK3PXP"
    mail = s.mail_for(account)
    assert mail.user == "me@gmail.com"
    assert mail.password == "abcdefghijklmnop"
    assert (mail.host, mail.port) == ("imap.gmail.com", 993)


def test_epic_accounts_fallbacks(clean_env):
    clean_env.setenv("EPIC_TOTP_SECRET", "JBSWY3DPEHPK3PXP")
    clean_env.setenv("MAIL_APP_PASSWORD", "global pass")
    clean_env.setenv("MAIL_IMAP_HOST", "imap.example.com")
    clean_env.setenv(
        "EPIC_ACCOUNTS",
        '[{"email":"a@x.com","password":"1"},'
        '{"email":"b@x.com","password":"2","totp_secret":"ab cd ef gh ij kl mn op",'
        '"mail_user":"box@x.com","mail_app_password":"own pass","mail_imap_host":"imap.x.com"}]',
    )
    s = load_settings([])
    a, b = s.accounts
    assert s.totp_for(a) is None  # the global TOTP secret belongs to EPIC_EMAIL only
    assert s.totp_for(b) == "ABCDEFGHIJKLMNOP"
    ma, mb = s.mail_for(a), s.mail_for(b)
    assert (ma.user, ma.password, ma.host) == ("a@x.com", "globalpass", "imap.example.com")
    assert (mb.user, mb.password, mb.host) == ("box@x.com", "ownpass", "imap.x.com")


def test_mail_user_global_fallback(clean_env):
    clean_env.setenv("MAIL_USER", "shared@x.com")
    clean_env.setenv("MAIL_APP_PASSWORD", "p")
    clean_env.setenv("EPIC_ACCOUNTS", '[{"email":"a@x.com","password":"1"}]')
    s = load_settings([])
    assert s.mail_for(s.accounts[0]).user == "shared@x.com"


def test_no_mail_without_password(clean_env):
    clean_env.setenv("EPIC_EMAIL", "a@x.com")
    clean_env.setenv("EPIC_PASSWORD", "1")
    s = load_settings([])
    assert s.mail_for(s.accounts[0]) is None


def test_epic_accounts_typo_does_not_leak_password(clean_env):
    clean_env.setenv("EPIC_ACCOUNTS", '[{"email":"a@x.com","Password":"Hunter2-secret"}]')
    s = load_settings([])
    problems = s.problems(need_gemini=False)
    text = "\n".join(problems)
    assert "Hunter2-secret" not in text
    assert "EPIC_ACCOUNTS[0].password" in text
    assert "EPIC_ACCOUNTS[0].Password" in text
    assert s.accounts == []


def test_epic_accounts_broken_json(clean_env):
    clean_env.setenv("EPIC_ACCOUNTS", '[{"email":"a@x.com","password":"Hunter2-secret"')
    problems = load_settings([]).problems(need_gemini=False)
    assert len(problems) == 1
    assert "битый JSON" in problems[0] and "Hunter2-secret" not in problems[0]


def test_bad_types_raise_config_error_without_values(clean_env):
    clean_env.setenv("TASK_TIMEOUT_SECONDS", "Hunter2-secret")
    with pytest.raises(settings_module.ConfigError) as info:
        load_settings([])
    assert info.value.lines == ["TASK_TIMEOUT_SECONDS: ожидается целое число"]


def test_schedule_validation(clean_env):
    clean_env.setenv("EPIC_EMAIL", "a@x.com")
    clean_env.setenv("EPIC_PASSWORD", "1")
    clean_env.setenv("CRON_SCHEDULE", "99 * *")
    s = load_settings([])
    assert s.problems(need_gemini=False) == []
    assert any("CRON_SCHEDULE" in p for p in s.problems(need_gemini=False, need_schedule=True))

    clean_env.setenv("CRON_SCHEDULE", "10 4,16 * * *")
    clean_env.setenv("SCHEDULE_TIMEZONE", "Mars/Olympus")
    s = load_settings([])
    assert any("SCHEDULE_TIMEZONE" in p for p in s.problems(need_gemini=False))


def test_only_email_without_password(clean_env):
    clean_env.setenv("EPIC_EMAIL", "a@x.com")
    problems = load_settings([]).problems(need_gemini=False)
    assert problems == ["задан только один из EPIC_EMAIL/EPIC_PASSWORD — не хватает EPIC_PASSWORD"]


@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("http://host:8080", {"server": "http://host:8080"}),
        (
            "socks5://user:p%40ss%3Aword@10.0.0.1:1080",
            {"server": "socks5://10.0.0.1:1080", "username": "user", "password": "p@ss:word"},
        ),
        ("//host:3128", {"server": "http://host:3128"}),
        ("123.45.67.89:8080", {"server": "http://123.45.67.89:8080"}),
        ("localhost:8080", {"server": "http://localhost:8080"}),
        (
            "user:pw@host:3128",
            {"server": "http://host:3128", "username": "user", "password": "pw"},
        ),
        ("HTTP://Proxy.Example.com:3128/", {"server": "http://proxy.example.com:3128"}),
        ("http://[::1]:3128", {"server": "http://[::1]:3128"}),
    ],
)
def test_parse_proxy(raw, expected):
    assert parse_proxy(raw) == expected


@pytest.mark.parametrize(
    "raw, reason",
    [
        ("not a proxy", "недопустимые символы"),
        ("http://:80", "не указан адрес"),
        ("http://u:Hunter2-secret@host:99999", "порт"),
        ("http://u:Hunter2-secret@host:0", "порт"),
        ("http://u:Hunter2-secret@host:abc", "порт"),
        ("http://u:Hunter2-secret@[::1", "IPv6"),
        ("ftp://host:21", "схема"),
        ("http://host:3128/path?x=1", "пути"),
    ],
)
def test_parse_proxy_rejects(raw, reason):
    with pytest.raises(ProxyError, match=reason) as info:
        parse_proxy(raw)
    assert "Hunter2" not in str(info.value)


@pytest.mark.parametrize(
    "raw",
    ["123.45.67.89:8080", "user:pw@host:3128", "localhost:8080"],
)
def test_bare_proxy_is_used_not_ignored(clean_env, raw):
    clean_env.setenv("EPIC_EMAIL", "a@x.com")
    clean_env.setenv("EPIC_PASSWORD", "1")
    clean_env.setenv("EPIC_PROXY", raw)
    s = load_settings([])
    assert s.proxy_for(s.accounts[0])["server"].startswith("http://")


@pytest.mark.parametrize(
    "raw, reason",
    [
        ("not a proxy", "недопустимые символы"),
        ("http://:80", "не указан адрес"),
        ("http://u:Hunter2-secret@host:99999", "порт должен быть числом от 1 до 65535"),
        ("http://u:Hunter2-secret@[::1", "IPv6"),
    ],
)
def test_bad_epic_proxy_is_a_config_error(clean_env, raw, reason):
    clean_env.setenv("EPIC_EMAIL", "a@x.com")
    clean_env.setenv("EPIC_PASSWORD", "1")
    clean_env.setenv("EPIC_PROXY", raw)
    with pytest.raises(settings_module.ConfigError) as info:
        load_settings([])
    (line,) = info.value.lines
    assert line.startswith("EPIC_PROXY: неверный прокси — ") and reason in line
    assert "host:3128" in line  # the format example
    assert "Hunter2" not in line


def test_bad_account_proxy_names_the_field(clean_env):
    clean_env.setenv(
        "EPIC_ACCOUNTS",
        '[{"email":"a@x.com","password":"1"},'
        '{"email":"b@x.com","password":"2","proxy":"u:Hunter2-secret@host:99999"}]',
    )
    s = load_settings([])
    problems = s.problems(need_gemini=False)
    assert len(problems) == 1
    assert problems[0].startswith("EPIC_ACCOUNTS[1].proxy: неверный прокси — порт")
    assert "Hunter2" not in problems[0]


@pytest.mark.parametrize(
    "name, value, expected",
    [
        ("TASK_TIMEOUT_SECONDS", "5", "TASK_TIMEOUT_SECONDS: должно быть числом не меньше 60"),
        ("TASK_TIMEOUT_SECONDS", "90.5", "TASK_TIMEOUT_SECONDS: ожидается целое число"),
        ("HEADLESS", "maybe", "HEADLESS: ожидается логическое значение: true или false"),
        ("MAIL_IMAP_PORT", "imap", "MAIL_IMAP_PORT: ожидается целое число"),
    ],
)
def test_settings_errors_are_russian(clean_env, name, value, expected):
    clean_env.setenv(name, value)
    with pytest.raises(settings_module.ConfigError) as info:
        load_settings([])
    assert info.value.lines == [expected]


def test_unknown_error_kind_has_a_readable_fallback():
    from settings import _explain_error_kind

    assert _explain_error_kind("weird_kind", {}) == (
        "недопустимое значение (код проверки: weird_kind)"
    )
    assert _explain_error_kind("value_error", {"error": ValueError("Hunter2")}) == (
        "недопустимое значение (код проверки: value_error)"
    )


def test_account_rejects_unknown_fields():
    with pytest.raises(Exception):
        EpicAccount.model_validate({"email": "a@x.com", "password": "1", "pasword": "2"})
