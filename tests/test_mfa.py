import asyncio
import email
import imaplib
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import format_datetime
from pathlib import Path

import pytest

from services import mfa
from services.mfa import (
    MfaError,
    code_from_message,
    extract_code,
    fetch_latest_code,
    is_epic_sender,
    is_valid_totp_secret,
    message_text,
    totp_code,
    totp_seconds_left,
    wait_for_mail_code,
)
from settings import MailConfig

FIXTURES = Path(__file__).parent / "fixtures" / "mail"

# RFC 6238 test secret "12345678901234567890" (ASCII) in base32
RFC_SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"


def test_totp_rfc6238_vectors():
    # RFC 6238 SHA1 vectors truncated to six digits
    assert totp_code(RFC_SECRET, at=59) == "287082"
    assert totp_code(RFC_SECRET, at=1111111109) == "081804"
    assert totp_code(RFC_SECRET, at=1234567890) == "005924"


def test_totp_secret_normalization():
    spaced = "gezd gnbv gy3t qojq gezd gnbv gy3t qojq"
    assert totp_code(spaced, at=59) == "287082"
    assert is_valid_totp_secret(spaced)
    assert is_valid_totp_secret("JBSWY3DPEHPK3PXP")
    assert not is_valid_totp_secret("not-base32-!!!")
    assert not is_valid_totp_secret("ABC")
    assert not is_valid_totp_secret(None)


def test_totp_seconds_left():
    assert totp_seconds_left(at=60) == 30
    assert totp_seconds_left(at=88.5) == pytest.approx(1.5)


def test_fresh_totp_waits_at_window_end(monkeypatch):
    clock = {"t": 88.0}
    slept = []

    async def fake_sleep(s):
        slept.append(s)
        clock["t"] += s

    monkeypatch.setattr(mfa.time, "time", lambda: clock["t"])
    monkeypatch.setattr(mfa.asyncio, "sleep", fake_sleep)
    code = asyncio.run(mfa.fresh_totp_code(RFC_SECRET))
    assert slept and slept[0] == pytest.approx(2.5)
    assert code == totp_code(RFC_SECRET, at=90.5)


SAMPLES = [
    # plain English text
    (
        "Your Epic Games security code",
        "Hello,\n\nHere is your two-factor sign in code:\n\n482915\n\n"
        "This code expires in 15 minutes. Epic Games, Inc. 620 Crossroads Blvd, Cary, NC 27518",
        "482915",
    ),
    # HTML with colors, years and a ZIP-like number around the code
    (
        "Epic Games - Sign-in code",
        """<html><head><style>.a{color:#123456} td{width:600px}</style></head>
        <body><table><tr><td style="color:#654321">Your sign-in security code</td></tr>
        <tr><td><div style="font-size:32px;letter-spacing:8px"><b>739 012</b></div></td></tr>
        <tr><td>&copy; 2026, Epic Games, Inc. 275180 Cary</td></tr></table></body></html>""",
        "739012",
    ),
    # Russian HTML, code in its own block
    (
        "Код безопасности Epic Games",
        "<div>Здравствуйте!</div><p>Ваш код для входа:</p><h1>604217</h1>"
        "<p>Если вы не входили в аккаунт, смените пароль.</p><p>© 2026 Epic Games</p>",
        "604217",
    ),
    # German, code in subject
    ("Ihr Sicherheitscode: 551093", "<p>Verwenden Sie den Code aus dem Betreff.</p>", "551093"),
    # code with non-breaking space inside text
    ("Epic Games", "Your code is&nbsp;918273.&nbsp;Do not share it.", "918273"),
]


@pytest.mark.parametrize("subject, body, expected", SAMPLES)
def test_extract_code_samples(subject, body, expected):
    assert extract_code(subject, body) == expected


def test_extract_code_none_when_absent():
    assert extract_code("Welcome to Epic", "<p>No codes here, call 555-1234 in 2026.</p>") is None
    assert extract_code("", "") is None


def test_extract_code_ignores_unlabelled_noise():
    body = "Order 123456 and invoice 654321 were processed."
    assert extract_code("Receipt", body) is None


def test_real_epic_letter_fixture():
    files = sorted(FIXTURES.glob("*.eml"))
    if not files:
        pytest.skip("no captured Epic letter")
    for path in files:
        # A real letter (Russian, HTML only) with the code, names and addresses replaced.
        msg = email.message_from_bytes(path.read_bytes())
        assert is_epic_sender(msg.get("From"))
        assert code_from_message(msg) == "123456", path.name
        assert extract_code(None, message_text(msg)) == "123456"  # without the subject too


@pytest.mark.parametrize(
    "header, ok",
    [
        ("Epic Games <help@acct.epicgames.com>", True),
        ("Epic Games <noreply@acct-auth.epicgames.com>", True),  # the real sender
        ("noreply@epicgames.com", True),
        ("Phisher <help@epicgames.com.evil.io>", False),
        ("someone@notepicgames.com", False),
        ("", False),
    ],
)
def test_is_epic_sender(header, ok):
    assert is_epic_sender(header) is ok


GMAIL_PASS = (
    "mx.google.com; dkim=pass header.i=@fbl.zetaglobal.net header.s=v2 header.b=AAAA; "
    "dkim=pass header.i=@acct.epicgames.com header.s=v2 header.b=BBBB; spf=pass "
    'smtp.mailfrom="bounce@acct.epicgames.com"; dmarc=pass header.from=acct.epicgames.com'
)


@pytest.mark.parametrize(
    "headers, ok",
    [
        ([], True),  # providers without the header keep the From-only check
        ([GMAIL_PASS], True),
        # Gmail's own format without semicolons between the two DKIM results
        ([GMAIL_PASS.replace("AAAA;", "AAAA")], True),
        (["mx.google.com; dkim=pass header.d=epicgames.com"], True),
        (["mx.google.com; dkim=pass header.i=@evil.io; spf=pass; dmarc=fail"], False),
        (["mx.google.com; dkim=fail header.i=@acct.epicgames.com; spf=softfail"], False),
        (["mx.google.com; dkim=none; spf=pass smtp.mailfrom=epicgames.com"], False),
        (["mx.google.com; dkim=pass header.i=@epicgames.com.evil.io"], False),
        # a forged header below the server's own one must not help
        (["mx.google.com; dkim=none", GMAIL_PASS], False),
    ],
)
def test_passes_dkim(headers, ok):
    msg = email.message.Message()
    for value in headers:
        msg["Authentication-Results"] = value
    assert mfa.passes_dkim(msg) is ok


def test_real_letter_passes_dkim():
    for path in sorted(FIXTURES.glob("*.eml")):
        assert mfa.passes_dkim(email.message_from_bytes(path.read_bytes())), path.name


def test_imap_context_verifies_certificate(monkeypatch):
    import ssl

    FakeImap.instances = []
    monkeypatch.setattr(mfa.imaplib, "IMAP4_SSL", FakeImap)
    mfa.check_mailbox(CFG)
    ctx = FakeImap.instances[-1].ssl_context
    assert ctx is not None
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname is True


def test_certificate_failure_message():
    import ssl

    err = mfa._imap_error(CFG, ssl.SSLCertVerificationError("CERTIFICATE_VERIFY_FAILED"))
    assert "сертификат" in str(err)


# ---------------------------------------------------------------- IMAP with a fake server


def build_letter(sender: str, subject: str, body: str, when: datetime) -> bytes:
    msg = MIMEMultipart("alternative")
    msg["From"] = sender
    msg["Subject"] = subject
    msg["Date"] = format_datetime(when)
    msg.attach(MIMEText(body, "plain", "utf-8"))
    msg.attach(MIMEText(f"<p>{body}</p>", "html", "utf-8"))
    return msg.as_bytes()


class FakeImap:
    instances = []
    letters: list = []
    password = "right"

    def __init__(self, host, port, ssl_context=None, timeout=None):
        self.timeout = timeout
        self.ssl_context = ssl_context
        self.calls = []
        FakeImap.instances.append(self)

    def login(self, user, password):
        if password != self.password:
            raise imaplib.IMAP4.error("AUTHENTICATIONFAILED")
        return "OK", [b""]

    def select(self, mailbox, readonly=False):
        self.calls.append(("select", mailbox, readonly))
        return "OK", [b"1"]

    def search(self, charset, *criteria):
        self.calls.append(("search", criteria))
        ids = " ".join(str(i + 1) for i in range(len(self.letters)))
        return "OK", [ids.encode()]

    def fetch(self, msg_id, spec):
        self.calls.append(("fetch", spec))
        when, raw = self.letters[int(msg_id) - 1]
        meta = f'{int(msg_id)} (INTERNALDATE "{when.strftime("%d-%b-%Y %H:%M:%S %z")}" BODY[] {{1}}'
        return "OK", [(meta.encode(), raw), b")"]

    def logout(self):
        return "BYE", [b""]


@pytest.fixture
def fake_imap(monkeypatch):
    FakeImap.instances = []
    FakeImap.letters = []
    monkeypatch.setattr(mfa.imaplib, "IMAP4_SSL", FakeImap)
    return FakeImap


CFG = MailConfig(user="me@gmail.com", password="right", host="imap.test", port=993)


def test_fetch_latest_code_picks_newest_epic_letter(fake_imap):
    sent = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    fake_imap.letters = [
        (
            sent - timedelta(minutes=10),
            build_letter("help@acct.epicgames.com", "Code", "code: 111111", sent),
        ),
        (
            sent + timedelta(seconds=20),
            build_letter("help@acct.epicgames.com", "Code", "code: 222222", sent),
        ),
        (
            sent + timedelta(seconds=40),
            build_letter("spam@evil.io", "Epic code", "code: 999999", sent),
        ),
        (
            sent + timedelta(seconds=30),
            build_letter("help@acct.epicgames.com", "Code", "code: 333333", sent),
        ),
    ]
    found = fetch_latest_code(CFG, since=sent)
    assert found.code == "333333"
    calls = fake_imap.instances[-1].calls
    assert ("select", "INBOX", True) in calls  # read-only: nothing gets marked as read
    assert all("PEEK" in c[1] for c in calls if c[0] == "fetch")


def test_fetch_skips_excluded_and_old(fake_imap):
    sent = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    fake_imap.letters = [
        (
            sent - timedelta(minutes=5),
            build_letter("help@acct.epicgames.com", "Code", "code: 111111", sent),
        ),
        (
            sent + timedelta(seconds=5),
            build_letter("help@acct.epicgames.com", "Code", "code: 222222", sent),
        ),
    ]
    assert fetch_latest_code(CFG, since=sent, exclude={"222222"}) is None


def test_bad_mail_password_message(fake_imap):
    bad = MailConfig(user="me@gmail.com", password="wrong", host="imap.test", port=993)
    with pytest.raises(MfaError) as info:
        fetch_latest_code(bad, since=datetime.now(timezone.utc))
    assert "MAIL_APP_PASSWORD" in str(info.value)
    assert "me@gmail.com" not in str(info.value)


def test_wait_for_mail_code_times_out(fake_imap, monkeypatch):
    with pytest.raises(MfaError) as info:
        asyncio.run(wait_for_mail_code(CFG, datetime.now(timezone.utc), timeout=0.2, interval=0.05))
    assert "не пришло" in str(info.value)


def test_wait_for_mail_code_returns_code(fake_imap):
    sent = datetime.now(timezone.utc)
    fake_imap.letters = [
        (
            sent + timedelta(seconds=1),
            build_letter("help@acct.epicgames.com", "Code", "Your code: 777000", sent),
        )
    ]
    assert asyncio.run(wait_for_mail_code(CFG, sent, timeout=1, interval=0.05)) == "777000"
