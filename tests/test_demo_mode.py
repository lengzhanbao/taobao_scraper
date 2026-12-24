"""Tests for the --demo backend and the inline theme-bootstrap CSP hash."""
import hashlib
import base64
from pathlib import Path
import re

from src.control.demo import DemoManager
from src.control.server import VERSION, inline_script_hashes

ROOT = Path(__file__).resolve().parents[1]


def test_demo_state_exposes_dashboard_contract():
    manager = DemoManager(VERSION)
    state = manager.state()
    assert state["demo_mode"] is True
    assert state["version"] == VERSION
    assert len(state["instances"]) == 5
    assert len(state["jobs"]) == 5
    assert state["settings"]["status_refresh_seconds"] == 2
    states = {job["instance_id"]: job["status"]["control_state"] for job in state["jobs"]}
    assert states[1] == "RUNNING"
    assert states[4] == "COOKIE_EXPIRED"
    assert states[5] == "STOPPED"
    metrics = state["live_metrics"]
    assert isinstance(metrics["danmaku_per_minute"], int)
    assert metrics["danmaku_per_minute"] >= 0
    assert set(metrics["detections"]) == {"1", "2", "3", "4", "5"}
    assert metrics["detections"]["1"]["verdict"] == "digital_human"
    assert 0 <= metrics["detections"]["1"]["confidence"] <= 1
    assert state["totals"]["target_segments"] == 16
    assert state["totals"]["completed_segments"] == 8
    assert state["preflight"]["ok"] is True
    disk = next(c for c in state["preflight"]["checks"] if c["name"] == "剩余空间")
    assert "GB" in disk["detail"]
    assert manager.state()["live_metrics"]["updated_at"] >= metrics["updated_at"]


def test_demo_rate_limit_recovers_and_actions_are_simulated():
    manager = DemoManager(VERSION)
    limited = manager._status_for(3, manager.started_t + 1)
    recovered = manager._status_for(3, manager.started_t + 20)
    assert limited["control_state"] == "RATE_LIMITED"
    assert limited["ctrl_retry_in_seconds"] >= 1
    assert "限流" in limited["reason"]
    assert recovered["control_state"] == "RUNNING"
    paused = manager.set_paused(1, True)
    assert paused["paused"] is True
    assert manager.state()["jobs"][0]["phase"] == "paused"
    stopped = manager.stop()
    assert stopped["requested"] == 4
    assert all(job["status"]["control_state"] == "STOPPED" for job in manager.state()["jobs"])
    assert manager.start()["started"] is True
    assert manager.state()["jobs"][0]["status"]["control_state"] == "RUNNING"


def test_demo_urls_and_logs_are_readable():
    manager = DemoManager(VERSION)
    document = manager.url_document(1)
    assert document["instance_id"] == 1
    assert document["rows"][0]["live_id"] == "51203467891234"
    saved = manager.save_urls({"instance_id": 1, "text": "51203467891234\n111222333", "mode": "replace"})
    assert saved["revision"] != document["revision"]
    corrected = manager.correct_url_count({"instance_id": 1, "count": 3, "reason": "演示核对", "confirmed": True})
    assert corrected["rows"][0]["count"] == 3
    log = manager.log_tail(4)
    assert "COOKIE_EXPIRED" in log
    assert "Cookie" in log
    events = manager.timeline_page("demo-run")["events"]
    assert events and any(item.get("instance_id") == 3 for item in events)
    assert len(manager.run_list()) == 1
    assert manager.operation_list("demo-run")


def test_inline_theme_bootstrap_is_hashed_for_csp():
    html = (ROOT / "src" / "control" / "web" / "index.html").read_text(encoding="utf-8")
    assert html.index('data-theme="light"') < html.index("</head>")
    head = html[:html.index("</head>")]
    assert "taobao-console-theme" in head
    assert head.index("<script>") < head.index("style.css")
    match = re.search(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S | re.I)
    assert match
    expected = "'sha256-" + base64.b64encode(
        hashlib.sha256(match.group(1).encode("utf-8")).digest()).decode("ascii") + "'"
    hashes = inline_script_hashes()
    assert expected in hashes
    assert len(hashes) == 1
