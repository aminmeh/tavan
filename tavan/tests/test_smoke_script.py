"""The start-up smoke test passes against a real running server (empty database)."""
from __future__ import annotations

import importlib.util
import socket
import threading
import time
from pathlib import Path

import uvicorn

from fund_monitor.config import Config
from fund_monitor.web.app import create_app

ROOT = Path(__file__).resolve().parents[1]


def _load_smoke():
    spec = importlib.util.spec_from_file_location("smoke_test", ROOT / "scripts" / "smoke_test.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_smoke_script_against_running_server(tmp_path, monkeypatch):
    monkeypatch.chdir(ROOT)  # skills/ are seeded from the repo
    config = Config.model_validate({
        "app": {"database_path": str(tmp_path / "smoke.db").replace("\\", "/")}, "funds": [],
    })
    app = create_app(config, config_path=str(tmp_path / "config.yaml"), start_schedulers=False)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        report = tmp_path / "report.txt"
        code = _load_smoke().main(["--base-url", f"http://127.0.0.1:{port}", "--report", str(report), "--wait", "20"])
        text = report.read_text(encoding="utf-8")
        assert code == 0, text
        assert "FAIL" not in text
        assert "TOTAL:" in text
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_smoke_script_fails_when_app_is_down(tmp_path):
    report = tmp_path / "down.txt"
    code = _load_smoke().main(["--base-url", f"http://127.0.0.1:{_free_port()}", "--report", str(report), "--wait", "2"])
    assert code == 1
    assert "NOT REACHABLE" in report.read_text(encoding="utf-8")
