"""A browser fingerprint that stays the same for one account profile across launches."""

import json
import os
from dataclasses import asdict
from pathlib import Path
from random import randint, randrange

from loguru import logger

# Camoufox otherwise picks windows/macos/linux at random on every launch, while the profile
# (cookies, Epic's trusted device) persists: Epic then sees one device changing its OS and
# starts offering macOS downloads and "device not supported" pages.
FINGERPRINT_OS = "windows"
FINGERPRINT_FILE = "epic-claimer-fingerprint.json"
FORMAT_VERSION = 1
SCREEN_SIZE = (1920, 1080)

_CAMOUFOX_OS = {"windows": "win", "macos": "mac", "linux": "lin"}


def _generate() -> dict:
    from browserforge.fingerprints import Screen
    from camoufox.fingerprints import generate_fingerprint
    from camoufox.webgl import sample_webgl

    width, height = SCREEN_SIZE
    fp = generate_fingerprint(
        screen=Screen(min_width=width, max_width=width, min_height=height, max_height=height),
        window=SCREEN_SIZE,
        os=FINGERPRINT_OS,
    )
    webgl = sample_webgl(_CAMOUFOX_OS[FINGERPRINT_OS])
    return {
        "version": FORMAT_VERSION,
        "os": FINGERPRINT_OS,
        "fingerprint": asdict(fp),
        "webgl": [webgl["webGl:vendor"], webgl["webGl:renderer"]],
        # Camoufox rolls these per launch too; I keep them with the rest of the device.
        "config": {
            "window.history.length": randrange(1, 6),
            "fonts:spacing_seed": randint(0, 1_073_741_823),
            "canvas:aaOffset": randint(-50, 50),
        },
    }


def _restore(data: dict):
    """Rebuild the browserforge dataclass; raises on anything that does not fit."""
    from browserforge.fingerprints import Fingerprint
    from browserforge.fingerprints.generator import NavigatorFingerprint, VideoCard
    from camoufox.fingerprints import ExtendedScreen
    from camoufox.webgl import sample_webgl

    if data.get("version") != FORMAT_VERSION or data.get("os") != FINGERPRINT_OS:
        raise ValueError("stale fingerprint")
    raw = dict(data["fingerprint"])
    # A fixed window size turns the screen into Camoufox's ExtendedScreen (adds screenY).
    raw["screen"] = ExtendedScreen(**raw["screen"])
    raw["navigator"] = NavigatorFingerprint(**raw["navigator"])
    if raw.get("videoCard") is not None:
        raw["videoCard"] = VideoCard(**raw["videoCard"])
    fp = Fingerprint(**raw)
    if "Windows" not in fp.navigator.userAgent:
        raise ValueError("fingerprint OS does not match")
    vendor, renderer = data["webgl"]
    sample_webgl(_CAMOUFOX_OS[FINGERPRINT_OS], vendor, renderer)
    config = {k: v for k, v in data["config"].items() if isinstance(v, int)}
    return fp, (vendor, renderer), config


def _write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def profile_fingerprint(profile_dir: Path) -> dict:
    """Camoufox launch options that reproduce the device saved in the profile."""
    path = Path(profile_dir) / FINGERPRINT_FILE
    data = None
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            fp, webgl, config = _restore(data)
        except Exception as e:
            logger.warning(f"Saved browser fingerprint is unusable ({type(e).__name__}), new one")
            data = None
    if data is None:
        data = _generate()
        fp, webgl, config = _restore(data)
        _write(path, data)
        logger.info(f"Created a {FINGERPRINT_OS} browser fingerprint for this profile")
    return {
        "os": FINGERPRINT_OS,
        "fingerprint": fp,
        "webgl_config": webgl,
        "config": config,
        # The fingerprint comes from Camoufox's own generator, so its "custom fingerprint"
        # and "manual config" leak warnings do not apply here.
        "i_know_what_im_doing": True,
    }
