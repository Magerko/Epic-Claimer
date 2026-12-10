"""Friendly front end for Epic-Claimer: setup wizard, one-off run, autostart.

Started by start.bat / start.sh / start.command through `uv run`, so it only uses the standard
library plus python-dotenv (a dependency of pydantic-settings, which the app already needs).
"""

from __future__ import annotations

import argparse
import base64
import binascii
import getpass
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
REPO_ROOT = APP_DIR.parent
DEPLOY = APP_DIR / "deploy.py"

IS_WINDOWS = sys.platform == "win32"
START_NAME = "start.bat" if IS_WINDOWS else "bash start.sh"

ENV_KEYS = (
    "EPIC_EMAIL",
    "EPIC_PASSWORD",
    "GEMINI_API_KEY",
    "EPIC_TOTP_SECRET",
    "MAIL_USER",
    "MAIL_APP_PASSWORD",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
)
SECRET_KEYS = frozenset(
    {
        "EPIC_PASSWORD",
        "GEMINI_API_KEY",
        "EPIC_TOTP_SECRET",
        "MAIL_APP_PASSWORD",
        "TELEGRAM_BOT_TOKEN",
    }
)
REQUIRED_KEYS = ("EPIC_EMAIL", "EPIC_PASSWORD", "GEMINI_API_KEY")

GEMINI_URL = "https://aistudio.google.com/apikey"
APP_PASSWORD_URL = "https://myaccount.google.com/apppasswords"

# python-dotenv expands ${NAME} even inside single quotes; this default-value form yields a
# literal "$" whatever the environment holds, so a password like "a${b}" survives.
_DOLLAR_ESCAPE = "${EPIC_CLAIMER_LITERAL_DOLLAR:-$}"


# ---------------------------------------------------------------- console


def setup_console() -> None:
    os.environ.setdefault("PYTHONUTF8", "1")
    if IS_WINDOWS:
        try:
            if sys.stdout is not None and sys.stdout.isatty():
                import ctypes

                ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        except Exception:
            pass
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if sys.stdin is not None and hasattr(sys.stdin, "reconfigure") and not sys.stdin.isatty():
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")


def say(text: str = "") -> None:
    print(text, flush=True)


# ---------------------------------------------------------------- home and .env


def default_home(platform: str | None = None, env=None) -> Path:
    platform = platform or sys.platform
    env = os.environ if env is None else env
    if platform == "win32":
        base = env.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "Epic-Claimer"
    if platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Epic-Claimer"
    base = env.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "epic-claimer"


def resolve_home(cli_home: str | None) -> Path:
    raw = cli_home or os.environ.get("EPIC_CLAIMER_HOME", "").strip().strip('"')
    home = Path(raw).expanduser() if raw else default_home()
    home = home.resolve()
    os.environ["EPIC_CLAIMER_HOME"] = str(home)
    return home


def dotenv_quote(value: str) -> str:
    if "\n" in value or "\r" in value:
        raise ValueError("значение не должно содержать перенос строки")
    escaped = value.replace("\\", "\\\\").replace("'", "\\'").replace("${", _DOLLAR_ESCAPE + "{")
    return f"'{escaped}'"


def render_env(values: dict[str, str]) -> str:
    lines = ["# Written by the Epic-Claimer setup wizard. Safe to edit by hand."]
    lines += [f"{key}={dotenv_quote(val)}" for key, val in values.items() if val != ""]
    return "\n".join(lines) + "\n"


def read_env(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    from dotenv import dotenv_values

    raw = dotenv_values(path, encoding="utf-8-sig")
    return {k: v for k, v in raw.items() if v is not None}


def write_env(path: Path, values: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".env.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(render_env(values))
        if not IS_WINDOWS:
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def mask_secret(value: str) -> str:
    return "********" if value else ""


def mask_email(value: str) -> str:
    name, sep, domain = value.partition("@")
    if not sep:
        return mask_secret(value)
    return f"{name[:2]}{'*' * max(len(name) - 2, 1)}@{domain}"


def mask_value(key: str, value: str) -> str:
    if key in SECRET_KEYS:
        return mask_secret(value)
    if key in ("EPIC_EMAIL", "MAIL_USER"):
        return mask_email(value)
    return value


def is_configured(values: dict[str, str]) -> bool:
    return all(values.get(k) for k in REQUIRED_KEYS)


# ---------------------------------------------------------------- questions


def ask_text(prompt: str, current: str = "", key: str = "", optional: bool = False) -> str:
    """Enter keeps the current value; '-' clears an optional one."""
    while True:
        hint = ""
        if current:
            hint = f" [сейчас: {mask_value(key, current)}, Enter — оставить"
            hint += ", «-» — убрать]" if optional else "]"
        elif optional:
            hint = " [Enter — пропустить]"
        answer = input(f"{prompt}{hint}: ").strip()
        if not answer:
            if current or optional:
                return current
            say("  Это поле обязательно.")
            continue
        if answer == "-" and optional:
            return ""
        return answer


def ask_secret(
    prompt: str, current: str = "", key: str = "", optional: bool = False, validate=None
) -> str:
    """Hidden input; only the fact of acceptance is echoed.

    `validate` may normalize the answer or raise ValueError(message) to ask again."""
    hidden = sys.stdin is not None and sys.stdin.isatty()
    reader = getpass.getpass if hidden else input
    if not hidden:
        say("  Внимание: ввод будет виден на экране (скрытый ввод здесь недоступен).")
    while True:
        hint = ""
        if current:
            hint = f" [сохранено: {mask_secret(current)}, Enter — оставить"
            hint += ", «-» — убрать]" if optional else "]"
        elif optional:
            hint = " [Enter — пропустить]"
        note = " (ввод скрыт)" if hidden else ""
        answer = reader(f"{prompt}{hint}{note}: ").strip()
        if not answer:
            if current or optional:
                say("  Оставлено как есть." if current else "  Пропущено.")
                return current
            say("  Это поле обязательно.")
            continue
        if answer == "-" and optional:
            say("  Убрано.")
            return ""
        if validate:
            try:
                answer = validate(answer)
            except ValueError as err:
                say(f"  {err}")
                continue
        say("  Принято.")
        return answer


def ask_yes_no(prompt: str, default: bool = True) -> bool:
    suffix = "[Д/н]" if default else "[д/Н]"
    while True:
        answer = input(f"{prompt} {suffix}: ").strip().lower()
        if not answer:
            return default
        if answer in ("д", "да", "y", "yes", "1"):
            return True
        if answer in ("н", "нет", "n", "no", "0"):
            return False
        say("  Ответьте «д» или «н».")


def normalize_totp(raw: str) -> str:
    cleaned = "".join(raw.replace("-", "").split()).upper()
    padded = cleaned + "=" * (-len(cleaned) % 8)
    try:
        base64.b32decode(padded)
    except (binascii.Error, ValueError) as err:
        raise ValueError(
            "секретный ключ — это буквы A–Z и цифры 2–7 (его показывают под QR-кодом)"
        ) from err
    return cleaned


def looks_like_gemini_key(key: str) -> bool:
    return key.startswith(("AIza", "AQ."))


def run_wizard(existing: dict[str, str]) -> dict[str, str]:
    """Returns the full set of values to store; unknown keys of the old file are kept."""
    new = dict(existing)
    say()
    say("Настройка Epic-Claimer. На каждом шаге Enter оставляет текущее значение.")
    say("Всё хранится только на этом компьютере.")
    say()

    say("1. Аккаунт Epic Games")
    while True:
        email = ask_text("   Почта аккаунта Epic", existing.get("EPIC_EMAIL", ""), "EPIC_EMAIL")
        if "@" in email:
            break
        say("  Это не похоже на адрес почты.")
    new["EPIC_EMAIL"] = email
    new["EPIC_PASSWORD"] = ask_secret(
        "   Пароль от аккаунта Epic", existing.get("EPIC_PASSWORD", ""), "EPIC_PASSWORD"
    )

    say()
    say(f"2. Ключ Google Gemini — он решает капчу. Бесплатно: {GEMINI_URL}")
    key = ask_secret("   Ключ Gemini", existing.get("GEMINI_API_KEY", ""), "GEMINI_API_KEY")
    if not looks_like_gemini_key(key):
        say("  Ключ выглядит необычно (обычно он начинается с «AIza» или «AQ.»). Идём дальше.")
    new["GEMINI_API_KEY"] = key

    say()
    say("3. Защита входа в Epic. Откройте в Epic «Пароль и безопасность» и посмотрите,")
    say("   какая двухфакторная защита включена.")
    say("   1 — выключена")
    say("   2 — код из приложения-аутентификатора (Google Authenticator и подобные)")
    say("   3 — код приходит на почту Gmail")
    if existing.get("EPIC_TOTP_SECRET"):
        default_mode = "2"
    elif existing.get("MAIL_APP_PASSWORD"):
        default_mode = "3"
    else:
        default_mode = "1"
    while True:
        mode = input(f"   Ваш вариант [{default_mode}]: ").strip() or default_mode
        if mode in ("1", "2", "3"):
            break
        say("  Введите 1, 2 или 3.")

    for k in ("EPIC_TOTP_SECRET", "MAIL_APP_PASSWORD", "MAIL_USER"):
        new.pop(k, None)
    if mode == "2":
        say("   Секретный ключ показывается под QR-кодом при подключении аутентификатора")
        say(
            "   (в Epic: «Пароль и безопасность» → приложение-аутентификатор → «Ввести ключ вручную»)."
        )
        new["EPIC_TOTP_SECRET"] = ask_secret(
            "   Секретный ключ",
            existing.get("EPIC_TOTP_SECRET", ""),
            "EPIC_TOTP_SECRET",
            validate=normalize_totp,
        )
    elif mode == "3":
        say(f"   Нужен пароль приложения Gmail (16 букв): {APP_PASSWORD_URL}")
        say(
            "   Обычный пароль от почты не подойдёт; двухэтапная защита в Google должна быть включена."
        )
        raw = ask_secret(
            "   Пароль приложения", existing.get("MAIL_APP_PASSWORD", ""), "MAIL_APP_PASSWORD"
        )
        new["MAIL_APP_PASSWORD"] = "".join(raw.split())
        if email.rsplit("@", 1)[-1].lower() not in ("gmail.com", "googlemail.com"):
            new["MAIL_USER"] = ask_text(
                "   Адрес Gmail, куда приходят коды Epic",
                existing.get("MAIL_USER", ""),
                "MAIL_USER",
            )

    say()
    say(
        "4. Уведомления в Telegram (по желанию). Токен выдаёт @BotFather, номер чата — @userinfobot."
    )
    token = ask_secret(
        "   Токен бота", existing.get("TELEGRAM_BOT_TOKEN", ""), "TELEGRAM_BOT_TOKEN", optional=True
    )
    new.pop("TELEGRAM_BOT_TOKEN", None)
    new.pop("TELEGRAM_CHAT_ID", None)
    if token:
        new["TELEGRAM_BOT_TOKEN"] = token
        new["TELEGRAM_CHAT_ID"] = ask_text(
            "   Номер чата", existing.get("TELEGRAM_CHAT_ID", ""), "TELEGRAM_CHAT_ID"
        )

    ordered = {k: new[k] for k in ENV_KEYS if new.get(k)}
    ordered.update({k: v for k, v in new.items() if k not in ENV_KEYS})
    return ordered


def wizard_and_save(home: Path) -> dict[str, str]:
    path = home / ".env"
    values = run_wizard(read_env(path))
    write_env(path, values)
    say()
    say(f"Готово. Настройки сохранены в файле:\n  {path}")
    say("Пароли лежат только там; из папки с программой их никто не заберёт.")
    return values


# ---------------------------------------------------------------- browser


_MISSING_LIB = re.compile(
    r"(cannot open shared object file|ImportError:\s*lib[\w.+-]+\.so|"
    r"lib[\w.+-]+\.so[\w.]*:.*No such file)",
    re.IGNORECASE,
)

# From docker/Dockerfile (verified there) plus libgl1/libglib2.0-0, which OpenCV needs on a bare system.
DEBIAN_PACKAGES = (
    "libgtk-3-0 libdbus-glib-1-2 libasound2 libx11-xcb1 libxtst6 libatomic1 libgl1 libglib2.0-0"
)


def is_missing_lib_error(text: str) -> bool:
    return bool(_MISSING_LIB.search(text or ""))


def missing_libs_message() -> list[str]:
    return [
        "Системе не хватает библиотек, без которых браузер и обработка картинок не запускаются.",
        "Это не ошибка программы и не проблема с интернетом.",
        "Debian и Ubuntu — выполните одну команду и запустите программу ещё раз:",
        f"  sudo apt-get update && sudo apt-get install -y {DEBIAN_PACKAGES}",
        "Другие дистрибутивы: поставьте через менеджер пакетов аналоги этих библиотек",
        "(GTK 3, D-Bus GLib, ALSA, libX11-xcb, libXtst, libatomic, OpenGL/libGL, GLib).",
    ]


def check_system_libs() -> bool:
    """Importing the app is what trips over missing .so files, so I try it up front."""
    try:
        import deploy  # noqa: F401
    except (ImportError, OSError) as err:
        if is_missing_lib_error(str(err)):
            for line in missing_libs_message():
                say(line)
            return False
    except Exception:
        pass
    return True


def browser_ready() -> bool:
    # I reuse the app's own criterion and browser location so the two can never disagree.
    try:
        import deploy

        deploy.use_private_browser_dir()
        version, complete = deploy.browser_install_state()
        return version is not None and complete
    except Exception:
        return False


def browser_fetch_command(deploy: Path = DEPLOY) -> list[str]:
    return [sys.executable, str(deploy), "--fetch-browser"]


def ensure_browser(check=browser_ready, runner=subprocess.call) -> bool:
    if check():
        return True
    say("Первый запуск: нужно скачать браузер для работы с Epic (Camoufox).")
    say(
        "Это разовая загрузка — скачать нужно около 1,3 ГБ, на диске после распаковки — около 2,5 ГБ."
    )
    say("Загрузка может занять несколько минут.")
    say("Окно не закрывайте.")
    say()
    code = runner(browser_fetch_command())
    if code != 0 or not check():
        say()
        say("Не удалось скачать браузер. Проверьте интернет и запустите ещё раз.")
        return False
    say("Браузер скачан.")
    return True


# ---------------------------------------------------------------- running the app


def child_env() -> dict[str, str]:
    return {
        **os.environ,
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUNBUFFERED": "1",
        # The app uses this to print commands a beginner can actually type.
        "EPIC_CLAIMER_LAUNCHER": START_NAME,
    }


def run_deploy(flag: str, *extra: str) -> int:
    """Run the app, mirror its output live and explain a missing system library if it was the cause."""
    import codecs

    proc = subprocess.Popen(
        [sys.executable, str(DEPLOY), flag, *extra],
        env=child_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    tail = ""
    try:
        while chunk := proc.stdout.read1(4096):
            text = decoder.decode(chunk)
            sys.stdout.write(text)
            sys.stdout.flush()
            tail = (tail + text)[-20000:]
    except KeyboardInterrupt:
        proc.terminate()
        raise
    code = proc.wait()
    if code != 0 and is_missing_lib_error(tail):
        say()
        for line in missing_libs_message():
            say(line)
    return code


def app_problems() -> list[str]:
    """Ask the app's own settings loader (all .env files it reads) what is missing."""
    import settings

    try:
        loaded = settings.load_settings()
    except settings.ConfigError as err:
        return list(err.lines)
    return loaded.problems(need_gemini=True)


def app_configured() -> bool:
    try:
        return not app_problems()
    except Exception:
        return False


def prepare_app() -> bool:
    return check_system_libs() and ensure_browser()


def login_hint() -> str:
    return f"{START_NAME} login"


def autostart_job(home: Path):
    import autostart

    return autostart.Job(
        python=Path(sys.executable), script=Path(__file__).resolve(), home=home, workdir=REPO_ROOT
    )


def cmd_autostart(home: Path, action: str) -> int:
    import autostart

    try:
        if action == "on":
            lines = autostart.enable(autostart_job(home))
        elif action == "off":
            lines = autostart.disable()
        else:
            lines = autostart.status()
    except autostart.AutostartError as err:
        say(f"Не получилось: {err}")
        return 1
    for line in lines:
        say(line)
    return 0


def autostart_enabled() -> bool:
    import autostart

    try:
        lines = autostart.status()
    except autostart.AutostartError:
        return False
    return bool(lines) and not lines[0].startswith("Автозапуск выключен")


def offer_autostart(home: Path) -> None:
    marker = home / ".autostart-declined"
    if marker.exists() or autostart_enabled():
        return
    say()
    say("Забирать игры автоматически, без вас? Программа будет запускаться сама два раза в сутки")
    say("и тихо, без окон, проверять раздачи. Отключить можно в любой момент.")
    if ask_yes_no("Включить автозапуск?"):
        cmd_autostart(home, "on")
    else:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("", encoding="utf-8")
        say(f"Хорошо. Передумаете — выполните: {START_NAME} autostart on")


def cmd_default(home: Path) -> int:
    if not prepare_app():
        return 1
    if not app_configured():
        wizard_and_save(home)

    say()
    say("Проверяю настройки...")
    code = run_deploy("--check")
    if code != 0:
        say()
        say("Проверка нашла проблемы (см. выше).")
        if ask_yes_no("Пройти настройку заново?"):
            wizard_and_save(home)
            code = run_deploy("--check")
        if code != 0:
            say(f"Исправить можно командой: {START_NAME} setup")
            return code

    say()
    say("Запускаю забор игр. Это займёт несколько минут, окно браузера не появится.")
    code = run_deploy("--once")
    say()
    if code == 0:
        say("Всё в порядке.")
        offer_autostart(home)
    elif code == 2:
        say(f"Проблема в настройках. Пройдите мастер заново: {START_NAME} setup")
    else:
        say("Не получилось войти или забрать игры.")
        say(f"Войти вручную в окне браузера: {login_hint()}")
    return code


def cmd_quiet_run(home: Path) -> int:
    """Scheduler entry point: no questions, no pauses, output goes to a log file."""
    log = home / "volumes" / "logs" / "autostart.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    if log.exists() and log.stat().st_size > 1_000_000:
        log.replace(log.with_suffix(".old"))
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with log.open("a", encoding="utf-8", errors="replace") as fh:
        fh.write(f"\n=== {datetime.now():%Y-%m-%d %H:%M:%S} запуск по расписанию ===\n")
        fh.flush()
        if not app_configured():
            fh.write(f"Настройки не заполнены. Запустите {START_NAME} setup\n")
            return 2
        code = subprocess.call(
            [sys.executable, str(DEPLOY), "--once"],
            env=child_env(),
            stdout=fh,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=flags,
        )
        fh.write(f"=== код выхода: {code} ===\n")
    return code


# ---------------------------------------------------------------- entry


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=START_NAME, description="Epic-Claimer: запуск и настройка"
    )
    parser.add_argument("--home", help="каталог данных (по умолчанию EPIC_CLAIMER_HOME)")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("setup", help="настроить заново")
    sub.add_parser("check", help="проверить настройки")
    sub.add_parser("login", help="войти в Epic вручную в окне браузера")
    auto = sub.add_parser("autostart", help="автозапуск по расписанию")
    auto.add_argument("action", choices=("on", "off", "status"))
    run = sub.add_parser("run", help="прогон без вопросов (для планировщика)")
    run.add_argument("--quiet", action="store_true", required=True)
    return parser


def dispatch(args, home: Path) -> int:
    cmd = args.command
    if cmd == "run":
        return cmd_quiet_run(home)
    if cmd == "autostart":
        return cmd_autostart(home, args.action)
    if cmd == "setup":
        wizard_and_save(home)
        say()
        if ask_yes_no("Проверить настройки и сделать пробный прогон сейчас?"):
            return cmd_default(home)
        return 0
    if cmd in ("check", "login"):
        if not prepare_app():
            return 1
        if cmd == "check" and not app_configured():
            say("Настроек пока нет или они неполные. Запустите настройку: " + START_NAME + " setup")
            return 2
        if cmd == "check":
            return run_deploy("--check")
        say("Откроется окно браузера: войдите в Epic сами. Окно закроется само после входа.")
        return run_deploy("--login")
    return cmd_default(home)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    quiet = args.command == "run"
    if not quiet:
        setup_console()
    home = resolve_home(args.home)
    alive = os.environ.get("EPIC_CLAIMER_ALIVE")
    if alive:
        Path(alive).write_text("1")
    code = 1
    try:
        code = dispatch(args, home)
    except KeyboardInterrupt:
        say("\nОстановлено.")
        code = 130
    except EOFError:
        say("\nВвод закончился раньше, чем настройка. Запустите ещё раз.")
        code = 1
    # On Windows start.bat pauses itself with the OS-localized "pause".
    if not quiet and not IS_WINDOWS and os.environ.get("EPIC_CLAIMER_PAUSE") == "1":
        try:
            input("\nНажмите Enter, чтобы закрыть окно...")
        except (EOFError, KeyboardInterrupt):
            pass
    return code


if __name__ == "__main__":
    sys.exit(main())
