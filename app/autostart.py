"""Run Epic-Claimer on a schedule without admin rights: Task Scheduler, systemd/cron, launchd.

Everything that builds text or arguments is a pure function so it can be tested on any OS;
only enable/disable/status touch the system.
"""

from __future__ import annotations

import base64
import os
import plistlib
import shlex
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path

# 16:10 and 04:10 UTC, the same schedule the Docker image uses.
UTC_TIMES: tuple[tuple[int, int], ...] = ((16, 10), (4, 10))

DEFAULT_TASK_NAME = "Epic-Claimer"
LAUNCHD_LABEL = "com.epic-claimer"
SYSTEMD_UNIT = "epic-claimer"
CRON_MARK = "# epic-claimer"


class AutostartError(Exception):
    """A problem explained in plain Russian."""


@dataclass(frozen=True)
class Job:
    python: Path  # the venv interpreter that runs the launcher
    script: Path  # app/launcher.py
    home: Path  # EPIC_CLAIMER_HOME
    workdir: Path  # project root

    def argv(self) -> list[str]:
        return [str(self.python), str(self.script), "--home", str(self.home), "run", "--quiet"]


def task_name() -> str:
    return os.environ.get("EPIC_CLAIMER_TASK_NAME") or DEFAULT_TASK_NAME


# ---------------------------------------------------------------- time


def local_times(
    utc_times=UTC_TIMES, now: datetime | None = None, tz: tzinfo | None = None
) -> list[tuple[int, int]]:
    """UTC wall-clock times as local ones, using the UTC offset in force on `now`'s date."""
    now = now or datetime.now(timezone.utc)
    out = set()
    for hour, minute in utc_times:
        moment = datetime(now.year, now.month, now.day, hour, minute, tzinfo=timezone.utc)
        local = moment.astimezone(tz) if tz else moment.astimezone()
        out.add((local.hour, local.minute))
    return sorted(out)


def fmt_times(times) -> list[str]:
    return [f"{h:02d}:{m:02d}" for h, m in times]


def next_run(times, now: datetime) -> datetime:
    """Next moment (same tzinfo as `now`) at one of the daily wall-clock `times`."""
    candidates = []
    for day in (0, 1):
        for hour, minute in times:
            base = now + timedelta(days=day)
            candidates.append(base.replace(hour=hour, minute=minute, second=0, microsecond=0))
    return min(c for c in candidates if c > now)


# ---------------------------------------------------------------- Windows

WINDOWS_REGISTER_PS = r"""
$ErrorActionPreference = 'Stop'
try {
  $action = New-ScheduledTaskAction -Execute $env:EC_EXE -Argument $env:EC_ARGS -WorkingDirectory $env:EC_WORKDIR
  $triggers = @()
  foreach ($t in $env:EC_TIMES.Split(',')) {
    $triggers += New-ScheduledTaskTrigger -Daily -At ([datetime]::ParseExact($t, 'HH:mm', $null))
  }
  $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -Hidden -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 3)
  Register-ScheduledTask -TaskName $env:EC_TASK -Action $action -Trigger $triggers `
    -Settings $settings -Description 'Epic-Claimer: claim free Epic Games' -Force | Out-Null
} catch {
  [Console]::Error.WriteLine($_.Exception.Message)
  exit 1
}
"""

WINDOWS_REMOVE_PS = r"""
$ErrorActionPreference = 'Stop'
try {
  if (Get-ScheduledTask -TaskName $env:EC_TASK -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $env:EC_TASK -Confirm:$false
  }
} catch {
  [Console]::Error.WriteLine($_.Exception.Message)
  exit 1
}
"""

WINDOWS_STATUS_PS = r"""
$t = Get-ScheduledTask -TaskName $env:EC_TASK -ErrorAction SilentlyContinue
if (-not $t) { 'STATE=none'; exit 0 }
$i = $t | Get-ScheduledTaskInfo
'STATE=' + $t.State
'NEXT=' + $i.NextRunTime.ToString('yyyy-MM-ddTHH:mm:ss')
'LAST=' + $i.LastRunTime.ToString('yyyy-MM-ddTHH:mm:ss')
'RESULT=' + $i.LastTaskResult
'EXE=' + $t.Actions[0].Execute
'ARGS=' + $t.Actions[0].Arguments
"""


def powershell_command(script: str) -> list[str]:
    """-EncodedCommand keeps the script immune to quoting and console code pages."""
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-EncodedCommand",
        encoded,
    ]


def windows_gui_python(python: Path) -> Path:
    """pythonw.exe has no console window, which is what a hidden scheduled run needs."""
    candidate = python.with_name("pythonw.exe")
    return candidate if candidate.is_file() else python


def windows_env(job: Job, times, name: str | None = None) -> dict[str, str]:
    # Values travel through the environment so Cyrillic paths never touch a command line.
    return {
        "EC_TASK": name or task_name(),
        "EC_EXE": str(windows_gui_python(job.python)),
        "EC_ARGS": subprocess.list2cmdline(job.argv()[1:]),
        "EC_WORKDIR": str(job.workdir),
        "EC_TIMES": ",".join(fmt_times(times)),
    }


# ---------------------------------------------------------------- Linux


def _systemd_quote(arg: str) -> str:
    arg = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
    return f'"{arg}"'


def systemd_service_text(job: Job) -> str:
    exec_start = " ".join(_systemd_quote(a) for a in job.argv())
    home = _systemd_quote(f"EPIC_CLAIMER_HOME={job.home}")
    return (
        "[Unit]\n"
        "Description=Epic-Claimer: claim free Epic Games\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"WorkingDirectory={str(job.workdir).replace('%', '%%')}\n"
        f"Environment={home}\n"
        f"ExecStart={exec_start}\n"
        "TimeoutStartSec=3h\n"
    )


def systemd_timer_text(utc_times=UTC_TIMES) -> str:
    # systemd understands the "UTC" suffix itself, so no DST drift and no conversion needed.
    lines = "".join(f"OnCalendar=*-*-* {h:02d}:{m:02d}:00 UTC\n" for h, m in utc_times)
    return (
        "[Unit]\n"
        "Description=Epic-Claimer schedule\n"
        "\n"
        "[Timer]\n"
        f"{lines}"
        "Persistent=true\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def cron_lines(job: Job, times) -> list[str]:
    command = " ".join(shlex.quote(a) for a in job.argv()).replace("%", r"\%")
    workdir = shlex.quote(str(job.workdir)).replace("%", r"\%")
    return [f"{m} {h} * * * cd {workdir} && {command} {CRON_MARK}" for h, m in times]


def merge_crontab(current: str, new_lines: list[str]) -> str:
    kept = [ln for ln in current.splitlines() if CRON_MARK not in ln]
    return "\n".join(kept + new_lines) + "\n"


def strip_crontab(current: str) -> str:
    kept = [ln for ln in current.splitlines() if CRON_MARK not in ln]
    return "\n".join(kept) + "\n" if kept else ""


def systemd_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "systemd" / "user"


# ---------------------------------------------------------------- macOS


def launchd_plist(job: Job, times, log: Path) -> bytes:
    data = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": job.argv(),
        "WorkingDirectory": str(job.workdir),
        "EnvironmentVariables": {"EPIC_CLAIMER_HOME": str(job.home)},
        "StartCalendarInterval": [{"Hour": h, "Minute": m} for h, m in times],
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
        "ProcessType": "Background",
    }
    return plistlib.dumps(data)


def launchd_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"


# ---------------------------------------------------------------- execution


def _run(cmd, env=None, input_text=None) -> subprocess.CompletedProcess:
    encoding = "oem" if sys.platform == "win32" else "utf-8"
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding=encoding,
            errors="replace",
            env=env,
            input=input_text,
            timeout=90,
            stdin=subprocess.DEVNULL if input_text is None else None,
        )
    except FileNotFoundError as err:
        raise AutostartError(f"не найдена программа {cmd[0]}") from err
    except subprocess.TimeoutExpired as err:
        raise AutostartError(f"{cmd[0]} не ответила за 90 секунд") from err


def _ps(script: str, job_env: dict[str, str]) -> subprocess.CompletedProcess:
    return _run(powershell_command(script), env={**os.environ, **job_env})


def _fail(what: str, proc: subprocess.CompletedProcess) -> AutostartError:
    detail = (proc.stderr or proc.stdout or "").strip().splitlines()
    return AutostartError(f"{what}: {detail[-1] if detail else 'код ' + str(proc.returncode)}")


def _systemd_available() -> bool:
    if sys.platform != "linux":
        return False
    try:
        return _run(["systemctl", "--user", "show-environment"]).returncode == 0
    except AutostartError:
        return False


def enable(job: Job, now: datetime | None = None) -> list[str]:
    times = local_times(now=now)
    shown = ", ".join(fmt_times(times))
    if sys.platform == "win32":
        proc = _ps(WINDOWS_REGISTER_PS, windows_env(job, times))
        if proc.returncode != 0:
            raise _fail("Планировщик заданий отказал", proc)
        return [f"Задача «{task_name()}» создана в Планировщике заданий. Время запуска: {shown}."]
    if sys.platform == "darwin":
        path = launchd_path()
        log = job.home / "volumes" / "logs" / "autostart.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(launchd_plist(job, times, log))
        target = f"gui/{os.getuid()}"
        _run(["launchctl", "bootout", f"{target}/{LAUNCHD_LABEL}"])
        proc = _run(["launchctl", "bootstrap", target, str(path)])
        if proc.returncode != 0:
            raise _fail("launchd отказал", proc)
        return [
            f"Агент launchd создан: {path}. Время запуска: {shown}.",
            "Если Mac в это время спал, запуск выполнится сразу после пробуждения.",
        ]
    if _systemd_available():
        unit_dir = systemd_dir()
        unit_dir.mkdir(parents=True, exist_ok=True)
        (unit_dir / f"{SYSTEMD_UNIT}.service").write_text(systemd_service_text(job), "utf-8")
        (unit_dir / f"{SYSTEMD_UNIT}.timer").write_text(systemd_timer_text(), "utf-8")
        _run(["systemctl", "--user", "daemon-reload"])
        proc = _run(["systemctl", "--user", "enable", "--now", f"{SYSTEMD_UNIT}.timer"])
        if proc.returncode != 0:
            raise _fail("systemd отказал", proc)
        _remove_cron()
        return [
            f"Таймер systemd включён: {unit_dir / (SYSTEMD_UNIT + '.timer')}",
            "Запуски: 04:10 и 16:10 UTC; пропущенный запуск выполнится при следующем входе.",
            "Чтобы задача шла и без открытой сессии, один раз выполните: "
            "loginctl enable-linger $USER",
        ]
    current = _run(["crontab", "-l"])
    text = current.stdout if current.returncode == 0 else ""
    proc = _run(["crontab", "-"], input_text=merge_crontab(text, cron_lines(job, times)))
    if proc.returncode != 0:
        raise _fail("crontab отказал", proc)
    return [
        f"systemd недоступен, добавлена строка в crontab. Время запуска: {shown}.",
        "Cron не догоняет пропущенные запуски: компьютер должен быть включён в это время.",
    ]


def _remove_cron() -> bool:
    try:
        current = _run(["crontab", "-l"])
    except AutostartError:
        return False
    if current.returncode != 0 or CRON_MARK not in current.stdout:
        return False
    _run(["crontab", "-"], input_text=strip_crontab(current.stdout))
    return True


def disable() -> list[str]:
    if sys.platform == "win32":
        proc = _ps(WINDOWS_REMOVE_PS, {"EC_TASK": task_name()})
        if proc.returncode != 0:
            raise _fail("Не удалось удалить задачу", proc)
        return [f"Задача «{task_name()}» удалена из Планировщика заданий."]
    if sys.platform == "darwin":
        path = launchd_path()
        _run(["launchctl", "bootout", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"])
        existed = path.exists()
        path.unlink(missing_ok=True)
        return ["Агент launchd удалён." if existed else "Автозапуск и не был включён."]
    removed = False
    if _systemd_available():
        _run(["systemctl", "--user", "disable", "--now", f"{SYSTEMD_UNIT}.timer"])
    for suffix in ("service", "timer"):
        unit = systemd_dir() / f"{SYSTEMD_UNIT}.{suffix}"
        if unit.exists():
            unit.unlink()
            removed = True
    if removed and _systemd_available():
        _run(["systemctl", "--user", "daemon-reload"])
    removed = _remove_cron() or removed
    return ["Автозапуск выключен." if removed else "Автозапуск и не был включён."]


def status(now: datetime | None = None) -> list[str]:
    if sys.platform == "win32":
        proc = _ps(WINDOWS_STATUS_PS, {"EC_TASK": task_name()})
        if proc.returncode != 0:
            raise _fail("Не удалось прочитать задачу", proc)
        info = dict(ln.split("=", 1) for ln in proc.stdout.splitlines() if "=" in ln)
        if info.get("STATE", "none") == "none":
            return ["Автозапуск выключен."]
        lines = [f"Автозапуск включён (задача «{task_name()}», состояние: {info['STATE']})."]
        lines.append(f"Следующий запуск: {_fmt_iso(info.get('NEXT'))}")
        lines.append(f"Прошлый запуск: {_fmt_iso(info.get('LAST'), never='ещё не было')}")
        return lines
    path = launchd_path()
    now = now or datetime.now().astimezone()
    times = local_times(now=now)
    if sys.platform == "darwin":
        if not path.exists():
            return ["Автозапуск выключен."]
        loaded = _run(["launchctl", "print", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"]).returncode == 0
        nxt = next_run(times, now).strftime("%Y-%m-%d %H:%M")
        state = "включён" if loaded else "файл есть, но агент не загружен (включите заново)"
        return [f"Автозапуск {state}.", f"Следующий запуск: около {nxt}"]
    timer = f"{SYSTEMD_UNIT}.timer"
    if (systemd_dir() / timer).exists() and _systemd_available():
        enabled = _run(["systemctl", "--user", "is-enabled", timer]).stdout.strip()
        shown = _run(["systemctl", "--user", "show", timer, "-p", "NextElapseUSecRealtime"])
        nxt = shown.stdout.strip().split("=", 1)[-1] or "неизвестно"
        return [f"Автозапуск через systemd: {enabled}.", f"Следующий запуск: {nxt}"]
    try:
        current = _run(["crontab", "-l"])
    except AutostartError:
        current = None
    if current and current.returncode == 0 and CRON_MARK in current.stdout:
        nxt = next_run(times, now).strftime("%Y-%m-%d %H:%M")
        return ["Автозапуск включён (crontab).", f"Следующий запуск: около {nxt}"]
    return ["Автозапуск выключен."]


def _fmt_iso(value: str | None, never: str = "неизвестно") -> str:
    try:
        moment = datetime.fromisoformat(value or "")
    except ValueError:
        return never
    if moment.year < 2000:
        return never
    return moment.strftime("%d.%m.%Y %H:%M")
