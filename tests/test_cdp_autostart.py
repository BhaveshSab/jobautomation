"""Chrome CDP auto-start: /hr, /refer and /fill must work even when the debug-port Chrome is not open."""
from __future__ import annotations

import threading
import urllib.request
from pathlib import Path
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from jobautomation.autofill import browser as br
from jobautomation.autofill.env import AutofillConfig


def test_cdp_endpoint_parses_host_and_port():
    assert br._cdp_endpoint("http://127.0.0.1:9222") == ("127.0.0.1", 9222)
    assert br._cdp_endpoint("http://localhost:9333/") == ("localhost", 9333)
    assert br._cdp_endpoint("127.0.0.1:9222") == ("127.0.0.1", 9222)
    assert br._cdp_endpoint("") == ("127.0.0.1", 9222)


def test_cdp_reachable_false_when_port_closed_and_true_for_devtools_endpoint():
    # find a free port by binding then closing
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    assert br.cdp_reachable(f"http://127.0.0.1:{port}", timeout=0.5) is False

    class _H(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            data = b'{"Browser": "Chrome/140"}'
            self.send_response(200 if self.path == "/json/version" else 404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):  # silence
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        assert br.cdp_reachable(url) is True
        assert br.cdp_reachable(url + "/") is True
    finally:
        srv.shutdown()
        t.join(timeout=2)


def test_attach_cdp_starts_chrome_when_debug_port_is_not_open(monkeypatch):
    state = {"alive": False, "launched": [], "attach_calls": 0}
    sentinel = object()

    monkeypatch.setattr(br, "cdp_reachable", lambda url, timeout=1.5: state["alive"])

    def fake_launch(cfg, port):
        state["launched"].append((cfg.profile_dir, port))
        state["alive"] = True
        return object()

    def fake_attach(cfg, sync_playwright):
        state["attach_calls"] += 1
        return sentinel

    monkeypatch.setattr(br, "_launch_cdp_chrome", fake_launch)
    monkeypatch.setattr(br, "_attach_cdp_once", fake_attach)
    monkeypatch.setattr(br, "_import_playwright", lambda: object())

    cfg = AutofillConfig(profile_dir="C:/tmp/ja-profile", cdp_url="http://127.0.0.1:9222")
    sess = br.attach_cdp(cfg)
    assert sess is sentinel
    assert state["launched"] == [("C:/tmp/ja-profile", 9222)]
    assert state["attach_calls"] == 1


def test_attach_cdp_attaches_directly_when_debug_port_is_already_open(monkeypatch):
    state = {"launch": 0}
    sentinel = object()
    monkeypatch.setattr(br, "cdp_reachable", lambda url, timeout=1.5: True)
    monkeypatch.setattr(br, "_launch_cdp_chrome", lambda cfg, port: state.__setitem__("launch", state["launch"] + 1))
    monkeypatch.setattr(br, "_attach_cdp_once", lambda cfg, sp: sentinel)
    monkeypatch.setattr(br, "_import_playwright", lambda: object())
    cfg = AutofillConfig(profile_dir="C:/tmp/ja-profile", cdp_url="http://127.0.0.1:9222")
    assert br.attach_cdp(cfg) is sentinel
    assert state["launch"] == 0


def test_attach_cdp_reports_missing_chrome_binary(monkeypatch):
    monkeypatch.setattr(br, "cdp_reachable", lambda url, timeout=1.5: False)
    monkeypatch.setattr(br, "_launch_cdp_chrome", lambda cfg, port: None)
    monkeypatch.setattr(br, "_import_playwright", lambda: object())
    cfg = AutofillConfig(profile_dir="C:/tmp/ja-profile", cdp_url="http://127.0.0.1:9222")
    with pytest.raises(RuntimeError) as ei:
        br.attach_cdp(cfg)
    msg = str(ei.value)
    assert "no Chrome binary was found" in msg and "start-jobauto-chrome.bat" in msg


def test_attach_cdp_closes_leftover_profile_holders_when_launch_is_blocked(monkeypatch):
    state = {"alive": False, "launches": 0, "closed": 0}

    monkeypatch.setattr(br, "cdp_reachable", lambda url, timeout=1.5: state["alive"])

    def fake_launch(cfg, port):
        state["launches"] += 1
        return object()

    def fake_wait(url, timeout=25.0):
        # first launch blocked by a leftover Chrome on the profile; after closing holders + relaunch it works
        if state["launches"] >= 2:
            state["alive"] = True
        return state["alive"]

    def fake_close(profile_dir):
        state["closed"] += 1
        return 2

    sentinel = object()
    monkeypatch.setattr(br, "_launch_cdp_chrome", fake_launch)
    monkeypatch.setattr(br, "_wait_for_cdp", fake_wait)
    monkeypatch.setattr(br, "_close_profile_holders", fake_close)
    monkeypatch.setattr(br, "_attach_cdp_once", lambda cfg, sp: sentinel)
    monkeypatch.setattr(br, "_import_playwright", lambda: object())

    cfg = AutofillConfig(profile_dir="C:/tmp/ja-profile", cdp_url="http://127.0.0.1:9222")
    assert br.attach_cdp(cfg) is sentinel
    assert state["launches"] == 2 and state["closed"] == 1


def test_find_chrome_binary_prefers_env_override(tmp_path, monkeypatch):
    exe = tmp_path / "chrome.exe"
    exe.write_text("stub", encoding="utf-8")
    monkeypatch.setenv("AUTOFILL_CHROME_PATH", str(exe))
    assert br.find_chrome_binary() == str(exe)
    monkeypatch.setenv("AUTOFILL_CHROME_PATH", str(tmp_path / "missing.exe"))
    # falls back to scanning standard locations; either a real binary or "" — never the missing path
    assert br.find_chrome_binary() != str(tmp_path / "missing.exe")


def test_hr_outreach_url_fetch_failure_gives_actionable_message(settings, db, monkeypatch):
    import jobautomation.linkedin_outreach as lo

    def boom(cfg):
        raise RuntimeError("Could not attach to http://127.0.0.1:9222. Start Chrome with: ...")

    monkeypatch.setattr(br, "open_session", boom)
    res = lo.hr_outreach("https://www.linkedin.com/in/kanika-sharma-667b07260", db=db, settings=settings,
                         open_browser=True, dry_run=True)
    assert res["status"] == "no_profile"
    joined = "\n".join(res["lines"])
    assert "Could not open the LinkedIn profile in Chrome" in joined
    assert "start-jobauto-chrome.bat" in joined
    assert "Could not read a recruiter profile" not in joined


def test_autofill_config_resolves_profile_dir_to_absolute(monkeypatch):
    monkeypatch.setenv("AUTOFILL_PROFILE_DIR", "./data/browser_profile")
    monkeypatch.setenv("AUTOFILL_CDP_URL", "http://127.0.0.1:9222")
    cfg = AutofillConfig.from_env()
    assert Path(cfg.profile_dir).is_absolute()
    assert cfg.profile_dir.replace("\\", "/").endswith("data/browser_profile")


def test_launch_cdp_chrome_passes_absolute_profile_and_debug_port(tmp_path, monkeypatch):
    exe = tmp_path / "chrome.exe"
    exe.write_text("stub", encoding="utf-8")
    monkeypatch.setenv("AUTOFILL_CHROME_PATH", str(exe))
    seen = {}

    class _P:
        pass

    def fake_popen(args, **kw):
        seen["args"] = args
        seen["kw"] = kw
        return _P()

    monkeypatch.setattr(br.subprocess, "Popen", fake_popen)
    monkeypatch.chdir(tmp_path)
    cfg = AutofillConfig(profile_dir="./data/browser_profile", cdp_url="http://127.0.0.1:9222")
    assert br._launch_cdp_chrome(cfg, 9222) is not None
    args = seen["args"]
    assert args[0] == str(exe)
    assert "--remote-debugging-port=9222" in args
    ud = [a for a in args if a.startswith("--user-data-dir=")][0].split("=", 1)[1]
    assert Path(ud).is_absolute() and ud.replace("\\", "/").endswith("data/browser_profile")


def test_autofill_config_resolves_profile_dir_to_absolute(monkeypatch):
    monkeypatch.setenv("AUTOFILL_PROFILE_DIR", "./data/browser_profile")
    monkeypatch.setenv("AUTOFILL_CDP_URL", "http://127.0.0.1:9222")
    cfg = AutofillConfig.from_env()
    assert Path(cfg.profile_dir).is_absolute()
    assert cfg.profile_dir.replace("\\", "/").endswith("data/browser_profile")


def test_launch_cdp_chrome_passes_absolute_profile_and_debug_port(tmp_path, monkeypatch):
    exe = tmp_path / "chrome.exe"
    exe.write_text("stub", encoding="utf-8")
    monkeypatch.setenv("AUTOFILL_CHROME_PATH", str(exe))
    seen = {}

    class _P:
        pass

    def fake_popen(args, **kw):
        seen["args"] = args
        seen["kw"] = kw
        return _P()

    monkeypatch.setattr(br.subprocess, "Popen", fake_popen)
    monkeypatch.chdir(tmp_path)
    cfg = AutofillConfig(profile_dir="./data/browser_profile", cdp_url="http://127.0.0.1:9222")
    assert br._launch_cdp_chrome(cfg, 9222) is not None
    args = seen["args"]
    assert args[0] == str(exe)
    assert "--remote-debugging-port=9222" in args
    ud = [a for a in args if a.startswith("--user-data-dir=")][0].split("=", 1)[1]
    assert Path(ud).is_absolute() and ud.replace("\\", "/").endswith("data/browser_profile")
