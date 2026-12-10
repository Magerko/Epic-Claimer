import os
import time

import pytest
from loguru import logger

from utils import init_log, mask_email, prune_old_files, redact, register_secret, short_error


@pytest.mark.parametrize(
    "email, masked",
    [
        ("player@example.com", "pl***@example.com"),
        ("a@x.com", "a***@x.com"),
        ("  bob.smith@mail.ru ", "bo***@mail.ru"),
        ("", ""),
        (None, ""),
        ("no-at-sign", "no***"),
    ],
)
def test_mask_email(email, masked):
    assert mask_email(email) == masked


def test_redact_url_credentials():
    text = "Failed to connect to proxy: socks5://alice:s3cr3t@10.1.2.3:1080 (timeout)"
    out = redact(text)
    assert "alice" not in out and "s3cr3t" not in out
    assert "socks5://***:***@10.1.2.3:1080" in out


def test_redact_telegram_token_and_google_keys():
    token = "1234567890:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw1"
    out = redact(f"POST https://api.telegram.org/bot{token}/sendMessage failed")
    assert token not in out
    assert "AQ.FAKEfakeFAKEfakeFAKEfakeFAKEfake0" not in redact(
        "key=AQ.FAKEfakeFAKEfakeFAKEfakeFAKEfake0 rejected"
    )
    assert "AIza" not in redact("key AIzaSyA1234567890abcdefghijklmnopqrstu")


def test_redact_registered_secrets_and_emails():
    register_secret("Hunter2-very-secret")
    register_secret("owner.mail@example.org", replacement="ow***@example.org")
    out = redact("login owner.mail@example.org with Hunter2-very-secret failed")
    assert out == "login ow***@example.org with *** failed"
    register_secret("ab")  # too short to be meaningful, must be ignored
    assert redact("ab cd") == "ab cd"


def test_redact_email_ignores_case():
    register_secret("Name.Surname@Gmail.com", replacement="Na***@Gmail.com")
    out = redact("user name.surname@gmail.com and NAME.SURNAME%40GMAIL.COM")
    assert "surname" not in out.lower()


def test_redact_escaped_password_forms():
    secret = 'p"a&ss w<o>rd/\\é'
    register_secret(secret)
    import html
    import json
    from urllib.parse import quote, quote_plus

    for form in (
        json.dumps(secret)[1:-1],
        json.dumps(secret, ensure_ascii=False)[1:-1],
        html.escape(secret),
        quote(secret, safe=""),
        quote_plus(secret),
    ):
        assert redact(f"value={form};") == "value=***;", form


def test_redact_short_secret_threshold():
    register_secret("q7")
    assert redact("q7 here") == "q7 here"
    register_secret("z9k")
    assert redact("pw z9k here") == "pw *** here"


@pytest.mark.parametrize(
    "text, leaked",
    [
        ("http://user:p@ss@proxy.local:8080/x", ("user", "p@ss", "ss@")),
        ("socks5://:Pa55word@10.0.0.1:1080", ("Pa55word",)),
        ("https://onlyuser@host.example/path", ("onlyuser",)),
    ],
)
def test_redact_url_userinfo_edge_cases(text, leaked):
    out = redact(text)
    for part in leaked:
        assert part not in out, out
    assert "***:***@" in out


def test_redact_keeps_plain_urls():
    url = "https://store.epicgames.com/en-US/p/game?x=1"
    assert redact(url) == url
    assert redact("see https://a.example and b@c.example") == (
        "see https://a.example and b@c.example"
    )


def test_short_error_is_redacted_and_short():
    register_secret("pw-xyz-123456")
    err = RuntimeError("bad pw-xyz-123456 " + "x" * 500)
    text = short_error(err, limit=60)
    assert "pw-xyz-123456" not in text
    assert text.startswith("RuntimeError: bad ***")
    assert len(text) == 60


def test_log_scrubs_messages_and_tracebacks(tmp_path, capsys):
    register_secret("Tr4ceback-Secret-9")
    log_file = tmp_path / "runtime.log"
    init_log(level="DEBUG", tz="UTC", runtime=log_file)
    try:
        raise ValueError("proxy http://u:Tr4ceback-Secret-9@h:1 down")
    except ValueError:
        logger.exception("crash with Tr4ceback-Secret-9")
    logger.remove()
    content = log_file.read_text("utf-8") + capsys.readouterr().out
    assert "Tr4ceback-Secret-9" not in content
    assert "ValueError" in content  # traceback is still there, only scrubbed


def test_prune_old_files(tmp_path):
    old_dir = tmp_path / "shots" / "claim"
    old_dir.mkdir(parents=True)
    old_file = old_dir / "old.png"
    new_file = tmp_path / "shots" / "new.png"
    old_file.write_text("x")
    new_file.write_text("y")
    past = time.time() - 15 * 86400
    os.utime(old_file, (past, past))

    removed = prune_old_files([tmp_path / "shots", tmp_path / "missing"], days=14)

    assert removed == 1
    assert not old_file.exists() and not old_dir.exists()
    assert new_file.exists()
