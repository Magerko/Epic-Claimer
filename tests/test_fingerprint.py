import json

import fingerprint
from fingerprint import FINGERPRINT_FILE, profile_fingerprint


def test_fingerprint_is_saved_and_reused(tmp_path):
    first = profile_fingerprint(tmp_path)
    saved = (tmp_path / FINGERPRINT_FILE).read_text(encoding="utf-8")
    second = profile_fingerprint(tmp_path)
    assert first["os"] == "windows" and first["i_know_what_im_doing"] is True
    assert first["fingerprint"] == second["fingerprint"]
    assert first["webgl_config"] == second["webgl_config"]
    assert first["config"] == second["config"]
    assert (tmp_path / FINGERPRINT_FILE).read_text(encoding="utf-8") == saved


def test_broken_or_foreign_fingerprint_is_replaced(tmp_path):
    path = tmp_path / FINGERPRINT_FILE
    path.write_text("{not json", encoding="utf-8")
    assert "Windows" in profile_fingerprint(tmp_path)["fingerprint"].navigator.userAgent

    data = json.loads(path.read_text(encoding="utf-8"))
    data["fingerprint"]["navigator"][
        "userAgent"
    ] = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:135.0) Gecko/20100101 Firefox/135.0"
    path.write_text(json.dumps(data), encoding="utf-8")
    options = profile_fingerprint(tmp_path)
    assert "Windows" in options["fingerprint"].navigator.userAgent
    assert (
        "Windows"
        in json.loads(path.read_text(encoding="utf-8"))["fingerprint"]["navigator"]["userAgent"]
    )


def test_old_format_is_replaced(tmp_path):
    path = tmp_path / FINGERPRINT_FILE
    profile_fingerprint(tmp_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["version"] = fingerprint.FORMAT_VERSION + 1
    path.write_text(json.dumps(data), encoding="utf-8")
    profile_fingerprint(tmp_path)
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == fingerprint.FORMAT_VERSION
