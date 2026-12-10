"""Entry point.

uv run app/deploy.py            claim now, then keep running on schedule (ENABLE_APSCHEDULER)
uv run app/deploy.py --once     claim once and exit (exit code 0 ok, 1 problems, 2 settings)
uv run app/deploy.py --check    verify settings, Gemini, Telegram, mail and Epic without a browser
uv run app/deploy.py --login    open a visible browser window and sign in by hand
uv run app/deploy.py --fetch-browser   install the tested Camoufox browser build
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import inspect
import json
import os
import re
import signal
import sys
import time
import traceback
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Awaitable, List

from loguru import logger

import settings as settings_module
from fingerprint import profile_fingerprint
from notify import AccountReport, RunReport, publish_report, send_telegram
from settings import (
    CLAIMER_HOME,
    HCAPTCHA_DIR,
    RECORD_DIR,
    REPO_ROOT,
    LOG_DIR,
    RUNTIME_DIR,
    SCREENSHOTS_DIR,
    VOLUMES_DIR,
    EpicAccount,
    EpicSettings,
    env_files,
)
from utils import (
    command_hint,
    init_log,
    launcher_command,
    mask_email,
    prune_old_files,
    redact,
    short_error,
)

EXIT_OK, EXIT_FAILED, EXIT_CONFIG = 0, 1, 2

# With ENABLE_APSCHEDULER=false and `restart: unless-stopped` every exit is a restart,
# so this is the shortest interval at which a container can hit Epic.
RESTART_GUARD = timedelta(minutes=60)
LAST_RUN_FILE = RUNTIME_DIR.joinpath("last_run.json")
DATA_RETENTION_DAYS = 14
MANUAL_LOGIN_TIMEOUT = 600
BROWSER_LAUNCH_TIMEOUT = 120
BROWSER_CLOSE_TIMEOUT = 30
STOP_GRACE_SECONDS = 20
MISFIRE_GRACE_SECONDS = 6 * 3600

# Camoufox 0.4.x installs the newest browser build on `camoufox fetch`, pre-releases included,
# so any day a new build can stop launching. The tested build lives in one file shared with
# the Dockerfile and the workflow: the first line is "<version>-<release>", e.g. 159.0-beta.43,
# then "sha256 <os>.<arch> <hex>" per downloadable archive (digests from the GitHub release).
BROWSER_PIN_FILE = REPO_ROOT.joinpath("camoufox-browser.txt")
# 1.3 GB at a slow 1 MB/s still fits; a stalled socket is cut much earlier by the read timeout.
BROWSER_DOWNLOAD_TIMEOUT = 40 * 60
DOWNLOAD_NETWORK_TIMEOUT = (30, 120)
VIDEO_SIZE = (1920, 1080)


def _pin_lines() -> list[str]:
    raw = BROWSER_PIN_FILE.read_text("utf-8-sig")
    return [line.strip() for line in raw.splitlines() if line.strip()]


def pinned_browser() -> tuple[str, str]:
    lines = _pin_lines()
    raw = lines[0] if lines else ""
    version, _, release = raw.partition("-")
    if not version or not release or " " in raw:
        raise BrowserProblem(f"{BROWSER_PIN_FILE.name}: ожидается строка вида 159.0-beta.43")
    return version, release


def pinned_checksums() -> dict[str, str]:
    """{"win.x86_64": "<sha256 hex>", ...} from the pin file."""
    sums = {}
    for line in _pin_lines()[1:]:
        parts = line.split()
        if len(parts) == 3 and parts[0].lower() == "sha256":
            digest = parts[2].lower()
            if re.fullmatch(r"[0-9a-f]{64}", digest):
                sums[parts[1].lower()] = digest
                continue
        raise BrowserProblem(
            f"{BROWSER_PIN_FILE.name}: непонятная строка «{line[:40]}» — ожидается "
            "«sha256 <платформа> <64 hex-символа>»"
        )
    return sums


def download_verified(file, url: str, expected: str, deadline: float) -> None:
    """Stream `url` into `file`, refusing a slow, stalled or altered download."""
    import requests

    digest = hashlib.sha256()
    with requests.get(url, stream=True, timeout=DOWNLOAD_NETWORK_TIMEOUT) as resp:
        resp.raise_for_status()
        total = int(resp.headers.get("content-length") or 0)
        done, next_report = 0, 0.1
        for chunk in resp.iter_content(1 << 20):
            if time.monotonic() > deadline:
                raise BrowserProblem(
                    f"загрузка браузера не уложилась в {BROWSER_DOWNLOAD_TIMEOUT // 60} мин — "
                    "проверьте интернет и повторите: uv run app/deploy.py --fetch-browser"
                )
            file.write(chunk)
            digest.update(chunk)
            done += len(chunk)
            if total and done / total >= next_report:
                logger.info(f"Browser download: {done * 100 // total}%")
                next_report += 0.1
    if digest.hexdigest() != expected:
        raise BrowserProblem(
            "контрольная сумма скачанного браузера не совпала с camoufox-browser.txt — "
            "файл повреждён или подменён, установка отменена"
        )
    file.flush()
    file.seek(0)


def _settings() -> EpicSettings:
    return settings_module.settings


# ---------------------------------------------------------------- browser


def use_private_browser_dir() -> Path | None:
    """With EPIC_CLAIMER_HOME set, keep the browser in <home>/browser instead of the per-user
    cache shared by every Camoufox install on the machine.

    Camoufox 0.5 rewrites that shared folder in its own layout and 0.4 then sees no browser
    (it happened on the dev machine). camoufox.pkgman reads INSTALL_DIR at call time, so one
    assignment moves every lookup. Docker and Actions leave the variable unset and keep
    the default location their `camoufox fetch` step fills.
    """
    if not CLAIMER_HOME:
        return None
    from camoufox import pkgman

    pkgman.INSTALL_DIR = CLAIMER_HOME.joinpath("browser")
    return pkgman.INSTALL_DIR


def browser_install_state() -> tuple[str | None, bool]:
    """(installed version or None, files look complete)."""
    from camoufox import pkgman

    try:
        version = pkgman.installed_verstr()
    except Exception:
        return None, False
    try:
        root = Path(pkgman.INSTALL_DIR)
        launcher = Path(pkgman.launch_path())
        complete = launcher.is_file() and all(
            Path(pkgman.get_path(name)).is_file() for name in ("application.ini", "properties.json")
        )
        complete = complete and root.is_dir()
    except Exception:
        complete = False
    return version, complete


def download_geoip(deadline: float) -> None:
    """Camoufox's GeoIP base (country by proxy IP), fetched without camoufox's tqdm bar:
    the bar went to the console of `--fetch-browser` and the launcher as a wall of updates."""
    from camoufox.locale import MMDB_FILE, MMDB_REPO, MaxMindDownloader

    import requests

    url = MaxMindDownloader(MMDB_REPO).get_asset()
    logger.info("Downloading the GeoIP database")
    target = Path(MMDB_FILE)
    partial = target.with_name(target.name + ".part")
    try:
        with requests.get(url, stream=True, timeout=DOWNLOAD_NETWORK_TIMEOUT) as resp:
            resp.raise_for_status()
            with partial.open("wb") as f:
                for chunk in resp.iter_content(1 << 20):
                    if time.monotonic() > deadline:
                        raise BrowserProblem(
                            f"загрузка браузера не уложилась в {BROWSER_DOWNLOAD_TIMEOUT // 60} мин"
                        )
                    f.write(chunk)
        os.replace(partial, target)
    finally:
        with suppress(OSError):
            partial.unlink()
    logger.info("GeoIP database ready")


def fetch_pinned_browser() -> str:
    """Install the pinned Camoufox build (plus GeoIP base and default add-ons)."""
    from camoufox import pkgman
    from camoufox.addons import DefaultAddons, maybe_download_addons
    from camoufox.locale import ALLOW_GEOIP

    import requests

    version, release = pinned_browser()
    checksums = pinned_checksums()
    deadline = time.monotonic() + BROWSER_DOWNLOAD_TIMEOUT

    class PinnedFetcher(pkgman.CamoufoxFetcher):
        def fetch_latest(self) -> None:
            self.platform = f"{pkgman.OS_NAME}.{self.arch}"
            name = f"camoufox-{version}-{release}-{self.platform}.zip"
            self._version_obj = pkgman.Version(release=release, version=version)
            self._url = (
                "https://github.com/daijro/camoufox/releases/download/"
                f"v{version}-{release}/{name}"
            )

        def download_file(self, file, url):
            expected = checksums.get(self.platform)
            if not expected:
                raise BrowserProblem(
                    f"в {BROWSER_PIN_FILE.name} нет контрольной суммы для платформы "
                    f"{self.platform} — добавьте строку «sha256 {self.platform} <hex>»"
                )
            logger.info(f"Downloading {url}")
            download_verified(file, url, expected, deadline)
            return file

    fetcher = PinnedFetcher()
    # Camoufox fetches the GeoIP base and add-ons with requests and no timeout at all,
    # so I lend it one for the duration of the install.
    plain_get = requests.get

    def get_with_timeout(*args, **kwargs):
        kwargs.setdefault("timeout", DOWNLOAD_NETWORK_TIMEOUT)
        if time.monotonic() > deadline:
            raise BrowserProblem(
                f"загрузка браузера не уложилась в {BROWSER_DOWNLOAD_TIMEOUT // 60} мин"
            )
        return plain_get(*args, **kwargs)

    requests.get = get_with_timeout
    try:
        fetcher.install()
        if ALLOW_GEOIP:
            download_geoip(deadline)
        maybe_download_addons(list(DefaultAddons))
    finally:
        requests.get = plain_get
    return pkgman.installed_verstr()


def ensure_browser() -> None:
    """Refuse to start on a broken install, install the pinned build when nothing is there."""
    version, complete = browser_install_state()
    pinned = "-".join(pinned_browser())
    if version is None:
        logger.info(f"Camoufox browser is not installed, downloading build {pinned}")
        fetch_pinned_browser()
        return
    if not complete:
        raise BrowserProblem(
            "файлы браузера Camoufox повреждены или скачаны не полностью — выполните "
            "uv run app/deploy.py --fetch-browser"
        )
    if version != pinned:
        logger.warning(
            f"Camoufox browser {version} is installed, the tested build is {pinned}. "
            "If the browser fails to start, run: uv run app/deploy.py --fetch-browser"
        )


class BrowserProblem(Exception):
    pass


# ---------------------------------------------------------------- ffmpeg for RECORD_VIDEO

# Playwright writes the video through its own ffmpeg build, which `camoufox fetch` never
# installs, so a clean machine with RECORD_VIDEO=true dies at launch without it.
FFMPEG_INSTALL_TIMEOUT = 5 * 60
FFMPEG_EXECUTABLES = {"win32": "ffmpeg-win64.exe", "darwin": "ffmpeg-mac"}
FFMPEG_INSTALL_COMMAND = "uv run python -m playwright install ffmpeg"


class FfmpegProblem(Exception):
    pass


def playwright_browsers_dir() -> Path:
    """Where Playwright keeps browsers and ffmpeg (same rules as its registry)."""
    import playwright

    package = Path(playwright.__file__).parent.joinpath("driver", "package")
    env = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if env == "0":
        return package.joinpath(".local-browsers")
    if env:
        return Path(env).absolute()
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or Path.home().joinpath("AppData", "Local")
    elif sys.platform == "darwin":
        base = Path.home().joinpath("Library", "Caches")
    else:
        base = os.environ.get("XDG_CACHE_HOME") or Path.home().joinpath(".cache")
    return Path(base).joinpath("ms-playwright")


def ffmpeg_candidates() -> list[Path]:
    """Executable paths Playwright may use for the installed driver's ffmpeg revision."""
    import playwright

    browsers_json = Path(playwright.__file__).parent.joinpath("driver", "package", "browsers.json")
    entry = next(
        b for b in json.loads(browsers_json.read_text("utf-8"))["browsers"] if b["name"] == "ffmpeg"
    )
    name = FFMPEG_EXECUTABLES.get(sys.platform, "ffmpeg-linux")
    root = playwright_browsers_dir()
    dirs = [f"ffmpeg-{entry['revision']}"]
    # A per-platform override lands in its own folder; I don't compute Playwright's platform
    # tag, so every override is a candidate.
    for platform, revision in (entry.get("revisionOverrides") or {}).items():
        dirs.append(f"ffmpeg_{platform}_special".replace("-", "_") + f"-{revision}")
    return [root.joinpath(d, name) for d in dirs]


def find_ffmpeg() -> Path | None:
    try:
        return next((p for p in ffmpeg_candidates() if p.is_file()), None)
    except (OSError, ValueError, KeyError, StopIteration):
        return None


def _kill_tree(proc) -> None:
    import subprocess

    with suppress(OSError):
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=30
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    with suppress(Exception):
        proc.kill()
        proc.wait(10)


def run_ffmpeg_install(timeout: float) -> tuple[int, str]:
    """(exit code, output) of `python -m playwright install ffmpeg` in this interpreter."""
    import subprocess

    # The CLI is a Python wrapper around a Node process, so a timeout has to take down
    # the whole tree, not just the wrapper.
    extra = (
        dict(creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        if sys.platform == "win32"
        else dict(start_new_session=True)
    )
    proc = subprocess.Popen(
        [sys.executable, "-m", "playwright", "install", "ffmpeg"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        **extra,
    )
    try:
        output, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        raise
    return proc.returncode, output or ""


def ensure_ffmpeg() -> Path:
    """Return Playwright's ffmpeg, installing it when absent; FfmpegProblem says why not."""
    import subprocess

    found = find_ffmpeg()
    if found:
        return found
    try:
        expected = ffmpeg_candidates()[0]
    except Exception as err:
        raise FfmpegProblem(
            f"не удалось узнать версию ffmpeg у Playwright ({short_error(err, 120)})"
        ) from err
    logger.info(f"Playwright ffmpeg is missing ({expected}), installing it for RECORD_VIDEO")
    started = time.monotonic()
    try:
        code, output = run_ffmpeg_install(FFMPEG_INSTALL_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise FfmpegProblem(
            f"ffmpeg для записи не скачался за {FFMPEG_INSTALL_TIMEOUT // 60} мин"
        ) from None
    except OSError as err:
        raise FfmpegProblem(
            f"не удалось запустить установку ffmpeg ({short_error(err, 120)})"
        ) from err
    if code != 0:
        logger.debug(f"playwright install ffmpeg output: {redact(output[-2000:])}")
        lines = [re.sub(r"\x1b\[[0-9;]*m", "", ln).strip() for ln in output.splitlines()]
        lines = [ln for ln in lines if ln]
        # The Node CLI retries and ends with a generic "Download failure" under stack traces;
        # the first "Error: ..." line carries the real cause (DNS, refused, proxy).
        errors = [ln for ln in lines if ln.startswith("Error")]
        why = redact(errors[0] if errors else (lines or [""])[-1])[:200]
        raise FfmpegProblem(
            f"установка ffmpeg завершилась с кодом {code}" + (f": {why}" if why else "")
        )
    found = find_ffmpeg()
    if not found:
        raise FfmpegProblem(f"после установки ffmpeg не найден в {expected.parent}")
    logger.info(f"Playwright ffmpeg installed in {time.monotonic() - started:.0f} s: {found}")
    return found


def launch_failure(options: dict, err: BaseException | None) -> BrowserProblem | None:
    """With recording on, name the video side of a failed launch instead of the browser."""
    if not options.get("record_video_dir"):
        return None
    # Proxy and install problems surface here too and already have exact wording.
    text = str(err) if err else ""
    if err and not re.search(
        r"ffmpeg|launch|Connection closed|Browser closed|has been closed", text
    ):
        return None
    if not find_ffmpeg():
        return BrowserProblem(
            "браузер не запустился: для записи видео (RECORD_VIDEO=true) нет ffmpeg "
            f"Playwright — выполните {FFMPEG_INSTALL_COMMAND} или выключите RECORD_VIDEO"
        )
    what = short_error(err, 160) if err else f"нет ответа за {BROWSER_LAUNCH_TIMEOUT} с"
    return BrowserProblem(
        f"браузер не запустился с записью видео (RECORD_VIDEO=true): {what} — "
        "проверьте прогон без RECORD_VIDEO"
    )


def browser_options(account: EpicAccount, headless: bool, record_dir: Path | None = None) -> dict:
    s = _settings()
    proxy = s.proxy_for(account)
    profile_dir = s.user_data_dir_for(account.email)
    extra = {}
    if record_dir:
        width, height = VIDEO_SIZE
        extra = dict(
            record_video_dir=str(record_dir),
            # no_viewport leaves Playwright without a size to scale to, so I give it one.
            record_video_size={"width": width, "height": height},
        )
    return dict(
        persistent_context=True,
        user_data_dir=str(profile_dir),
        proxy=proxy,
        geoip=bool(proxy),
        humanize=0.2,
        headless=headless,
        # Without this Playwright pins a 1280x720 viewport whatever the window size is.
        no_viewport=True,
        **profile_fingerprint(profile_dir),
        **extra,
    )


class BrowserSession:
    """AsyncCamoufox with a bounded launch and a close that always runs and never hangs."""

    def __init__(self, options: dict):
        from camoufox import AsyncCamoufox

        self._cm = AsyncCamoufox(**options)
        self._options = options
        self.context = None

    async def __aenter__(self):
        from camoufox import pkgman

        # Camoufox looks for its bundled `fonts` folder relative to the working directory;
        # without them a Linux container renders squares and the solver cannot read the
        # task. The driver and the browser inherit the cwd at spawn, so I switch it only for
        # the launch.
        cwd = os.getcwd()
        browser_dir = Path(pkgman.INSTALL_DIR)
        try:
            if browser_dir.is_dir():
                os.chdir(browser_dir)
            self.context = await asyncio.wait_for(self._cm.__aenter__(), BROWSER_LAUNCH_TIMEOUT)
        except asyncio.TimeoutError:
            await self._close()
            raise launch_failure(self._options, None) or BrowserProblem(
                f"браузер не запустился за {BROWSER_LAUNCH_TIMEOUT} с — попробуйте "
                "uv run app/deploy.py --fetch-browser"
            ) from None
        except Exception as err:
            await self._close()
            if isinstance(err, BrowserProblem) or not (
                problem := launch_failure(self._options, err)
            ):
                raise
            raise problem from err
        except BaseException:
            await self._close()
            raise
        finally:
            with suppress(OSError):
                os.chdir(cwd)
        return self.context

    async def __aexit__(self, *exc):
        await self._close()
        return False

    async def _close(self):
        try:
            await asyncio.wait_for(self._cm.__aexit__(None, None, None), BROWSER_CLOSE_TIMEOUT)
        except BaseException as err:
            if isinstance(err, (KeyboardInterrupt, SystemExit)):
                raise
            logger.debug(f"Browser close: {short_error(err)}")


def explain_error(err: BaseException) -> str:
    """A short Russian reason for the report; the raw text stays in the debug log."""
    from camoufox.exceptions import CamoufoxNotInstalled, InvalidProxy, UnknownIPLocation

    name = type(err).__name__
    if isinstance(err, BrowserProblem):
        return str(err)
    if isinstance(err, InvalidProxy):
        return "прокси недоступен или указан неверно — проверьте EPIC_PROXY / proxy аккаунта"
    if isinstance(err, UnknownIPLocation):
        return "не удалось определить страну по IP прокси"
    if isinstance(err, CamoufoxNotInstalled):
        return "браузер Camoufox не установлен — выполните uv run app/deploy.py --fetch-browser"
    if name == "NotLoggedInError":
        return "сессия Epic пропала во время работы"
    text = str(err)
    if "Target page, context or browser has been closed" in text or "Browser closed" in text:
        return "браузер неожиданно закрылся"
    if "Failed to launch" in text or "launch_persistent_context" in text:
        return "браузер не запустился — попробуйте uv run app/deploy.py --fetch-browser"
    if "net::ERR" in text or "NS_ERROR" in text:
        return "нет связи с сайтом Epic (сеть или прокси)"
    return f"внутренняя ошибка ({name}), подробности в логе"


# ---------------------------------------------------------------- one account / one run


def explain_captcha_failures(results, watch) -> None:
    """Add the Gemini side of the story to a claim that failed on the captcha: "captcha
    not passed" alone sends people after their key when the server was merely busy."""
    from models import ClaimStatus

    failure = watch.final_failure()
    if failure is None:
        return
    for r in results:
        if r.status == ClaimStatus.FAILED and "капч" in (r.detail or "").lower():
            r.detail = f"{r.detail}: {failure.message}"


async def _process_account(
    account: EpicAccount, report: AccountReport, headless: bool, record_dir: Path | None = None
):
    from models import NotLoggedInError
    from services.epic_authorization_service import EpicAuthorization, GeminiErrorWatch
    from services.epic_games_service import EpicAgent

    proxy = _settings().proxy_for(account)
    if proxy:
        logger.debug(f"Routing {account.masked_email} through proxy {proxy['server']}")

    async with BrowserSession(browser_options(account, headless, record_dir)) as context:
        page = context.pages[0] if context.pages else await context.new_page()

        auth = EpicAuthorization(page, account)
        if not await auth.invoke():
            report.login_error = auth.failure.message if auth.failure else "вход не удался"
            logger.error(f"Login failed for {account.masked_email}: {report.login_error}")
            return
        report.logged_in = True

        game_page = await context.new_page()
        try:
            with GeminiErrorWatch() as watch:
                report.results = list(await EpicAgent(game_page).collect_epic_games() or [])
        except NotLoggedInError:
            report.logged_in = False
            report.login_error = "магазин Epic не видит сессию после входа"
        else:
            explain_captcha_failures(report.results, watch)


async def process_account(
    account: EpicAccount, headless: bool, record_dir: Path | None = None
) -> AccountReport:
    report = AccountReport(email=account.masked_email)
    limit = _settings().TASK_TIMEOUT_SECONDS
    timer = asyncio.timeout(limit)
    try:
        async with timer:
            await _process_account(account, report, headless, record_dir)
    except TimeoutError:
        if not timer.expired():
            raise
        message = f"превышено время обработки аккаунта ({limit} с, TASK_TIMEOUT_SECONDS)"
        logger.error(f"{account.masked_email}: account timed out after {limit}s")
        if report.logged_in:
            report.error = message
        else:
            report.login_error = message
    except Exception as err:
        reason = explain_error(err)
        logger.error(f"{account.masked_email}: {short_error(err)}")
        logger.debug(redact("".join(traceback.format_exception(err))))
        if report.logged_in:
            report.error = reason
        else:
            report.login_error = reason
    return report


def write_last_run(finished_at: datetime) -> None:
    with suppress(OSError):
        LAST_RUN_FILE.parent.mkdir(parents=True, exist_ok=True)
        LAST_RUN_FILE.write_text(json.dumps({"finished_at": finished_at.isoformat()}), "utf-8")


def last_run_age(now: datetime | None = None) -> timedelta | None:
    try:
        data = json.loads(LAST_RUN_FILE.read_text("utf-8"))
        finished = datetime.fromisoformat(data["finished_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return (now or datetime.now(timezone.utc)) - finished


async def run_all_accounts(headless: bool | None = None) -> RunReport:
    """Process every account in turn; one account's failure never blocks the rest."""
    s = _settings()
    headless = s.HEADLESS if headless is None else headless
    report = RunReport()
    record_dir = None
    if s.RECORD_VIDEO:
        try:
            await asyncio.to_thread(ensure_ffmpeg)
        except Exception as err:
            why = str(err) if isinstance(err, FfmpegProblem) else short_error(err, 200)
            logger.warning(f"Video recording is off for this run: {why}")
            report.notes.append(f"видео не записано: {why}")
        else:
            record_dir = RECORD_DIR.joinpath(datetime.now().strftime("%Y-%m-%d_%H-%M-%S"))
            record_dir.mkdir(parents=True, exist_ok=True)
    try:
        await asyncio.to_thread(ensure_browser)
    except Exception as err:
        reason = explain_error(err)
        logger.error(f"Browser is not ready: {short_error(err)}")
        report.accounts = [
            AccountReport(email=a.masked_email, login_error=reason) for a in s.accounts
        ]
    else:
        from services.captcha import enable_thinking

        # The claim flow builds its own solver, so the switch is made once for the whole run.
        enable_thinking(s.gemini_models)
        total = len(s.accounts)
        for idx, account in enumerate(s.accounts, start=1):
            logger.info(f"[{idx}/{total}] {account.masked_email}")
            report.accounts.append(await process_account(account, headless, record_dir))

    report.finished_at = datetime.now(timezone.utc)
    write_last_run(report.finished_at)
    try:
        await publish_report(report)
    except Exception as err:
        logger.error(f"Could not publish the report: {short_error(err)}")
    if record_dir:
        videos = sorted(record_dir.glob("*.webm"))
        logger.info(f"Video recordings ({len(videos)}): {record_dir}")
    return report


# ---------------------------------------------------------------- stop handling


def install_stop_handlers(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()

    def request_stop(*_):
        loop.call_soon_threadsafe(stop.set)

    if sys.platform != "win32":
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        return
    # Windows has no add_signal_handler; the proactor loop wakes on signals through its
    # wakeup fd, so a plain handler that schedules stop.set() is enough.
    for name in ("SIGINT", "SIGBREAK", "SIGTERM"):
        if sig := getattr(signal, name, None):
            with suppress(ValueError, OSError):
                signal.signal(sig, request_stop)


async def run_until_stopped(stop: asyncio.Event, work: Awaitable):
    """Run `work`; on a stop request cancel it so every browser closes on the way out."""
    task = asyncio.ensure_future(work)
    waiter = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        waiter.cancel()
    if task.done():
        return task.result()
    logger.warning("Stop requested, closing the browser")
    task.cancel()
    with suppress(BaseException):
        await asyncio.wait_for(task, STOP_GRACE_SECONDS)
    return None


# ---------------------------------------------------------------- modes


def safe_summary(s: EpicSettings) -> List[str]:
    accounts = s.accounts
    proxies = []
    for a in accounts:
        if p := s.proxy_for(a):
            server = p["server"]
            if server not in proxies:
                proxies.append(server)
    lines = [
        f"Accounts: {len(accounts)} ({', '.join(a.masked_email for a in accounts) or '-'})",
        f"Proxy: {', '.join(proxies) if proxies else 'none'}",
        f"Gemini model(s): {', '.join(s.gemini_models)}",
        (
            f"Schedule: {s.CRON_SCHEDULE} ({s.SCHEDULE_TIMEZONE})"
            if s.ENABLE_APSCHEDULER
            else "Schedule: off (single run)"
        ),
        f"Headless: {'yes' if s.HEADLESS else 'no'}; task timeout: {s.TASK_TIMEOUT_SECONDS}s"
        + ("; video recording: ON" if s.RECORD_VIDEO else ""),
        f"Telegram: {'yes' if s.telegram_enabled else 'no'}; "
        f"TOTP: {'yes' if any(a.totp_secret for a in accounts) else 'no'}; "
        f"mail codes: {'yes' if any(s.mail_for(a) for a in accounts) else 'no'}",
        f"Data dir: {VOLUMES_DIR}",
    ]
    for item in s.replaced_models:
        lines.append(f"Retired model ignored: {item} -> {s.GEMINI_MODEL}")
    return lines


def print_config_problems(problems: List[str]) -> None:
    found = [str(p) for p in env_files() if p.is_file()]
    print("❌ Epic-Claimer не запущен — проблема в настройках:", file=sys.stderr)
    for p in problems:
        print(f"  • {redact(p)}", file=sys.stderr)
    where = ", ".join(found) if found else "файлы .env не найдены, только переменные окружения"
    print(f"Настройки читаются из: {where}", file=sys.stderr)
    if launcher_command():
        print(f"Исправить настройки: {command_hint('setup')}", file=sys.stderr)
    print(f"Проверить всё сразу: {command_hint('check')}", file=sys.stderr)


async def serve(skip_first_run: bool) -> int:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.triggers.cron import CronTrigger

    s = _settings()
    stop = asyncio.Event()
    install_stop_handlers(stop)

    if not skip_first_run:
        await run_until_stopped(stop, run_all_accounts())
        if stop.is_set():
            return EXIT_OK

    active: set[asyncio.Task] = set()

    async def scheduled_run():
        task = asyncio.current_task()
        active.add(task)
        try:
            prune_old_files(_data_dirs(), DATA_RETENTION_DAYS)
            await run_all_accounts()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            logger.error(f"Scheduled run crashed: {short_error(err)}")
        finally:
            active.discard(task)

    trigger = CronTrigger.from_crontab(s.CRON_SCHEDULE, timezone=s.SCHEDULE_TIMEZONE)
    scheduler = AsyncIOScheduler(timezone=s.SCHEDULE_TIMEZONE)
    scheduler.add_job(
        scheduled_run,
        trigger=trigger,
        id="epic_games_task",
        name="epic_games_task",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=MISFIRE_GRACE_SECONDS,
        replace_existing=True,
    )
    scheduler.start()
    logger.success("Scheduler started")
    for job in scheduler.get_jobs():
        if next_run := job.next_run_time:
            logger.info(f"Next run: {next_run.strftime('%Y-%m-%d %H:%M %Z')}")

    try:
        await stop.wait()
    finally:
        scheduler.shutdown(wait=False)
        for task in list(active):
            task.cancel()
        if active:
            with suppress(BaseException):
                await asyncio.wait(list(active), timeout=STOP_GRACE_SECONDS)
        logger.success("Scheduler stopped")
    return EXIT_OK


async def run_once() -> int:
    stop = asyncio.Event()
    install_stop_handlers(stop)
    report = await run_until_stopped(stop, run_all_accounts())
    return report.exit_code if report else EXIT_FAILED


def _data_dirs() -> List[Path]:
    return [SCREENSHOTS_DIR, HCAPTCHA_DIR, RECORD_DIR]


def has_display() -> bool:
    if sys.platform in ("win32", "darwin"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


async def manual_login(email_filter: str | None) -> int:
    from services.epic_authorization_service import (
        URL_CLAIM,
        read_login_state,
        wait_for_manual_login,
    )

    s = _settings()
    accounts = s.accounts
    if email_filter:
        accounts = [a for a in accounts if a.email.lower() == email_filter.strip().lower()]
        if not accounts:
            print(f"❌ Аккаунт {mask_email(email_filter)} не найден в настройках")
            return EXIT_CONFIG
    if not has_display():
        print(
            "❌ Ручной вход открывает окно браузера, а здесь нет экрана (DISPLAY не задан).\n"
            "   Запустите --login на компьютере с рабочим столом с тем же каталогом данных "
            "(EPIC_CLAIMER_HOME или app/volumes) — сессия сохранится в профиле."
        )
        return EXIT_FAILED
    try:
        ensure_browser()
    except Exception as err:
        print(f"❌ {explain_error(err)}")
        return EXIT_FAILED

    ok_all = True
    for account in accounts:
        who = account.masked_email
        try:
            async with BrowserSession(browser_options(account, headless=False)) as context:
                page = context.pages[0] if context.pages else await context.new_page()
                await page.goto(URL_CLAIM, wait_until="domcontentloaded")
                if await read_login_state(page) == "true":
                    print(f"✅ {who}: уже выполнен вход, ничего делать не нужно")
                    continue
                print(
                    f"🔑 {who}: в открывшемся окне войдите в Epic Games (капча и код "
                    f"подтверждения — как обычно). Жду до {MANUAL_LOGIN_TIMEOUT // 60} минут…",
                    flush=True,
                )
                if await wait_for_manual_login(page, MANUAL_LOGIN_TIMEOUT):
                    print(f"✅ {who}: вход выполнен, сессия сохранена — дальше всё автоматически")
                else:
                    ok_all = False
                    print(f"❌ {who}: вход не завершён (окно закрыто или прошло 10 минут)")
        except Exception as err:
            ok_all = False
            logger.debug(redact("".join(traceback.format_exception(err))))
            print(f"❌ {who}: {explain_error(err)}")
    return EXIT_OK if ok_all else EXIT_FAILED


# ---------------------------------------------------------------- --check


GEMINI_CHECK_ATTEMPTS = 3
GEMINI_CHECK_PAUSE = 5
GEMINI_CHECK_TIMEOUT = 45


async def check_gemini_model(api_key: str, model: str) -> tuple[bool | None, str]:
    """True — works; None — a warning that must not fail --check (busy server, quota);
    False — the settings are wrong (rejected key, unknown model, anything unexplained)."""
    from services.epic_authorization_service import GEMINI_QUOTA_MESSAGE

    kind, detail = "other", ""
    for attempt in range(1, GEMINI_CHECK_ATTEMPTS + 1):
        kind, detail = await _probe_gemini(api_key, model)
        if kind != "busy" or attempt == GEMINI_CHECK_ATTEMPTS:
            break
        logger.debug(f"Gemini {model} is busy ({detail}), retry {attempt + 1}")
        await asyncio.sleep(GEMINI_CHECK_PAUSE * attempt)

    if kind == "ok":
        return True, detail
    if kind == "busy" and detail.startswith("нет связи"):
        return None, f"{detail}; ключ не проверен, попробуйте позже"
    if kind == "busy":
        return None, (
            f"сервер Gemini сейчас перегружен ({detail}, {GEMINI_CHECK_ATTEMPTS} попытки); "
            "ключ не отклонён, попробуйте позже"
        )
    if kind == "quota":
        return None, (
            f"{GEMINI_QUOTA_MESSAGE}. Вход по сохранённой сессии сработает и без Gemini ({detail})"
        )
    if kind == "key":
        return False, f"ключ GEMINI_API_KEY отклонён ({detail})"
    if kind == "model":
        return False, f"модель не найдена — проверьте GEMINI_MODEL ({detail})"
    return False, detail


async def _probe_gemini(api_key: str, model: str) -> tuple[str, str]:
    """One tiny request with the same generation config the captcha solver uses.

    Returns ("ok", timing) or (kind of error from classify_gemini_error, short text)."""
    from google import genai
    from google.genai import errors, types
    from hcaptcha_challenger.tools.internal.providers.gemini import GeminiProvider
    from pydantic import BaseModel

    from services.epic_authorization_service import classify_gemini_error

    class Pong(BaseModel):
        ok: bool

    provider = GeminiProvider(api_key=api_key, model=model)
    config = types.GenerateContentConfig(
        system_instruction="Answer with JSON only.",
        media_resolution=types.MediaResolution.MEDIA_RESOLUTION_HIGH,
        response_mime_type="application/json",
        response_schema=Pong,
    )
    set_thinking = getattr(provider, "_set_thinking_config", None)
    if callable(set_thinking):
        set_thinking(config=config)
    client = genai.Client(api_key=api_key)
    started = time.monotonic()
    try:
        await asyncio.wait_for(
            client.aio.models.generate_content(
                model=model, contents='Return {"ok": true}', config=config
            ),
            GEMINI_CHECK_TIMEOUT,
        )
    except errors.APIError as err:
        message = (err.message or "").strip().splitlines()[0][:200] if err.message else ""
        text = f"{err.code} {err.status or ''}: {message}".strip()
        return classify_gemini_error(err.code, text), redact(text)
    except asyncio.TimeoutError:
        return "busy", f"нет ответа за {GEMINI_CHECK_TIMEOUT} с"
    except Exception as err:
        # No HTTP answer at all (DNS, proxy, offline): nothing says the settings are wrong.
        return "busy", f"нет связи с Gemini: {short_error(err, 160)}"
    return "ok", f"ответ за {time.monotonic() - started:.1f} с"


async def run_check() -> int:
    s = _settings()
    failed = config_failed = False
    launcher = launcher_command()

    def line(ok: bool | str | None, text: str, *, config: bool = False):
        nonlocal failed, config_failed
        icon = {True: "✅", False: "❌", None: "➖", "warn": "⚠️"}[ok]
        failed = failed or ok is False
        config_failed = config_failed or (config and ok is False)
        print(f"{icon} {redact(text)}", flush=True)

    print("Epic-Claimer — проверка настроек\n")
    found = [str(p) for p in env_files() if p.is_file()]
    line(
        True,
        f"Настройки прочитаны ({', '.join(found) if found else 'только переменные окружения'})",
    )
    line(None, f"Каталог данных: {VOLUMES_DIR}")
    for item in s.replaced_models:
        line(None, f"Устаревшая модель проигнорирована: {item} → {s.GEMINI_MODEL}")

    # Under the launcher the OS scheduler runs `--once`, so CRON_SCHEDULE is never used.
    builtin_schedule = s.ENABLE_APSCHEDULER and not launcher
    problems = s.problems(need_gemini=False, need_schedule=builtin_schedule)
    for p in problems:
        line(False, p, config=True)
    if s.accounts:
        line(
            True, f"Аккаунтов: {len(s.accounts)} ({', '.join(a.masked_email for a in s.accounts)})"
        )
    for a in s.accounts:
        if p := s.proxy_for(a):
            line(None, f"{a.masked_email}: прокси {p['server']}")

    if launcher:
        line(None, f"Расписание задаёт автозапуск — состояние: {launcher} autostart status")
    elif s.ENABLE_APSCHEDULER and not s.cron_error():
        from apscheduler.triggers.cron import CronTrigger

        trigger = CronTrigger.from_crontab(s.CRON_SCHEDULE, timezone=s.SCHEDULE_TIMEZONE)
        nxt = trigger.get_next_fire_time(None, datetime.now(trigger.timezone))
        line(
            True,
            f"Расписание {s.CRON_SCHEDULE} ({s.SCHEDULE_TIMEZONE}), ближайший запуск {nxt:%Y-%m-%d %H:%M %Z}",
        )
    elif not s.ENABLE_APSCHEDULER:
        line(None, "Расписание выключено (ENABLE_APSCHEDULER=false): один прогон за запуск")

    key = s.GEMINI_API_KEY.get_secret_value()
    if not key:
        line(False, "GEMINI_API_KEY не задан — https://aistudio.google.com/app/apikey", config=True)
    else:
        from services.captcha import enable_thinking

        enable_thinking(s.gemini_models)
        for model in s.gemini_models:
            ok, detail = await check_gemini_model(key, model)
            line("warn" if ok is None else ok, f"Gemini {model}: {detail}")

    if s.telegram_enabled:
        ok, reason = await send_telegram(
            "✅ Epic-Claimer: проверка настроек — уведомления работают",
            s.TELEGRAM_BOT_TOKEN.get_secret_value(),
            s.TELEGRAM_CHAT_ID,
        )
        line(
            ok,
            (
                "Telegram работает — отправлено тестовое сообщение (оно приходит при каждой проверке)"
                if ok
                else f"Telegram: {reason}"
            ),
        )
    elif s.TELEGRAM_BOT_TOKEN or s.TELEGRAM_CHAT_ID:
        line(False, "Telegram: нужны оба значения — TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID")
    else:
        line(None, "Telegram не настроен (необязательно)")

    from services.mfa import MfaError, check_mailbox, is_valid_totp_secret

    mail_checked: set[tuple] = set()
    for a in s.accounts:
        if a.totp_secret:
            ok = is_valid_totp_secret(a.totp_secret.get_secret_value())
            line(
                ok,
                f"{a.masked_email}: TOTP-секрет "
                + ("корректен" if ok else "не похож на base32-ключ"),
            )
        mail = s.mail_for(a)
        if not mail:
            if not a.totp_secret:
                line(
                    None,
                    f"{a.masked_email}: 2FA-коды не настроены (нужно, только если 2FA включена)",
                )
            continue
        key_ = (mail.user.lower(), mail.host, mail.port)
        if key_ in mail_checked:
            continue
        mail_checked.add(key_)
        try:
            await asyncio.wait_for(asyncio.to_thread(check_mailbox, mail), 60)
            line(True, f"Почта {mail.masked_user} ({mail.host}): вход по IMAP выполнен")
        except MfaError as err:
            line(False, str(err))
        except asyncio.TimeoutError:
            line(False, f"Почта {mail.masked_user}: сервер {mail.host} не ответил за 60 с")

    from camoufox import pkgman

    version, complete = browser_install_state()
    pinned = "-".join(pinned_browser())
    where = pkgman.INSTALL_DIR
    if version is None:
        line(
            None, f"Браузер Camoufox не найден в {where} — скачается при первом прогоне ({pinned})"
        )
    elif not complete:
        line(False, f"Браузер Camoufox в {where} повреждён — uv run app/deploy.py --fetch-browser")
    elif version != pinned:
        line(None, f"Браузер Camoufox {version} (проверенная сборка {pinned}: --fetch-browser)")
    else:
        line(True, f"Браузер Camoufox {version} ({where})")
    if s.RECORD_VIDEO:
        if found := find_ffmpeg():
            line(True, f"ffmpeg для записи видео: есть ({found})")
        else:
            line(
                None,
                f"ffmpeg для записи видео не найден в {playwright_browsers_dir()} — "
                "будет скачан перед первым прогоном",
            )

    try:
        from services.epic_games_service import get_promotions

        promos = get_promotions()
        if inspect.isawaitable(promos):
            promos = await asyncio.wait_for(promos, 60)
        titles = [p.title for p in promos or []]
        line(True, f"Раздачи Epic сейчас: {', '.join(titles) if titles else 'нет бесплатных игр'}")
    except Exception as err:
        line(False, f"Не удалось получить список раздач Epic: {short_error(err, 200)}")

    print()
    if config_failed:
        print("Итог: ошибка в настройках (❌ выше)")
        if launcher:
            print(f"Исправить настройки: {command_hint('setup')}")
        return EXIT_CONFIG
    print("Итог: всё в порядке" if not failed else "Итог: есть проблемы (❌ выше)")
    return EXIT_FAILED if failed else EXIT_OK


# ---------------------------------------------------------------- main


def parse_args(argv: List[str] | None):
    parser = argparse.ArgumentParser(
        prog="deploy.py", description="Epic-Claimer: забирает бесплатные игры Epic Games Store"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="один прогон и выход")
    mode.add_argument("--check", action="store_true", help="проверить настройки без браузера")
    mode.add_argument(
        "--login",
        nargs="?",
        const="",
        metavar="EMAIL",
        help="войти вручную в окне браузера (все аккаунты или указанный)",
    )
    mode.add_argument(
        "--fetch-browser", action="store_true", help="скачать проверенную сборку браузера Camoufox"
    )
    return parser.parse_args(argv)


def main(argv: List[str] | None = None) -> int:
    args = parse_args(argv)
    s = _settings()
    quiet = args.check or args.login is not None or args.fetch_browser
    init_log(
        level=os.getenv("LOG_LEVEL") or ("WARNING" if quiet else "DEBUG"),
        tz=s.SCHEDULE_TIMEZONE,
        runtime=LOG_DIR.joinpath("runtime.log"),
        error=LOG_DIR.joinpath("error.log"),
        serialize=LOG_DIR.joinpath("serialize.log"),
    )

    if browser_dir := use_private_browser_dir():
        logger.debug(f"Camoufox browser folder: {browser_dir}")

    # Runs at image build time, before any .env exists, so it needs no settings at all.
    if args.fetch_browser:
        print(
            "Скачиваю браузер Camoufox, базу GeoIP (страна по IP прокси) и дополнения — "
            "это несколько минут…",
            flush=True,
        )
        try:
            version = fetch_pinned_browser()
        except Exception as err:
            print(f"❌ Не удалось скачать браузер: {short_error(err)}")
            return EXIT_FAILED
        print(f"✅ Браузер Camoufox {version} установлен")
        return EXIT_OK

    if settings_module.SETTINGS_ERROR is not None:
        print_config_problems(settings_module.SETTINGS_ERROR.lines)
        return EXIT_CONFIG

    if args.check:
        return asyncio.run(run_check())

    if args.login is not None:
        problems = s.problems(need_gemini=False)
        if problems:
            print_config_problems(problems)
            return EXIT_CONFIG
        return asyncio.run(manual_login(args.login or None))

    scheduler_mode = not args.once and s.ENABLE_APSCHEDULER
    problems = s.problems(need_gemini=True, need_schedule=scheduler_mode)
    if problems:
        print_config_problems(problems)
        return EXIT_CONFIG

    for item in safe_summary(s):
        logger.info(item)
    with suppress(Exception):
        removed = prune_old_files(_data_dirs(), DATA_RETENTION_DAYS)
        if removed:
            logger.debug(f"Removed {removed} file(s) older than {DATA_RETENTION_DAYS} days")

    if args.once:
        return asyncio.run(run_once())

    skip_first = False
    age = last_run_age()
    if age is not None and timedelta(0) <= age < RESTART_GUARD:
        skip_first = True
        logger.warning(
            f"Предыдущий прогон закончился {int(age.total_seconds() // 60)} мин назад — "
            "немедленный прогон пропущен (защита от цикла перезапусков). "
            "Запустить принудительно: uv run app/deploy.py --once"
        )

    if scheduler_mode:
        return asyncio.run(serve(skip_first_run=skip_first))
    if skip_first:
        return EXIT_OK
    return asyncio.run(run_once())


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
