"""In-memory demo backend for the local control panel.

Enabled with ``python scripts/control_panel.py --demo``. It serves the same
``/api/*`` contract as :class:`src.control.server.Manager` so the real dashboard
can be previewed without crawler binaries, cookies, or study data. It never
spawns processes or writes to ``_control``/study directories.
"""
import copy
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import re
import threading
import time

from src.control.settings import defaults, validate
from src.utils.runtime_options import RUNTIME_FIELDS

ROOT = Path(__file__).resolve().parents[2]
DEMO_RUN_ID = "20261224_000000_demo"


class DemoManager:
    """Deterministic, time-varying state for UI demos and screenshots."""

    def __init__(self, version):
        self.version = version
        self.lock = threading.RLock()
        self.base_settings = defaults()
        self.base_settings["status_refresh_seconds"] = 2
        self.settings = copy.deepcopy(self.base_settings)
        self.started_t = time.time()
        self.running = True
        self.paused = {}
        self.url_revisions = {i: 1 for i in range(1, 6)}
        self.url_texts = {
            1: "https://tbzb.taobao.com/live?liveId=51203467891234",
            2: "https://tbzb.taobao.com/live?liveId=68901234567890",
            3: "https://tbzb.taobao.com/live?liveId=73456789012345",
            4: "https://tbzb.taobao.com/live?liveId=89012345678901",
            5: "https://tbzb.taobao.com/live?liveId=90123456789012",
        }
        self.url_counts = {1: 2, 2: 3, 3: 2, 4: 1, 5: 0}
        self.check_cache = self._preflight_result()

    # ------------------------------------------------------------------ helpers
    def _row(self, instance_id):
        return copy.deepcopy(next(row for row in self.settings["instances"]
                                  if row["id"] == instance_id))

    def _live_id(self, instance_id):
        text = self.url_texts.get(instance_id, "")
        for match in re.finditer(r"(?:liveId=)?(\d{1,30})", text):
            return match.group(1)
        return str(instance_id)

    def _target(self, instance_id):
        return self._row(instance_id)["segments"]

    def _actual_settings(self, instance_id):
        config = copy.deepcopy(self.settings)
        row = next(item for item in config["instances"] if item["id"] == instance_id)
        for key in ("max_minutes", "cooldown_minutes", "room_gap_seconds", "page_refresh_seconds"):
            if row.get(key) is not None:
                config[key] = row[key]
        config["segments"] = row["segments"]
        return config

    def _status_for(self, instance_id, now):
        elapsed = max(0.0, now - self.started_t)
        target = self._target(instance_id)
        count = self.url_counts.get(instance_id, 0)
        live_id = self._live_id(instance_id)
        if not self.running:
            return {"control_state": "STOPPED", "phase": "stopped"}
        if self.paused.get(instance_id):
            return {"control_state": "PAUSED", "phase": "paused", "live_id": live_id,
                    "segment_index": min(target, max(1, count + 1)),
                    "elapsed_seconds": min(180, int(elapsed) % 180),
                    "planned_duration_seconds": 180, "reason": "已暂停，等待继续（演示）"}
        if instance_id == 1:
            planned = 180
            return {"control_state": "RUNNING", "phase": "recording", "live_id": live_id,
                    "segment_index": 1 + (int(elapsed) // planned) % target,
                    "elapsed_seconds": int(elapsed) % planned,
                    "planned_duration_seconds": planned,
                    "latest_response_t": now - 2, "last_persisted_t": now - 1,
                    "last_persisted_sequence": 120 + int(elapsed) % 400,
                    "unattributed_response_count": 0, "journal_error": False,
                    "last_scan_result": "success_platform_flag", "pending_rooms": 0}
        if instance_id == 2:
            planned = 150
            return {"control_state": "RUNNING", "phase": "recording", "live_id": live_id,
                    "segment_index": 1 + (int(elapsed + 54) // planned) % target,
                    "elapsed_seconds": int(elapsed + 54) % planned,
                    "planned_duration_seconds": planned,
                    "latest_response_t": now - 1, "last_persisted_t": now - 2,
                    "last_persisted_sequence": 90 + int(elapsed) % 300,
                    "unattributed_response_count": 0, "journal_error": False,
                    "last_scan_result": "success_title_rule", "pending_rooms": 0}
        if instance_id == 3:
            cycle = elapsed % 60
            if cycle < 18:
                retry = max(1, int(18 - cycle))
                return {"control_state": "RATE_LIMITED", "phase": "waiting", "live_id": live_id,
                        "segment_index": 2, "elapsed_seconds": 0, "planned_duration_seconds": 180,
                        "latest_response_t": now - 3, "last_persisted_t": now - 6,
                        "last_persisted_sequence": 64, "unattributed_response_count": 1,
                        "journal_error": False, "last_scan_result": "network_or_navigation_error",
                        "pending_rooms": 0, "ctrl_retry_in_seconds": retry,
                        "reason": "mtop 接口限流，正在退避重试（约 %d 秒后）" % retry}
            return {"control_state": "RUNNING", "phase": "recording", "live_id": live_id,
                    "segment_index": 2, "elapsed_seconds": int(cycle - 18) % 120 + 1,
                    "planned_duration_seconds": 180,
                    "latest_response_t": now - 2, "last_persisted_t": now - 1,
                    "last_persisted_sequence": 70 + int(elapsed) % 200,
                    "unattributed_response_count": 0, "journal_error": False,
                    "last_scan_result": "success_platform_flag", "pending_rooms": 0}
        if instance_id == 4:
            return {"control_state": "COOKIE_EXPIRED", "phase": "login_required",
                    "live_id": live_id, "segment_index": 1, "elapsed_seconds": 0,
                    "planned_duration_seconds": 240,
                    "latest_response_t": now - 42, "last_persisted_t": now - 48,
                    "last_persisted_sequence": 12, "unattributed_response_count": 0,
                    "journal_error": False, "last_scan_result": "scan_failed",
                    "pending_rooms": 0, "reason": "Cookie 已失效，请更新登录态后重试"}
        return {"control_state": "STOPPED", "phase": "stopped"}

    def _detections(self, now):
        elapsed = max(0.0, now - self.started_t)
        wobble = math.sin(elapsed / 7.0)
        return {
            "1": {"verdict": "digital_human", "verdict_text": "疑似数字人",
                  "confidence": round(0.92 + wobble * 0.02, 2),
                  "features": ["平台数字人标记：全 true", "标题规则命中「虚拟主播」",
                               "画面特征：人脸区域稳定、口型周期规律", "声纹节奏：合成语音高相似度"],
                  "rules": ["detail.get 响应全 true", "标题含「虚拟主播」"],
                  "has_thumbnail": True},
            "2": {"verdict": "digital_human", "verdict_text": "疑似数字人",
                  "confidence": round(0.88 - wobble * 0.02, 2),
                  "features": ["平台数字人标记：全 true", "口播节奏连续无换气停顿",
                               "商品讲解文本模板匹配"],
                  "rules": ["detail.get 响应全 true", "画面帧差低波动"],
                  "has_thumbnail": True},
            "3": {"verdict": "unknown", "verdict_text": "待复核",
                  "confidence": 0.54,
                  "features": ["平台数字人标记：缺少响应", "本段处于 mtop 限流退避中"],
                  "rules": ["响应缺失时不判定为数字人"],
                  "has_thumbnail": False},
            "4": {"verdict": "unknown", "verdict_text": "未检测",
                  "confidence": None,
                  "features": ["Cookie 失效，页面无法完成扫码/详情拉取"],
                  "rules": ["登录态失效时不输出置信度"],
                  "has_thumbnail": False},
            "5": {"verdict": "human", "verdict_text": "非数字人",
                  "confidence": 0.86,
                  "features": ["平台数字人标记：false", "画面局部动作自然抖动",
                               "语音存在换气与停顿"],
                  "rules": ["detail.get 响应含 false", "人工复核一致"],
                  "has_thumbnail": True},
        }

    def _preflight_result(self):
        checks = [
            {"name": "Python", "ok": True, "detail": self.settings["python"], "required": True},
            {"name": "FFmpeg", "ok": True, "detail": self.settings["ffmpeg"], "required": True},
            {"name": "FFprobe", "ok": True, "detail": self.settings["ffprobe"], "required": True},
            {"name": "Edge", "ok": True, "detail": self.settings["edge"], "required": True},
            {"name": "DrissionPage", "ok": True, "detail": "演示环境不实际启动浏览器", "required": True},
            {"name": "数据目录", "ok": True, "detail": self.settings["study_root"], "required": True},
            {"name": "剩余空间", "ok": True, "detail": "128.4 GB（保留原视频会增加占用）", "required": True},
            {"name": "登录态", "ok": True, "detail": "演示数据：1 个实例模拟 Cookie 失效", "required": False},
        ]
        for instance in self.settings["instances"]:
            checks.append({"name": "实例 %d 链接" % instance["id"], "ok": True,
                           "detail": "urls_%d.txt：1 个去重直播间（演示）" % instance["id"], "required": True})
            checks.append({"name": "端口 %d" % instance["port"], "ok": True,
                           "detail": "演示模式不占用真实端口", "required": True})
        checks.extend([
            {"name": "实例间链接重复", "ok": True, "detail": "0 个待录直播 ID 重复", "required": True},
            {"name": "待录房间", "ok": True, "detail": "5 个房间未达到设置段数（演示）", "required": True},
            {"name": "已有采集任务", "ok": True,
             "detail": "演示任务运行中；点击停止可模拟结束" if self.running else "没有运行中的演示任务",
             "required": True},
            {"name": "旧版 / 新版采集进程", "ok": True, "detail": "演示模式不检查真实进程", "required": True},
        ])
        return {"checks": checks, "ok": all(c["ok"] for c in checks if c["required"]),
                "checked_t": time.time()}

    # ------------------------------------------------------------------ API surface
    def state(self):
        with self.lock:
            now = time.time()
            instances = []
            jobs = []
            totals = {"rooms": 0, "completed_rooms": 0, "recorded_segments": 0,
                      "remaining_segments": 0, "valid_segments": 0, "archived_segments": 0,
                      "target_segments": 0, "completed_segments": 0}
            for instance in self.settings["instances"]:
                instance_id = instance["id"]
                target = instance["segments"]
                count = self.url_counts.get(instance_id, 0)
                valid = min(count, target)
                archived = max(0, valid - (1 if instance_id in (1, 3) else 0))
                instances.append(dict(instance, rooms=1, complete=1 if count >= target else 0,
                                      recorded=count, remaining=max(0, target - count),
                                      target_segments=target, completed_segments=valid,
                                      unverified_rooms=0, progress_source="演示数据",
                                      valid_segments=valid, archived_segments=archived,
                                      digital_markers={"all_true": 1} if valid else {},
                                      quality_records={}))
                totals["rooms"] += 1
                totals["completed_rooms"] += 1 if count >= target else 0
                totals["recorded_segments"] += count
                totals["valid_segments"] += valid
                totals["archived_segments"] += archived
                totals["target_segments"] += target
                totals["completed_segments"] += valid
                status = self._status_for(instance_id, now)
                alive = bool(self.running and status.get("control_state") != "STOPPED")
                phase = status.get("phase", "stopped")
                jobs.append({"instance_id": instance_id, "alive": alive, "phase": phase,
                             "pause_supported": True,
                             "pause_requested": bool(self.paused.get(instance_id)),
                             "stop_requested": False,
                             "status": status,
                             "actual_settings": self._actual_settings(instance_id),
                             "operations": []})
            totals["remaining_segments"] = max(0, totals["target_segments"] -
                                               totals["completed_segments"])
            totals["unverified_rooms"] = 0
            totals["progress_percent"] = (round(totals["completed_segments"] * 100.0 /
                                                totals["target_segments"], 1)
                                          if totals["target_segments"] else 0)
            totals["digital_markers"] = {"all_true": 6, "not_all_true": 1, "missing": 1}
            totals["target_duration_met_segments"] = 6
            totals["target_duration_not_met_segments"] = 2
            totals["audio_missing_segments"] = 0
            totals["quality_unknown_segments"] = 0
            elapsed = max(0.0, now - self.started_t)
            danmaku = int(126 + 26 * math.sin(elapsed / 3.1) + 11 * math.sin(elapsed / 1.3))
            detections = self._detections(now)
            live_metrics = {"danmaku_per_minute": max(0, danmaku),
                            "danmaku_total": 4200 + int(elapsed * 18),
                            "digital_human_hits": 6,
                            "disk_free_gb": 128.4,
                            "updated_at": now,
                            "detections": detections}
            attempts = self._attempts(now)
            return {"settings": copy.deepcopy(self.settings),
                    "default_settings": copy.deepcopy(self.base_settings),
                    "runtime_fields": RUNTIME_FIELDS,
                    "instances": instances, "totals": totals, "jobs": jobs,
                    "recent_attempts": attempts, "preflight": copy.deepcopy(self.check_cache),
                    "run_settings": copy.deepcopy(self.settings),
                    "telemetry_gap": False, "version": self.version,
                    "code_root": str(ROOT), "server_pid": os.getpid(),
                    "run_id": DEMO_RUN_ID, "server_time": now,
                    "demo_mode": True, "live_metrics": live_metrics}

    def _attempts(self, now):
        rows = [
            {"instance_id": 1, "live_id": self._live_id(1), "stage": "recording",
             "decision": "recorded", "decision_text": "已录制", "target_duration_met": True,
             "recording_id": "demo-rec-0001", "recording_duration_seconds": 178,
             "attempt_end_t": now - 120, "detail": {"has_audio": True, "attempt_count": 1}},
            {"instance_id": 2, "live_id": self._live_id(2), "stage": "recording",
             "decision": "recorded", "decision_text": "已录制", "target_duration_met": True,
             "recording_id": "demo-rec-0002", "recording_duration_seconds": 149,
             "attempt_end_t": now - 64, "detail": {"has_audio": True}},
            {"instance_id": 1, "live_id": self._live_id(1), "stage": "recording",
             "decision": "recorded", "decision_text": "已录制", "target_duration_met": False,
             "recording_id": "demo-rec-0003", "recording_duration_seconds": 112,
             "attempt_end_t": now - 360, "detail": {"has_audio": True, "attempt_count": 2}},
            {"instance_id": 3, "live_id": self._live_id(3), "stage": "scan",
             "decision": "skipped_not_eligible", "decision_text": "跳过 · 非数字人",
             "failure_reason": "non_digital", "reason_text": "平台标记为非数字人",
             "attempt_end_t": now - 240, "detail": {}},
            {"instance_id": 4, "live_id": self._live_id(4), "stage": "scan",
             "decision": "failed_scan", "decision_text": "扫描失败",
             "failure_reason": "captcha_timeout_or_stop", "reason_text": "登录态失效，等待更新 Cookie",
             "attempt_end_t": now - 90, "detail": {"error": "Cookie expired (demo)"}},
            {"instance_id": 3, "live_id": self._live_id(3), "stage": "scan",
             "decision": "failed_scan", "decision_text": "扫描失败",
             "failure_reason": "network_or_navigation_error", "reason_text": "mtop 接口限流，退避重试中",
             "attempt_end_t": now - 30, "detail": {"error": "RATE_LIMITED (demo)"}},
        ]
        return rows

    def preflight(self):
        with self.lock:
            self.check_cache = self._preflight_result()
            return copy.deepcopy(self.check_cache)

    def save(self, config):
        with self.lock:
            self.settings = validate(config)
            self.check_cache = self._preflight_result()
            return copy.deepcopy(self.settings)

    def start(self):
        with self.lock:
            self.running = True
            self.started_t = time.time()
            self.paused = {}
            self.check_cache = self._preflight_result()
            return {"started": True, "run_id": DEMO_RUN_ID,
                    "message": "演示模式已重新开始模拟采集（不会启动真实爬虫）"}

    def stop(self, operation_id=None):
        with self.lock:
            self.running = False
            self.paused = {}
            self.check_cache = self._preflight_result()
            return {"requested": 4, "operation_id": operation_id or "demo-stop",
                    "operations": [], "message": "已请求录完当前段后停止（演示）"}

    def set_paused(self, instance_id, paused, operation_id=None):
        with self.lock:
            if type(instance_id) is not int or not 1 <= instance_id <= 5:
                raise ValueError("实例编号必须是 1—5 的整数")
            if not self.running or instance_id == 5:
                raise ValueError("该实例没有正在运行的演示任务")
            self.paused[instance_id] = bool(paused)
            return {"paused": bool(paused), "instance_id": instance_id,
                    "operation_id": operation_id or "demo-op",
                    "message": ("实例 %d 已请求暂停，录完当前段后生效（演示）" % instance_id if paused
                                else "实例 %d 已请求继续采集（演示）" % instance_id)}

    def _url_document(self, instance_id):
        if type(instance_id) is not int or not 1 <= instance_id <= 5:
            raise ValueError("实例编号必须是 1—5")
        text = self.url_texts.get(instance_id, "")
        live_ids = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            match = re.search(r"(?:[?&]liveId=|^)(\d{1,30})$", stripped)
            if match:
                live_ids.append(match.group(1))
        unique = list(dict.fromkeys(live_ids)) or [self._live_id(instance_id)]
        target = self._target(instance_id)
        count = self.url_counts.get(instance_id, 0)
        rows = [{"live_id": unique[0], "count": count, "target": target,
                 "valid_count": min(count, target), "archived_count": max(0, min(count, target) - 1),
                 "validation_state": "历史计数已满" if count >= target else "待录制",
                 "digital_markers": {"all_true": 1} if count else {},
                 "quality_records": {}}]
        return {"instance_id": instance_id, "path": "demo://_config/urls_%d.txt" % instance_id,
                "revision": "demo-%d" % self.url_revisions.get(instance_id, 1),
                "active_text": text, "text": text, "rows": rows, "running": self.running,
                "message": "演示清单已加载"}

    def url_document(self, instance_id):
        with self.lock:
            return self._url_document(instance_id)

    def save_urls(self, body):
        with self.lock:
            instance_id = body.get("instance_id")
            if type(instance_id) is not int or not 1 <= instance_id <= 5:
                raise ValueError("实例编号必须是 1—5")
            text = str(body.get("text") or "")
            if body.get("mode") == "append":
                current = self.url_texts.get(instance_id, "")
                text = (current + "\n" + text).strip()
            if len(text) > 48000:
                raise ValueError("TXT 最多 48 KB，请分批导入")
            self.url_texts[instance_id] = text
            self.url_revisions[instance_id] = self.url_revisions.get(instance_id, 1) + 1
            document = self._url_document(instance_id)
            document["backup"] = None
            document["message"] = "网址清单已保存（演示模式，未写入真实文件）"
            return document

    def correct_url_count(self, body):
        with self.lock:
            instance_id = body.get("instance_id")
            if type(instance_id) is not int or not 1 <= instance_id <= 5:
                raise ValueError("实例编号必须是 1—5 的整数")
            count = body.get("count")
            reason = str(body.get("reason") or "").strip()
            if type(count) is not int or not 0 <= count <= 10000:
                raise ValueError("更正段数必须是 0—10000 的整数")
            if not reason or len(reason) > 200:
                raise ValueError("请填写 1—200 字的更正原因")
            if body.get("confirmed") is not True:
                raise ValueError("请先勾选凭据核对确认")
            self.url_counts[instance_id] = count
            document = self._url_document(instance_id)
            document["message"] = "演示计数已更正（未写入真实清单）"
            document["correction_id"] = "demo-correction-%d" % int(time.time())
            return document

    def run_list(self):
        return [{"run_id": DEMO_RUN_ID,
                 "created_at": datetime.now(timezone.utc).isoformat(),
                 "started_t": self.started_t, "instances": [1, 2, 3, 4, 5],
                 "study_root": self.settings["study_root"], "current": True}]

    def timeline_page(self, run_id, *, cursor=None, limit=100, instance_id=None):
        now = time.time()
        stamp = lambda offset: datetime.fromtimestamp(now - offset, timezone.utc).isoformat()
        events = [
            {"event_id": "demo-event-1", "time_utc": stamp(74), "instance_id": 1,
             "operation": "start", "operation_id": "demo-run-start", "status": "applied",
             "source": "controller", "detail": "演示任务启动"},
            {"event_id": "demo-event-2", "time_utc": stamp(66), "instance_id": 2,
             "operation": "start", "operation_id": "demo-run-start", "status": "applied",
             "source": "controller", "detail": "Edge 2 进入录制"},
            {"event_id": "demo-event-3", "time_utc": stamp(48), "instance_id": 3,
             "operation": "scan", "status": "network_or_navigation_error",
             "source": "worker", "detail": "mtop 接口限流，进入退避重试"},
            {"event_id": "demo-event-4", "time_utc": stamp(42), "instance_id": 4,
             "operation": "scan", "status": "scan_failed",
             "source": "worker", "detail": "Cookie 失效，等待更新登录态"},
            {"event_id": "demo-event-5", "time_utc": stamp(18), "instance_id": 1,
             "operation": "pause", "operation_id": "demo-op-pause", "status": "applied",
             "source": "worker", "detail": "实例 1 暂停后已继续"},
            {"event_id": "demo-event-6", "time_utc": stamp(4), "instance_id": 2,
             "live_id": self._live_id(2), "segment_index": 2, "recording_id": "demo-rec-0002",
             "status": "segment_completed", "source": "worker",
             "detail": "第 2 段录制完成，等待归档"},
        ]
        if instance_id is not None:
            events = [item for item in events if item.get("instance_id") == instance_id]
        events = events[:max(1, limit)]
        return {"events": events, "cursor": "", "has_more": False}

    def operation_list(self, run_id):
        return [{"instance_id": 1, "operation": "pause", "operation_id": "demo-op-pause",
                 "status": "applied", "status_history": [
                     {"status": "accepted", "time_utc": datetime.fromtimestamp(
                         self.started_t + 6, timezone.utc).isoformat()},
                     {"status": "applied", "time_utc": datetime.fromtimestamp(
                         self.started_t + 18, timezone.utc).isoformat()},
                 ], "detail": "演示操作回执"}]

    def log_tail(self, instance_id):
        try:
            instance_id = int(instance_id)
        except (TypeError, ValueError):
            instance_id = 1
        if not 1 <= instance_id <= 5:
            instance_id = 1
        with self.lock:
            now = time.time()
            status = self._status_for(instance_id, now)
        clock = lambda offset: time.strftime("%H:%M:%S", time.localtime(now - offset))
        live_id = status.get("live_id", self._live_id(instance_id))
        state = status.get("control_state", "STOPPED")
        lines = ["[%s] Edge %d demo log · live=%s · state=%s" % (clock(9), instance_id, live_id, state)]
        if state == "RUNNING":
            phase = status.get("phase", "recording")
            lines.extend([
                "[%s] Edge %d 页面状态：%s，第 %s 段" % (clock(8), instance_id, phase, status.get("segment_index", 1)),
                "[%s] Edge %d 录制中：已录 %s秒 / 上限 %s秒" % (
                    clock(6), instance_id, status.get("elapsed_seconds", 0),
                    status.get("planned_duration_seconds", 180)),
                "[%s] Edge %d 最近响应已落盘，序号 %s" % (clock(4), instance_id,
                                                          status.get("last_persisted_sequence", 0)),
                "[%s] Edge %d 数字人标记全 true，继续录制" % (clock(2), instance_id),
            ])
        elif state == "RATE_LIMITED":
            lines.extend([
                "[%s] Edge %d mtop 接口返回限流，等待退避重试" % (clock(8), instance_id),
                "[%s] Edge %d %s" % (clock(5), instance_id, status.get("reason", "退避重试中")),
                "[%s] Edge %d 原始响应已保留，不会丢弃失败段" % (clock(2), instance_id),
            ])
        elif state == "COOKIE_EXPIRED":
            lines.extend([
                "[%s] Edge %d 页面跳转登录，Cookie 已失效" % (clock(8), instance_id),
                "[%s] Edge %d %s" % (clock(5), instance_id, status.get("reason", "等待更新登录态")),
                "[%s] Edge %d 请更新 Cookie 后重新建连（演示）" % (clock(2), instance_id),
            ])
        elif state == "PAUSED":
            lines.append("[%s] Edge %d 已暂停：录完当前段后停止写入" % (clock(3), instance_id))
        else:
            lines.append("[%s] Edge %d 已停止，无新日志" % (clock(2), instance_id))
        return "\n".join(lines)
