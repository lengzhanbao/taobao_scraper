"""Loopback-only, standard-library dashboard. Crawlers start only on explicit clicks."""
import argparse
import base64
import ctypes
import copy
from datetime import datetime
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
import uuid
import webbrowser

from src.control.settings import ROOT, defaults, validate, migrate_settings, read_url_list, build_environment
from src.utils.runtime_options import RUNTIME_FIELDS, effective_settings
from src.utils.safe_io import atomic_json, digest
from src.utils.segment_evidence import (EvidenceCache, validation_matches, digital_observation,
                                       observation_counts, inspect_archive)
from src.crawler.runtime_control import pause_requested
from src.control.url_lists import (inspect as inspect_urls, save_list, correct_count,
                                   canonical_live_id, url_file_lock)
from src.control.event_store import EventWriter, read_event_page, utc_now
from src.control.operation_store import OperationStore

CONTROL = ROOT / "_control"
VERSION = "2.9.0-local-panel"
TERMINAL_PHASES = {"stopped", "finished", "login_timeout", "failed"}
OPERATION_STATUSES = {"accepted", "pending", "applied", "failed", "superseded", "timed_out"}
WEB_DIR = ROOT / "src" / "control" / "web"


def inline_script_hashes():
    """CSP hashes for the render-blocking theme bootstrap in index.html."""
    try:
        html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    except OSError:
        return []
    hashes = []
    for match in re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S | re.I):
        digest = hashlib.sha256(match.group(1).encode("utf-8")).digest()
        hashes.append("'sha256-" + base64.b64encode(digest).decode("ascii") + "'")
    return hashes


def _parse_utc_epoch(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError, OverflowError):
        return time.time()


def _receipt_matches(request, receipt):
    return bool(isinstance(request, dict) and isinstance(receipt, dict)
                and all(receipt.get(field) == request.get(field)
                        for field in ("run_id", "instance_id", "operation_id", "command_seq")))


def summarize_rows(rows):
    target = sum(row["target"] for row in rows)
    completed = sum(min(row["count"], row["target"]) for row in rows)
    quality_records = [value for row in rows
                       for value in (row.get("quality_records") or {}).values()
                       if isinstance(value, dict)]
    known = [row["valid_count"] for row in rows if row.get("valid_count") is not None]
    unknown = sum(row.get("valid_count") is None for row in rows)
    verified = sum(known)
    archived = sum(row.get("archived_count", 0) for row in rows)
    verified_completed = sum(min(row["valid_count"], row["target"])
                             for row in rows if row.get("valid_count") is not None)
    progress_percent = (round(verified_completed * 100 / target, 1) if target else 0)
    if not known and unknown:
        verified = verified_completed = progress_percent = None
    observations = {(row.get("live_id"), key): value for row in rows
                    for key, value in row.get("digital_observations", {}).items()}
    return {"digital_markers": observation_counts(observations),
            "rooms": len(rows), "complete": sum(r["count"] >= r["target"] for r in rows),
            "verified_complete": sum(r.get("valid_count") is not None and
                                     r["valid_count"] >= r["target"] for r in rows),
            "recorded": sum(r["count"] for r in rows), "remaining": target - completed,
            "valid_segments": verified, "archived_segments": archived,
            "unverified_rooms": unknown, "target_segments": target,
            "completed_segments": verified_completed, "progress_percent": progress_percent,
            "progress_state": "unverified" if not known and unknown else
                              "partial" if unknown else "verified",
            "target_duration_met_segments": sum(
                item.get("target_duration_met") is True for item in quality_records),
            "target_duration_not_met_segments": sum(
                item.get("target_duration_met") is False for item in quality_records),
            "audio_missing_segments": sum(item.get("has_audio") is False
                                          for item in quality_records),
            "quality_unknown_segments": sum(
                item.get("target_duration_met") is None for item in quality_records)}


def verified_progress_records(progress, study_root, observations=None, cache=None,
                              parsed_cache=None, qualities=None):
    """Return receipt identities, historical counts and per-room receipt state."""
    if not isinstance(progress, dict):
        return {}, {}, {}
    if progress.get("schema_version") != 2 or not isinstance(progress.get("rooms"), dict):
        legacy = {key: value.get("count", 0) for key, value in progress.items()
                  if isinstance(value, dict) and type(value.get("count")) is int}
        return {}, legacy, {}
    staging = (Path(study_root) / "_staging").resolve()
    cache = cache or EvidenceCache()
    parsed_cache = parsed_cache if parsed_cache is not None else {}
    verified = {}
    receipt_states = {}
    raw_legacy = progress.get("legacy_counts", {})
    legacy = ({str(key): value for key, value in raw_legacy.items()
               if type(value) is int and value >= 0} if isinstance(raw_legacy, dict) else {})
    for live_id, room in progress["rooms"].items():
        if not isinstance(room, dict):
            continue
        if type(room.get("count")) is int and room["count"] >= 0:
            legacy[live_id] = max(legacy.get(live_id, 0), room["count"])
        receipts = room.get("segments", [])
        if not isinstance(receipts, list):
            receipts = []
        if receipts:
            receipt_states[live_id] = "invalid"
        identities = set()
        for receipt in receipts:
            try:
                final_path = Path(receipt["final_json"]).resolve()
                video_path = Path(receipt["video_path"]).resolve()
                if not final_path.is_relative_to(staging) or not video_path.is_relative_to(staging):
                    continue
                final_stat, video_stat = final_path.stat(), video_path.stat()
                if ((final_stat.st_size, final_stat.st_mtime_ns) !=
                        (receipt["final_size"], receipt["final_mtime_ns"]) or
                        (video_stat.st_size, video_stat.st_mtime_ns) !=
                        (receipt["video_size"], receipt["video_mtime_ns"])):
                    continue
                signature = (final_stat.st_size, final_stat.st_mtime_ns,
                             final_stat.st_ctime_ns, getattr(final_stat, "st_ino", 0))
                final_hash = cache.get(final_path, "sha256", digest)
                after_hash_stat = final_path.stat()
                if signature != (after_hash_stat.st_size, after_hash_stat.st_mtime_ns,
                                 after_hash_stat.st_ctime_ns, getattr(after_hash_stat, "st_ino", 0)):
                    continue
                parse_key = (str(final_path), str(live_id))
                cached = parsed_cache.get(parse_key)
                if cached and cached[0] == signature and cached[1] == final_hash:
                    summary = copy.deepcopy(cached[2])
                else:
                    with final_path.open(encoding="utf-8") as stream:
                        final = json.load(stream)
                    after_read_stat = final_path.stat()
                    if signature != (after_read_stat.st_size, after_read_stat.st_mtime_ns,
                                     after_read_stat.st_ctime_ns, getattr(after_read_stat, "st_ino", 0)):
                        continue
                    if not isinstance(final, dict) or not isinstance(final.get("recorded_files"), list):
                        continue
                    summary = {key: final.get(key) for key in (
                        "recorded_files", "technical_validation", "video_duration_seconds",
                        "max_minutes", "recording_id", "segment_index", "record_start_t",
                        "record_end_t", "recording_quality")}
                    summary["digital_observation"] = digital_observation(final, live_id)
                    if len(parsed_cache) >= 2048:
                        parsed_cache.clear()
                    parsed_cache[parse_key] = (signature, final_hash, copy.deepcopy(summary))
                final = summary
                if not isinstance(final.get("recorded_files"), list):
                    continue
                if receipt.get("validation_schema_version") != 1 or not final.get("technical_validation"):
                    receipt_states[live_id] = "unverified"
                    continue
                if (not validation_matches(final)
                        or final_hash != receipt.get("final_sha256")
                        or cache.get(video_path, "sha256", digest) != receipt.get("video_sha256")
                        or receipt.get("video_sha256") != final["technical_validation"]["video_sha256"]):
                    continue
                if (str(final.get("recording_id")) != str(receipt["recording_id"])
                        or int(final.get("segment_index", -1)) != int(receipt["segment_index"])
                        or video_path not in [Path(item).resolve() for item in final.get("recorded_files", [])]
                        or float(final.get("video_duration_seconds", 0)) != float(receipt["video_duration_seconds"])):
                    continue
                identities.add(str(receipt["recording_id"]))
                if observations is not None:
                    observations.setdefault(live_id, {})[str(receipt["recording_id"])] = copy.deepcopy(final["digital_observation"])
                if qualities is not None:
                    embedded = final.get("recording_quality")
                    embedded = embedded if isinstance(embedded, dict) else {}
                    qualities.setdefault(live_id, {})[str(receipt["recording_id"])] = {
                        "technical_valid": True,
                        "quality_state": receipt.get("quality_state") or embedded.get("quality_state"),
                        "target_duration_met": (receipt.get("target_duration_met")
                                                if "target_duration_met" in receipt
                                                else embedded.get("target_duration_met")),
                        "has_audio": (receipt.get("has_audio") if "has_audio" in receipt
                                      else embedded.get("has_audio")),
                    }
            except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
                continue
        if receipts:
            if identities or receipt_states.get(live_id) != "unverified":
                verified[live_id] = identities
            if identities:
                receipt_states[live_id] = "verified"
    return verified, legacy if isinstance(legacy, dict) else {}, receipt_states


def verified_progress_counts(progress, study_root):
    records, legacy, _ = verified_progress_records(progress, study_root)
    return {live_id: len(items) for live_id, items in records.items()}, legacy


def archived_segment_records(study_root, ffprobe=None, observations=None, diagnostics=None, cache=None):
    """Count only complete JSON/video/comments/summary sets with actual media duration."""
    if ffprobe is None:
        from src.utils.config import FFPROBE
        ffprobe = FFPROBE
    sessions = (Path(study_root) / "sessions").resolve()
    recordings_by_room = {}
    if not sessions.is_dir():
        return recordings_by_room
    for manifest_path in sessions.glob("*/archive_manifest.json"):
        try:
            live_id, records, flags, issues = inspect_archive(manifest_path, ffprobe, cache)
            recordings_by_room.setdefault(live_id, set()).update(records)
            if observations is not None:
                observations.setdefault(live_id, {}).update(flags)
            if diagnostics is not None:
                diagnostics.setdefault(live_id, []).extend(issues)
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as error:
            if diagnostics is not None:
                live_id = manifest_path.parent.name.rsplit("_", 1)[-1]
                diagnostics.setdefault(live_id, []).append("归档清单无法核验：" + str(error))
    return recordings_by_room


def archived_segment_counts(study_root):
    return {live_id: len(records) for live_id, records in archived_segment_records(study_root).items()}


def read_count_corrections(study_root):
    """Read retained correction requests; malformed lines do not hide earlier entries."""
    path = Path(study_root) / "_control" / "url_count_corrections.jsonl"
    events = {}
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                    if not isinstance(event, dict):
                        continue
                    correction_id = event.get("correction_id")
                    if isinstance(correction_id, str) and correction_id:
                        events.setdefault(correction_id, {}).update(event)
                except (ValueError, TypeError):
                    continue
    except OSError:
        pass
    latest = {}
    for event in events.values():
        if event.get("event") not in ("requested", "completed"):
            continue
        instance_id = event.get("instance_id")
        live_id = event.get("live_id")
        if (type(instance_id) is not int or not 1 <= instance_id <= 5
                or not isinstance(live_id, str) or not live_id.isdigit()
                or type(event.get("after_count")) is not int):
            continue
        timestamp = event.get("corrected_t", event.get("requested_t", 0))
        if type(timestamp) not in (int, float):
            continue
        key = (instance_id, live_id)
        if key not in latest or timestamp >= latest[key].get("corrected_t", 0):
            latest[key] = {**event, "corrected_t": timestamp}
    return latest


def append_count_correction(study_root, event):
    path = Path(study_root) / "_control" / "url_count_corrections.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def load_json(path, fallback):
    try:
        with Path(path).open(encoding="utf-8") as stream:
            return json.load(stream)
    except (OSError, ValueError):
        return fallback


_KERNEL32 = None
if os.name == "nt":
    _KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _KERNEL32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    _KERNEL32.OpenProcess.restype = ctypes.c_void_p
    _KERNEL32.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.c_void_p] * 4
    _KERNEL32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _KERNEL32.CloseHandle.argtypes = [ctypes.c_void_p]


def process_birth(pid):
    """Windows creation time identifies the same process even after a panel restart."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return str(pid)
        except OSError:
            return None
    kernel = _KERNEL32
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        exit_code = ctypes.c_uint32()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)) or exit_code.value != 259:
            return None
        times = [ctypes.c_uint64() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(item) for item in times)):
            return None
        return str(times[0].value)
    finally:
        kernel.CloseHandle(handle)


def port_free(port):
    try:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False


def compatible_existing_service(state, expected_root, expected_version):
    return (isinstance(state, dict) and state.get("code_root") == str(expected_root)
            and state.get("version") == expected_version)


def existing_crawler_pids():
    """Read-only check includes legacy/delayed Python workers, before Edge opens."""
    if os.name != "nt":
        return []
    command = (
        "Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe'\" "
        "| Where-Object { $_.CommandLine -match 'taobao_run_edge_[1-5]\\.py|crawler_instance_[1-5]\\.py|taobao_crawler\\.py' } "
        "| Select-Object -ExpandProperty ProcessId | ConvertTo-Json -Compress"
    )
    result = subprocess.run(["powershell.exe", "-NoProfile", "-Command", command],
                            capture_output=True, timeout=20,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        raise ValueError("无法查询已有采集进程，请稍后重试")
    if not result.stdout.strip():
        return []
    pids = json.loads(result.stdout)
    return pids if isinstance(pids, list) else [pids]


ATTEMPT_DECISION_TEXT = {
    "recorded": "已录制",
    "skipped_not_eligible": "按规则跳过",
    "failed_scan": "扫描失败",
    "failed_recording": "录制失败",
    "stopped": "已停止",
    "paused": "已暂停",
}
ATTEMPT_REASON_TEXT = {
    "platform_flag_false": "平台标记 false，按样本规则跳过",
    "digital_flag_missing": "未捕获数字人标记，待核查",
    "network_or_navigation_error": "网络或页面导航失败",
    "captcha_timeout_or_stop": "验证码等待超时或已停止",
    "journal_write_error": "响应日志写入失败，原始数据保留",
    "ambiguous_live_id": "响应含多个直播 ID，已保留原始响应",
    "stream_or_detail_not_attributed": "未取得可归属的直播流或直播详情",
    "scan_exception": "扫描过程异常",
    "connect_timeout": "FFmpeg 接流超时",
    "stream_stalled": "视频流停止增长，已保留文件",
    "technical_validation_failed": "视频实测时长不足或无法读取",
    "connect_or_journal_failure": "接流失败或响应日志写入失败",
    "record_segment_failed": "录制失败",
    "stop_requested": "收到停止请求",
    "stop_requested_after_scan": "扫描后收到停止请求",
    "pause_before_recording": "录制前已暂停",
}


def attempt_reason_text(reason):
    if not reason:
        return ""
    text = str(reason)
    return ATTEMPT_REASON_TEXT.get(text, text.replace("_", " ")[:160])


def read_recent_attempts(paths, limit=20):
    """Read only complete tail rows so a long-running ledger stays cheap."""
    rows = []
    for path in paths:
        path = Path(path)
        try:
            size = path.stat().st_size
            with path.open("rb") as stream:
                stream.seek(max(0, size - 256 * 1024))
                raw = stream.read()
        except OSError:
            continue
        for line in raw.splitlines():
            try:
                row = json.loads(line)
            except (ValueError, TypeError):
                continue
            if isinstance(row, dict):
                rows.append(row)
    rows.sort(key=lambda item: (item.get("attempt_end_t") or 0,
                                item.get("attempt_start_t") or 0), reverse=True)
    result = []
    for row in rows[:limit]:
        detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
        selected = {key: detail.get(key) for key in
                    ("scan_result", "error", "message", "has_audio",
                     "attempt_count", "product_event_count")
                    if detail.get(key) is not None}
        decision = str(row.get("decision") or "")
        reason = str(row.get("failure_reason") or "")
        result.append({
            "run_id": row.get("run_id"),
            "instance_id": row.get("instance_id"),
            "live_id": row.get("live_id"),
            "attempt_id": row.get("attempt_id"),
            "stage": row.get("stage"),
            "decision": decision,
            "decision_text": ATTEMPT_DECISION_TEXT.get(decision, decision or "未知结果"),
            "failure_reason": reason or None,
            "reason_text": attempt_reason_text(reason),
            "attempt_end_time": row.get("attempt_end_time"),
            "attempt_end_t": row.get("attempt_end_t"),
            "attempt_start_t": row.get("attempt_start_t"),
            "retry_count": row.get("retry_count"),
            "recording_id": row.get("recording_id"),
            "segment_index": row.get("segment_index"),
            "recording_duration_seconds": row.get("recording_duration_seconds"),
            "target_duration_met": row.get("target_duration_met"),
            "quality_state": row.get("quality_state"),
            "detail": selected,
        })
    return result


class Manager:
    def __init__(self, initial=None, control=CONTROL):
        self.control = Path(control)
        self.control.mkdir(parents=True, exist_ok=True)
        self.settings_path = self.control / "settings.json"
        base = validate(initial or defaults())
        if self.settings_path.exists():
            try:
                saved = json.loads(self.settings_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as error:
                raise ValueError("设置文件无法读取；已保留原文件，请先检查或恢复备份") from error
            self.settings = migrate_settings(saved, base)
            if self.settings != saved:
                atomic_json(self.settings_path, self.settings, backup=True)
        else:
            self.settings = base
        self.lock = threading.RLock()
        self.children = {}
        self.run = load_json(self.control / "active_run.json", {})
        self.check_cache = None
        self._archive_cache = ("", 0, {})
        self._attempts_cache = ((), 0.0, [])
        self.evidence_cache = EvidenceCache()
        self._progress_parse_cache = {}
        self._event_writers = {}
        self._event_writers_lock = threading.Lock()

    def save(self, config):
        with self.lock:
            self.settings = validate(config)
            atomic_json(self.settings_path, self.settings, backup=True)
            self.check_cache = None
            return self.settings

    def url_document(self, instance_id):
        if type(instance_id) is not int or not 1 <= instance_id <= 5:
            raise ValueError('实例编号必须是 1—5')
        with self.lock:
            instance = self.settings['instances'][instance_id - 1]
            path = Path(self.settings['study_root']) / '_config' / instance['urls_file']
            result = inspect_urls(path, instance['segments'])
            result['rows'] = self.url_rows(instance)
            result['instance_id'] = instance_id
            result['active_text'] = '\n'.join(line for line in result['text'].splitlines()
                                            if line.strip() and not line.lstrip().startswith('#'))
            result['running'] = any(job['alive'] for job in self.jobs())
            return result

    def save_urls(self, body):
        with self.lock:
            document = self.url_document(body.get('instance_id'))
            saved = save_list(document['path'], document['target'], body.get('text'),
                              body.get('revision'), body.get('mode', 'replace'))
            self.check_cache = None
            result = self.url_document(document['instance_id'])
            result['backup'] = saved['backup']
            result['message'] = '网址清单已保存；正在运行的任务使用启动时的清单，新清单下次启动生效。'
            return result

    def correct_url_count(self, body):
        with self.lock:
            instance_id = body.get('instance_id')
            live_id = canonical_live_id(body.get('live_id', ''))
            count = body.get('count')
            reason = body.get('reason', '').strip() if isinstance(body.get('reason'), str) else ''
            if type(instance_id) is not int or not 1 <= instance_id <= 5:
                raise ValueError('实例编号必须是 1—5 的整数')
            if type(count) is not int or not 0 <= count <= 10000:
                raise ValueError('更正段数必须是 0—10000 的整数')
            if not reason or len(reason) > 200:
                raise ValueError('请填写 1—200 字的更正原因')
            if body.get('confirmed') is not True:
                raise ValueError('请先确认已对照有效视频和 final JSON 核对段数')
            document = self.url_document(instance_id)
            if body.get('revision') != document['revision']:
                raise ValueError('网址文件已被其他操作修改。请重新加载后再更正。')
            row = next((item for item in document['rows'] if item['live_id'] == live_id), None)
            if row is None:
                raise ValueError('当前实例清单中找不到这个直播 ID')
            progress = load_json(Path(self.settings['study_root']) / '_control' /
                                 f"progress_{self.settings['instances'][instance_id - 1]['port']}.json", {})
            receipt_records, _, _ = verified_progress_records(progress, self.settings['study_root'],
                                                               cache=self.evidence_cache,
                                                               parsed_cache=self._progress_parse_cache)
            archive_ids = archived_segment_records(self.settings['study_root'], self.settings['ffprobe'],
                                                  cache=self.evidence_cache).get(live_id, set())
            evidence_floor = len(receipt_records.get(live_id, set()) | archive_ids)
            if count < evidence_floor:
                raise ValueError(f'更正值不能低于已核验的 {evidence_floor} 段')

            correction_id = uuid.uuid4().hex
            requested_t = time.time()
            source_row = next((item for item in read_url_list(document['path'], document['target'])
                               if item['live_id'] == live_id), row)
            event = {"correction_id": correction_id, "instance_id": instance_id,
                     "live_id": live_id, "before_count": row['count'],
                     "source_count": source_row['count'], "after_count": count,
                     "valid_count": row['valid_count'], "archived_count": row['archived_count'],
                     "reason": reason, "confirmed": True, "requested_t": requested_t,
                     "expected_revision": document['revision'],
                     "event": "requested"}
            append_count_correction(self.settings['study_root'], event)
            try:
                saved = correct_count(document['path'], document['target'], live_id, count,
                                      body.get('revision'))
            except Exception as error:
                try:
                    append_count_correction(self.settings['study_root'], {
                        **event, "event": "failed", "failure_type": type(error).__name__,
                        "failed_t": time.time()})
                except OSError:
                    pass
                raise
            append_count_correction(self.settings['study_root'], {
                **event, "event": "completed", "corrected_t": requested_t,
                "revision": saved['revision']})
            self._archive_cache = ("", 0, {})
            self.check_cache = None
            result = self.url_document(instance_id)
            result['backup'] = saved['backup']
            result['correction_id'] = correction_id
            result['corrected_t'] = requested_t
            result['message'] = ('历史计数已更正并写入审计日志。运行中的任务仍使用启动时的网址快照；'
                                 '更正值从下一次启动生效。')
            return result

    def url_rows(self, instance, config=None, snapshot=None, *, corrections=None):
        config = config or self.settings
        source = snapshot or Path(config["study_root"]) / "_config" / instance["urls_file"]
        rows = read_url_list(source, instance["segments"])
        progress = load_json(Path(config["study_root"]) / "_control" /
                             f"progress_{instance['port']}.json", {})
        observations = {}
        qualities = {}
        valid_records, legacy_counts, receipt_states = verified_progress_records(
            progress, config["study_root"], observations, self.evidence_cache,
            self._progress_parse_cache, qualities)
        archive_bundle = self.archive_bundle(config["study_root"], config["ffprobe"])
        archive_records = archive_bundle["records"]
        if snapshot is not None:
            corrections = {}
        elif corrections is None:
            corrections = read_count_corrections(config["study_root"])
        for row in rows:
            live_id = row["live_id"]
            progress_entry = progress.get("rooms", {}).get(live_id, {}) if isinstance(progress, dict) else {}
            saved_count = progress_entry.get("count", 0) if isinstance(progress_entry, dict) else 0
            archive_ids = archive_records.get(live_id, set())
            receipt_ids = valid_records.get(live_id, set())
            all_valid_ids = receipt_ids | archive_ids
            correction = corrections.get((instance["id"], live_id))
            if correction and correction['event'] == 'requested':
                correction = correction if row['count'] == correction.get('after_count') else None
            if correction:
                updated_t = progress_entry.get('updated_t', 0) if isinstance(progress_entry, dict) else 0
                post_correction_count = (saved_count if isinstance(updated_t, (int, float))
                                         and updated_t > correction['corrected_t'] else 0)
                row["count"] = max(row["count"], correction['after_count'], post_correction_count,
                                   len(archive_ids))
            else:
                row["count"] = max(row["count"], legacy_counts.get(live_id, 0), saved_count)
            row["valid_count"] = (len(all_valid_ids) if all_valid_ids or
                                  receipt_states.get(live_id) == "invalid" else None)
            row["valid_record_ids"] = sorted(all_valid_ids)
            row["archived_count"] = len(archive_ids)
            row["digital_observations"] = {**archive_bundle["observations"].get(live_id, {}),
                                            **observations.get(live_id, {})}
            row["digital_markers"] = observation_counts(row["digital_observations"])
            row["quality_records"] = qualities.get(live_id, {})
            row["archive_issues"] = archive_bundle["issues"].get(live_id, [])
            if row["valid_count"] is None:
                row['validation_state'] = '未核验'
            elif row["valid_count"] == 0 and receipt_states.get(live_id) == 'invalid':
                row['validation_state'] = '凭据失效'
            elif row['valid_count'] < row['count']:
                row['validation_state'] = '部分核验'
            else:
                row['validation_state'] = '已核验'
        return rows

    def archive_records(self, study_root):
        return self.archive_bundle(study_root, self.settings["ffprobe"])["records"]

    def archive_bundle(self, study_root, ffprobe):
        now = time.monotonic()
        root = str(Path(study_root).resolve()) + "|" + str(ffprobe)
        if self._archive_cache[0] == root and now - self._archive_cache[1] < 30:
            return self._archive_cache[2]
        observations, issues = {}, {}
        records = archived_segment_records(study_root, ffprobe, observations, issues, self.evidence_cache)
        bundle = {"records": records, "observations": observations, "issues": issues}
        self._archive_cache = (root, now, bundle)
        return bundle

    def archive_counts(self, study_root):
        return {live_id: len(records) for live_id, records in self.archive_records(study_root).items()}

    def attempt_paths(self):
        run_dir = self._run_dir()
        paths = sorted(run_dir.glob("collection_attempts_instance_*.jsonl")) if run_dir else []
        if not paths:
            study = Path(self.settings["study_root"])
            if study.is_dir():
                paths = sorted(study.glob(
                    "_staging/browser_*/collection_attempts_instance_*.jsonl"))
        return paths

    def recent_attempts(self, limit=20):
        paths = self.attempt_paths()
        signature = []
        for path in paths:
            try:
                stat = path.stat()
            except OSError:
                continue
            signature.append((str(path), stat.st_size, stat.st_mtime_ns))
        signature = tuple(signature)
        now = time.monotonic()
        cached_signature, cached_at, cached_rows = self._attempts_cache
        if signature == cached_signature and now - cached_at < 10:
            return cached_rows
        rows = read_recent_attempts(paths, limit)
        self._attempts_cache = (signature, now, rows)
        return rows

    def jobs(self):
        for pid in list(self.children):
            proc = self.children.get(pid)
            if proc is not None and proc.poll() is not None:
                self.children.pop(pid, None)
        jobs = []
        run_dir = self._run_dir()
        run_id = self.run.get("run_id")
        store = self._operation_store() if run_id else None
        all_requests = store.list_requests(run_id) if store else []
        requests_by_instance = {}
        for row in all_requests:
            requests_by_instance.setdefault(row.get("instance_id"), []).append(row)
        for job in self.run.get("jobs", []):
            status = load_json(job.get("status_file", ""), {})
            alive = bool(job.get("birth") and process_birth(job["pid"]) == job["birth"])
            phase = status.get("phase", "starting")
            if not alive and phase not in TERMINAL_PHASES:
                phase = "exited"
            operation_rows = []
            if store:
                operation_rows = [self._operation_view(row, store, run_dir, job)
                                  for row in requests_by_instance.get(job.get("instance_id"), [])]
            last = operation_rows[-1] if operation_rows else None
            pending_pause = (last and last.get("operation") in ("pause", "resume")
                             and last.get("status") in ("accepted", "pending", "timed_out"))
            pause_state = pause_requested(job.get("pause_file"))
            if pending_pause:
                pause_state = bool(last.get("desired_state"))
            run_settings = self.run.get("settings") or self.settings
            run_instance = next((row for row in run_settings.get("instances", [])
                                 if row.get("id") == job.get("instance_id")), {})
            actual_settings = (effective_settings(run_settings, run_instance)
                               if all(key in run_settings for key in RUNTIME_FIELDS) else None)
            jobs.append(dict(job, actual_settings=actual_settings,
                             status=status, phase=phase, alive=alive,
                             pause_supported=bool(job.get("pause_file")),
                             pause_requested=pause_state,
                             stop_requested=Path(job["stop_file"]).is_file(),
                             operations=operation_rows[-20:]))
        return jobs

    def active(self):
        return any(job["alive"] for job in self.jobs())

    def preflight(self):
        with self.lock:
            config = self.settings
            checks = []
            def check(name, ok, detail, required=True):
                checks.append({"name": name, "ok": bool(ok), "detail": detail, "required": required})
            for key, name in (("python", "Python"), ("ffmpeg", "FFmpeg"),
                              ("ffprobe", "FFprobe"), ("edge", "Edge")):
                check(name, Path(config[key]).is_file(), config[key])
            if Path(config["python"]).is_file():
                try:
                    result = subprocess.run([config["python"], "-B", "-c",
                                             "import importlib.util; print(bool(importlib.util.find_spec('DrissionPage')))"],
                                            capture_output=True, timeout=15,
                                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    check("DrissionPage", result.returncode == 0 and result.stdout.strip() == b"True",
                          "所选 Python 必须安装 DrissionPage")
                except (OSError, subprocess.TimeoutExpired):
                    check("DrissionPage", False, "无法检查所选 Python")
            root = Path(config["study_root"])
            check("数据目录", root.is_dir(), str(root))
            try:
                disk = shutil.disk_usage(root if root.is_dir() else root.parent)
                check("剩余空间", disk.free > 2 * 1024**3, f"{disk.free / 1024**3:.1f} GB（保留原视频会增加占用）")
            except OSError:
                check("剩余空间", False, "目录所在磁盘不可读")
            check("登录态", (root / "_config" / "taobao_cookies.json").is_file(),
                  "没有 Cookie 时，启动后在 Edge 登录；最多等待 5 分钟", required=False)
            used_ids = {}
            duplicate_ids = set()
            remaining = 0
            for instance in config["instances"]:
                if not instance["enabled"]:
                    continue
                rows = self.url_rows(instance)
                check(f"实例 {instance['id']} 链接", bool(rows),
                      f"{instance['urls_file']}：{len(rows)} 个去重直播间")
                check(f"端口 {instance['port']}", port_free(instance["port"]), "启动前检查端口占用")
                for row in rows:
                    if row["count"] >= row["target"]:
                        continue
                    remaining += 1
                    if row["live_id"] in used_ids:
                        duplicate_ids.add(row["live_id"])
                    used_ids[row["live_id"]] = instance["id"]
            check("实例间链接重复", not duplicate_ids,
                  f"{len(duplicate_ids)} 个待录直播 ID 重复；调整链接文件后再启动")
            check("待录房间", remaining > 0, f"{remaining} 个房间未达到设置段数")
            check("已有采集任务", not self.active(), "运行中任务请等待完成或录完当前段后停止")
            try:
                existing = existing_crawler_pids()
                check("旧版 / 新版采集进程", not existing,
                      "已运行 PID：" + ", ".join(str(pid) for pid in existing) if existing else "没有已运行的采集进程")
            except (OSError, ValueError, subprocess.TimeoutExpired) as error:
                check("采集进程查询", False, str(error))
            result = {"checks": checks, "ok": all(c["ok"] for c in checks if c["required"]), "checked_t": time.time()}
            self.check_cache = result
            return result

    def start(self):
        with self.lock:
            result = self.preflight()
            if not result["ok"]:
                raise ValueError("启动条件未满足，请查看环境检查结果")
            config = json.loads(json.dumps(self.settings))
            run_id = time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:8]
            run_dir = self.control / "runs" / run_id
            run_dir.mkdir(parents=True, exist_ok=False)
            atomic_json(run_dir / "settings_snapshot.json", config)
            run = {"run_id": run_id, "run_dir": str(run_dir), "started_t": time.time(),
                   "settings": config, "jobs": [], "created_at": utc_now()}
            # Save every successfully spawned child immediately, including partial launch failures.
            self.run = run
            atomic_json(self.control / "active_run.json", run, backup=True)
            atomic_json(run_dir / "run.json", {"run_id": run_id, "run_dir": str(run_dir),
                                                "started_t": run["started_t"], "created_at": run["created_at"],
                                                "settings": config, "jobs": []})
            self._emit_event(run_id, None, status="run_started", source="controller",
                             details={"instances": []})
            for index, instance in enumerate(i for i in config["instances"] if i["enabled"]):
                rows = self.url_rows(instance)
                if not any(row["count"] < row["target"] for row in rows):
                    continue
                snapshot = run_dir / instance["urls_file"]
                snapshot.write_text("".join(f"{r['url']},已录制{r['count']}/{r['target']}\n" for r in rows), encoding="utf-8")
                status_path = run_dir / f"status_{instance['id']}.json"
                stop_path = run_dir / f"stop_{instance['id']}.request"
                pause_path = run_dir / f"pause_{instance['id']}.json"
                command_path = run_dir / f"command_{instance['id']}.json"
                command_lock_path = run_dir / f"commands_lock_{instance['id']}"
                event_dir = run_dir / "events"
                receipt_dir = run_dir / "operation_receipts" / f"instance_{instance['id']}"
                atomic_json(pause_path, {"paused": False})
                log_path = run_dir / f"crawler_{instance['id']}.log"
                env = dict(os.environ)
                env.update(build_environment(config, instance, snapshot, status_path, stop_path, run_id,
                                             pause_path, command_path=command_path,
                                             command_lock=command_lock_path, event_dir=event_dir,
                                             receipt_dir=receipt_dir))
                delay = index * config["launch_gap_seconds"]
                command = [config["python"], "-B", str(ROOT / "src" / "crawler" / "taobao_crawler.py"),
                           instance["urls_file"], str(instance["port"]), str(delay)]
                with log_path.open("xb") as log:
                    process = subprocess.Popen(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                               stdout=log, stderr=subprocess.STDOUT,
                                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                               start_new_session=os.name != "nt")
                job = {"instance_id": instance["id"], "port": instance["port"], "pid": process.pid,
                       "birth": process_birth(process.pid), "status_file": str(status_path),
                       "stop_file": str(stop_path), "pause_file": str(pause_path),
                       "command_file": str(command_path), "event_dir": str(event_dir),
                       "receipt_dir": str(receipt_dir), "log_file": str(log_path), "urls_file": str(snapshot)}
                self.children[process.pid] = process
                run["jobs"].append(job)
                atomic_json(self.control / "active_run.json", run, backup=True)
                run_meta = load_json(run_dir / "run.json", {})
                run_meta["jobs"] = run["jobs"]
                atomic_json(run_dir / "run.json", run_meta)
                self._emit_event(run_id, instance["id"], status="instance_started", source="controller",
                                 details={"pid": process.pid, "port": instance["port"]})
            return run

    def _run_dir(self, run=None):
        run = run or self.run
        candidate = run.get("run_dir")
        if candidate:
            path = Path(candidate)
        elif run.get("run_id"):
            path = self.control / "runs" / str(run["run_id"])
        else:
            return None
        root = (self.control / "runs").resolve()
        resolved = path.resolve()
        return resolved if resolved.is_relative_to(root) else None

    def _event_writer(self, run_id, instance_id):
        writer_id = "controller" if instance_id is None else f"worker_{instance_id}"
        key = (str(run_id), writer_id)
        with self._event_writers_lock:
            if key not in self._event_writers:
                run_dir = self._run_dir({"run_id": run_id})
                if not run_dir:
                    return None
                self._event_writers[key] = EventWriter(run_dir / "events", run_id, writer_id, instance_id)
            return self._event_writers[key]

    def _emit_event(self, run_id, instance_id, *, status, source, operation_id=None,
                    live_id=None, segment_index=None, recording_id=None, details=None):
        writer = self._event_writer(run_id, instance_id)
        if not writer:
            return None
        return writer.emit(status=status, source=source, operation_id=operation_id,
                           live_id=live_id, segment_index=segment_index,
                           recording_id=recording_id, details=details)

    def _operation_store(self, run=None):
        run = run or self.run
        config = run.get("settings") or self.settings
        return OperationStore(config["study_root"])

    def _operation_timeout(self, operation, run=None, instance_id=None):
        config = (run or self.run).get("settings") or self.settings
        instance = next((row for row in config.get("instances", [])
                         if row.get("id") == instance_id), None)
        if instance is not None:
            max_minutes = int(effective_settings(config, instance).get("max_minutes", 20))
        else:
            max_minutes = max((int(effective_settings(config, row).get("max_minutes", 20))
                               for row in config.get("instances", [])), default=int(config.get("max_minutes", 20)))
        if operation == "resume":
            return 30
        return max(120, max_minutes * 60 + 120)

    def _queue_operation(self, job, operation, operation_id):
        instance_id = job["instance_id"]
        run_id = str(self.run.get("run_id", ""))
        store = self._operation_store()
        desired = {"pause": True, "resume": False, "stop": "stop"}[operation]
        request, created = store.create_request(run_id=run_id, instance_id=instance_id,
                                               operation_id=operation_id, operation=operation,
                                               desired_state=desired)
        operation_id = request["operation_id"]
        if not created:
            return self._operation_view(request, store, self._run_dir(), job)
        self._emit_event(run_id, instance_id, status="accepted", source="controller",
                         operation_id=operation_id, live_id=job.get("status", {}).get("live_id"),
                         segment_index=job.get("status", {}).get("segment_index"),
                         recording_id=job.get("status", {}).get("recording_id"),
                         details={"operation": operation, "command_seq": request["command_seq"]})
        run_dir = self._run_dir()
        if not run_dir:
            store.update_request(instance_id, operation_id, "failed", detail="run 路径无效")
            return self._operation_view(request, store, run_dir, job)
        command_path = Path(job.get("command_file") or store.command_path(run_dir, instance_id))
        command_lock_path = run_dir / f"commands_lock_{instance_id}"
        try:
            with url_file_lock(command_lock_path):
                if operation != "stop" and job.get("stop_requested"):
                    raise ValueError("该实例已请求停止，停止意图不可由暂停/继续覆盖")
                if operation in ("pause", "resume"):
                    previous = load_json(command_path, {})
                    if (previous.get("operation") in ("pause", "resume")
                            and previous.get("operation_id") != operation_id):
                        prior_id = previous.get("operation_id")
                        prior_seq = previous.get("command_seq")
                        prior_request = store.get_request(instance_id, prior_id)
                        prior_ack = store.get_worker_receipt(run_dir, instance_id, prior_id)
                        if not _receipt_matches(prior_request, prior_ack):
                            prior = store.update_request(instance_id, prior_id, "superseded",
                                                         detail=f"被 command_seq {request['command_seq']} 取代")
                            if prior:
                                self._emit_event(run_id, instance_id, status="superseded", source="controller",
                                                 operation_id=prior_id, details={"command_seq": prior_seq,
                                                 "superseded_by": operation_id})
                    command = {"run_id": run_id, "instance_id": instance_id,
                               "operation_id": operation_id, "command_seq": request["command_seq"],
                               "operation": operation, "desired_state": desired,
                               "created_at": request["created_at"]}
                    atomic_json(command_path, command)
                else:
                    previous = load_json(command_path, {})
                    if previous.get("operation") in ("pause", "resume"):
                        prior_id = previous.get("operation_id")
                        prior_seq = previous.get("command_seq")
                        prior_request = store.get_request(instance_id, prior_id)
                        prior_ack = store.get_worker_receipt(run_dir, instance_id, prior_id)
                        if not _receipt_matches(prior_request, prior_ack):
                            prior = store.update_request(instance_id, prior_id, "superseded",
                                                         detail="停止意图优先于尚未执行的暂停/继续")
                            if prior:
                                self._emit_event(run_id, instance_id, status="superseded", source="controller",
                                                 operation_id=prior_id, details={"command_seq": prior_seq,
                                                 "superseded_by": operation_id, "reason": "stop_priority"})
                    stop_path = Path(job["stop_file"])
                    if not stop_path.resolve().is_relative_to(run_dir):
                        raise ValueError("停止控制路径无效")
                    command = {"run_id": run_id, "instance_id": instance_id,
                               "operation_id": operation_id, "command_seq": request["command_seq"],
                               "operation": "stop", "desired_state": "stop",
                               "created_at": request["created_at"]}
                    atomic_json(stop_path, command)
            request = store.update_request(instance_id, operation_id, "pending") or request
            self._emit_event(run_id, instance_id, status="pending", source="controller",
                             operation_id=operation_id, details={"operation": operation,
                             "command_seq": request["command_seq"]})
        except Exception as error:
            request = store.update_request(instance_id, operation_id, "failed", detail=str(error)) or request
            self._emit_event(run_id, instance_id, status="failed", source="controller",
                             operation_id=operation_id, details={"error": str(error)})
        return self._operation_view(request, store, run_dir, job)

    def _operation_view(self, request, store, run_dir, job=None):
        if not request:
            return None
        receipt = store.get_worker_receipt(run_dir, request["instance_id"], request["operation_id"]) if run_dir else None
        matches = _receipt_matches(request, receipt)
        status = receipt.get("status") if matches else request.get("status")
        return {**request, "status": status,
                "worker_ack_at": receipt.get("ack_at") if matches else None,
                "worker_details": receipt.get("details", {}) if matches else {}}

    def reconcile_operations(self, run=None, *, jobs=None):
        run = run or self.run
        run_id = run.get("run_id")
        if not run_id:
            return False
        store = self._operation_store(run)
        run_dir = self._run_dir(run)
        if jobs is not None:
            jobs_by_id = {job["instance_id"]: job for job in jobs}
        elif run_id == self.run.get("run_id"):
            jobs_by_id = {job["instance_id"]: job for job in self.jobs()}
        else:
            jobs_by_id = {}
            for job in run.get("jobs", []):
                status_data = load_json(job.get("status_file", ""), {})
                alive = bool(job.get("birth") and process_birth(job["pid"]) == job["birth"])
                jobs_by_id[job["instance_id"]] = dict(job, alive=alive, status=status_data)
        now = time.time()
        changed = False
        for request in store.list_requests(run_id):
            status = request.get("status")
            receipt = store.get_worker_receipt(run_dir, request["instance_id"], request["operation_id"])
            if _receipt_matches(request, receipt):
                ack_status = receipt.get("status")
                if ack_status in ("applied", "failed", "superseded") and status != ack_status:
                    store.update_request(request["instance_id"], request["operation_id"], ack_status,
                                         detail=receipt.get("details", {}).get("message"))
                    changed = True
                continue
            if status not in ("accepted", "pending"):
                continue
            job = jobs_by_id.get(request["instance_id"], {})
            if not job.get("alive"):
                failed = store.update_request(request["instance_id"], request["operation_id"], "failed",
                                              detail="worker exited before acknowledgment")
                if failed:
                    changed = True
                    self._emit_event(run_id, request["instance_id"], status="failed", source="controller",
                                     operation_id=request["operation_id"], details={"error": failed.get("detail")})
                continue
            age = now - _parse_utc_epoch(request.get("created_at"))
            if age > self._operation_timeout(request.get("operation"), self.run,
                                             request.get("instance_id")):
                timed_out = store.update_request(request["instance_id"], request["operation_id"], "timed_out",
                                                 detail="尚未收到 worker 确认；命令仍有效，不自动重发")
                if timed_out:
                    changed = True
                    self._emit_event(run_id, request["instance_id"], status="timed_out", source="controller",
                                     operation_id=request["operation_id"], details={"age_seconds": int(age)})
        return changed

    def operation_list(self, run_id):
        run_dir = self._run_dir({"run_id": run_id})
        if not run_dir or not run_dir.is_dir():
            raise ValueError("运行记录不存在")
        metadata = load_json(run_dir / "run.json", {})
        config = metadata.get("settings") or load_json(run_dir / "settings_snapshot.json", {})
        if not config.get("study_root"):
            return []
        run_data = metadata or {"run_id": run_id, "run_dir": str(run_dir),
                                "settings": config, "jobs": []}
        store = OperationStore(config["study_root"])
        self.reconcile_operations(run_data)
        return [self._operation_view(row, store, run_dir) for row in store.list_requests(run_id)]

    def run_list(self):
        runs_root = self.control / "runs"
        results = []
        if not runs_root.is_dir():
            return results
        for run_dir in sorted((path for path in runs_root.iterdir() if path.is_dir()), reverse=True):
            run_id = run_dir.name
            if not re.fullmatch(r"\d{8}_\d{6}_[A-Za-z0-9]+", run_id):
                continue
            metadata = load_json(run_dir / "run.json", {})
            settings = metadata.get("settings") or load_json(run_dir / "settings_snapshot.json", {})
            results.append({"run_id": run_id, "created_at": metadata.get("created_at"),
                            "started_t": metadata.get("started_t"),
                            "instances": [job.get("instance_id") for job in metadata.get("jobs", [])],
                            "study_root": settings.get("study_root"), "current": run_id == self.run.get("run_id")})
        return results

    def timeline_page(self, run_id, *, cursor=None, limit=100, instance_id=None):
        run_dir = self._run_dir({"run_id": run_id})
        if not run_dir or not run_dir.is_dir():
            raise ValueError("运行记录不存在")
        return read_event_page(run_dir / "events", cursor=cursor, limit=limit, instance_id=instance_id)

    def stop(self, operation_id=None):
        with self.lock:
            count = 0
            operation_id = OperationStore.normalize_id(operation_id)
            operations = []
            reused_existing = False
            for job in self.jobs():
                if job["alive"]:
                    stop_path = Path(job["stop_file"])
                    if stop_path.exists():
                        previous_stop = load_json(stop_path, {})
                        if (previous_stop.get("run_id") == self.run.get("run_id")
                                and previous_stop.get("operation") == "stop"
                                and previous_stop.get("operation_id")):
                            store = self._operation_store()
                            previous_request = store.get_request(job["instance_id"],
                                                                 previous_stop["operation_id"])
                            operations.append(self._operation_view(previous_request, store,
                                                                   self._run_dir(), job))
                        else:
                            operations.append({"instance_id": job["instance_id"], "operation": "stop",
                                               "status": "pending", "detail": "既有停止请求标记保留，未覆盖"})
                        count += 1
                        reused_existing = True
                        continue
                    result = self._queue_operation(job, "stop", operation_id)
                    operations.append(result)
                    if result and result.get("status") in ("pending", "accepted", "timed_out", "applied"):
                        count += 1
            message = "已有停止请求正在等待生效" if reused_existing else "已请求录完当前段后停止"
            return {"requested": count, "operation_id": operation_id, "operations": operations,
                    "message": message}

    def set_paused(self, instance_id, paused, operation_id=None):
        with self.lock:
            if type(instance_id) is not int or not 1 <= instance_id <= 5:
                raise ValueError("实例编号必须是 1—5 的整数")
            job = next((j for j in self.jobs() if j["instance_id"] == instance_id and j["alive"]), None)
            if not job:
                raise ValueError("该实例没有正在运行的任务")
            if job["stop_requested"]:
                raise ValueError("该实例已请求停止，请等待退出后再启动")
            if not job["pause_supported"]:
                raise ValueError("该任务由旧版本启动，暂停功能在下次启动时生效")
            run_dir = self._run_dir()
            if not run_dir or not Path(job["pause_file"]).resolve().is_relative_to(run_dir):
                raise ValueError("暂停控制路径无效")
            operation = "pause" if paused else "resume"
            result = self._queue_operation(job, operation, OperationStore.normalize_id(operation_id))
            result["paused"] = paused
            result["message"] = (f"实例 {instance_id} 已请求暂停，录完当前段后生效" if paused
                                  else f"实例 {instance_id} 已请求继续采集")
            return result

    def state(self):
        with self.lock:
            totals = {"rooms": 0, "completed_rooms": 0, "recorded_segments": 0,
                      "remaining_segments": 0, "valid_segments": 0, "archived_segments": 0}
            instances = []
            distinct = {}
            jobs = self.jobs()
            if self.reconcile_operations(jobs=jobs):
                jobs = self.jobs()
            corrections = read_count_corrections(self.settings["study_root"])
            for instance in self.settings["instances"]:
                job = next((j for j in jobs if j["instance_id"] == instance["id"] and j["alive"]), None)
                if job:
                    config = self.run["settings"]
                    running_instance = next(i for i in config["instances"] if i["id"] == instance["id"])
                    rows = self.url_rows(running_instance, config, job["urls_file"])
                else:
                    rows = self.url_rows(instance, corrections=corrections)
                instances.append(dict(instance, **summarize_rows(rows),
                                      progress_source="本次运行" if job else "当前设置"))
                if instance["enabled"] or job:
                    for row in rows:
                        previous = distinct.get(row["live_id"], {"count": 0, "target": 0,
                                                                   "valid_count": None, "archived_count": 0})
                        previous_valid = previous["valid_count"]
                        row_valid = row["valid_count"]
                        merged_ids = set(previous.get("valid_record_ids", [])) | set(row["valid_record_ids"])
                        distinct[row["live_id"]] = {
                            "count": max(previous["count"], row["count"]),
                            "target": max(previous["target"], row["target"]),
                            "valid_count": len(merged_ids) if previous_valid is not None or row_valid is not None else None,
                            "valid_record_ids": sorted(merged_ids),
                            "digital_observations": {**previous.get("digital_observations", {}),
                                                     **row["digital_observations"]},
                            "quality_records": {**previous.get("quality_records", {}),
                                                **row.get("quality_records", {})},
                            "archived_count": max(previous["archived_count"], row["archived_count"]),
                        }
            totals["rooms"] = len(distinct)
            totals["completed_rooms"] = sum(r["count"] >= r["target"] for r in distinct.values())
            known_counts = [r["valid_count"] for r in distinct.values() if r["valid_count"] is not None]
            unverified_rooms = sum(r["valid_count"] is None for r in distinct.values())
            totals["verified_rooms"] = sum(r["valid_count"] is not None and
                                            r["valid_count"] >= r["target"] for r in distinct.values())
            totals["recorded_segments"] = sum(r["count"] for r in distinct.values())
            totals["valid_segments"] = sum(known_counts) if known_counts or not unverified_rooms else None
            totals["archived_segments"] = sum(r["archived_count"] for r in distinct.values())
            totals["digital_markers"] = observation_counts({(lid, key): value
                for lid, row in distinct.items() for key, value in row["digital_observations"].items()})
            totals["remaining_segments"] = sum(max(0, r["target"] - r["count"]) for r in distinct.values())
            totals["target_segments"] = sum(r["target"] for r in distinct.values())
            completed_valid = sum(min(r["valid_count"], r["target"]) for r in distinct.values()
                                  if r["valid_count"] is not None)
            totals["completed_segments"] = (completed_valid if known_counts or not unverified_rooms else None)
            totals["unverified_rooms"] = unverified_rooms
            totals["progress_percent"] = (round(completed_valid * 100 / totals["target_segments"], 1)
                                          if totals["target_segments"] and
                                          (known_counts or not unverified_rooms) else None)
            quality_values = [value for room in distinct.values()
                              for value in (room.get("quality_records") or {}).values()
                              if isinstance(value, dict)]
            totals["target_duration_met_segments"] = sum(
                value.get("target_duration_met") is True for value in quality_values)
            totals["target_duration_not_met_segments"] = sum(
                value.get("target_duration_met") is False for value in quality_values)
            totals["audio_missing_segments"] = sum(
                value.get("has_audio") is False for value in quality_values)
            totals["quality_unknown_segments"] = sum(
                value.get("target_duration_met") is None for value in quality_values)
            run_id = str(self.run.get("run_id", ""))
            controller_gap = any(writer.telemetry_gap for (writer_run, _), writer in self._event_writers.items()
                                 if writer_run == run_id)
            worker_gap = any(job.get("status", {}).get("telemetry_gap") for job in jobs)
            return {"settings": self.settings, "default_settings": defaults(), "runtime_fields": RUNTIME_FIELDS,
                    "instances": instances, "totals": totals,
                    "jobs": jobs, "recent_attempts": self.recent_attempts(),
                    "preflight": self.check_cache,
                    "run_settings": self.run.get("settings") if self.run.get("run_id") else None,
                    "telemetry_gap": bool(controller_gap or worker_gap),
                    "version": VERSION, "code_root": str(ROOT),
                    "server_pid": os.getpid(),
                    "run_id": self.run.get("run_id"), "server_time": time.time()}

    def log_tail(self, instance_id):
        job = next((j for j in self.jobs() if j["instance_id"] == instance_id), None)
        if not job:
            return "本次没有这个实例的运行日志。"
        path = Path(job["log_file"])
        if not path.is_relative_to(self.control):
            raise ValueError("日志路径无效")
        with path.open("rb") as stream:
            stream.seek(max(0, path.stat().st_size - 24000))
            content = stream.read().decode("utf-8", errors="replace")
        return re.sub(r"(?i)(cookie:|authorization:)[^\r\n]*", r"\1 [hidden]", content)


def handler_for(manager, token, expected_origin):
    script_sources = " ".join(["'self'"] + inline_script_hashes())

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, payload, kind="application/json; charset=utf-8"):
            data = json.dumps(payload, ensure_ascii=False).encode() if kind.startswith("application/json") else payload
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self'; script-src " + script_sources +
                             "; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.headers.get("Host") != urlparse(expected_origin).netloc:
                return self.reply(403, {"error": "只允许本机面板地址"})
            url = urlparse(self.path)
            try:
                if url.path == "/api/state":
                    state = manager.state()
                    state["token"] = token
                    return self.reply(200, state)
                if url.path == "/api/runs":
                    return self.reply(200, {"runs": manager.run_list()})
                if url.path == "/api/events":
                    query = parse_qs(url.query)
                    run_id = query.get("run_id", [""])[0]
                    instance_text = query.get("instance", [""])[0]
                    instance_id = int(instance_text) if instance_text else None
                    cursor = query.get("cursor", [""])[0] or None
                    limit = int(query.get("limit", ["100"])[0])
                    return self.reply(200, manager.timeline_page(run_id, cursor=cursor,
                                                                 limit=limit, instance_id=instance_id))
                if url.path == "/api/operations":
                    run_id = parse_qs(url.query).get("run_id", [""])[0]
                    return self.reply(200, {"operations": manager.operation_list(run_id)})
                if url.path == "/api/log":
                    return self.reply(200, {"text": manager.log_tail(int(parse_qs(url.query).get("instance", [1])[0]))})
                if url.path == "/api/urls":
                    return self.reply(200, manager.url_document(int(parse_qs(url.query).get('instance', [1])[0])))
                static = {"/": "index.html", "/app.js": "app.js", "/style.css": "style.css"}
                if url.path in static:
                    path = ROOT / "src" / "control" / "web" / static[url.path]
                    types = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
                             ".css": "text/css; charset=utf-8"}
                    return self.reply(200, path.read_bytes(), types[path.suffix])
                return self.reply(404, {"error": "页面不存在"})
            except Exception as error:
                return self.reply(400, {"error": str(error)})

        def do_POST(self):
            if (self.headers.get("Host") != urlparse(expected_origin).netloc
                    or self.headers.get("Origin") != expected_origin
                    or not secrets.compare_digest(self.headers.get("X-Control-Token", ""), token)):
                return self.reply(403, {"error": "请求来源无效"})
            try:
                path = urlparse(self.path).path
                max_length = 131072 if path == "/api/urls" else 64000
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= max_length:
                    raise ValueError("请求大小无效")
                body = json.loads(self.rfile.read(length))
                actions = {"/api/settings": lambda: manager.save(body),
                           "/api/settings/validate": lambda: migrate_settings(body, defaults()),
                           "/api/check": manager.preflight, "/api/start": manager.start,
                           "/api/stop": lambda: manager.stop(body.get("operation_id"))}
                actions["/api/pause"] = lambda: manager.set_paused(body.get("instance_id"), True,
                                                                     body.get("operation_id"))
                actions["/api/resume"] = lambda: manager.set_paused(body.get("instance_id"), False,
                                                                      body.get("operation_id"))
                actions['/api/urls'] = lambda: manager.save_urls(body)
                actions['/api/urls/correct-count'] = lambda: manager.correct_url_count(body)
                if path not in actions:
                    return self.reply(404, {"error": "操作不存在"})
                return self.reply(200, actions[path]())
            except Exception as error:
                return self.reply(400, {"error": str(error)})

        def log_message(self, message, *args):
            pass
    return Handler


def main():
    parser = argparse.ArgumentParser(description="Taobao crawler local control panel")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--study-root")
    parser.add_argument("--ffmpeg")
    parser.add_argument("--ffprobe")
    parser.add_argument("--python")
    parser.add_argument("--open", action="store_true")
    parser.add_argument("--demo", action="store_true",
                        help="以内存模拟数据启动控制台（不启动采集、不写入真实数据）")
    args = parser.parse_args()
    if args.demo:
        from src.control.demo import DemoManager
        manager = DemoManager(VERSION)
        origin = f"http://127.0.0.1:{args.port}"
        try:
            server = ThreadingHTTPServer(("127.0.0.1", args.port),
                                         handler_for(manager, secrets.token_hex(32), origin))
        except OSError as error:
            print(f"面板端口 {args.port} 无法启动: {error}")
            return
        if args.open:
            webbrowser.open(origin)
        print("本地控制台（演示模式）: " + origin, flush=True)
        server.serve_forever()
        return
    config = defaults(args.study_root)
    for key in ("ffmpeg", "ffprobe", "python"):
        if getattr(args, key):
            config[key] = getattr(args, key)
    manager = Manager(config)
    origin = f"http://127.0.0.1:{args.port}"
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(manager, secrets.token_hex(32), origin))
    except OSError as error:
        print(f"面板端口 {args.port} 无法启动: {error}")
        # Open an existing server only after verifying its version and code root.
        from urllib.request import urlopen
        try:
            with urlopen(origin + "/api/state", timeout=2) as response:
                state = json.load(response)
            server_pid = state.get("server_pid", load_json(CONTROL / "panel_server.json", {}).get("pid", "未知"))
            if compatible_existing_service(state, ROOT, VERSION) and args.open:
                webbrowser.open(origin)
            elif args.open:
                notice = (f"端口已有不同版本控制台：PID {server_pid}，版本 {state.get('version', '未知')}。\n"
                          f"本次需要 {VERSION}。请先在旧面板请求停止并确认采集任务退出，再关闭旧控制台后重试。\n"
                          "未连接旧服务，也未停止任何任务。")
                if os.name == "nt":
                    ctypes.windll.user32.MessageBoxW(None, notice, "采集控制台版本不匹配", 0x30)
                try:
                    print(notice)
                except (AttributeError, OSError):
                    pass
        except Exception:
            pass
        return
    atomic_json(CONTROL / "panel_server.json", {"pid": os.getpid(), "birth": process_birth(os.getpid()), "url": origin})
    if args.open:
        webbrowser.open(origin)
    print("本地控制台: " + origin, flush=True)
    server.serve_forever()

