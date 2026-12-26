"""Optional browser leg of the AS01 round trip, reading the same on-disk books."""

import os
from pathlib import Path
import secrets
import socket
import subprocess
from threading import Thread
import time


def check_paper_ui(config_path, tmp_path, monkeypatch):
    if os.environ.get("QUANT_E2E_CHROME") != "1":
        return

    from quant_system.api.server import create_app
    from quant_system.core.config import load_config

    cfg = load_config(config_path)
    assert cfg.system.environment == "paper"
    assert Path(cfg.system.data_dir).resolve().is_relative_to(tmp_path.resolve())
    web = Path(__file__).resolve().parents[1] / "web"
    assert (web / "dist/index.html").exists(), "First run npm --prefix web run build"
    password = secrets.token_urlsafe(24)
    monkeypatch.setenv("DASHBOARD_USER", "paper-test")
    monkeypatch.setenv("DASHBOARD_PASSWORD", password)
    app = create_app(config_path, enable_scheduler=False, env_path=tmp_path / ".ui.env")
    run_browser_case(app, password, "paper-records.mjs")


def run_browser_case(app, password, script):
    import uvicorn

    web = Path(__file__).resolve().parents[1] / "web"
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", ws="none"))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline, "API failed to start"
                time.sleep(0.05)
            subprocess.run(
                ["node", "tests/" + script, str(port)],
                cwd=web,
                env={k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "UI_CAPTURE") if k in os.environ},
                input=password,
                text=True,
                timeout=60,
                check=True,
            )
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive(), "Temporary API did not shut down"
