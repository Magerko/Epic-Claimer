"""Settings and per-account configuration loaded from the environment / .env files."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import List, Sequence
from urllib.parse import unquote, urlparse
from zoneinfo import ZoneInfo

from hcaptcha_challenger.agent import AgentConfig
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import SettingsConfigDict

from utils import mask_email, register_secret

APP_DIR = Path(__file__).resolve().parent
REPO_ROOT = APP_DIR.parent
PROJECT_ROOT = APP_DIR

# One place to change the solver model for every role. Picked by live probes on 2026-12-10:
# it answered every time, while gemini-3.6-flash and gemini-3.8-flash hung or returned 503.
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"

GEMINI_ROLE_FIELDS = (
    "CHALLENGE_CLASSIFIER_MODEL",
    "IMAGE_CLASSIFIER_MODEL",
    "SPATIAL_POINT_REASONER_MODEL",
    "SPATIAL_PATH_REASONER_MODEL",
)

# Google shut these down on 2026-12-01. Old .env templates pinned every role to them, so
# I treat them as "not set" instead of keeping a user on a dead model.
RETIRED_GEMINI_MODELS = frozenset({"gemini-2.5-flash", "gemini-2.5-pro"})

DEFAULT_CRON_SCHEDULE = "10 4,16 * * *"


def resolve_home() -> Path | None:
    raw = os.environ.get("EPIC_CLAIMER_HOME", "").strip().strip('"')
    return Path(raw).expanduser().resolve() if raw else None


CLAIMER_HOME = resolve_home()
VOLUMES_DIR = CLAIMER_HOME.joinpath("volumes") if CLAIMER_HOME else APP_DIR.joinpath("volumes")

LOG_DIR = VOLUMES_DIR.joinpath("logs")
USER_DATA_DIR = VOLUMES_DIR.joinpath("user_data")

RUNTIME_DIR = VOLUMES_DIR.joinpath("runtime")
SCREENSHOTS_DIR = VOLUMES_DIR.joinpath("screenshots")
HCAPTCHA_DIR = VOLUMES_DIR.joinpath("hcaptcha")
RECORD_DIR = VOLUMES_DIR.joinpath("record")


def env_files(repo_root: Path = REPO_ROOT, home: Path | None = CLAIMER_HOME) -> tuple[Path, ...]:
    """The .env files in ascending priority: a later file overrides an earlier one."""
    files = [repo_root.joinpath("docker", ".env"), repo_root.joinpath(".env")]
    if home:
        files.append(home.joinpath(".env"))
    return tuple(files)


class ConfigError(Exception):
    """A configuration problem explained in plain Russian for the user."""

    def __init__(self, lines: List[str]):
        self.lines = list(lines)
        super().__init__("; ".join(self.lines))


def _strip_spaces(v):
    if isinstance(v, SecretStr):
        v = v.get_secret_value()
    if isinstance(v, str):
        v = "".join(v.split())
        return v or None
    return v


def normalize_totp_secret(raw: str) -> str:
    return "".join(raw.split()).replace("-", "").upper().rstrip("=")


class EpicAccount(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str
    password: SecretStr
    proxy: str | None = None
    totp_secret: SecretStr | None = None
    mail_user: str | None = None
    mail_app_password: SecretStr | None = None
    mail_imap_host: str | None = None

    @field_validator("email", mode="before")
    @classmethod
    def _email(cls, v):
        return v.strip() if isinstance(v, str) else v

    @field_validator("totp_secret", mode="before")
    @classmethod
    def _totp(cls, v):
        if isinstance(v, SecretStr):
            v = v.get_secret_value()
        if isinstance(v, str):
            return normalize_totp_secret(v) or None
        return v

    @field_validator("mail_app_password", mode="before")
    @classmethod
    def _mail_password(cls, v):
        return _strip_spaces(v)

    @property
    def masked_email(self) -> str:
        return mask_email(self.email)


@dataclass(frozen=True)
class MailConfig:
    user: str
    password: str
    host: str
    port: int

    @property
    def masked_user(self) -> str:
        return mask_email(self.user)


def parse_proxy(raw: str | None) -> dict | None:
    if not raw:
        return None

    parsed = urlparse(raw.strip())
    if not parsed.hostname:
        return None

    server = f"{parsed.scheme or 'http'}://{parsed.hostname}"
    if parsed.port:
        server = f"{server}:{parsed.port}"

    proxy = {"server": server}
    if parsed.username:
        proxy["username"] = unquote(parsed.username)
    if parsed.password:
        proxy["password"] = unquote(parsed.password)
    return proxy


# Kept for callers that still use the old private name.
_parse_proxy = parse_proxy


def describe_validation_error(err: ValidationError, prefix: str = "") -> List[str]:
    """Field path and error kind only: pydantic would otherwise echo the input, passwords included."""
    lines = []
    for e in err.errors(include_input=False, include_url=False, include_context=False):
        loc = prefix + "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in e["loc"])
        loc = loc.lstrip(".") or "?"
        kind = e.get("type", "")
        human = {
            "missing": "обязательное поле не задано",
            "extra_forbidden": "неизвестное поле (опечатка в названии?)",
            "bool_parsing": "ожидается true или false",
            "bool_type": "ожидается true или false",
            "int_parsing": "ожидается целое число",
            "int_type": "ожидается целое число",
            "float_parsing": "ожидается число",
            "string_type": "ожидается строка",
            "list_type": "ожидается JSON-массив [...]",
            "model_type": "ожидается JSON-объект {...}",
            "model_attributes_type": "ожидается JSON-объект {...}",
            "json_invalid": "битый JSON",
        }.get(kind, kind)
        lines.append(f"{loc}: {human}")
    return lines


class EpicSettings(AgentConfig):
    model_config = SettingsConfigDict(
        env_file=env_files(),
        env_file_encoding="utf-8-sig",
        env_ignore_empty=True,
        extra="ignore",
    )

    # AgentConfig rejects an empty key at construction time; I validate it later so a
    # missing key becomes a readable message instead of a traceback at import.
    GEMINI_API_KEY: SecretStr = Field(default=SecretStr(""))

    EPIC_EMAIL: str | None = Field(default=None, description="Epic account email")
    EPIC_PASSWORD: SecretStr | None = Field(default=None, description="Epic account password")

    # Raw JSON on purpose: parsing it myself keeps passwords out of error messages.
    EPIC_ACCOUNTS: str | None = Field(
        default=None,
        description="Multiple accounts as a JSON array. Takes precedence over EPIC_EMAIL",
    )

    EPIC_TOTP_SECRET: SecretStr | None = Field(
        default=None, description="Authenticator (TOTP) secret for the EPIC_EMAIL account"
    )

    MAIL_USER: str | None = Field(default=None, description="Mailbox for Epic e-mail codes")
    MAIL_APP_PASSWORD: SecretStr | None = Field(default=None, description="Mail app password")
    MAIL_IMAP_HOST: str = Field(default="imap.gmail.com")
    MAIL_IMAP_PORT: int = Field(default=993)

    EPIC_PROXY: str | None = Field(
        default=None,
        description="Default proxy (e.g. http://user:pass@host:port) for accounts without their own",
    )

    GEMINI_MODEL: str = Field(
        default=DEFAULT_GEMINI_MODEL, description="Gemini model for every solver role"
    )
    CHALLENGE_CLASSIFIER_MODEL: str = Field(default=DEFAULT_GEMINI_MODEL)
    IMAGE_CLASSIFIER_MODEL: str = Field(default=DEFAULT_GEMINI_MODEL)
    SPATIAL_POINT_REASONER_MODEL: str = Field(default=DEFAULT_GEMINI_MODEL)
    SPATIAL_PATH_REASONER_MODEL: str = Field(default=DEFAULT_GEMINI_MODEL)

    DISABLE_BEZIER_TRAJECTORY: bool = Field(
        default=True,
        description="Disable bezier-curve trajectory simulation and rely on Camoufox's native behaviour",
    )

    cache_dir: Path = HCAPTCHA_DIR.joinpath(".cache")
    challenge_dir: Path = HCAPTCHA_DIR.joinpath(".challenge")
    captcha_response_dir: Path = HCAPTCHA_DIR.joinpath(".captcha")
    ignore_request_questions: List[str] | None = Field(
        default_factory=lambda: ["Please drag the crossing to complete the lines"]
    )

    HEADLESS: bool = Field(default=True, description="Hide the browser window")
    RECORD_VIDEO: bool = Field(
        default=False,
        description="Record every browser page of a run to <volumes>/record/<run time>/",
    )

    ENABLE_APSCHEDULER: bool = Field(
        default=True, description="Keep running as a scheduler after the immediate run"
    )
    CRON_SCHEDULE: str = Field(default=DEFAULT_CRON_SCHEDULE)
    SCHEDULE_TIMEZONE: str = Field(default="UTC")

    TELEGRAM_BOT_TOKEN: SecretStr | None = Field(default=None)
    TELEGRAM_CHAT_ID: str | None = Field(default=None)

    TASK_TIMEOUT_SECONDS: int = Field(
        default=900, ge=60, description="Hard limit for processing one account, in seconds"
    )

    _accounts: List[EpicAccount] = PrivateAttr(default_factory=list)
    _account_errors: List[str] = PrivateAttr(default_factory=list)
    _replaced_models: List[str] = PrivateAttr(default_factory=list)

    @field_validator("GEMINI_API_KEY", mode="before")
    @classmethod
    def validate_api_key(cls, v):
        # Overrides AgentConfig's validator of the same name, which raises on empty keys.
        if isinstance(v, SecretStr):
            v = v.get_secret_value()
        return (v or "").strip()

    @field_validator("MAIL_APP_PASSWORD", mode="before")
    @classmethod
    def _mail_password(cls, v):
        return _strip_spaces(v)

    @field_validator("EPIC_TOTP_SECRET", mode="before")
    @classmethod
    def _totp(cls, v):
        if isinstance(v, SecretStr):
            v = v.get_secret_value()
        if isinstance(v, str):
            return normalize_totp_secret(v) or None
        return v

    @field_validator("TELEGRAM_CHAT_ID", mode="before")
    @classmethod
    def _chat_id(cls, v):
        return str(v).strip() if v is not None else v

    @model_validator(mode="after")
    def _finalize(self):
        model = (self.GEMINI_MODEL or "").strip() or DEFAULT_GEMINI_MODEL
        if model in RETIRED_GEMINI_MODELS:
            self._replaced_models.append(f"GEMINI_MODEL={model}")
            model = DEFAULT_GEMINI_MODEL
        self.GEMINI_MODEL = model
        for name in GEMINI_ROLE_FIELDS:
            value = (getattr(self, name) or "").strip()
            explicit = name in self.model_fields_set and value
            if explicit and value in RETIRED_GEMINI_MODELS:
                self._replaced_models.append(f"{name}={value}")
                explicit = False
            setattr(self, name, value if explicit else model)

        self._accounts, self._account_errors = self._build_accounts()
        self._register_secrets()
        return self

    def _build_accounts(self) -> tuple[List[EpicAccount], List[str]]:
        if self.EPIC_ACCOUNTS and self.EPIC_ACCOUNTS.strip():
            try:
                raw = json.loads(self.EPIC_ACCOUNTS)
            except json.JSONDecodeError as err:
                return [], [
                    f"EPIC_ACCOUNTS: битый JSON (строка {err.lineno}, символ {err.colno}: "
                    f"{err.msg}). Нужен массив вида "
                    '[{"email": "...", "password": "..."}]'
                ]
            if isinstance(raw, dict):
                raw = [raw]
            if not isinstance(raw, list):
                return [], ["EPIC_ACCOUNTS: ожидается JSON-массив [...]"]

            accounts, errors = [], []
            for idx, item in enumerate(raw):
                try:
                    accounts.append(EpicAccount.model_validate(item))
                except ValidationError as err:
                    errors.extend(describe_validation_error(err, prefix=f"EPIC_ACCOUNTS[{idx}]"))
            return accounts, errors

        if self.EPIC_EMAIL and self.EPIC_PASSWORD:
            account = EpicAccount(
                email=self.EPIC_EMAIL,
                password=self.EPIC_PASSWORD,
                totp_secret=self.EPIC_TOTP_SECRET,
            )
            return [account], []
        if self.EPIC_EMAIL or self.EPIC_PASSWORD:
            missing = "EPIC_PASSWORD" if self.EPIC_EMAIL else "EPIC_EMAIL"
            return [], [f"задан только один из EPIC_EMAIL/EPIC_PASSWORD — не хватает {missing}"]
        return [], []

    def _register_secrets(self) -> None:
        for value in (
            self.GEMINI_API_KEY,
            self.EPIC_PASSWORD,
            self.MAIL_APP_PASSWORD,
            self.EPIC_TOTP_SECRET,
            self.TELEGRAM_BOT_TOKEN,
        ):
            if value:
                register_secret(value.get_secret_value())
        for raw_proxy in [self.EPIC_PROXY] + [a.proxy for a in self._accounts]:
            if proxy := parse_proxy(raw_proxy):
                register_secret(proxy.get("password"))
        for account in self._accounts:
            register_secret(account.password.get_secret_value())
            for value in (account.totp_secret, account.mail_app_password):
                if value:
                    register_secret(value.get_secret_value())
            register_secret(account.email, replacement=account.masked_email)
            if account.mail_user:
                register_secret(account.mail_user, replacement=mask_email(account.mail_user))
        if self.MAIL_USER:
            register_secret(self.MAIL_USER, replacement=mask_email(self.MAIL_USER))

    @property
    def accounts(self) -> List[EpicAccount]:
        return list(self._accounts)

    @property
    def replaced_models(self) -> List[str]:
        return list(self._replaced_models)

    @property
    def gemini_models(self) -> List[str]:
        """Distinct models across all solver roles, in role order."""
        seen: List[str] = []
        for name in GEMINI_ROLE_FIELDS:
            if (m := getattr(self, name)) not in seen:
                seen.append(m)
        return seen

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.TELEGRAM_BOT_TOKEN and self.TELEGRAM_CHAT_ID)

    def user_data_dir_for(self, email: str) -> Path:
        target_ = USER_DATA_DIR.joinpath(email)
        target_.mkdir(parents=True, exist_ok=True)
        return target_

    def proxy_for(self, account: EpicAccount) -> dict | None:
        return parse_proxy(account.proxy or self.EPIC_PROXY)

    def totp_for(self, account: EpicAccount) -> str | None:
        return account.totp_secret.get_secret_value() if account.totp_secret else None

    def mail_for(self, account: EpicAccount) -> MailConfig | None:
        secret = account.mail_app_password or self.MAIL_APP_PASSWORD
        if not secret:
            return None
        return MailConfig(
            user=(account.mail_user or self.MAIL_USER or account.email).strip(),
            password=secret.get_secret_value(),
            host=(account.mail_imap_host or self.MAIL_IMAP_HOST).strip(),
            port=self.MAIL_IMAP_PORT,
        )

    def problems(self, *, need_gemini: bool = True, need_schedule: bool = False) -> List[str]:
        """Everything that stops a run, as Russian sentences for the user."""
        issues: List[str] = []
        issues.extend(self._account_errors)
        if not self._accounts and not self._account_errors:
            issues.append(
                "не задан ни один аккаунт Epic: укажите EPIC_EMAIL и EPIC_PASSWORD "
                "(или EPIC_ACCOUNTS для нескольких аккаунтов)"
            )
        if need_gemini and not self.GEMINI_API_KEY.get_secret_value():
            issues.append(
                "не задан GEMINI_API_KEY — ключ нужен для решения капчи. "
                "Получить бесплатно: https://aistudio.google.com/app/apikey"
            )
        try:
            ZoneInfo(self.SCHEDULE_TIMEZONE)
        except Exception:
            issues.append(
                f"SCHEDULE_TIMEZONE={self.SCHEDULE_TIMEZONE!r}: неизвестный часовой пояс "
                "(пример: UTC или Europe/Moscow)"
            )
        else:
            if need_schedule and (err := self.cron_error()):
                issues.append(err)
        return issues

    def cron_error(self) -> str | None:
        from apscheduler.triggers.cron import CronTrigger

        try:
            CronTrigger.from_crontab(self.CRON_SCHEDULE, timezone=self.SCHEDULE_TIMEZONE)
        except Exception:
            return (
                f"CRON_SCHEDULE={self.CRON_SCHEDULE!r}: неверное расписание. Нужно пять полей "
                f"«минуты часы день месяц день_недели», например {DEFAULT_CRON_SCHEDULE!r}"
            )
        return None


def load_settings(files: Sequence[Path] | None = None) -> EpicSettings:
    """Build settings; raise ConfigError with a readable message instead of a pydantic dump."""
    from pydantic_settings import SettingsError

    try:
        if files is None:
            return EpicSettings()
        return EpicSettings(_env_file=tuple(files))
    except ValidationError as err:
        raise ConfigError(describe_validation_error(err)) from None
    except SettingsError as err:
        raise ConfigError([f"не удалось прочитать настройки ({type(err).__name__})"]) from None


SETTINGS_ERROR: ConfigError | None = None
try:
    settings = load_settings()
except ConfigError as _err:
    SETTINGS_ERROR = _err
    # A placeholder so modules that import `settings` still load; deploy.py exits with code 2.
    settings = EpicSettings.model_construct()
