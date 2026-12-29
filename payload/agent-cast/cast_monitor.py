#!/usr/bin/env python3
"""Real-time telemetry, streaming parsers, and run-store helpers for agent-cast.

Standard library only (Python 3.9+). Shared by `cast.py` and `cast_web.py`,
and consumed by the Antigravity side-pane MCP App via `~/.config/agent-cast/runs/`.
"""
from __future__ import annotations

import datetime
import json
import os
import queue
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Callable, Optional

if os.name == "nt":
    import ctypes
    from ctypes import wintypes
else:
    ctypes = None  # type: ignore[assignment]
    wintypes = None  # type: ignore[assignment]

ACTIVE_STATUSES: frozenset[str] = frozenset({"starting", "running", "thinking", "tool", "writing"})
TERMINAL_STATUSES: frozenset[str] = frozenset({"completed", "warning", "failed", "cancelled", "timeout"})
MAX_STORED_RUNS = 80
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{4,120}$")


class RunCancelled(Exception):
    """Raised when the user cancels a running agent from the monitor UI or CLI."""


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def _truncate(text: str, limit: int = 800) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(0, limit - 1)].rstrip() + "…"


def _compact_json(value: Any, limit: int = 320) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return _truncate(value, limit)
    try:
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        raw = str(value)
    return _truncate(raw, limit)


def runs_dir(config_file: str) -> str:
    return os.environ.get("AGENT_CAST_RUNS_DIR") or os.path.join(os.path.dirname(config_file), "runs")


def ui_server_info_path(config_file: str) -> str:
    return os.path.join(os.path.dirname(config_file), "ui-server.json")


def ui_prefs_path(config_file: str) -> str:
    return os.path.join(os.path.dirname(config_file), "ui.json")


def remote_config_path(config_file: str) -> str:
    return os.path.join(os.path.dirname(config_file), "remote.json")


def models_cache_path(config_file: str) -> str:
    return os.path.join(os.path.dirname(config_file), "models-cache.json")


def limits_config_path(config_file: str) -> str:
    return os.path.join(os.path.dirname(config_file), "limits.json")


DEFAULT_LIMITS: dict[str, Any] = {
    "warn_tools": 40,
    "max_tools": 0,
    "warn_minutes": 20,
    "max_minutes": 0,
    "auto_stop": False,
}


def load_limits_config(config_file: str) -> dict[str, Any]:
    out = dict(DEFAULT_LIMITS)
    path = limits_config_path(config_file)
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                for key in ("warn_tools", "max_tools", "warn_minutes", "max_minutes"):
                    if key in raw and raw[key] is not None:
                        try:
                            out[key] = max(0, int(raw[key]))
                        except (TypeError, ValueError):
                            pass
                if "auto_stop" in raw:
                    out["auto_stop"] = bool(raw["auto_stop"])
        except (OSError, ValueError):
            pass
    for env_key, cfg_key in (
        ("AGENT_CAST_WARN_TOOLS", "warn_tools"),
        ("AGENT_CAST_MAX_TOOLS", "max_tools"),
        ("AGENT_CAST_WARN_MINUTES", "warn_minutes"),
        ("AGENT_CAST_MAX_MINUTES", "max_minutes"),
    ):
        val = os.environ.get(env_key, "").strip()
        if val.isdigit():
            out[cfg_key] = int(val)
    if os.environ.get("AGENT_CAST_AUTO_STOP", "").strip().lower() in ("1", "true", "on", "yes"):
        out["auto_stop"] = True
    return out


def save_limits_config(config_file: str, data: dict[str, Any]) -> dict[str, Any]:
    cur = load_limits_config(config_file)
    for key in ("warn_tools", "max_tools", "warn_minutes", "max_minutes"):
        if key in data and data[key] is not None:
            try:
                cur[key] = max(0, int(data[key]))
            except (TypeError, ValueError):
                return {"ok": False, "error": f"参数 {key} 必须是非负整数"}
    if "auto_stop" in data:
        cur["auto_stop"] = bool(data["auto_stop"])
    try:
        write_json_atomic_retry(limits_config_path(config_file), cur)
    except OSError as err:
        return {"ok": False, "error": f"保存护栏配置失败：{err}"}
    return {"ok": True, "limits": cur}


def load_models_cache(config_file: str) -> dict[str, Any]:
    path = models_cache_path(config_file)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def save_models_cache_entry(config_file: str, member: str, entry: dict[str, Any]) -> None:
    cache = load_models_cache(config_file)
    cache[member] = {**entry, "updated_at": time.time()}
    try:
        write_json_atomic_retry(models_cache_path(config_file), cache)
    except OSError:
        pass


def read_codex_default_model() -> tuple[str, str]:
    path = os.path.expanduser("~/.codex/config.toml")
    if not os.path.isfile(path):
        return "", ""
    try:
        text = open(path, encoding="utf-8", errors="replace").read(32768)
    except OSError:
        return "", ""
    m = re.search(r'^\s*model\s*=\s*["\']([^"\']+)["\']', text, re.M)
    e = re.search(r'^\s*model_reasoning_effort\s*=\s*["\']([^"\']+)["\']', text, re.M)
    return (m.group(1).strip() if m else ""), (e.group(1).strip() if e else "")


def read_codex_models_catalog() -> tuple[list[dict[str, str]], list[str]]:
    """Read official Codex model slugs, display names, and reasoning levels from ~/.codex/models_cache.json."""
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    efforts: list[str] = []
    for fname in ("models_cache.json", "models_cache.codex_work_desktop.json"):
        path = os.path.expanduser(f"~/.codex/{fname}")
        if not os.path.isfile(path):
            continue
        try:
            raw = json.load(open(path, encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        models_raw = raw.get("models") if isinstance(raw, dict) else None
        if not isinstance(models_raw, list):
            continue
        visible = [m for m in models_raw if isinstance(m, dict) and m.get("visibility") == "list"]
        pool = visible or [m for m in models_raw if isinstance(m, dict)]
        pool.sort(key=lambda x: int(x.get("priority") or 999))
        for m in pool:
            slug = str(m.get("slug") or m.get("id") or "").strip()
            if not slug or slug in seen:
                continue
            seen.add(slug)
            disp = str(m.get("display_name") or slug).strip()
            items.append({"id": slug, "label": disp if disp != slug else slug})
            for lvl in m.get("supported_reasoning_levels") or []:
                ef = str(lvl.get("effort") if isinstance(lvl, dict) else lvl or "").strip()
                if ef and ef not in efforts:
                    efforts.append(ef)
    return items, efforts


def format_model_label(raw_id: str) -> str:
    s = str(raw_id or "").strip()
    if s.startswith("[") and s.endswith("]"):
        try:
            arr = json.loads(s)
            if isinstance(arr, list) and len(arr) >= 2:
                return f"{arr[1]} ({arr[0]})"
        except ValueError:
            pass
    return s


VALID_EFFORT_VALUES: frozenset[str] = frozenset(
    {"", "default", "off", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"}
)


def update_member_model_config(
    config_file: str,
    member: str,
    *,
    scene: str = "",
    model: Optional[str] = None,
    effort: Optional[str] = None,
) -> dict[str, Any]:
    if not os.path.isfile(config_file):
        return {"ok": False, "error": f"配置文件不存在：{config_file}"}
    try:
        with open(config_file, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError) as err:
        return {"ok": False, "error": f"读取配置失败：{err}"}
    if not isinstance(cfg, dict) or member not in (cfg.get("members") or {}):
        return {"ok": False, "error": f"找不到成员 {member}"}
    if effort is not None and effort.strip() not in VALID_EFFORT_VALUES:
        return {"ok": False, "error": f"无效的思考强度：{effort}"}

    clean_scene = (scene or "").strip()
    if not clean_scene or clean_scene == "global":
        m_obj = cfg["members"][member]
        if model is not None:
            mv = model.strip()
            if not mv or mv == "default":
                m_obj.pop("model", None)
            else:
                m_obj["model"] = mv
        if effort is not None:
            ev = effort.strip()
            if not ev or ev == "default":
                m_obj.pop("effort", None)
            else:
                m_obj["effort"] = ev
    else:
        scenes = cfg.setdefault("scenes", {})
        s_entry = scenes.setdefault(clean_scene, {})
        own = s_entry.setdefault("set", {}).setdefault(member, {})
        if model is not None:
            mv = model.strip()
            if not mv or mv == "default":
                own.pop("model", None)
            else:
                own["model"] = mv
        if effort is not None:
            ev = effort.strip()
            if not ev or ev == "default":
                own.pop("effort", None)
            else:
                own["effort"] = ev
        if not own:
            s_entry["set"].pop(member, None)
        if not s_entry.get("set"):
            s_entry.pop("set", None)
        if not s_entry:
            scenes.pop(clean_scene, None)

    try:
        write_json_atomic_retry(config_file, cfg)
    except OSError as err:
        return {"ok": False, "error": f"保存配置失败：{err}"}
    return {
        "ok": True,
        "member": member,
        "scene": clean_scene or "global",
        "member_config": cfg["members"][member],
        "scenes": cfg.get("scenes") or {},
    }


def load_remote_config(config_file: str) -> dict[str, Any]:
    env_url = os.environ.get("AGENT_CAST_REMOTE_URL", "").strip().rstrip("/")
    env_tok = os.environ.get("AGENT_CAST_REMOTE_TOKEN", "").strip()
    env_host = os.environ.get("AGENT_CAST_HOST_NAME", "").strip()
    data: dict[str, Any] = {"enabled": False, "url": "", "token": "", "host_name": ""}
    path = remote_config_path(config_file)
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                data["enabled"] = bool(raw.get("enabled", bool(raw.get("url"))))
                data["url"] = str(raw.get("url") or "").strip().rstrip("/")
                data["token"] = str(raw.get("token") or "").strip()
                data["host_name"] = str(raw.get("host_name") or "").strip()
        except (OSError, ValueError):
            pass
    if env_url:
        data["url"] = env_url
        data["enabled"] = True
    if env_tok:
        data["token"] = env_tok
    if env_host:
        data["host_name"] = env_host
    if not data["host_name"]:
        try:
            data["host_name"] = socket.gethostname()
        except OSError:
            data["host_name"] = "local"
    return data


def save_remote_config(config_file: str, cfg: dict[str, Any]) -> None:
    path = remote_config_path(config_file)
    write_json_atomic_retry(path, cfg)
    if os.name == "posix":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _remote_opener(url: str) -> urllib.request.OpenerDirector:
    parsed = urllib.parse.urlparse(url)
    if parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


class RemotePusher:
    """Non-blocking background relay that pushes live run state/events to a remote cast_web server
    and polls remote cancel requests back to the local process."""

    def __init__(self, *, url: str, token: str, host_name: str, run_id: str, cancel_path: str, log_path: str) -> None:
        self.base_url = url.rstrip("/")
        self.token = token
        self.host_name = host_name or "local"
        self.run_id = run_id
        self.cancel_path = cancel_path
        self.log_path = log_path
        self._opener = _remote_opener(self.base_url)
        self._lock = threading.Lock()
        self._pending_events: list[dict[str, Any]] = []
        self._latest_meta: Optional[dict[str, Any]] = None
        self._final_answer: Optional[str] = None
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._done = threading.Event()
        self._last_log_push = 0.0
        self._last_control_poll = 0.0
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _post(self, path: str, payload: dict[str, Any], timeout: float = 4.0) -> Optional[dict[str, Any]]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.base_url + path, data=body, method="POST", headers=headers)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {"ok": True}
        except Exception:
            return None

    def _get(self, path: str, timeout: float = 3.0) -> Optional[dict[str, Any]]:
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.base_url + path, method="GET", headers=headers)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else None
        except Exception:
            return None

    def _apply_remote_cancel(self, resp: Optional[dict[str, Any]]) -> None:
        if not resp or not resp.get("cancel_requested"):
            return
        if not os.path.exists(self.cancel_path):
            try:
                write_json_atomic_retry(self.cancel_path, {"requested_at": time.time(), "by": "remote-web"})
            except OSError:
                pass

    def enqueue(self, meta: dict[str, Any], event: Optional[dict[str, Any]] = None) -> None:
        with self._lock:
            self._latest_meta = dict(meta)
            if event is not None:
                self._pending_events.append(dict(event))
        self._wake.set()

    def flush_and_close(self, meta: dict[str, Any], answer: str = "", wait_sec: float = 4.0) -> None:
        with self._lock:
            self._latest_meta = dict(meta)
            if answer:
                self._final_answer = answer
        self._stop.set()
        self._wake.set()
        self._done.wait(timeout=wait_sec)

    def _push_log_tail(self) -> None:
        if not self.log_path or not os.path.isfile(self.log_path):
            return
        try:
            size = os.path.getsize(self.log_path)
            with open(self.log_path, "rb") as f:
                if size > 65536:
                    f.seek(size - 65536)
                raw = f.read()
            text = strip_ansi(raw.decode("utf-8", errors="replace"))
            self._post(
                "/api/push/log",
                {"run_id": self.run_id, "text": text, "size": size, "truncated": size > 65536},
                timeout=3.0,
            )
        except OSError:
            pass

    def _drain_once(self, *, final: bool = False) -> None:
        with self._lock:
            meta = self._latest_meta
            self._latest_meta = None
            events = self._pending_events
            self._pending_events = []
            answer = self._final_answer
            self._final_answer = None

        if meta is not None:
            m_copy = dict(meta)
            m_copy["remote"] = True
            m_copy["host_name"] = self.host_name
            m_copy["last_push_at"] = time.time()
            resp = self._post("/api/push/meta", {"run_id": self.run_id, "meta": m_copy}, timeout=4.0)
            self._apply_remote_cancel(resp)
            if resp is None and not final:
                with self._lock:
                    if self._latest_meta is None:
                        self._latest_meta = meta

        if events:
            resp = self._post("/api/push/events", {"run_id": self.run_id, "events": events[:200]}, timeout=4.0)
            self._apply_remote_cancel(resp)
            if resp is None and not final:
                with self._lock:
                    self._pending_events = (events + self._pending_events)[-500:]

        if answer:
            self._post("/api/push/answer", {"run_id": self.run_id, "answer": answer[:200_000]}, timeout=5.0)

        now = time.time()
        if final or (now - self._last_log_push) >= 5.0:
            self._last_log_push = now
            self._push_log_tail()

        if not final and (now - self._last_control_poll) >= 1.5:
            self._last_control_poll = now
            ctrl = self._get(f"/api/push/control/{urllib.parse.quote(self.run_id)}", timeout=2.5)
            self._apply_remote_cancel(ctrl)

    def _loop(self) -> None:
        try:
            while not self._stop.is_set():
                self._wake.wait(timeout=0.5)
                self._wake.clear()
                self._drain_once(final=False)
            self._drain_once(final=True)
        finally:
            self._done.set()


def load_ui_prefs(config_file: str) -> dict[str, Any]:
    path = ui_prefs_path(config_file)
    default: dict[str, Any] = {"auto_open": False, "port": 18429}
    if not os.path.isfile(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            return {
                "auto_open": bool(raw.get("auto_open", False)),
                "port": int(raw.get("port", 18429)) if str(raw.get("port", "")).isdigit() else 18429,
            }
    except (OSError, ValueError):
        pass
    return default


def save_ui_prefs(config_file: str, prefs: dict[str, Any]) -> None:
    write_json_atomic_retry(ui_prefs_path(config_file), prefs)


def write_json_atomic_retry(path: str, data: Any) -> None:
    """Atomically write JSON with brief retry on Windows concurrent-reader PermissionError."""
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
        last_err: Optional[OSError] = None
        for attempt in range(6):
            try:
                os.replace(tmp, path)
                tmp = ""
                return
            except OSError as err:
                last_err = err
                time.sleep(0.015 * (attempt + 1))
        # Fallback for virtualized filesystems where atomic rename fails (e.g. WinError 650)
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
            return
        except OSError:
            if last_err is not None:
                raise last_err
            raise
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def is_pid_alive(pid: Optional[int]) -> bool:
    if not pid or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt" and ctypes is not None:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            err = ctypes.windll.kernel32.GetLastError()
            return err == 5  # ERROR_ACCESS_DENIED => process exists
        try:
            code = wintypes.DWORD()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return False
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def kill_pid_tree(pid: Optional[int]) -> None:
    if not pid or pid <= 0:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8,
            )
        except OSError:
            pass
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.kill(pid, sig)
        except OSError:
            return
        time.sleep(0.4)
        if not is_pid_alive(pid):
            return


def make_run_id(member: str) -> str:
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    safe_member = re.sub(r"[^a-zA-Z0-9._-]", "_", member)[:24] or "agent"
    return f"{stamp}-{safe_member}-{uuid.uuid4().hex[:6]}"


def format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def prune_old_runs(runs_root: str, keep: int = MAX_STORED_RUNS) -> None:
    if not os.path.isdir(runs_root):
        return
    entries: list[tuple[float, str, bool]] = []
    try:
        names = os.listdir(runs_root)
    except OSError:
        return
    for name in names:
        rdir = os.path.join(runs_root, name)
        mpath = os.path.join(rdir, "meta.json")
        if not os.path.isdir(rdir) or not os.path.isfile(mpath):
            continue
        try:
            with open(mpath, encoding="utf-8") as f:
                meta = json.load(f)
            active = meta.get("status") in ACTIVE_STATUSES and is_pid_alive(meta.get("pid"))
            ts = float(meta.get("started_at") or os.path.getmtime(mpath))
            entries.append((ts, rdir, active))
        except (OSError, ValueError):
            continue
    finished = [item for item in entries if not item[2]]
    if len(finished) <= keep:
        return
    finished.sort(key=lambda x: x[0], reverse=True)
    for _, old_dir, _ in finished[keep:]:
        shutil.rmtree(old_dir, ignore_errors=True)


class RunTracker:
    """Thread-safe real-time event recorder for a single agent-cast invocation."""

    def __init__(
        self,
        *,
        runs_root: str,
        member: str,
        short: str,
        label: str,
        kind: str,
        scene: str,
        scene_name: str,
        write: bool,
        folder: str,
        model: str,
        effort: str,
        resume: str,
        round_num: int,
        max_rounds: Optional[int],
        timeout_minutes: float,
        task_preview: str,
        log_path: str,
        live_stderr_fn: Optional[Callable[[str], None]] = None,
        remote_cfg: Optional[dict[str, Any]] = None,
        caller: str = "",
        caller_label: str = "",
        config_file: str = "",
    ) -> None:
        self._lock = threading.Lock()
        self.runs_root = runs_root
        self.config_file = config_file
        self._warned_tools = False
        self._warned_minutes = False
        self._tripped_reason = ""
        self.run_id = make_run_id(member)
        self.run_dir = os.path.join(runs_root, self.run_id)
        self.meta_path = os.path.join(self.run_dir, "meta.json")
        self.events_path = os.path.join(self.run_dir, "events.jsonl")
        self.cancel_path = os.path.join(self.run_dir, "cancel.req")
        self.answer_path = os.path.join(self.run_dir, "answer.md")
        self._live_stderr_fn = live_stderr_fn
        self._remote_pusher: Optional[RemotePusher] = None
        self.remote_url = ""
        host_name = ""
        if remote_cfg and remote_cfg.get("enabled") and remote_cfg.get("url"):
            host_name = str(remote_cfg.get("host_name") or "")
            self.remote_url = str(remote_cfg["url"]).rstrip("/")
            self._remote_pusher = RemotePusher(
                url=self.remote_url,
                token=str(remote_cfg.get("token") or ""),
                host_name=host_name,
                run_id=self.run_id,
                cancel_path=self.cancel_path,
                log_path=log_path,
            )
        else:
            try:
                host_name = socket.gethostname()
            except OSError:
                host_name = "local"
        self._live_stderr_enabled = os.environ.get("AGENT_CAST_LIVE_STDERR", "1").strip().lower() not in (
            "0",
            "false",
            "no",
            "off",
        )
        self._last_stderr_phase_ts = 0.0
        self._last_stderr_line = ""
        self._seq = 0
        self._chunk_kind: Optional[str] = None
        self._chunk_buf: list[str] = []
        self._chunk_started_at = 0.0
        self._last_meta_flush = 0.0
        self._stderr_buf: list[str] = []
        self._stderr_last_ts = 0.0
        self._finished = False

        now = time.time()
        self.started_at = now
        self.meta: dict[str, Any] = {
            "run_id": self.run_id,
            "pid": os.getpid(),
            "child_pid": None,
            "host_name": host_name,
            "remote": False,
            "caller": caller or "cli",
            "caller_label": caller_label or caller or "主助手",
            "folder_name": os.path.basename(folder.rstrip("\\/")) or folder,
            "member": member,
            "short": short or member,
            "label": label or member,
            "kind": kind,
            "scene": scene,
            "scene_name": scene_name,
            "write": bool(write),
            "folder": folder,
            "model": model or "",
            "effort": effort or "",
            "resume": resume or "",
            "session": resume or "",
            "round": round_num,
            "max_rounds": max_rounds,
            "timeout_minutes": timeout_minutes,
            "task_preview": _truncate(task_preview, 1200),
            "status": "starting",
            "phase": f"正在启动 {short or member}…",
            "started_at": now,
            "updated_at": now,
            "last_activity_at": now,
            "finished_at": None,
            "event_count": 0,
            "tool_count": 0,
            "thought_chars": 0,
            "output_chars": 0,
            "active_tool": None,
            "stage": "starting",
            "usage": {
                "input_tokens": 0,
                "cached_input_tokens": 0,
                "output_tokens": 0,
                "thinking_tokens": 0,
                "total_tokens": 0,
                "cost_usd": None,
            },
            "changed_files": [],
            "plan": [],
            "log_path": log_path,
            "answer_preview": "",
            "error": "",
            "problems": [],
            "limit_warning": "",
            "limit_tripped": "",
            "exit_code": None,
        }
        os.makedirs(self.run_dir, exist_ok=True)
        self._flush_meta_locked(force=True)
        prune_old_runs(self.runs_root)
        self.emit(
            "status",
            title=f"启动 {short or member}",
            detail=(
                f"场景：{scene_name}｜{'可改目录' if write else '只看不改'}｜"
                f"模型：{model or '默认'}｜深度：{effort or '默认'}"
            ),
            meta={"status": "starting"},
            status="starting",
            phase=f"已启动 {short or member}，等待响应…",
        )

    def _say_live(self, text: str, *, force: bool = False) -> None:
        if not self._live_stderr_enabled or not self._live_stderr_fn:
            return
        now = time.time()
        clean = " ".join(text.split())
        if not clean:
            return
        if not force and clean == self._last_stderr_line and (now - self._last_stderr_phase_ts) < 10.0:
            return
        self._last_stderr_line = clean
        self._last_stderr_phase_ts = now
        stamp = format_elapsed(now - self.started_at)
        try:
            self._live_stderr_fn(f"[{stamp}] {clean}")
        except Exception:
            pass

    def _append_event_locked(
        self,
        event_type: str,
        title: str = "",
        detail: str = "",
        meta: Optional[dict[str, Any]] = None,
        *,
        activity: bool = True,
    ) -> dict[str, Any]:
        now = time.time()
        self._seq += 1
        ev: dict[str, Any] = {
            "seq": self._seq,
            "ts": round(now, 3),
            "type": event_type,
            "title": title,
            "detail": detail,
        }
        if meta:
            ev["meta"] = meta
        try:
            with open(self.events_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
                f.flush()
        except OSError:
            pass
        self.meta["event_count"] = self._seq
        self.meta["updated_at"] = now
        if activity:
            self.meta["last_activity_at"] = now
        if self._remote_pusher is not None:
            self._remote_pusher.enqueue(self.meta, ev)
        return ev

    def _flush_meta_locked(self, *, force: bool = False) -> None:
        now = time.time()
        if not force and (now - self._last_meta_flush) < 0.25:
            return
        self._last_meta_flush = now
        try:
            write_json_atomic_retry(self.meta_path, self.meta)
        except OSError:
            pass

    def _flush_chunks_locked(self) -> None:
        if not self._chunk_kind or not self._chunk_buf:
            self._chunk_kind = None
            self._chunk_buf = []
            return
        kind = self._chunk_kind
        text = "".join(self._chunk_buf)
        self._chunk_kind = None
        self._chunk_buf = []
        if not text.strip():
            return
        if kind == "thought":
            self.meta["thought_chars"] = int(self.meta.get("thought_chars", 0)) + len(text)
            self._append_event_locked("thought", title="思考", detail=_truncate(text, 2000))
        else:
            self.meta["output_chars"] = int(self.meta.get("output_chars", 0)) + len(text)
            self._append_event_locked("message", title="输出", detail=_truncate(text, 3000))
        self._flush_meta_locked(force=True)

    def _flush_stderr_locked(self) -> None:
        if not self._stderr_buf:
            return
        text = "\n".join(self._stderr_buf)
        self._stderr_buf = []
        if text.strip():
            self._append_event_locked("stderr", title="CLI 输出", detail=_truncate(text, 1500))
            self._flush_meta_locked()

    def flush(self) -> None:
        with self._lock:
            self._flush_chunks_locked()
            self._flush_stderr_locked()
            self._flush_meta_locked(force=True)

    def cancel_requested(self) -> bool:
        return os.path.exists(self.cancel_path)

    def trip_reason(self) -> str:
        return self._tripped_reason

    def check_limits(self) -> None:
        if not self.config_file or self._finished or self._tripped_reason:
            return
        limits = load_limits_config(self.config_file)
        now = time.time()
        elapsed_min = (now - self.started_at) / 60.0
        with self._lock:
            tools = int(self.meta.get("tool_count") or 0)
        warn_t = int(limits.get("warn_tools") or 0)
        max_t = int(limits.get("max_tools") or 0)
        warn_m = int(limits.get("warn_minutes") or 0)
        max_m = int(limits.get("max_minutes") or 0)
        auto_stop = bool(limits.get("auto_stop"))

        if warn_t > 0 and tools >= warn_t and not self._warned_tools:
            self._warned_tools = True
            msg = f"工具调用已达 {tools} 次（超过告警阈值 {warn_t} 次），请注意上下文膨胀与额度消耗"
            with self._lock:
                self.meta["limit_warning"] = msg
            self.emit("status", title="⚠ 护栏告警：工具调用偏多", detail=msg, stderr_line=f"⚠ {msg}")

        if warn_m > 0 and elapsed_min >= warn_m and not self._warned_minutes:
            self._warned_minutes = True
            msg = f"任务已连续运行 {int(elapsed_min)} 分钟（超过告警阈值 {warn_m} 分钟），请注意是否跑偏或消耗过多额度"
            with self._lock:
                self.meta["limit_warning"] = msg
            self.emit("status", title="⚠ 护栏告警：运行耗时偏长", detail=msg, stderr_line=f"⚠ {msg}")

        if auto_stop:
            reason = ""
            if max_t > 0 and tools >= max_t:
                reason = f"自动熔断：工具调用次数达到上限（{tools}/{max_t} 次），已自动中止以防烧爆额度"
            elif max_m > 0 and elapsed_min >= max_m:
                reason = f"自动熔断：运行耗时达到上限（{int(elapsed_min)}/{max_m} 分钟），已自动中止以防烧爆额度"
            if reason:
                self._tripped_reason = reason
                with self._lock:
                    self.meta["limit_tripped"] = reason
                self.emit("error", title="🛑 触发自动熔断", detail=reason, stderr_line=f"🛑 {reason}")
                try:
                    write_json_atomic_retry(self.cancel_path, {"requested_at": now, "by": "circuit-breaker", "reason": reason})
                except OSError:
                    pass

    def set_child_pid(self, pid: Optional[int]) -> None:
        with self._lock:
            self.meta["child_pid"] = pid
            self.meta["updated_at"] = time.time()
            self._flush_meta_locked(force=True)

    def set_session(self, session_id: str) -> None:
        if not session_id:
            return
        with self._lock:
            if self.meta.get("session") != session_id:
                self.meta["session"] = session_id
                self._flush_meta_locked(force=True)

    def set_model_info(self, model: str = "", effort: str = "") -> None:
        changed = False
        with self._lock:
            if model and self.meta.get("model") != model:
                self.meta["model"] = model
                changed = True
            if effort and self.meta.get("effort") != effort:
                self.meta["effort"] = effort
                changed = True
            if changed:
                self.meta["updated_at"] = time.time()
                self._flush_meta_locked(force=True)
                if self._remote_pusher is not None:
                    self._remote_pusher.enqueue(self.meta)

    def emit(
        self,
        event_type: str,
        title: str = "",
        detail: str = "",
        meta: Optional[dict[str, Any]] = None,
        *,
        status: Optional[str] = None,
        phase: Optional[str] = None,
        activity: bool = True,
        stderr_line: Optional[str] = None,
    ) -> None:
        with self._lock:
            if event_type not in ("heartbeat",):
                self._flush_chunks_locked()
                self._flush_stderr_locked()
            if status:
                self.meta["status"] = status
            if phase:
                self.meta["phase"] = _truncate(phase, 160)
            self._append_event_locked(event_type, title=title, detail=detail, meta=meta, activity=activity)
            self._flush_meta_locked(force=True)
        if stderr_line:
            self._say_live(stderr_line)

    def push_chunk(self, kind: str, text: str) -> None:
        if not text:
            return
        now = time.time()
        announce: Optional[str] = None
        with self._lock:
            self._flush_stderr_locked()
            if self._chunk_kind and self._chunk_kind != kind:
                self._flush_chunks_locked()
            was_empty = not self._chunk_buf
            if was_empty:
                self._chunk_kind = kind
                self._chunk_started_at = now
            self._chunk_buf.append(text)
            self.meta["updated_at"] = now
            self.meta["last_activity_at"] = now
            prev_status = self.meta.get("status")
            if kind == "thought":
                self.meta["status"] = "thinking"
                self.meta["stage"] = "thinking"
                self.meta["phase"] = "深度思考中…"
                if prev_status != "thinking":
                    announce = f"{self.meta['short']} 正在思考…"
            else:
                self.meta["status"] = "writing"
                self.meta["stage"] = "writing"
                self.meta["phase"] = "正在生成回复…"
                if prev_status != "writing":
                    announce = f"{self.meta['short']} 正在输出回复…"
            joined_len = sum(len(part) for part in self._chunk_buf)
            has_break = "\n" in text
            if joined_len >= 280 or (has_break and joined_len >= 70) or (now - self._chunk_started_at) >= 0.45:
                self._flush_chunks_locked()
            else:
                self._flush_meta_locked()
        if announce:
            self._say_live(announce)

    def emit_thought(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        with self._lock:
            self._flush_chunks_locked()
            self._flush_stderr_locked()
            self.meta["status"] = "thinking"
            self.meta["phase"] = "思考：" + _truncate(" ".join(cleaned.split()), 90)
            self.meta["thought_chars"] = int(self.meta.get("thought_chars", 0)) + len(cleaned)
            self._append_event_locked("thought", title="思考", detail=_truncate(cleaned, 2500))
            self._flush_meta_locked(force=True)
        self._say_live(f"思考：{_truncate(' '.join(cleaned.split()), 90)}")

    def emit_message(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        with self._lock:
            self._flush_chunks_locked()
            self._flush_stderr_locked()
            self.meta["status"] = "writing"
            self.meta["phase"] = "输出：" + _truncate(" ".join(cleaned.split()), 90)
            self.meta["output_chars"] = int(self.meta.get("output_chars", 0)) + len(cleaned)
            self._append_event_locked("message", title="回复片段", detail=_truncate(cleaned, 3000))
            self._flush_meta_locked(force=True)

    def emit_tool_start(
        self,
        tool_id: str,
        kind: str,
        name: str,
        input_summary: str = "",
    ) -> None:
        label = name or kind or "工具"
        short_in = _truncate(" ".join(input_summary.split()), 140) if input_summary else ""
        phase = f"工具 {label}" + (f"：{short_in}" if short_in else "")
        with self._lock:
            self._flush_chunks_locked()
            self._flush_stderr_locked()
            self.meta["status"] = "tool"
            self.meta["stage"] = "tool"
            self.meta["phase"] = _truncate(phase, 160)
            self.meta["tool_count"] = int(self.meta.get("tool_count", 0)) + 1
            self.meta["active_tool"] = {
                "tool_id": tool_id,
                "name": label,
                "kind": kind or "tool",
                "summary": short_in,
                "started_at": time.time(),
            }
            self._append_event_locked(
                "tool_start",
                title=label,
                detail=_truncate(input_summary, 1200),
                meta={"tool_id": tool_id, "kind": kind or "tool", "name": label},
            )
            self._flush_meta_locked(force=True)
        self._say_live(phase, force=True)
        self.check_limits()

    def emit_tool_update(self, tool_id: str, status: str = "", title: str = "", detail: str = "") -> None:
        with self._lock:
            self._flush_chunks_locked()
            self.meta["status"] = "tool"
            if title or status:
                self.meta["phase"] = _truncate(f"工具 {title or tool_id}（{status or '进行中'}）", 160)
            self._append_event_locked(
                "tool_update",
                title=title or "工具更新",
                detail=_truncate(detail, 1000),
                meta={"tool_id": tool_id, "status": status},
            )
            self._flush_meta_locked()

    def emit_tool_end(
        self,
        tool_id: str,
        kind: str = "",
        name: str = "",
        *,
        ok: bool = True,
        exit_code: Optional[int] = None,
        output_summary: str = "",
    ) -> None:
        label = name or kind or "工具"
        badge = f"完成（退出码 {exit_code}）" if exit_code is not None else ("完成" if ok else "失败")
        with self._lock:
            self._flush_chunks_locked()
            self._flush_stderr_locked()
            self.meta["status"] = "running"
            self.meta["active_tool"] = None
            self.meta["phase"] = _truncate(f"{label} {badge}", 160)
            self._append_event_locked(
                "tool_end",
                title=f"{label} · {badge}",
                detail=_truncate(output_summary, 1400),
                meta={
                    "tool_id": tool_id,
                    "kind": kind or "tool",
                    "name": label,
                    "ok": ok,
                    "exit_code": exit_code,
                },
            )
            self._flush_meta_locked(force=True)

    def emit_permission(self, kind: str, title: str) -> None:
        self.emit(
            "permission",
            title=f"自动放行：{kind or '操作'}",
            detail=_truncate(title, 300),
            meta={"kind": kind, "title": title},
            stderr_line=f"放行：{kind} {title}".strip(),
        )

    def emit_plan(self, entries: list[dict[str, Any]]) -> None:
        cleaned = []
        for item in entries[:30]:
            if isinstance(item, dict):
                cleaned.append(
                    {
                        "content": str(item.get("content") or item.get("text") or item.get("title") or "").strip(),
                        "status": str(item.get("status") or ("completed" if item.get("completed") else "pending")),
                        "priority": str(item.get("priority") or ""),
                    }
                )
        if not cleaned:
            return
        with self._lock:
            self._flush_chunks_locked()
            self.meta["plan"] = cleaned
            done = sum(1 for item in cleaned if item["status"] in ("completed", "done"))
            self.meta["phase"] = f"计划进度：{done}/{len(cleaned)}"
            self._append_event_locked(
                "plan",
                title=f"更新计划（{done}/{len(cleaned)}）",
                detail="\n".join(f"- [{item['status']}] {item['content']}" for item in cleaned[:12]),
                meta={"entries": cleaned},
            )
            self._flush_meta_locked(force=True)

    def emit_files(self, files: list[str]) -> None:
        norm = sorted(set(files))
        with self._lock:
            prev = self.meta.get("changed_files") or []
            if norm == prev:
                return
            added = [f for f in norm if f not in prev]
            self.meta["changed_files"] = norm
            summary = "、".join((added or norm)[:8])
            if len(norm) > 8:
                summary += f" 等共 {len(norm)} 个文件"
            self._append_event_locked(
                "files",
                title=f"目录文件变更（共 {len(norm)} 个）",
                detail=summary,
                meta={"files": norm[:100], "added": added[:50], "total": len(norm)},
            )
            self._flush_meta_locked(force=True)
        self._say_live(f"目录文件变更（{len(norm)} 个）：{summary}")

    def emit_usage(
        self,
        *,
        input_tokens: int = 0,
        cached_input_tokens: int = 0,
        output_tokens: int = 0,
        thinking_tokens: int = 0,
        total_tokens: int = 0,
        cost_usd: Optional[float] = None,
        accumulate: bool = False,
    ) -> None:
        with self._lock:
            usage = self.meta.get("usage") or {}
            def _merge(key: str, val: int) -> None:
                if not val:
                    return
                prev = int(usage.get(key) or 0)
                usage[key] = (prev + int(val)) if accumulate else max(prev, int(val))
            _merge("input_tokens", input_tokens)
            _merge("cached_input_tokens", cached_input_tokens)
            _merge("output_tokens", output_tokens)
            _merge("thinking_tokens", thinking_tokens)
            computed_total = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
            if total_tokens:
                _merge("total_tokens", total_tokens)
            else:
                usage["total_tokens"] = max(int(usage.get("total_tokens") or 0), computed_total)
            if cost_usd is not None:
                usage["cost_usd"] = float(cost_usd)
            self.meta["usage"] = usage
            parts = []
            if usage.get("total_tokens"):
                parts.append(f"总计 {usage['total_tokens']:,}")
            if usage.get("input_tokens"):
                parts.append(f"输入 {usage['input_tokens']:,}")
            if usage.get("cached_input_tokens"):
                parts.append(f"缓存 {usage['cached_input_tokens']:,}")
            if usage.get("thinking_tokens"):
                parts.append(f"思考 {usage['thinking_tokens']:,}")
            if usage.get("output_tokens"):
                parts.append(f"输出 {usage['output_tokens']:,}")
            if usage.get("cost_usd") is not None:
                parts.append(f"${usage['cost_usd']:.4f}")
            self._append_event_locked("usage", title="用量统计", detail=" ｜ ".join(parts), meta=dict(usage))
            self._flush_meta_locked(force=True)

    def emit_stderr(self, line: str) -> None:
        cleaned = strip_ansi(line).strip()
        if not cleaned:
            return
        now = time.time()
        with self._lock:
            self._stderr_buf.append(cleaned)
            self.meta["updated_at"] = now
            self.meta["last_activity_at"] = now
            if len(self._stderr_buf) >= 6 or (now - self._stderr_last_ts) >= 1.0:
                self._stderr_last_ts = now
                self._flush_stderr_locked()
            else:
                self._flush_meta_locked()

    def heartbeat(self) -> tuple[float, float, str]:
        """Update liveness timestamp without masking real idle duration."""
        now = time.time()
        with self._lock:
            self._flush_chunks_locked()
            self._flush_stderr_locked()
            self.meta["updated_at"] = now
            elapsed = now - self.started_at
            idle = now - float(self.meta.get("last_activity_at") or self.started_at)
            phase = str(self.meta.get("phase") or "运行中")
            self._append_event_locked(
                "heartbeat",
                title="心跳",
                detail=f"已运行 {format_elapsed(elapsed)}｜最近活动 {int(idle)} 秒前｜{phase}",
                meta={"elapsed_sec": int(elapsed), "idle_sec": int(idle)},
                activity=False,
            )
            self._flush_meta_locked(force=True)
            return elapsed, idle, phase

    def finish(
        self,
        status: str,
        *,
        answer: str = "",
        session: str = "",
        error: str = "",
        problems: Optional[list[str]] = None,
        changed_files: Optional[list[str]] = None,
        exit_code: int = 0,
    ) -> None:
        with self._lock:
            if self._finished:
                return
            self._finished = True
            self._flush_chunks_locked()
            self._flush_stderr_locked()
            now = time.time()
            self.meta["status"] = status
            self.meta["stage"] = "done"
            self.meta["active_tool"] = None
            self.meta["finished_at"] = now
            self.meta["updated_at"] = now
            self.meta["child_pid"] = None
            self.meta["exit_code"] = exit_code
            if session:
                self.meta["session"] = session
            if error:
                self.meta["error"] = _truncate(error, 1500)
            if problems is not None:
                self.meta["problems"] = list(problems)
            if changed_files is not None:
                self.meta["changed_files"] = sorted(set(changed_files))
            if answer:
                self.meta["answer_preview"] = _truncate(answer, 8000)
                try:
                    with open(self.answer_path, "w", encoding="utf-8") as f:
                        f.write(answer)
                except OSError:
                    pass
            dur = format_elapsed(now - self.started_at)
            labels = {
                "completed": f"已完成（耗时 {dur}）",
                "warning": f"已完成但触发护栏（耗时 {dur}）",
                "failed": f"运行失败（耗时 {dur}）",
                "cancelled": f"已手动中止（耗时 {dur}）",
                "timeout": f"运行超时已停下（耗时 {dur}）",
            }
            self.meta["phase"] = labels.get(status, f"已结束：{status}")
            if error:
                self._append_event_locked("error", title=self.meta["phase"], detail=_truncate(error, 1500))
            self._append_event_locked(
                "done",
                title=self.meta["phase"],
                detail=_truncate(error or ("; ".join(problems or [])), 1000),
                meta={
                    "status": status,
                    "duration_sec": round(now - self.started_at, 2),
                    "session": self.meta.get("session") or "",
                    "problems": self.meta.get("problems") or [],
                    "exit_code": exit_code,
                },
            )
            self._flush_meta_locked(force=True)
            final_meta = dict(self.meta)
            pusher = self._remote_pusher
        if pusher is not None:
            pusher.flush_and_close(final_meta, answer=answer)


# ---------- streaming CLI parsers ----------

class CodexStreamParser:
    """Parses `codex exec --json` JSONL events into RunTracker events."""

    def __init__(self, tracker: Optional[RunTracker]) -> None:
        self.tracker = tracker
        self.saw_json = False
        self.session_id = ""
        self.last_message = ""
        self.error_text = ""
        self.turn_failed = False
        self.turn_completed = False

    def feed_line(self, line: str) -> None:
        stripped = line.strip()
        if not stripped or not stripped.startswith("{"):
            return
        try:
            obj = json.loads(stripped)
        except ValueError:
            return
        if not isinstance(obj, dict):
            return
        ev_type = str(obj.get("type") or "")
        if not ev_type:
            return
        self.saw_json = True
        if ev_type == "thread.started":
            tid = str(obj.get("thread_id") or obj.get("session_id") or "")
            if tid:
                self.session_id = tid
                if self.tracker:
                    self.tracker.set_session(tid)
                    self.tracker.emit("status", title="会话已建立", detail=f"Thread: {tid}", status="running", phase="会话已建立，等待思考…")
            return
        if ev_type == "turn.started":
            if self.tracker:
                self.tracker.emit("status", title="开始新一轮推理", status="thinking", phase="Codex 思考中…")
            return
        if ev_type == "turn.completed":
            self.turn_completed = True
            usage = obj.get("usage") or {}
            if isinstance(usage, dict) and self.tracker:
                self.tracker.emit_usage(
                    input_tokens=int(usage.get("input_tokens") or 0),
                    cached_input_tokens=int(usage.get("cached_input_tokens") or 0),
                    output_tokens=int(usage.get("output_tokens") or 0),
                    thinking_tokens=int(usage.get("reasoning_tokens") or usage.get("thinking_tokens") or 0),
                    accumulate=True,
                )
            return
        if ev_type in ("turn.failed", "error"):
            if ev_type == "turn.failed":
                self.turn_failed = True
            err = obj.get("error")
            msg = str(err.get("message") if isinstance(err, dict) else (obj.get("message") or err or ""))
            if msg:
                self.error_text = msg
                if self.tracker:
                    self.tracker.emit("error", title="Codex 报错", detail=msg)
            return
        if ev_type in ("item.started", "item.updated", "item.completed"):
            item = obj.get("item") or {}
            if not isinstance(item, dict):
                return
            itype = str(item.get("type") or "")
            item_id = str(item.get("id") or "")
            if itype == "reasoning":
                text = str(item.get("text") or "")
                if text and self.tracker and ev_type == "item.completed":
                    self.tracker.emit_thought(text)
                elif self.tracker and ev_type == "item.started":
                    self.tracker.emit("status", title="推理中", status="thinking", phase="Codex 推理中…")
            elif itype == "command_execution":
                cmd = str(item.get("command") or "")
                if ev_type == "item.started" and self.tracker:
                    self.tracker.emit_tool_start(item_id, "shell", "Shell 命令", cmd)
                elif ev_type == "item.completed" and self.tracker:
                    code = item.get("exit_code")
                    out = str(item.get("aggregated_output") or "")
                    ok = (code == 0) if isinstance(code, int) else (item.get("status") != "failed")
                    self.tracker.emit_tool_end(
                        item_id,
                        "shell",
                        "Shell 命令",
                        ok=ok,
                        exit_code=code if isinstance(code, int) else None,
                        output_summary=(f"$ {cmd}\n{out}" if out else f"$ {cmd}"),
                    )
            elif itype == "file_change":
                changes = item.get("changes") or []
                paths = [f"{c.get('kind', 'edit')}: {c.get('path', '')}" for c in changes if isinstance(c, dict)]
                if ev_type == "item.completed" and self.tracker:
                    self.tracker.emit_tool_end(
                        item_id,
                        "edit",
                        "修改文件",
                        ok=item.get("status") != "failed",
                        output_summary="\n".join(paths) or _compact_json(changes),
                    )
            elif itype == "mcp_tool_call":
                server = str(item.get("server") or "")
                tool = str(item.get("tool") or "")
                name = f"{server}/{tool}".strip("/") or "MCP 工具"
                if ev_type == "item.started" and self.tracker:
                    self.tracker.emit_tool_start(item_id, "mcp", name, _compact_json(item.get("arguments")))
                elif ev_type == "item.completed" and self.tracker:
                    err = item.get("error")
                    ok = not err and item.get("status") != "failed"
                    self.tracker.emit_tool_end(
                        item_id,
                        "mcp",
                        name,
                        ok=ok,
                        output_summary=_compact_json(err or item.get("result"), 1000),
                    )
            elif itype == "web_search":
                query = str(item.get("query") or "")
                if ev_type == "item.started" and self.tracker:
                    self.tracker.emit_tool_start(item_id, "search", "网页搜索", query)
                elif ev_type == "item.completed" and self.tracker:
                    self.tracker.emit_tool_end(item_id, "search", "网页搜索", ok=True, output_summary=query)
            elif itype == "todo_list":
                items = item.get("items") or []
                if isinstance(items, list) and self.tracker:
                    self.tracker.emit_plan(
                        [
                            {"content": str(it.get("text") or ""), "status": "completed" if it.get("completed") else "pending"}
                            for it in items
                            if isinstance(it, dict)
                        ]
                    )
            elif itype == "agent_message":
                text = str(item.get("text") or "")
                if text:
                    self.last_message = text
                    if ev_type == "item.completed" and self.tracker:
                        self.tracker.emit_message(text)


class ClaudeStreamParser:
    """Parses `claude -p --output-format stream-json --verbose` NDJSON events."""

    def __init__(self, tracker: Optional[RunTracker]) -> None:
        self.tracker = tracker
        self.saw_json = False
        self.session_id = ""
        self.result_data: dict[str, Any] = {}
        self.last_text = ""
        self._tool_names: dict[str, str] = {}

    def feed_line(self, line: str) -> None:
        stripped = line.strip()
        if not stripped or not stripped.startswith("{"):
            return
        try:
            obj = json.loads(stripped)
        except ValueError:
            return
        if not isinstance(obj, dict):
            return
        ev_type = str(obj.get("type") or "")
        if not ev_type:
            if "result" in obj or "session_id" in obj:
                self.result_data = obj
                self.saw_json = True
            return
        self.saw_json = True
        sid = str(obj.get("session_id") or "")
        if sid:
            self.session_id = sid
            if self.tracker:
                self.tracker.set_session(sid)

        if ev_type == "system":
            model = str(obj.get("model") or "")
            if model and self.tracker:
                self.tracker.set_model_info(model)
            if self.tracker:
                self.tracker.emit("status", title="Claude Code 已就绪", detail=f"模型：{model or '默认'}", status="running", phase="已连接，等待思考…")
            return

        if ev_type == "stream_event":
            inner = obj.get("event") or {}
            delta = inner.get("delta") or {}
            dtype = str(delta.get("type") or "")
            if dtype == "thinking_delta" and self.tracker:
                self.tracker.push_chunk("thought", str(delta.get("thinking") or ""))
            elif dtype == "text_delta" and self.tracker:
                self.tracker.push_chunk("message", str(delta.get("text") or ""))
            return

        if ev_type == "assistant":
            msg = obj.get("message") or {}
            if isinstance(msg, dict):
                m_name = str(msg.get("model") or "")
                if m_name and self.tracker:
                    self.tracker.set_model_info(m_name)
                m_usage = msg.get("usage")
                if isinstance(m_usage, dict) and self.tracker:
                    self.tracker.emit_usage(
                        input_tokens=int(m_usage.get("input_tokens") or 0),
                        cached_input_tokens=int(m_usage.get("cache_read_input_tokens") or 0),
                        output_tokens=int(m_usage.get("output_tokens") or 0),
                        accumulate=True,
                    )
            content = msg.get("content") if isinstance(msg, dict) else []
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = str(block.get("type") or "")
                    if btype == "thinking":
                        thought = str(block.get("thinking") or "")
                        if thought and self.tracker:
                            self.tracker.emit_thought(thought)
                    elif btype == "tool_use":
                        tid = str(block.get("id") or "")
                        name = str(block.get("name") or "工具")
                        self._tool_names[tid] = name
                        if self.tracker:
                            self.tracker.emit_tool_start(tid, "tool", name, _compact_json(block.get("input"), 500))
                    elif btype == "text":
                        text = str(block.get("text") or "")
                        if text:
                            self.last_text = text
                            if self.tracker:
                                self.tracker.emit_message(text)
            return

        if ev_type == "user":
            msg = obj.get("message") or {}
            content = msg.get("content") if isinstance(msg, dict) else []
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict) or block.get("type") != "tool_result":
                        continue
                    tid = str(block.get("tool_use_id") or "")
                    name = self._tool_names.get(tid, "工具")
                    is_err = bool(block.get("is_error"))
                    raw_content = block.get("content")
                    if isinstance(raw_content, list):
                        text = "\n".join(str(x.get("text") or "") for x in raw_content if isinstance(x, dict))
                    else:
                        text = str(raw_content or "")
                    if self.tracker:
                        self.tracker.emit_tool_end(tid, "tool", name, ok=not is_err, output_summary=text)
            return

        if ev_type == "result":
            self.result_data = obj
            usage = obj.get("usage") or {}
            if self.tracker and (isinstance(usage, dict) or obj.get("total_cost_usd") is not None):
                self.tracker.emit_usage(
                    input_tokens=int(usage.get("input_tokens") or 0) if isinstance(usage, dict) else 0,
                    cached_input_tokens=int(usage.get("cache_read_input_tokens") or 0) if isinstance(usage, dict) else 0,
                    output_tokens=int(usage.get("output_tokens") or 0) if isinstance(usage, dict) else 0,
                    cost_usd=obj.get("total_cost_usd"),
                )


class AgyStreamParser:
    """Parses `agy -p ... --output-format stream-json` NDJSON (and single-JSON fallback)."""

    def __init__(self, tracker: Optional[RunTracker]) -> None:
        self.tracker = tracker
        self.saw_json = False
        self.session_id = ""
        self.result_data: dict[str, Any] = {}
        self.text_parts: list[str] = []
        self._tool_names: dict[str, str] = {}

    def feed_line(self, line: str) -> None:
        stripped = line.strip()
        if not stripped or not stripped.startswith("{"):
            return
        try:
            obj = json.loads(stripped)
        except ValueError:
            return
        if not isinstance(obj, dict):
            return
        self.saw_json = True

        cid = str(obj.get("conversation_id") or obj.get("session_id") or "")
        if cid:
            self.session_id = cid
            if self.tracker:
                self.tracker.set_session(cid)

        # Single-object final response without explicit `type`
        if "response" in obj and not obj.get("type"):
            self.result_data = obj
            return

        ev_type = str(obj.get("type") or obj.get("event") or "").lower()
        if ev_type in ("system", "init", "session", "start"):
            model = str(obj.get("model") or "")
            if model and self.tracker:
                self.tracker.set_model_info(model)
            if self.tracker:
                self.tracker.emit("status", title="Antigravity 已连接", detail=f"模型：{model or '默认'}", status="running", phase="已连接，等待思考…")
            return

        if ev_type in ("thought", "thinking", "reasoning", "thought_delta", "thinking_delta"):
            text = str(obj.get("text") or obj.get("thinking") or obj.get("content") or obj.get("delta") or "")
            if text and self.tracker:
                if "delta" in ev_type:
                    self.tracker.push_chunk("thought", text)
                else:
                    self.tracker.emit_thought(text)
            return

        if ev_type in ("tool_use", "tool_call", "tool_start"):
            tid = str(obj.get("id") or obj.get("tool_call_id") or obj.get("call_id") or "")
            name = str(obj.get("name") or obj.get("tool") or obj.get("title") or "工具")
            self._tool_names[tid] = name
            args = obj.get("input") or obj.get("arguments") or obj.get("args") or obj.get("params")
            if self.tracker:
                self.tracker.emit_tool_start(tid, str(obj.get("kind") or "tool"), name, _compact_json(args, 500))
            return

        if ev_type in ("tool_result", "tool_end", "tool_call_update"):
            tid = str(obj.get("tool_use_id") or obj.get("tool_call_id") or obj.get("call_id") or obj.get("id") or "")
            name = str(obj.get("name") or obj.get("tool") or self._tool_names.get(tid) or "工具")
            is_err = bool(obj.get("is_error") or obj.get("error") or str(obj.get("status") or "").lower() in ("failed", "error"))
            out = obj.get("output") or obj.get("result") or obj.get("content") or obj.get("error") or ""
            if self.tracker:
                self.tracker.emit_tool_end(tid, "tool", name, ok=not is_err, output_summary=_compact_json(out, 1000))
            return

        if ev_type == "assistant":
            msg = obj.get("message") or obj
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, str) and content:
                self.text_parts.append(content)
                if self.tracker:
                    self.tracker.emit_message(content)
            elif isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = str(block.get("type") or "")
                    if btype in ("thinking", "thought"):
                        t = str(block.get("thinking") or block.get("text") or "")
                        if t and self.tracker:
                            self.tracker.emit_thought(t)
                    elif btype == "tool_use":
                        tid = str(block.get("id") or "")
                        name = str(block.get("name") or "工具")
                        self._tool_names[tid] = name
                        if self.tracker:
                            self.tracker.emit_tool_start(tid, "tool", name, _compact_json(block.get("input"), 500))
                    elif btype == "text":
                        t = str(block.get("text") or "")
                        if t:
                            self.text_parts.append(t)
                            if self.tracker:
                                self.tracker.emit_message(t)
            return

        if ev_type in ("message", "text", "delta", "text_delta", "assistant_delta", "content_block_delta"):
            delta = obj.get("delta")
            if isinstance(delta, dict):
                dtype = str(delta.get("type") or "")
                if "think" in dtype:
                    t = str(delta.get("thinking") or delta.get("text") or "")
                    if t and self.tracker:
                        self.tracker.push_chunk("thought", t)
                    return
                text = str(delta.get("text") or "")
            else:
                text = str(obj.get("text") or obj.get("content") or obj.get("delta") or "")
            if text:
                self.text_parts.append(text)
                if self.tracker:
                    self.tracker.push_chunk("message", text)
            return

        if ev_type in ("result", "final", "done", "complete"):
            inner = obj.get("result") if isinstance(obj.get("result"), dict) else obj
            self.result_data = inner
            cid2 = str(inner.get("conversation_id") or inner.get("session_id") or "")
            if cid2:
                self.session_id = cid2
                if self.tracker:
                    self.tracker.set_session(cid2)
            model2 = str(inner.get("model") or obj.get("model") or "")
            if model2 and self.tracker:
                self.tracker.set_model_info(model2)
            usage = inner.get("usage") or obj.get("usage")
            if isinstance(usage, dict) and self.tracker:
                self.tracker.emit_usage(
                    input_tokens=int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0),
                    cached_input_tokens=int(usage.get("cache_read_tokens") or usage.get("cached_input_tokens") or usage.get("cache_read_input_tokens") or 0),
                    output_tokens=int(usage.get("output_tokens") or usage.get("completion_tokens") or 0),
                    thinking_tokens=int(usage.get("thinking_tokens") or usage.get("reasoning_tokens") or 0),
                    total_tokens=int(usage.get("total_tokens") or 0),
                    cost_usd=inner.get("total_cost_usd") if inner.get("total_cost_usd") is not None else obj.get("total_cost_usd"),
                )
            return

        if ev_type == "error":
            err = str(obj.get("error") or obj.get("message") or _compact_json(obj))
            self.result_data = {**self.result_data, "error": err, "status": "error"}
            if self.tracker:
                self.tracker.emit("error", title="Antigravity 报错", detail=err)


# ---------- read / control helpers ----------

def _validate_run_id(run_id: str) -> bool:
    return bool(run_id and SAFE_ID_RE.match(run_id) and ".." not in run_id and "/" not in run_id and "\\" not in run_id)


# ---------- Web GPT (四端互通) read-only relay adapter ----------

WEB_GPT_PREFIX = "webgpt-"

_WEB_GPT_CALLER_MAP = {
    "agy": ("antigravity", "Antigravity"),
    "antigravity": ("antigravity", "Antigravity"),
    "codex": ("codex", "Codex"),
    "dsh": ("dsh", "DeepSeek Harness"),
    "deepseek": ("dsh", "DeepSeek Harness"),
    "claude": ("claude", "Claude Code"),
}

_WEB_GPT_REASON_ZH = {
    "quota_unconfirmed": "发送前未确认网页套餐额度（quota_unconfirmed）",
    "login_required": "Edge 网页版 ChatGPT 需要登录（login_required）",
    "invalid_reply": "网页回复格式校验未通过（invalid_reply）",
    "page_changed": "网页标签页发生变化（page_changed）",
    "timeout": "等待网页版 GPT 回复超时（timeout）",
    "need_info": "网页版 GPT 要求补充信息（need_info）",
    "blocked": "网页版 GPT 标记受阻（blocked）",
}


def web_gpt_config_path() -> str:
    return os.path.join(os.path.expanduser("~"), ".config", "agent-cast", "web-gpt.json")


def resolve_web_gpt_paths() -> tuple[str, str]:
    db_path = (os.environ.get("AGENT_CAST_WEB_GPT_DB") or "").strip()
    del_dir = (os.environ.get("AGENT_CAST_WEB_GPT_DELEGATED_DIR") or "").strip()
    if not db_path:
        cfg_p = web_gpt_config_path()
        if os.path.isfile(cfg_p):
            try:
                with open(cfg_p, encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    db_path = str(raw.get("db_path") or "").strip()
                    if not del_dir:
                        del_dir = str(raw.get("delegated_dir") or "").strip()
            except (OSError, ValueError):
                pass
    if db_path and not del_dir:
        # .../state/edge/browser-v21/web.sqlite3 -> .../state/delegated-v3
        cand = os.path.normpath(os.path.join(os.path.dirname(db_path), "..", "..", "delegated-v3"))
        if os.path.isdir(cand):
            del_dir = cand
    return db_path, del_dir


def _open_web_gpt_db_ro(db_path: str) -> Optional[sqlite3.Connection]:
    if not db_path or not os.path.isfile(db_path):
        return None
    try:
        uri = "file:" + urllib.parse.quote(os.path.abspath(db_path).replace("\\", "/"), safe="/:") + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=1.5)
        con.row_factory = sqlite3.Row
        return con
    except sqlite3.Error:
        return None


def _read_web_gpt_delegated(del_dir: str, kf_id: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not del_dir or not kf_id:
        return out
    kdir = os.path.join(del_dir, kf_id)
    if not os.path.isdir(kdir):
        return out
    for name in ("started", "attempt", "sent", "receipt"):
        fpath = os.path.join(kdir, f"{name}.json")
        if os.path.isfile(fpath):
            try:
                with open(fpath, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    out[name] = data
            except (OSError, ValueError):
                pass
    return out


def _map_web_gpt_status(raw_status: str, reason: str) -> tuple[str, str, str, str]:
    st = (raw_status or "").strip().lower()
    rsn = (reason or "").strip()
    rsn_zh = _WEB_GPT_REASON_ZH.get(rsn, rsn) if rsn else ""
    if st in ("queued", "pending", "new"):
        return "starting", "init", "已入队，等待 Edge 扩展领单", ""
    if st in ("claimed", "sending", "sent", "running", "waiting", "in_progress"):
        return "running", "thinking", "网页版 GPT 正在思考与生成回复", ""
    if st == "done":
        return "completed", "done", "已回收网页版 GPT 回执", ""
    if st == "need_info":
        return "warning", "done", "需要补充信息（need_info）", rsn_zh or "网页版 GPT 要求补充信息，尚未通过（need_info）"
    if st in ("cancelled", "canceled"):
        return "cancelled", "done", "任务已取消", rsn_zh or "任务已取消"
    if st in ("timeout", "timed_out"):
        return "timeout", "done", "等待网页版 GPT 回复超时", rsn_zh or "等待网页版 GPT 回复超时"
    return "failed", "done", f"执行失败（{st or 'failed'}）", rsn_zh or f"网页版 GPT 任务失败（{st or 'unknown'}）"


def _format_web_gpt_answer(
    kf_id: str,
    web_id: str,
    version: str,
    caller_label: str,
    raw_status: str,
    reason: str,
    result_obj: Optional[dict[str, Any]],
    local_verified: Optional[bool],
) -> str:
    lines: list[str] = []
    lines.append(f"### 网页版 GPT 四端互通回执 · `{kf_id or web_id}`")
    meta_bits = [f"发起端：**{caller_label}**", f"网页编号：`{web_id}`"]
    if version:
        meta_bits.append(f"版本：`{version}`")
    meta_bits.append(f"状态：`{raw_status}`")
    if local_verified is True:
        meta_bits.append("本地复算：**已核验通过**")
    elif local_verified is False:
        meta_bits.append("本地复算：未启用/待核验")
    lines.append(" · ".join(meta_bits))
    lines.append("")
    if reason:
        lines.append(f"> **原因**：{_WEB_GPT_REASON_ZH.get(reason, reason)}")
        lines.append("")
    if isinstance(result_obj, dict):
        summary = str(result_obj.get("summary") or "").strip()
        if summary:
            lines.append("#### 摘要")
            lines.append(summary)
            lines.append("")
        findings = result_obj.get("findings")
        if isinstance(findings, list) and findings:
            lines.append(f"#### 发现问题（{len(findings)} 项）")
            for idx, item in enumerate(findings, 1):
                if isinstance(item, dict):
                    sev = str(item.get("severity") or "info").upper()
                    loc = str(item.get("location") or "").strip()
                    issue = str(item.get("issue") or "").strip()
                    ce = str(item.get("counterexample") or "").strip()
                    chk = str(item.get("local_check") or "").strip()
                    head = f"{idx}. **[{sev}]** " + (f"`{loc}` — " if loc else "") + (issue or "(无描述)")
                    lines.append(head)
                    if ce:
                        lines.append(f"   - 反例：{ce}")
                    if chk:
                        lines.append(f"   - 建议核查：{chk}")
                else:
                    lines.append(f"{idx}. {item}")
            lines.append("")
        missing = result_obj.get("missing_info")
        if isinstance(missing, list) and missing:
            lines.append(f"#### 缺失信息（{len(missing)} 项）")
            for m in missing:
                lines.append(f"- {m}")
            lines.append("")
        untested = str(result_obj.get("untested") or "").strip()
        if untested:
            lines.append("#### 未测边界")
            lines.append(untested)
    return "\n".join(lines).strip()


def _build_web_gpt_meta(
    row: sqlite3.Row,
    bridge_hb: Optional[float],
    del_dir: str,
) -> tuple[dict[str, Any], Optional[dict[str, Any]], dict[str, Any]]:
    now = time.time()
    web_id = str(row["id"] or "")
    kf_id = str(row["kf"] or "") if "kf" in row.keys() and row["kf"] else ""
    src = str(row["source"] or "").strip().lower() if "source" in row.keys() and row["source"] else ""
    version = str(row["version"] or "") if "version" in row.keys() and row["version"] else ""
    raw_status = str(row["status"] or "unknown")
    reason = str(row["reason"] or "").strip()
    created = float(row["created"]) if "created" in row.keys() and row["created"] is not None else None
    updated = float(row["updated"]) if row["updated"] is not None else (created or now)

    del_data = _read_web_gpt_delegated(del_dir, kf_id)
    started_rec = del_data.get("started") or {}
    receipt_rec = del_data.get("receipt") or {}
    if not created and isinstance(started_rec.get("time"), (int, float)):
        created = float(started_rec["time"])
    started_at = created or updated

    result_obj: Optional[dict[str, Any]] = None
    if row["result"]:
        try:
            parsed = json.loads(row["result"])
            if isinstance(parsed, dict):
                result_obj = parsed
        except (ValueError, TypeError):
            pass
    if result_obj is None and isinstance(receipt_rec.get("result"), dict):
        result_obj = receipt_rec["result"]

    local_verified = receipt_rec.get("local_verified") if "local_verified" in receipt_rec else None
    caller_id, caller_label = _WEB_GPT_CALLER_MAP.get(src, (src or "web-gpt-relay", src or "知识工厂四端互通"))
    status, stage, phase, err_msg = _map_web_gpt_status(raw_status, reason)
    bridge_online = bool(bridge_hb is not None and (now - bridge_hb) <= 120.0)

    summary_text = ""
    findings_cnt = 0
    if isinstance(result_obj, dict):
        summary_text = str(result_obj.get("summary") or "").strip()
        if isinstance(result_obj.get("findings"), list):
            findings_cnt = len(result_obj["findings"])

    preview_parts = []
    if kf_id:
        preview_parts.append(f"[{kf_id}]")
    if version:
        preview_parts.append(version)
    if summary_text:
        preview_parts.append(summary_text)
    elif err_msg:
        preview_parts.append(err_msg)
    task_preview = _truncate(" · ".join(preview_parts) or f"网页版 GPT 任务 {web_id}", 260)

    active = status in ACTIVE_STATUSES
    finished_at = None if active else updated
    elapsed = max(0.0, round(((finished_at if finished_at is not None else now) - started_at), 1))
    idle_sec = max(0.0, round(now - updated, 1)) if active else 0.0

    answer_md = _format_web_gpt_answer(
        kf_id, web_id, version, caller_label, raw_status, reason, result_obj, local_verified
    )

    meta: dict[str, Any] = {
        "run_id": WEB_GPT_PREFIX + web_id,
        "member": "web-gpt",
        "short": "网页版 GPT",
        "label": "网页版 GPT (四端互通)",
        "kind": "web-gpt",
        "model": "ChatGPT Web (Edge 套餐)",
        "effort": "",
        "scene": "web-review",
        "scene_name": "四端互通复核",
        "caller": caller_id,
        "caller_label": caller_label,
        "folder": "知识工厂四端互通 (WebGptRelay)",
        "folder_name": "知识工厂 · 网页版 GPT",
        "task_preview": task_preview,
        "status": status,
        "stage": stage,
        "phase": phase + (f" · 发现 {findings_cnt} 项" if findings_cnt else ""),
        "active": active,
        "stalled": bool(active and idle_sec >= 120.0),
        "started_at": started_at,
        "updated_at": updated,
        "last_activity_at": updated,
        "finished_at": finished_at,
        "elapsed_sec": elapsed,
        "idle_sec": idle_sec,
        "tool_count": 1 if (not active or raw_status not in ("queued", "pending")) else 0,
        "changed_files": [],
        "error": err_msg,
        "answer_preview": _truncate(answer_md, 400),
        "usage": {},
        "kf_task_id": kf_id,
        "web_task_id": web_id,
        "web_version": version,
        "web_gpt_status": raw_status,
        "local_verified": local_verified,
        "bridge_online": bridge_online,
        "bridge_heartbeat": bridge_hb,
        "read_only_external": True,
    }
    return meta, result_obj, del_data


def get_web_gpt_bridge_info() -> Optional[dict[str, Any]]:
    db_path, _ = resolve_web_gpt_paths()
    con = _open_web_gpt_db_ro(db_path)
    if not con:
        return None
    try:
        hb_row = con.execute("SELECT extension, heartbeat FROM bridge LIMIT 1").fetchone()
        total = con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        active = con.execute(
            "SELECT COUNT(*) FROM jobs WHERE lower(status) IN ('queued','pending','claimed','sending','sent','running','waiting')"
        ).fetchone()[0]
        hb = float(hb_row["heartbeat"]) if hb_row and hb_row["heartbeat"] is not None else None
        online = bool(hb is not None and (time.time() - hb) <= 120.0)
        return {
            "configured": True,
            "db_path": db_path,
            "online": online,
            "heartbeat": hb,
            "total_jobs": int(total or 0),
            "active_jobs": int(active or 0),
        }
    except sqlite3.Error:
        return None
    finally:
        con.close()


def list_web_gpt_runs(limit: int = 40) -> list[dict[str, Any]]:
    db_path, del_dir = resolve_web_gpt_paths()
    con = _open_web_gpt_db_ro(db_path)
    if not con:
        return []
    try:
        hb_row = con.execute("SELECT heartbeat FROM bridge LIMIT 1").fetchone()
        bridge_hb = float(hb_row["heartbeat"]) if hb_row and hb_row["heartbeat"] is not None else None
        rows = con.execute(
            """
            SELECT j.id, j.status, j.deadline, j.reason, j.result, j.updated,
                   k.kf, k.source, k.version, k.created
            FROM jobs j
            LEFT JOIN kf_reviews k ON k.web_id = j.id
            ORDER BY COALESCE(j.updated, k.created, 0) DESC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            meta, _, _ = _build_web_gpt_meta(row, bridge_hb, del_dir)
            out.append(meta)
        return out
    except sqlite3.Error:
        return []
    finally:
        con.close()


def read_web_gpt_run(
    run_id: str,
    *,
    after_seq: int = 0,
    max_events: int = 400,
    include_answer: bool = False,
) -> Optional[dict[str, Any]]:
    if not run_id.startswith(WEB_GPT_PREFIX):
        return None
    web_id = run_id[len(WEB_GPT_PREFIX) :]
    if not web_id:
        return None
    db_path, del_dir = resolve_web_gpt_paths()
    con = _open_web_gpt_db_ro(db_path)
    if not con:
        return None
    try:
        hb_row = con.execute("SELECT heartbeat FROM bridge LIMIT 1").fetchone()
        bridge_hb = float(hb_row["heartbeat"]) if hb_row and hb_row["heartbeat"] is not None else None
        row = con.execute(
            """
            SELECT j.id, j.status, j.deadline, j.reason, j.result, j.updated,
                   k.kf, k.source, k.version, k.created
            FROM jobs j
            LEFT JOIN kf_reviews k ON k.web_id = j.id
            WHERE j.id = ?
            LIMIT 1
            """,
            (web_id,),
        ).fetchone()
        if not row:
            return None
        meta, result_obj, del_data = _build_web_gpt_meta(row, bridge_hb, del_dir)
        kf_id = meta.get("kf_task_id") or ""
        version = meta.get("web_version") or ""
        caller_label = meta.get("caller_label") or "知识工厂"
        raw_status = meta.get("web_gpt_status") or ""
        reason = str(row["reason"] or "").strip()

        all_events: list[dict[str, Any]] = []
        seq = 0

        def _add(ev_type: str, title: str, detail: str = "", ts: Optional[float] = None, extra: Optional[dict[str, Any]] = None) -> None:
            nonlocal seq
            seq += 1
            ev = {"seq": seq, "ts": ts or meta["started_at"], "type": ev_type, "title": title, "detail": detail}
            if extra:
                ev.update(extra)
            all_events.append(ev)

        _add(
            "status",
            f"发起端 {caller_label} 派发网页版 GPT 工单",
            f"工单号：{kf_id or '—'} · 网页编号：{web_id}" + (f" · 版本：{version}" if version else ""),
            meta["started_at"],
        )

        attempt = del_data.get("attempt") or {}
        doctor = attempt.get("doctor") if isinstance(attempt.get("doctor"), dict) else {}
        if doctor or bridge_hb is not None:
            edge_ok = doctor.get("edge_connected", meta.get("bridge_online"))
            _add(
                "tool_start",
                "Edge 网页桥接派单",
                f"Edge 连接：{'正常' if edge_ok else '未在线'} · 套餐校验：{doctor.get('quota') or '发送前页面核对'}",
                float(attempt.get("time") or meta["started_at"]),
            )

        if isinstance(result_obj, dict):
            summary = str(result_obj.get("summary") or "").strip()
            findings = result_obj.get("findings") if isinstance(result_obj.get("findings"), list) else []
            missing = result_obj.get("missing_info") if isinstance(result_obj.get("missing_info"), list) else []
            _add(
                "message",
                f"网页版 GPT 返回结构化回执（发现 {len(findings)} 项 · 缺失 {len(missing)} 项）",
                summary or "已收到结构化回执，详见右侧「最终输出」标签。",
                meta["updated_at"],
            )

        if meta["active"]:
            _add("status", meta["phase"], "Edge 扩展正在处理或等待网页版 GPT 生成回复…", meta["updated_at"])
        elif meta["status"] == "completed":
            lv_txt = "（本地复算已核验）" if meta.get("local_verified") is True else "（已回收回执）"
            _add("done", f"已完成 {lv_txt}", meta.get("phase") or "", meta["updated_at"])
        else:
            _add("error", meta["phase"], meta.get("error") or reason, meta["updated_at"])

        filtered = [e for e in all_events if int(e["seq"]) > after_seq]
        has_more = len(filtered) > max_events
        events = filtered[:max_events]
        last_seq = max([after_seq] + [int(e["seq"]) for e in events]) if events else after_seq

        out: dict[str, Any] = {
            "meta": meta,
            "events": events,
            "last_seq": last_seq,
            "has_more": has_more,
        }
        if include_answer:
            out["answer"] = _format_web_gpt_answer(
                kf_id, web_id, version, caller_label, raw_status, reason, result_obj, meta.get("local_verified")
            )
        return out
    except sqlite3.Error:
        return None
    finally:
        con.close()


def read_web_gpt_raw_log(run_id: str) -> dict[str, Any]:
    if not run_id.startswith(WEB_GPT_PREFIX):
        return {"ok": False, "error": "无效的网页版 GPT 记录编号", "text": "", "log_path": ""}
    web_id = run_id[len(WEB_GPT_PREFIX) :]
    db_path, del_dir = resolve_web_gpt_paths()
    con = _open_web_gpt_db_ro(db_path)
    if not con:
        return {"ok": False, "error": "网页版 GPT 状态库不可用", "text": "", "log_path": db_path}
    try:
        row = con.execute(
            """
            SELECT j.id, j.status, j.deadline, j.reason, j.result, j.updated,
                   k.kf, k.source, k.version, k.created
            FROM jobs j
            LEFT JOIN kf_reviews k ON k.web_id = j.id
            WHERE j.id = ?
            LIMIT 1
            """,
            (web_id,),
        ).fetchone()
        if not row:
            return {"ok": False, "error": "找不到该网页版 GPT 任务记录", "text": "", "log_path": db_path}
        kf_id = str(row["kf"] or "") if row["kf"] else ""
        payload = {
            "kf_task_id": kf_id,
            "web_task_id": web_id,
            "source": row["source"],
            "version": row["version"],
            "status": row["status"],
            "reason": row["reason"],
            "created": row["created"],
            "updated": row["updated"],
            "result": json.loads(row["result"]) if row["result"] else None,
            "delegated_v3": _read_web_gpt_delegated(del_dir, kf_id),
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        return {"ok": True, "text": text, "log_path": f"{db_path}#{web_id}", "truncated": False, "size": len(text.encode("utf-8"))}
    except (sqlite3.Error, ValueError) as err:
        return {"ok": False, "error": str(err), "text": "", "log_path": db_path}
    finally:
        con.close()


def _enrich_meta(meta: dict[str, Any]) -> dict[str, Any]:
    out = dict(meta)
    now = time.time()
    status = str(out.get("status") or "unknown")
    started = float(out.get("started_at") or now)
    finished = out.get("finished_at")
    last_act = float(out.get("last_activity_at") or out.get("updated_at") or started)
    if status in ACTIVE_STATUSES:
        if out.get("remote"):
            last_push = float(out.get("last_push_at") or out.get("updated_at") or started)
            if (now - last_push) > 180.0:
                status = "failed"
                out["status"] = "failed"
                out["phase"] = "远程节点已失联（超过 3 分钟无心跳）"
                if not out.get("error"):
                    out["error"] = "远程机器超过 3 分钟未上报状态，可能已断网或进程异常退出"
                out["finished_at"] = last_push
                finished = last_push
        else:
            pid = out.get("pid")
            if pid and not is_pid_alive(int(pid)):
                status = "failed"
                out["status"] = "failed"
                out["phase"] = "进程已退出（未正常收尾）"
                if not out.get("error"):
                    out["error"] = "检测到主进程已不存在，可能被外部强制结束"
                out["finished_at"] = out.get("updated_at") or now
                finished = out["finished_at"]
    end_ts = float(finished) if finished else now
    out["active"] = status in ACTIVE_STATUSES
    out["elapsed_sec"] = max(0.0, round(end_ts - started, 1))
    out["idle_sec"] = max(0.0, round(now - last_act, 1)) if out["active"] else 0.0
    out["stalled"] = bool(out["active"] and out["idle_sec"] >= 120.0)
    return out


def list_runs(runs_root: str, limit: int = 50) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if os.path.isdir(runs_root):
        try:
            names = os.listdir(runs_root)
        except OSError:
            names = []
        for name in names:
            if not _validate_run_id(name):
                continue
            mpath = os.path.join(runs_root, name, "meta.json")
            if not os.path.isfile(mpath):
                continue
            try:
                with open(mpath, encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    items.append(_enrich_meta(raw))
            except (OSError, ValueError):
                continue
    items.extend(list_web_gpt_runs(limit=max(1, limit)))
    items.sort(key=lambda m: (0 if m.get("active") else 1, -float(m.get("started_at") or 0)))
    return items[: max(1, limit)]


def read_run(
    runs_root: str,
    run_id: str,
    *,
    after_seq: int = 0,
    max_events: int = 400,
    include_answer: bool = False,
) -> Optional[dict[str, Any]]:
    if not _validate_run_id(run_id):
        return None
    if run_id.startswith(WEB_GPT_PREFIX):
        return read_web_gpt_run(
            run_id, after_seq=after_seq, max_events=max_events, include_answer=include_answer
        )
    rdir = os.path.join(runs_root, run_id)
    mpath = os.path.join(rdir, "meta.json")
    epath = os.path.join(rdir, "events.jsonl")
    if not os.path.isfile(mpath):
        return None
    try:
        with open(mpath, encoding="utf-8") as f:
            meta = _enrich_meta(json.load(f))
    except (OSError, ValueError):
        return None

    events: list[dict[str, Any]] = []
    last_seq = after_seq
    has_more = False
    if os.path.isfile(epath):
        try:
            with open(epath, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    seq = int(ev.get("seq") or 0)
                    if seq <= after_seq:
                        continue
                    if len(events) < max_events:
                        events.append(ev)
                        last_seq = max(last_seq, seq)
                    else:
                        has_more = True
                        break
        except OSError:
            pass

    result: dict[str, Any] = {
        "meta": meta,
        "events": events,
        "last_seq": last_seq,
        "has_more": has_more,
    }
    if include_answer:
        apath = os.path.join(rdir, "answer.md")
        if os.path.isfile(apath):
            try:
                with open(apath, encoding="utf-8", errors="replace") as f:
                    result["answer"] = f.read(200_000)
            except OSError:
                result["answer"] = meta.get("answer_preview") or ""
        else:
            result["answer"] = meta.get("answer_preview") or ""
    return result


def read_raw_log(runs_root: str, run_id: str, tail_bytes: int = 65536) -> dict[str, Any]:
    if run_id.startswith(WEB_GPT_PREFIX):
        return read_web_gpt_raw_log(run_id)
    data = read_run(runs_root, run_id, after_seq=10**9, max_events=0)
    if not data:
        return {"ok": False, "error": "找不到该运行记录", "text": "", "log_path": ""}
    remote_log = os.path.join(runs_root, run_id, "remote.log")
    if data["meta"].get("remote") and os.path.isfile(remote_log):
        try:
            size = os.path.getsize(remote_log)
            with open(remote_log, "rb") as f:
                if size > tail_bytes:
                    f.seek(size - tail_bytes)
                raw = f.read()
            return {
                "ok": True,
                "text": strip_ansi(raw.decode("utf-8", errors="replace")),
                "log_path": f"[{data['meta'].get('host_name') or 'remote'}] {data['meta'].get('log_path') or 'remote.log'}",
                "truncated": size > tail_bytes,
                "size": size,
            }
        except OSError as err:
            return {"ok": False, "error": str(err), "text": "", "log_path": remote_log}
    log_path = str(data["meta"].get("log_path") or "")
    if not log_path or not os.path.isfile(log_path):
        return {"ok": False, "error": "日志文件不存在或已被清理", "text": "", "log_path": log_path}
    try:
        size = os.path.getsize(log_path)
        with open(log_path, "rb") as f:
            if size > tail_bytes:
                f.seek(size - tail_bytes)
            raw = f.read()
        text = strip_ansi(raw.decode("utf-8", errors="replace"))
        return {"ok": True, "text": text, "log_path": log_path, "truncated": size > tail_bytes, "size": size}
    except OSError as err:
        return {"ok": False, "error": str(err), "text": "", "log_path": log_path}


def request_cancel(runs_root: str, run_id: str, *, by: str = "ui", force_kill: bool = True) -> dict[str, Any]:
    if not _validate_run_id(run_id):
        return {"ok": False, "error": "无效的 run_id"}
    if run_id.startswith(WEB_GPT_PREFIX):
        return {"ok": False, "error": "网页版 GPT 任务由知识工厂四端互通只读监控，请在四端互通或 Edge 中操作"}
    rdir = os.path.join(runs_root, run_id)
    mpath = os.path.join(rdir, "meta.json")
    if not os.path.isfile(mpath):
        return {"ok": False, "error": "找不到该运行记录"}
    try:
        with open(mpath, encoding="utf-8") as f:
            meta = _enrich_meta(json.load(f))
    except (OSError, ValueError) as err:
        return {"ok": False, "error": str(err)}
    if not meta.get("active"):
        return {"ok": True, "already_finished": True, "status": meta.get("status")}

    cancel_path = os.path.join(rdir, "cancel.req")
    try:
        write_json_atomic_retry(cancel_path, {"requested_at": time.time(), "by": by})
    except OSError as err:
        return {"ok": False, "error": f"写入中止标记失败：{err}"}

    if force_kill and not meta.get("remote"):
        child_pid = meta.get("child_pid")
        pid = meta.get("pid")

        def _watchdog_kill() -> None:
            deadline = time.time() + 2.5
            while time.time() < deadline:
                cur = read_run(runs_root, run_id, after_seq=10**9, max_events=0)
                if cur and not cur["meta"].get("active"):
                    return
                time.sleep(0.2)
            if child_pid and is_pid_alive(int(child_pid)):
                kill_pid_tree(int(child_pid))
            time.sleep(0.5)
            if pid and is_pid_alive(int(pid)):
                kill_pid_tree(int(pid))

        threading.Thread(target=_watchdog_kill, daemon=True).start()

    return {"ok": True, "already_finished": False, "run_id": run_id}


def delete_run(runs_root: str, run_id: str) -> dict[str, Any]:
    if not _validate_run_id(run_id):
        return {"ok": False, "error": "无效的 run_id"}
    if run_id.startswith(WEB_GPT_PREFIX):
        return {"ok": False, "error": "网页版 GPT 记录来自知识工厂数据库（只读），不支持从监控器删除"}
    rdir = os.path.join(runs_root, run_id)
    mpath = os.path.join(rdir, "meta.json")
    if not os.path.isdir(rdir):
        return {"ok": False, "error": "记录不存在"}
    if os.path.isfile(mpath):
        try:
            with open(mpath, encoding="utf-8") as f:
                meta = _enrich_meta(json.load(f))
            if meta.get("active"):
                return {"ok": False, "error": "正在运行中的任务不能直接删除，请先停止"}
        except (OSError, ValueError):
            pass
    shutil.rmtree(rdir, ignore_errors=True)
    return {"ok": True, "run_id": run_id}


def clear_finished_runs(runs_root: str) -> dict[str, Any]:
    removed = 0
    for item in list_runs(runs_root, limit=500):
        if item.get("read_only_external"):
            continue
        if not item.get("active"):
            res = delete_run(runs_root, item["run_id"])
            if res.get("ok"):
                removed += 1
    return {"ok": True, "removed": removed}


# ---------- cloud relay ingestion helpers (server-side) ----------

_INGEST_LOCK = threading.Lock()


def is_cancel_requested(runs_root: str, run_id: str) -> bool:
    if not _validate_run_id(run_id):
        return False
    return os.path.isfile(os.path.join(runs_root, run_id, "cancel.req"))


def ingest_remote_meta(runs_root: str, run_id: str, meta: dict[str, Any]) -> dict[str, Any]:
    if not _validate_run_id(run_id) or not isinstance(meta, dict):
        return {"ok": False, "error": "无效的 run_id 或 meta"}
    rdir = os.path.join(runs_root, run_id)
    os.makedirs(rdir, exist_ok=True)
    clean = dict(meta)
    clean["run_id"] = run_id
    clean["remote"] = True
    clean["last_push_at"] = time.time()
    clean["host_name"] = str(clean.get("host_name") or "remote")[:64]
    with _INGEST_LOCK:
        write_json_atomic_retry(os.path.join(rdir, "meta.json"), clean)
        prune_old_runs(runs_root)
    return {"ok": True, "cancel_requested": is_cancel_requested(runs_root, run_id)}


def ingest_remote_events(runs_root: str, run_id: str, events: list[dict[str, Any]]) -> dict[str, Any]:
    if not _validate_run_id(run_id) or not isinstance(events, list):
        return {"ok": False, "error": "无效的 run_id 或 events"}
    rdir = os.path.join(runs_root, run_id)
    os.makedirs(rdir, exist_ok=True)
    epath = os.path.join(rdir, "events.jsonl")
    with _INGEST_LOCK:
        max_seq = 0
        if os.path.isfile(epath):
            try:
                with open(epath, encoding="utf-8", errors="replace") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            s = int(json.loads(line).get("seq") or 0)
                            if s > max_seq:
                                max_seq = s
                        except ValueError:
                            continue
            except OSError:
                pass
        appended = 0
        with open(epath, "a", encoding="utf-8") as f:
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                seq = int(ev.get("seq") or 0)
                if seq <= max_seq:
                    continue
                max_seq = seq
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
                appended += 1
            f.flush()
    return {"ok": True, "appended": appended, "cancel_requested": is_cancel_requested(runs_root, run_id)}


def ingest_remote_answer(runs_root: str, run_id: str, answer: str) -> dict[str, Any]:
    if not _validate_run_id(run_id):
        return {"ok": False, "error": "无效的 run_id"}
    rdir = os.path.join(runs_root, run_id)
    os.makedirs(rdir, exist_ok=True)
    with _INGEST_LOCK:
        with open(os.path.join(rdir, "answer.md"), "w", encoding="utf-8") as f:
            f.write(str(answer or "")[:200_000])
    return {"ok": True}


def ingest_remote_log(runs_root: str, run_id: str, text: str) -> dict[str, Any]:
    if not _validate_run_id(run_id):
        return {"ok": False, "error": "无效的 run_id"}
    rdir = os.path.join(runs_root, run_id)
    os.makedirs(rdir, exist_ok=True)
    with _INGEST_LOCK:
        with open(os.path.join(rdir, "remote.log"), "w", encoding="utf-8") as f:
            f.write(str(text or "")[-131072:])
    return {"ok": True}
