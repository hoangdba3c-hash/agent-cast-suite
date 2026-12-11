#!/usr/bin/env python3
"""Zero-dependency local Web Live Dashboard (HTTP + SSE) for agent-cast.

Serves a real-time multi-agent monitor on 127.0.0.1 using Python's standard library only.
Works across all AI coding hosts (Antigravity, Codex, Claude Code, DeepSeek Harness, etc.).
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import http.cookies
import http.server
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from typing import Any, Optional

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import cast_monitor  # noqa: E402

DEFAULT_PORT = 18429
VERSION = "0.3.0"
MAX_POST_BYTES = 2_000_000


def _read_config_members(config_file: str) -> list[dict[str, Any]]:
    if not os.path.isfile(config_file):
        return []
    try:
        with open(config_file, encoding="utf-8") as f:
            raw = json.load(f)
        members = raw.get("members") or {}
        tested = raw.get("tested") or {}
        out: list[dict[str, Any]] = []
        for name, m in members.items():
            if not isinstance(m, dict):
                continue
            t = tested.get(name) or {}
            out.append(
                {
                    "id": name,
                    "short": m.get("short") or name,
                    "label": m.get("label") or name,
                    "kind": m.get("kind") or "",
                    "answers": t.get("answers"),
                    "writes": t.get("writes"),
                    "why": t.get("why") or "",
                }
            )
        return out
    except (OSError, ValueError):
        return []


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_get_json(url: str, timeout: float = 0.8) -> Optional[dict[str, Any]]:
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None


def _http_post_json(url: str, timeout: float = 1.2) -> Optional[dict[str, Any]]:
    try:
        req = urllib.request.Request(url, data=b"{}", method="POST", headers={"Content-Type": "application/json"})
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None


def server_status(config_file: str) -> dict[str, Any]:
    info_path = cast_monitor.ui_server_info_path(config_file)
    want_runs = os.path.realpath(cast_monitor.runs_dir(config_file))
    if not os.path.isfile(info_path):
        return {"running": False}
    try:
        with open(info_path, encoding="utf-8") as f:
            info = json.load(f)
    except (OSError, ValueError):
        return {"running": False}
    url = str(info.get("url") or "").rstrip("/")
    if not url:
        return {"running": False}
    health = _http_get_json(url + "/api/health", timeout=0.6)
    if not health or not health.get("ok"):
        return {"running": False}
    if os.path.realpath(str(health.get("runs_root") or "")) != want_runs:
        return {"running": False}
    return {
        "running": True,
        "url": url,
        "port": health.get("port") or info.get("port"),
        "pid": health.get("pid") or info.get("pid"),
        "runs_root": want_runs,
    }


def stop_server(config_file: str) -> bool:
    st = server_status(config_file)
    info_path = cast_monitor.ui_server_info_path(config_file)
    if not st.get("running"):
        if os.path.isfile(info_path):
            try:
                os.remove(info_path)
            except OSError:
                pass
        return False
    _http_post_json(st["url"] + "/api/shutdown", timeout=1.0)
    time.sleep(0.2)
    pid = st.get("pid")
    if pid and cast_monitor.is_pid_alive(int(pid)):
        cast_monitor.kill_pid_tree(int(pid))
    if os.path.isfile(info_path):
        try:
            os.remove(info_path)
        except OSError:
            pass
    return True


def ensure_server(
    config_file: str,
    *,
    port: int = DEFAULT_PORT,
    open_browser: bool = False,
    run_id: str = "",
) -> dict[str, Any]:
    """Ensure the local Web Dashboard is running in background, optionally opening browser."""
    st = server_status(config_file)
    if not st.get("running"):
        cmd = [sys.executable, os.path.realpath(__file__), "--serve", "--config", config_file, "--port", str(port)]
        env = dict(os.environ)
        env["AGENT_CAST_CONFIG"] = config_file
        env["AGENT_CAST_RUNS_DIR"] = cast_monitor.runs_dir(config_file)
        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
            "env": env,
        }
        if os.name == "nt":
            CREATE_NEW_PROCESS_GROUP = 0x00000200
            DETACHED_PROCESS = 0x00000008
            CREATE_NO_WINDOW = 0x08000000
            CREATE_BREAKAWAY_FROM_JOB = 0x01000000
            base_flags = CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS | CREATE_NO_WINDOW
            try:
                subprocess.Popen(cmd, creationflags=base_flags | CREATE_BREAKAWAY_FROM_JOB, **kwargs)
            except OSError:
                subprocess.Popen(cmd, creationflags=base_flags, **kwargs)
        else:
            kwargs["start_new_session"] = True
            subprocess.Popen(cmd, **kwargs)
        deadline = time.time() + 3.5
        while time.time() < deadline:
            st = server_status(config_file)
            if st.get("running"):
                break
            time.sleep(0.1)
    if not st.get("running"):
        raise RuntimeError("启动本地监控看板失败（端口可能被拦截或环境限制）")
    url = str(st["url"])
    run_url = f"{url}/?run={urllib.parse.quote(run_id)}" if run_id else url
    if open_browser:
        try:
            webbrowser.open(run_url, new=2)
        except Exception:
            pass
    return {**st, "run_url": run_url}


def _session_cookie_value(token: str) -> str:
    return hmac.new(token.encode("utf-8"), b"agent-cast-web-session-v1", hashlib.sha256).hexdigest()


def _is_origin_allowed(headers: Any, bind_host: str) -> bool:
    origin = (headers.get("Origin") or "").strip()
    if not origin:
        return True
    parsed = urllib.parse.urlparse(origin)
    if bind_host in ("127.0.0.1", "localhost", "::1"):
        return parsed.hostname in ("127.0.0.1", "localhost", "::1")
    req_host = (headers.get("Host") or "").split(":")[0].strip().lower()
    return not req_host or (parsed.hostname or "").lower() == req_host


def _bind_server(
    preferred_port: int,
    handler_cls: type[http.server.BaseHTTPRequestHandler],
    *,
    host: str = "127.0.0.1",
) -> http.server.ThreadingHTTPServer:
    candidates = [preferred_port] if host not in ("127.0.0.1", "localhost") else [preferred_port] + list(range(preferred_port + 1, preferred_port + 20)) + [0]
    last_err: Optional[OSError] = None
    for candidate in candidates:
        try:
            srv = http.server.ThreadingHTTPServer((host, candidate), handler_cls)
            srv.daemon_threads = True
            return srv
        except OSError as err:
            last_err = err
    assert last_err is not None
    raise last_err


def make_handler(
    config_file: str,
    runs_root: str,
    stop_event: threading.Event,
    *,
    bind_host: str = "127.0.0.1",
    auth_token: str = "",
) -> type[http.server.BaseHTTPRequestHandler]:
    expected_cookie = _session_cookie_value(auth_token) if auth_token else ""
    server_host_name = socket.gethostname()

    class DashboardHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _is_authenticated(self) -> bool:
            if not auth_token:
                return True
            auth_hdr = (self.headers.get("Authorization") or "").strip()
            if auth_hdr.lower().startswith("bearer "):
                cand = auth_hdr[7:].strip()
                if hmac.compare_digest(cand, auth_token):
                    return True
            raw_cookie = self.headers.get("Cookie") or ""
            if raw_cookie:
                c = http.cookies.SimpleCookie()
                try:
                    c.load(raw_cookie)
                except http.cookies.CookieError:
                    pass
                morsel = c.get("cast_auth")
                if morsel and hmac.compare_digest(morsel.value, expected_cookie):
                    return True
            return False

        def _send_bytes(
            self,
            code: int,
            body: bytes,
            content_type: str,
            extra_headers: Optional[list[tuple[str, str]]] = None,
        ) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in extra_headers or []:
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def _send_json(
            self,
            code: int,
            data: Any,
            extra_headers: Optional[list[tuple[str, str]]] = None,
        ) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self._send_bytes(code, raw, "application/json; charset=utf-8", extra_headers=extra_headers)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            if length > MAX_POST_BYTES:
                raise ValueError("Payload too large")
            raw = self.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
            return parsed if isinstance(parsed, dict) else {}

        def _cookie_header(self, value: str, max_age: int) -> str:
            proto = (self.headers.get("X-Forwarded-Proto") or "").lower()
            sec = "; Secure" if proto == "https" else ""
            return f"cast_auth={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}{sec}"

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/api/health":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "version": VERSION,
                        "pid": os.getpid(),
                        "port": self.server.server_address[1],
                        "host_name": server_host_name,
                        "runs_root": os.path.realpath(runs_root),
                        "auth_required": bool(auth_token),
                        "auth_ok": self._is_authenticated(),
                    },
                )
                return

            if path in ("/", "/index.html"):
                q_tok = (qs.get("token") or [""])[0].strip()
                if auth_token and q_tok and hmac.compare_digest(q_tok, auth_token):
                    clean_qs = {k: v for k, v in qs.items() if k != "token"}
                    target = "/" + ("?" + urllib.parse.urlencode(clean_qs, doseq=True) if clean_qs else "")
                    self.send_response(302)
                    self.send_header("Set-Cookie", self._cookie_header(expected_cookie, 86400 * 30))
                    self.send_header("Location", target)
                    self.end_headers()
                    return
                if not self._is_authenticated():
                    self._send_bytes(200, LOGIN_HTML.encode("utf-8"), "text/html; charset=utf-8")
                    return
                self._send_bytes(200, DASHBOARD_HTML.encode("utf-8"), "text/html; charset=utf-8")
                return

            if not self._is_authenticated():
                self._send_json(401, {"ok": False, "error": "Unauthorized"})
                return

            if path == "/api/runs":
                limit_raw = (qs.get("limit") or ["60"])[0]
                limit = int(limit_raw) if limit_raw.isdigit() else 60
                runs = cast_monitor.list_runs(runs_root, limit=limit)
                members = _read_config_members(config_file)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "runs": runs,
                        "members": members,
                        "auth_required": bool(auth_token),
                        "server_host": server_host_name,
                        "server_ts": time.time(),
                    },
                )
                return

            if path == "/api/stream":
                self._handle_sse(qs)
                return

            if path.startswith("/api/push/control/"):
                run_id = urllib.parse.unquote(path[len("/api/push/control/") :].strip("/"))
                self._send_json(200, {"ok": True, "cancel_requested": cast_monitor.is_cancel_requested(runs_root, run_id)})
                return

            if path.startswith("/api/runs/"):
                rest = path[len("/api/runs/") :].strip("/")
                parts = rest.split("/")
                run_id = urllib.parse.unquote(parts[0])
                if len(parts) == 1:
                    after_raw = (qs.get("after") or ["0"])[0]
                    after = int(after_raw) if after_raw.isdigit() else 0
                    inc_ans = (qs.get("answer") or ["1"])[0] not in ("0", "false")
                    data = cast_monitor.read_run(runs_root, run_id, after_seq=after, max_events=600, include_answer=inc_ans)
                    if not data:
                        self._send_json(404, {"ok": False, "error": "找不到该任务记录"})
                        return
                    self._send_json(200, {"ok": True, **data})
                    return
                if len(parts) == 2 and parts[1] == "log":
                    res = cast_monitor.read_raw_log(runs_root, run_id)
                    self._send_json(200 if res.get("ok") else 404, res)
                    return

            self._send_json(404, {"ok": False, "error": "Not found"})

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if path == "/api/login":
                try:
                    body = self._read_json_body()
                except ValueError as err:
                    self._send_json(400, {"ok": False, "error": str(err)})
                    return
                cand = str(body.get("token") or "").strip()
                if not auth_token or hmac.compare_digest(cand, auth_token):
                    hdrs = [("Set-Cookie", self._cookie_header(expected_cookie, 86400 * 30))] if auth_token else []
                    self._send_json(200, {"ok": True}, extra_headers=hdrs)
                else:
                    self._send_json(401, {"ok": False, "error": "访问令牌不正确"})
                return

            if path == "/api/logout":
                self._send_json(200, {"ok": True}, extra_headers=[("Set-Cookie", self._cookie_header("", 0))])
                return

            if not self._is_authenticated():
                self._send_json(401, {"ok": False, "error": "Unauthorized"})
                return

            if path.startswith("/api/push/"):
                try:
                    body = self._read_json_body()
                except ValueError as err:
                    self._send_json(400, {"ok": False, "error": str(err)})
                    return
                run_id = str(body.get("run_id") or "")
                if path == "/api/push/meta":
                    res = cast_monitor.ingest_remote_meta(runs_root, run_id, body.get("meta") or {})
                    self._send_json(200 if res.get("ok") else 400, res)
                    return
                if path == "/api/push/events":
                    res = cast_monitor.ingest_remote_events(runs_root, run_id, body.get("events") or [])
                    self._send_json(200 if res.get("ok") else 400, res)
                    return
                if path == "/api/push/answer":
                    res = cast_monitor.ingest_remote_answer(runs_root, run_id, str(body.get("answer") or ""))
                    self._send_json(200 if res.get("ok") else 400, res)
                    return
                if path == "/api/push/log":
                    res = cast_monitor.ingest_remote_log(runs_root, run_id, str(body.get("text") or ""))
                    self._send_json(200 if res.get("ok") else 400, res)
                    return
                self._send_json(404, {"ok": False, "error": "Not found"})
                return

            if not _is_origin_allowed(self.headers, bind_host):
                self._send_json(403, {"ok": False, "error": "Forbidden origin"})
                return
            length = int(self.headers.get("Content-Length") or "0")
            if length > 0:
                try:
                    self.rfile.read(min(length, 65536))
                except OSError:
                    pass

            if path == "/api/shutdown":
                if bind_host not in ("127.0.0.1", "localhost", "::1"):
                    self._send_json(403, {"ok": False, "error": "Remote shutdown disabled"})
                    return
                self._send_json(200, {"ok": True})
                stop_event.set()
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return

            if path == "/api/runs/clear":
                res = cast_monitor.clear_finished_runs(runs_root)
                self._send_json(200, res)
                return

            if path.startswith("/api/runs/"):
                rest = path[len("/api/runs/") :].strip("/")
                parts = rest.split("/")
                if len(parts) == 2:
                    run_id = urllib.parse.unquote(parts[0])
                    action = parts[1]
                    if action == "cancel":
                        res = cast_monitor.request_cancel(runs_root, run_id, by="web")
                        self._send_json(200 if res.get("ok") else 400, res)
                        return
                    if action == "delete":
                        res = cast_monitor.delete_run(runs_root, run_id)
                        self._send_json(200 if res.get("ok") else 400, res)
                        return

            self._send_json(404, {"ok": False, "error": "Not found"})

        def _handle_sse(self, qs: dict[str, list[str]]) -> None:
            selected_id = (qs.get("run") or [""])[0]
            after_raw = (qs.get("after") or ["0"])[0]
            last_seq = int(after_raw) if after_raw.isdigit() else 0

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            def push(event_name: str, payload: Any) -> bool:
                data = json.dumps(payload, ensure_ascii=False)
                frame = f"event: {event_name}\ndata: {data}\n\n".encode("utf-8")
                try:
                    self.wfile.write(frame)
                    self.wfile.flush()
                    return True
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return False

            last_runs_sig = ""
            last_meta_sig = ""
            last_ping = time.time()

            while not stop_event.is_set():
                runs = cast_monitor.list_runs(runs_root, limit=60)
                runs_sig = json.dumps(
                    [
                        (
                            r.get("run_id"),
                            r.get("status"),
                            r.get("phase"),
                            r.get("event_count"),
                            r.get("tool_count"),
                            len(r.get("changed_files") or []),
                            int(float(r.get("updated_at") or 0)),
                        )
                        for r in runs
                    ],
                    ensure_ascii=False,
                )
                if runs_sig != last_runs_sig:
                    last_runs_sig = runs_sig
                    if not push(
                        "runs",
                        {
                            "runs": runs,
                            "members": _read_config_members(config_file),
                            "auth_required": bool(auth_token),
                            "server_host": server_host_name,
                            "server_ts": time.time(),
                        },
                    ):
                        return

                target_id = selected_id or (runs[0]["run_id"] if runs else "")
                if target_id:
                    detail = cast_monitor.read_run(runs_root, target_id, after_seq=last_seq, max_events=300, include_answer=True)
                    if detail:
                        meta = detail["meta"]
                        meta_sig = json.dumps(
                            (
                                meta.get("run_id"),
                                meta.get("status"),
                                meta.get("phase"),
                                meta.get("event_count"),
                                meta.get("tool_count"),
                                meta.get("thought_chars"),
                                meta.get("output_chars"),
                                meta.get("changed_files"),
                                meta.get("plan"),
                                meta.get("usage"),
                                meta.get("error"),
                                meta.get("problems"),
                                meta.get("session"),
                                bool(detail.get("answer")),
                            ),
                            ensure_ascii=False,
                        )
                        if detail["events"] or meta_sig != last_meta_sig:
                            last_meta_sig = meta_sig
                            last_seq = int(detail["last_seq"])
                            if not push(
                                "delta",
                                {
                                    "run_id": target_id,
                                    "meta": meta,
                                    "events": detail["events"],
                                    "last_seq": last_seq,
                                    "answer": detail.get("answer") or "",
                                    "server_ts": time.time(),
                                },
                            ):
                                return

                now = time.time()
                if now - last_ping >= 15.0:
                    last_ping = now
                    try:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return

                time.sleep(0.35)

    return DashboardHandler


def serve_forever(
    config_file: str,
    *,
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    token: str = "",
) -> None:
    runs_root = cast_monitor.runs_dir(config_file)
    os.makedirs(runs_root, exist_ok=True)
    effective_token = token or os.environ.get("AGENT_CAST_WEB_TOKEN", "").strip()
    if host not in ("127.0.0.1", "localhost", "::1") and not effective_token:
        effective_token = secrets.token_urlsafe(24)
        print(f"[agent-cast] 公网监听已自动生成访问令牌：{effective_token}", file=sys.stderr, flush=True)
    stop_event = threading.Event()
    handler_cls = make_handler(config_file, runs_root, stop_event, bind_host=host, auth_token=effective_token)
    srv = _bind_server(port, handler_cls, host=host)
    actual_port = srv.server_address[1]
    url = f"http://127.0.0.1:{actual_port}" if host in ("127.0.0.1", "localhost", "0.0.0.0") else f"http://{host}:{actual_port}"
    info_path = cast_monitor.ui_server_info_path(config_file)
    cast_monitor.write_json_atomic_retry(
        info_path,
        {
            "url": url,
            "host": host,
            "port": actual_port,
            "pid": os.getpid(),
            "runs_root": os.path.realpath(runs_root),
            "auth_required": bool(effective_token),
            "started_at": time.time(),
        },
    )
    print(f"[agent-cast] Web 实时看板已监听 http://{host}:{actual_port}（runs: {runs_root}，鉴权：{'已开启' if effective_token else '关闭'}）", file=sys.stderr, flush=True)
    try:
        srv.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        srv.server_close()
        try:
            if os.path.isfile(info_path):
                with open(info_path, encoding="utf-8") as f:
                    cur = json.load(f)
                if cur.get("pid") == os.getpid():
                    os.remove(info_path)
        except Exception:
            pass


LOGIN_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Agent Cast 云端看板 · 登录</title>
<style>
* { box-sizing: border-box; }
body {
  margin: 0; min-height: 100vh; display: grid; place-items: center;
  background: #0c0f17; color: #eef2ff;
  font-family: system-ui, -apple-system, "Segoe UI", "Microsoft YaHei UI", sans-serif;
}
.card {
  width: min(400px, 92vw); padding: 28px 24px; border-radius: 16px;
  background: #121725; border: 1px solid rgba(148,163,184,0.2);
  box-shadow: 0 20px 50px rgba(0,0,0,0.45);
}
h1 { margin: 0 0 6px; font-size: 18px; display: flex; align-items: center; gap: 8px; }
p { margin: 0 0 18px; font-size: 13px; color: #94a3b8; }
input {
  width: 100%; padding: 10px 12px; border-radius: 9px; font-size: 14px;
  background: #1a2133; color: #eef2ff; border: 1px solid rgba(148,163,184,0.28);
  outline: none; margin-bottom: 12px;
}
input:focus { border-color: #60a5fa; }
button {
  width: 100%; padding: 10px 14px; border-radius: 9px; border: none; cursor: pointer;
  background: linear-gradient(135deg, #2563eb, #7c3aed); color: #fff;
  font-size: 14px; font-weight: 600;
}
.err { color: #f87171; font-size: 12px; margin-top: 10px; min-height: 18px; }
</style>
</head>
<body>
<form class="card" id="f">
  <h1>⚡ Agent Cast 实时监控</h1>
  <p>请输入云端看板访问令牌（Token）以查看实时任务进度与远程控制。</p>
  <input id="tok" type="password" placeholder="输入访问令牌…" autocomplete="current-password" autofocus required>
  <button type="submit">进入实时看板</button>
  <div class="err" id="err"></div>
</form>
<script>
document.getElementById('f').onsubmit = async (e) => {
  e.preventDefault();
  const err = document.getElementById('err');
  err.textContent = '';
  const token = document.getElementById('tok').value.trim();
  const res = await fetch('/api/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token }),
  });
  if (res.ok) { location.reload(); return; }
  const data = await res.json().catch(() => ({}));
  err.textContent = data.error || '验证失败';
};
</script>
</body>
</html>
"""


DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Agent Cast 实时监控看板</title>
<style>
:root {
  --bg: #0c0f17;
  --bg-2: #121725;
  --bg-3: #1a2133;
  --border: rgba(148, 163, 184, 0.16);
  --border-strong: rgba(148, 163, 184, 0.28);
  --text: #eef2ff;
  --text-2: #a5b4cf;
  --text-3: #6c7c99;
  --accent: #60a5fa;
  --accent-soft: rgba(96, 165, 250, 0.14);
  --green: #34d399;
  --green-soft: rgba(52, 211, 153, 0.14);
  --amber: #fbbf24;
  --amber-soft: rgba(251, 191, 36, 0.14);
  --red: #f87171;
  --red-soft: rgba(248, 113, 113, 0.14);
  --purple: #c084fc;
  --purple-soft: rgba(192, 132, 252, 0.14);
  --radius: 12px;
  --mono: ui-monospace, "Cascadia Code", "JetBrains Mono", Consolas, monospace;
  --sans: system-ui, -apple-system, "Segoe UI", "Microsoft YaHei UI", sans-serif;
}
html[data-theme="light"] {
  --bg: #f4f6fb;
  --bg-2: #ffffff;
  --bg-3: #eef2f9;
  --border: rgba(15, 23, 42, 0.10);
  --border-strong: rgba(15, 23, 42, 0.20);
  --text: #0f172a;
  --text-2: #475569;
  --text-3: #64748b;
  --accent: #2563eb;
  --accent-soft: rgba(37, 99, 235, 0.10);
  --green: #059669;
  --green-soft: rgba(5, 150, 105, 0.11);
  --amber: #d97706;
  --amber-soft: rgba(217, 119, 6, 0.12);
  --red: #dc2626;
  --red-soft: rgba(220, 38, 38, 0.10);
  --purple: #7c3aed;
  --purple-soft: rgba(124, 58, 237, 0.10);
}
* { box-sizing: border-box; }
html, body { margin: 0; height: 100%; background: var(--bg); color: var(--text); font-family: var(--sans); font-size: 13px; line-height: 1.5; }
button { font: inherit; color: inherit; cursor: pointer; background: none; border: none; }
.app { display: grid; grid-template-columns: 310px 1fr; height: 100vh; overflow: hidden; }
@media (max-width: 860px) {
  .app { grid-template-columns: 1fr; grid-template-rows: auto 1fr; }
  .sidebar { max-height: 36vh; border-right: none !important; border-bottom: 1px solid var(--border); }
}
.sidebar {
  background: var(--bg-2);
  border-right: 1px solid var(--border);
  display: flex;
  flex-direction: column;
  min-height: 0;
}
.brand {
  padding: 14px 16px 12px;
  border-bottom: 1px solid var(--border);
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.brand-left { display: flex; align-items: center; gap: 10px; min-width: 0; }
.logo {
  width: 28px; height: 28px; border-radius: 8px;
  background: linear-gradient(135deg, #3b82f6, #8b5cf6);
  display: grid; place-items: center; color: #fff; font-weight: 700; font-size: 14px; flex-shrink: 0;
}
.brand-title { font-weight: 700; font-size: 14px; letter-spacing: -0.01em; }
.conn { display: inline-flex; align-items: center; gap: 5px; font-size: 11px; color: var(--text-2); }
.dot { width: 8px; height: 8px; border-radius: 50%; background: var(--text-3); display: inline-block; flex-shrink: 0; }
.dot.live { background: var(--green); box-shadow: 0 0 0 3px var(--green-soft); animation: pulse 1.8s infinite; }
.dot.warn { background: var(--amber); }
.dot.err { background: var(--red); }
.dot.think { background: var(--purple); box-shadow: 0 0 0 3px var(--purple-soft); animation: pulse 1.6s infinite; }
.dot.tool { background: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft); animation: pulse 1.2s infinite; }
@keyframes pulse { 0%, 100% { opacity: 1; transform: scale(1); } 50% { opacity: .55; transform: scale(.86); } }

.side-controls {
  padding: 10px 12px;
  border-bottom: 1px solid var(--border);
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.filter-row { display: flex; gap: 4px; flex-wrap: wrap; }
.chip {
  padding: 3px 9px; border-radius: 999px; font-size: 11px;
  border: 1px solid var(--border); color: var(--text-2); background: transparent;
  transition: .15s;
}
.chip:hover { border-color: var(--border-strong); color: var(--text); }
.chip.active { background: var(--accent-soft); border-color: var(--accent); color: var(--accent); font-weight: 600; }
.toggle-row { display: flex; align-items: center; justify-content: space-between; font-size: 11px; color: var(--text-2); }
.toggle-row label { display: flex; align-items: center; gap: 6px; cursor: pointer; }

.run-list { flex: 1; overflow-y: auto; padding: 8px; display: flex; flex-direction: column; gap: 6px; }
.run-card {
  padding: 10px 11px; border-radius: 10px; border: 1px solid var(--border);
  background: transparent; text-align: left; transition: .15s; width: 100%;
  display: flex; flex-direction: column; gap: 5px;
}
.run-card:hover { background: var(--bg-3); border-color: var(--border-strong); }
.run-card.selected { background: var(--accent-soft); border-color: var(--accent); }
.run-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
.run-who { display: flex; align-items: center; gap: 7px; font-weight: 600; min-width: 0; }
.run-who span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.run-time { font-family: var(--mono); font-size: 11px; color: var(--text-2); flex-shrink: 0; }
.run-phase { font-size: 12px; color: var(--text-2); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.run-meta { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; font-size: 11px; color: var(--text-3); }
.badge {
  display: inline-flex; align-items: center; gap: 4px; padding: 1px 7px; border-radius: 999px;
  font-size: 11px; font-weight: 600; background: var(--bg-3); color: var(--text-2);
}
.badge.green { background: var(--green-soft); color: var(--green); }
.badge.blue { background: var(--accent-soft); color: var(--accent); }
.badge.purple { background: var(--purple-soft); color: var(--purple); }
.badge.amber { background: var(--amber-soft); color: var(--amber); }
.badge.red { background: var(--red-soft); color: var(--red); }

.side-footer {
  padding: 10px 12px; border-top: 1px solid var(--border);
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
}
.btn {
  padding: 5px 10px; border-radius: 8px; border: 1px solid var(--border);
  background: var(--bg-3); color: var(--text); font-size: 12px; font-weight: 500;
  display: inline-flex; align-items: center; gap: 5px; transition: .15s;
}
.btn:hover { border-color: var(--border-strong); }
.btn.danger { background: var(--red-soft); border-color: rgba(248,113,113,0.4); color: var(--red); }
.btn.danger:hover { background: var(--red); color: #fff; }
.btn.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
.btn.sm { padding: 3px 8px; font-size: 11px; }

.main { display: flex; flex-direction: column; min-width: 0; min-height: 0; overflow: hidden; }
.empty-state {
  margin: auto; max-width: 520px; text-align: center; padding: 32px 24px;
  background: var(--bg-2); border: 1px solid var(--border); border-radius: 16px;
}
.empty-state h2 { margin: 0 0 8px; font-size: 17px; }
.empty-state p { margin: 0 0 14px; color: var(--text-2); }
.member-grid { display: flex; flex-wrap: wrap; gap: 8px; justify-content: center; margin-top: 12px; }

.hero {
  padding: 14px 18px 12px; background: var(--bg-2); border-bottom: 1px solid var(--border);
  display: flex; flex-direction: column; gap: 10px; flex-shrink: 0;
}
.hero-row { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.hero-title { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.hero-title h1 { margin: 0; font-size: 16px; font-weight: 700; }
.hero-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.hero-phase { font-size: 13px; color: var(--text); font-weight: 500; }
.hero-sub { font-size: 11px; color: var(--text-3); font-family: var(--mono); word-break: break-all; }
.kpi-bar { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
.kpi {
  background: var(--bg-3); border: 1px solid var(--border); border-radius: 8px;
  padding: 4px 10px; font-size: 11px; display: inline-flex; align-items: center; gap: 6px;
}
.kpi b { font-family: var(--mono); font-size: 12px; color: var(--text); }
.stall-banner {
  padding: 8px 12px; border-radius: 9px; background: var(--amber-soft);
  border: 1px solid rgba(251, 191, 36, 0.35); color: var(--amber); font-size: 12px; font-weight: 500;
}
.err-banner {
  padding: 8px 12px; border-radius: 9px; background: var(--red-soft);
  border: 1px solid rgba(248, 113, 113, 0.35); color: var(--red); font-size: 12px; white-space: pre-wrap;
}
.task-box {
  background: var(--bg-3); border: 1px solid var(--border); border-radius: 8px;
  padding: 8px 10px; font-size: 12px; color: var(--text-2); white-space: pre-wrap; max-height: 140px; overflow-y: auto;
}
.plan-strip {
  background: var(--bg-3); border: 1px solid var(--border); border-radius: 8px;
  padding: 8px 10px; display: flex; flex-direction: column; gap: 4px;
}
.plan-item { display: flex; align-items: center; gap: 6px; font-size: 12px; }

.tabs {
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  padding: 0 18px; background: var(--bg-2); border-bottom: 1px solid var(--border); flex-shrink: 0;
  flex-wrap: wrap;
}
.tab-btns { display: flex; gap: 2px; }
.tab-btn {
  padding: 9px 12px; font-size: 12px; font-weight: 600; color: var(--text-2);
  border-bottom: 2px solid transparent; display: inline-flex; align-items: center; gap: 6px;
}
.tab-btn:hover { color: var(--text); }
.tab-btn.active { color: var(--accent); border-bottom-color: var(--accent); }
.tab-filters { display: flex; gap: 4px; padding: 6px 0; }

.content-wrap { flex: 1; min-height: 0; position: relative; overflow: hidden; display: flex; flex-direction: column; }
.scroll-pane { flex: 1; overflow-y: auto; padding: 14px 18px 28px; display: flex; flex-direction: column; gap: 8px; }

.ev {
  background: var(--bg-2); border: 1px solid var(--border); border-radius: 10px;
  padding: 9px 12px; display: flex; flex-direction: column; gap: 5px;
}
.ev.type-thought { border-left: 3px solid var(--purple); }
.ev.type-tool_start, .ev.type-tool_update { border-left: 3px solid var(--accent); }
.ev.type-tool_end { border-left: 3px solid var(--green); }
.ev.type-tool_end.is-err, .ev.type-error { border-left: 3px solid var(--red); background: var(--red-soft); }
.ev.type-files { border-left: 3px solid var(--amber); }
.ev.type-message { border-left: 3px solid var(--green); }
.ev.type-heartbeat { opacity: .68; padding: 6px 10px; background: transparent; border-style: dashed; }
.ev-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.ev-title { font-weight: 600; font-size: 12px; display: flex; align-items: center; gap: 6px; }
.ev-time { font-family: var(--mono); font-size: 11px; color: var(--text-3); flex-shrink: 0; }
.ev-body {
  font-size: 12px; color: var(--text-2); white-space: pre-wrap; word-break: break-word;
  margin: 0; font-family: var(--sans);
}
.ev-body.mono { font-family: var(--mono); font-size: 11.5px; background: var(--bg-3); padding: 7px 9px; border-radius: 6px; max-height: 220px; overflow-y: auto; }
.ev-body.clamped { display: -webkit-box; -webkit-line-clamp: 4; -webkit-box-orient: vertical; overflow: hidden; cursor: pointer; }

.file-row {
  padding: 8px 12px; border-radius: 8px; background: var(--bg-2); border: 1px solid var(--border);
  font-family: var(--mono); font-size: 12px; display: flex; align-items: center; justify-content: space-between; gap: 8px;
}
.answer-box {
  background: var(--bg-2); border: 1px solid var(--border); border-radius: 10px;
  padding: 14px 16px; white-space: pre-wrap; word-break: break-word; font-size: 13px; line-height: 1.65;
}
.log-box {
  background: #080b12; color: #cbd5e1; border: 1px solid var(--border); border-radius: 10px;
  padding: 12px 14px; font-family: var(--mono); font-size: 11.5px; white-space: pre-wrap; word-break: break-all;
  min-height: 260px;
}
.jump-btn {
  position: absolute; right: 20px; bottom: 16px; z-index: 10;
  background: var(--accent); color: #fff; padding: 6px 12px; border-radius: 999px;
  box-shadow: 0 6px 18px rgba(0,0,0,0.35); font-size: 12px; font-weight: 600; display: none;
}
.jump-btn.show { display: inline-flex; align-items: center; gap: 5px; }
.ov-wrap { flex: 1; overflow-y: auto; padding: 18px 20px 32px; display: flex; flex-direction: column; gap: 18px; }
.ov-stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(145px, 1fr)); gap: 10px; }
.stat-card {
  background: var(--bg-2); border: 1px solid var(--border); border-radius: 12px;
  padding: 12px 14px; display: flex; flex-direction: column; gap: 3px;
}
.stat-card .lbl { font-size: 11px; color: var(--text-3); }
.stat-card .val { font-size: 20px; font-weight: 700; font-family: var(--mono); }
.ov-sec-title { font-size: 13px; font-weight: 700; color: var(--text-2); margin: 0 0 8px; display: flex; align-items: center; gap: 8px; }
.ov-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(310px, 1fr)); gap: 10px; }
.collab-card {
  background: var(--bg-2); border: 1px solid var(--border); border-radius: 12px;
  padding: 12px 14px; display: flex; flex-direction: column; gap: 8px; transition: .15s;
}
.collab-card:hover { border-color: var(--accent); }
.collab-card.active { border-color: rgba(52, 211, 153, 0.45); box-shadow: 0 0 0 1px rgba(52, 211, 153, 0.14); }
.edge-line { display: flex; align-items: center; gap: 6px; font-weight: 700; font-size: 13px; flex-wrap: wrap; }
.edge-arrow { color: var(--accent); font-weight: 700; }
.proj-group {
  background: var(--bg-2); border: 1px solid var(--border); border-radius: 12px; overflow: hidden;
}
.proj-head {
  padding: 10px 14px; background: var(--bg-3); border-bottom: 1px solid var(--border);
  display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap;
}
.proj-rows { display: flex; flex-direction: column; }
.proj-row {
  padding: 9px 14px; border-bottom: 1px solid var(--border);
  display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
  cursor: pointer; transition: .12s; text-align: left; width: 100%;
}
.proj-row:last-child { border-bottom: none; }
.proj-row:hover { background: var(--accent-soft); }
</style>
</head>
<body>
<div class="app">
  <aside class="sidebar">
    <div class="brand">
      <div class="brand-left">
        <div class="logo">⚡</div>
        <div>
          <div class="brand-title">Agent Cast 监控</div>
          <div class="conn"><span id="connDot" class="dot"></span><span id="connText">连接中…</span></div>
        </div>
      </div>
      <span id="activeCountPill" class="badge">0 运行中</span>
    </div>
    <div class="side-controls">
      <button class="btn primary" id="btnOverview" style="width:100%;justify-content:center">📊 协作总览（全部 Agent）</button>
      <div class="filter-row" id="runFilters">
        <button class="chip active" data-rf="all">全部</button>
        <button class="chip" data-rf="active">运行中</button>
        <button class="chip" data-rf="done">已结束</button>
        <button class="chip" data-rf="error">异常</button>
      </div>
      <div class="toggle-row">
        <label><input type="checkbox" id="autoFollow" checked> 自动跟随新任务</label>
        <button class="btn sm" id="btnTheme">切换主题</button>
      </div>
    </div>
    <div class="run-list" id="runList"></div>
    <div class="side-footer">
      <button class="btn sm" id="btnClear">清空已结束</button>
      <div style="display:flex;align-items:center;gap:6px">
        <button class="btn sm" id="btnLogout" style="display:none">退出</button>
        <span style="font-size:11px;color:var(--text-3)">SSE 实时流</span>
      </div>
    </div>
  </aside>

  <main class="main" id="mainPane">
    <div class="empty-state" id="emptyState">
      <h2>还没有协作任务记录</h2>
      <p>在任意 AI 助手（Antigravity / Codex / Claude Code / DeepSeek Harness）中使用 <code>agent-cast</code> 调用其他 Agent 后，这里会自动实时展示思考过程、工具调用、改动文件与运行耗时。</p>
      <div class="member-grid" id="memberGrid"></div>
    </div>

    <div class="ov-wrap" id="overviewWrap" style="display:none"></div>

    <div id="detailWrap" style="display:none;flex-direction:column;height:100%;min-height:0">
      <header class="hero" id="heroCard"></header>
      <div class="tabs">
        <div class="tab-btns" id="tabBtns">
          <button class="tab-btn active" data-tab="timeline">实时过程 <span class="badge" id="cntEvents">0</span></button>
          <button class="tab-btn" data-tab="files">改动文件 <span class="badge" id="cntFiles">0</span></button>
          <button class="tab-btn" data-tab="output">最终回复</button>
          <button class="tab-btn" data-tab="log">原始日志</button>
        </div>
        <div class="tab-filters" id="evFilters">
          <button class="chip active" data-ef="all">全部</button>
          <button class="chip" data-ef="tool">工具</button>
          <button class="chip" data-ef="thought">思考</button>
          <button class="chip" data-ef="message">输出</button>
          <button class="chip" data-ef="files">文件</button>
        </div>
      </div>
      <div class="content-wrap">
        <div class="scroll-pane" id="paneTimeline"></div>
        <div class="scroll-pane" id="paneFiles" style="display:none"></div>
        <div class="scroll-pane" id="paneOutput" style="display:none"></div>
        <div class="scroll-pane" id="paneLog" style="display:none"></div>
        <button class="jump-btn" id="jumpBottom">↓ 回到最新</button>
      </div>
    </div>
  </main>
</div>

<script>
const $ = (id) => document.getElementById(id);
const params = new URLSearchParams(location.search);

const state = {
  runs: [],
  members: [],
  viewMode: params.get('run') ? 'detail' : 'overview',
  selectedId: params.get('run') || '',
  runFilter: 'all',
  eventFilter: 'all',
  tab: 'timeline',
  autoFollow: true,
  showTask: false,
  confirmCancelId: '',
  meta: null,
  events: [],
  lastSeq: 0,
  answer: '',
  rawLog: '',
  rawLogPath: '',
  es: null,
  pinnedBottom: true,
};

// Theme setup
(function initTheme() {
  const saved = localStorage.getItem('agent-cast-theme');
  if (saved) document.documentElement.dataset.theme = saved;
  else if (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches) {
    document.documentElement.dataset.theme = 'light';
  }
})();
$('btnTheme').onclick = () => {
  const next = document.documentElement.dataset.theme === 'light' ? 'dark' : 'light';
  document.documentElement.dataset.theme = next;
  localStorage.setItem('agent-cast-theme', next);
};

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function fmtDur(sec) {
  const s = Math.max(0, Math.floor(sec || 0));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  return h > 0 ? `${String(h).padStart(2,'0')}:${String(m).padStart(2,'0')}:${String(r).padStart(2,'0')}` : `${String(m).padStart(2,'0')}:${String(r).padStart(2,'0')}`;
}

function fmtClock(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  return d.toTimeString().slice(0, 8);
}

function statusMeta(st) {
  const map = {
    starting: ['启动中', 'blue', 'live'],
    running: ['运行中', 'green', 'live'],
    thinking: ['思考中', 'purple', 'think'],
    tool: ['调用工具', 'blue', 'tool'],
    writing: ['正在输出', 'green', 'live'],
    completed: ['已完成', 'green', ''],
    warning: ['护栏告警', 'amber', 'warn'],
    failed: ['失败', 'red', 'err'],
    cancelled: ['已中止', 'amber', 'warn'],
    timeout: ['已超时', 'red', 'err'],
  };
  return map[st] || [st || '未知', '', ''];
}

function liveElapsed(meta) {
  if (!meta) return 0;
  if (meta.active && meta.started_at) return Math.max(0, Date.now() / 1000 - meta.started_at);
  return meta.elapsed_sec || 0;
}

function liveIdle(meta) {
  if (!meta || !meta.active) return 0;
  const last = meta.last_activity_at || meta.updated_at || meta.started_at;
  return last ? Math.max(0, Date.now() / 1000 - last) : 0;
}

function renderRunList() {
  const activeCount = state.runs.filter((r) => r.active).length;
  const pill = $('activeCountPill');
  pill.textContent = `${activeCount} 运行中`;
  pill.className = 'badge' + (activeCount > 0 ? ' green' : '');

  const filtered = state.runs.filter((r) => {
    if (state.runFilter === 'active') return r.active;
    if (state.runFilter === 'done') return !r.active;
    if (state.runFilter === 'error') return ['failed', 'timeout', 'warning', 'cancelled'].includes(r.status);
    return true;
  });

  if (!state.runs.length) {
    $('runList').innerHTML = '<div style="padding:18px;text-align:center;color:var(--text-3)">暂无任务</div>';
    $('emptyState').style.display = 'block';
    $('overviewWrap').style.display = 'none';
    $('detailWrap').style.display = 'none';
    $('memberGrid').innerHTML = state.members.map((m) => `<span class="badge">${esc(m.short)} (${esc(m.id)})</span>`).join('');
    return;
  }

  $('emptyState').style.display = 'none';
  if (state.viewMode === 'overview') {
    $('overviewWrap').style.display = 'flex';
    $('detailWrap').style.display = 'none';
    renderOverview();
  } else {
    $('overviewWrap').style.display = 'none';
    $('detailWrap').style.display = 'flex';
  }
  if ($('btnOverview')) $('btnOverview').className = state.viewMode === 'overview' ? 'btn primary' : 'btn';

  $('runList').innerHTML = filtered.map((r) => {
    const [label, color, dotCls] = statusMeta(r.status);
    const sel = (state.viewMode === 'detail' && r.run_id === state.selectedId) ? ' selected' : '';
    const dur = fmtDur(liveElapsed(r));
    const caller = r.caller_label || r.caller || '主助手';
    return `<button class="run-card${sel}" data-id="${esc(r.run_id)}">
      <div class="run-top">
        <div class="run-who"><span class="dot ${dotCls}"></span><span>${esc(caller)} → ${esc(r.short || r.member)}</span></div>
        <span class="run-time" data-timer="${esc(r.run_id)}">${dur}</span>
      </div>
      <div class="run-phase">${esc(r.scene_name || r.scene)} · ${esc(r.phase || label)}</div>
      <div class="run-meta">
        <span class="badge ${color}">${esc(label)}</span>
        <span class="badge">${r.remote ? '💻 ' + esc(r.host_name || '远程') : '🖥️ 本机'}</span>
        <span>${r.tool_count || 0} 工具</span>
        ${(r.changed_files && r.changed_files.length) ? `<span>${r.changed_files.length} 文件</span>` : ''}
        <span>${fmtClock(r.started_at)}</span>
      </div>
    </button>`;
  }).join('') || '<div style="padding:18px;text-align:center;color:var(--text-3)">该筛选下无记录</div>';

  $('runList').querySelectorAll('.run-card').forEach((btn) => {
    btn.onclick = () => selectRun(btn.dataset.id, false);
  });
}

function renderOverview() {
  const wrap = $('overviewWrap');
  const runs = state.runs || [];
  const activeRuns = runs.filter((r) => r.active);
  const membersUsed = new Set(runs.map((r) => r.short || r.member));
  const totalTools = runs.reduce((a, r) => a + (r.tool_count || 0), 0);
  const totalFiles = runs.reduce((a, r) => a + ((r.changed_files && r.changed_files.length) || 0), 0);

  const byFolder = new Map();
  for (const r of runs) {
    const key = r.folder || '(未知目录)';
    if (!byFolder.has(key)) byFolder.set(key, []);
    byFolder.get(key).push(r);
  }

  const activeHtml = activeRuns.length
    ? `<div class="ov-grid">${activeRuns.map((r) => {
        const [stLabel, stColor, dotCls] = statusMeta(r.status);
        const caller = r.caller_label || r.caller || '主助手';
        const idle = liveIdle(r);
        return `<div class="collab-card active">
          <div class="run-top">
            <div class="edge-line">
              <span class="dot ${dotCls}"></span>
              <span>${esc(caller)}</span><span class="edge-arrow">→</span><span>${esc(r.short || r.member)}</span>
              <span class="badge ${stColor}">${esc(stLabel)}</span>
            </div>
            <span class="run-time" data-timer="${esc(r.run_id)}">${fmtDur(liveElapsed(r))}</span>
          </div>
          <div style="font-size:12px;color:var(--text)">${esc(r.scene_name || r.scene)} · ${esc(r.phase || '')}</div>
          <div class="hero-sub">${esc(r.folder_name || r.folder || '')} · ${r.remote ? '💻 ' + esc(r.host_name || '远程') : '🖥️ 本机'}${idle >= 120 ? ` · ⚠ 已静默 ${fmtDur(idle)}` : ''}</div>
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-top:2px">
            <div class="run-meta"><span>🔧 ${r.tool_count || 0}</span><span>📄 ${(r.changed_files || []).length}</span></div>
            <div style="display:flex;gap:6px">
              <button class="btn sm primary" data-open="${esc(r.run_id)}">查看过程</button>
              <button class="btn sm danger" data-stop="${esc(r.run_id)}">停止</button>
            </div>
          </div>
        </div>`;
      }).join('')}</div>`
    : `<div class="collab-card" style="color:var(--text-3);text-align:center">当前没有运行中的 Agent。每当任意主助手调用 <code>agent-cast</code> 时，所有并行协作卡片会自动出现在这里。</div>`;

  const groupsHtml = Array.from(byFolder.entries()).map(([folder, list]) => {
    const fname = (list[0] && list[0].folder_name) || folder;
    const actors = Array.from(new Set(list.map((r) => r.short || r.member)));
    const rows = list.map((r) => {
      const [stLabel, stColor, dotCls] = statusMeta(r.status);
      const caller = r.caller_label || r.caller || '主助手';
      const rnd = (r.round && r.round > 1) ? `第 ${r.round} 轮` : '';
      return `<button class="proj-row" data-open="${esc(r.run_id)}">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <span class="dot ${dotCls}"></span>
          <b>${esc(caller)} → ${esc(r.short || r.member)}</b>
          <span class="badge">${esc(r.scene_name || r.scene)}${rnd ? ' · ' + rnd : ''}</span>
          <span class="badge ${stColor}">${esc(stLabel)}</span>
          <span class="badge">${r.remote ? '💻 ' + esc(r.host_name || '远程') : '🖥️ 本机'}</span>
          <span style="color:var(--text-2);font-size:12px">${esc(r.phase || '')}</span>
        </div>
        <div class="run-meta">
          <span>🔧 ${r.tool_count || 0}</span>
          <span>📄 ${(r.changed_files || []).length}</span>
          <span class="run-time" data-timer="${esc(r.run_id)}">${fmtDur(liveElapsed(r))}</span>
          <span>${fmtClock(r.started_at)}</span>
        </div>
      </button>`;
    }).join('');
    return `<div class="proj-group">
      <div class="proj-head">
        <div><b>📁 ${esc(fname)}</b> <span class="hero-sub" style="margin-left:6px">${esc(folder)}</span></div>
        <div class="run-meta"><span>参与：${esc(actors.join('、'))}</span><span>共 ${list.length} 次协作</span></div>
      </div>
      <div class="proj-rows">${rows}</div>
    </div>`;
  }).join('');

  wrap.innerHTML = `
    <div class="ov-stats">
      <div class="stat-card"><span class="lbl">并行运行中</span><span class="val" style="color:var(--green)">${activeRuns.length}</span></div>
      <div class="stat-card"><span class="lbl">累计协作次数</span><span class="val">${runs.length}</span></div>
      <div class="stat-card"><span class="lbl">参与 Agent</span><span class="val">${membersUsed.size}</span></div>
      <div class="stat-card"><span class="lbl">累计工具调用</span><span class="val">${totalTools}</span></div>
      <div class="stat-card"><span class="lbl">累计改动文件</span><span class="val">${totalFiles}</span></div>
    </div>
    <div>
      <h3 class="ov-sec-title">⚡ 正在协作中的 Agent（${activeRuns.length}）</h3>
      ${activeHtml}
    </div>
    <div style="display:flex;flex-direction:column;gap:10px">
      <h3 class="ov-sec-title">🗂️ 按项目目录汇总协作脉络（${byFolder.size} 个目录）</h3>
      ${groupsHtml}
    </div>
  `;

  wrap.querySelectorAll('[data-open]').forEach((btn) => {
    btn.onclick = () => selectRun(btn.dataset.open, false);
  });
  wrap.querySelectorAll('[data-stop]').forEach((btn) => {
    btn.onclick = async (e) => {
      e.stopPropagation();
      await fetch(`/api/runs/${encodeURIComponent(btn.dataset.stop)}/cancel`, { method: 'POST' });
    };
  });
}

function renderHero() {
  const m = state.meta;
  if (!m) return;
  const [stLabel, stColor, dotCls] = statusMeta(m.status);
  const elapsed = liveElapsed(m);
  const idle = liveIdle(m);
  const idleWarn = m.active && idle >= 120;
  const idleMild = m.active && idle >= 45 && idle < 120;
  const usage = m.usage || {};
  const tokParts = [];
  if (usage.input_tokens) tokParts.push(`入 ${usage.input_tokens.toLocaleString()}`);
  if (usage.cached_input_tokens) tokParts.push(`缓存 ${usage.cached_input_tokens.toLocaleString()}`);
  if (usage.output_tokens) tokParts.push(`出 ${usage.output_tokens.toLocaleString()}`);
  if (usage.cost_usd != null) tokParts.push(`$${Number(usage.cost_usd).toFixed(4)}`);

  const cancelBtn = m.active
    ? (state.confirmCancelId === m.run_id
      ? `<button class="btn danger" id="btnConfirmCancel">确认立即停止？</button><button class="btn" id="btnAbortCancel">取消</button>`
      : `<button class="btn danger" id="btnCancel">🛑 停止任务</button>`)
    : `<button class="btn" id="btnDelete">删除记录</button>`;

  let planHtml = '';
  if (m.plan && m.plan.length) {
    planHtml = `<div class="plan-strip"><div style="font-size:11px;font-weight:700;color:var(--text-2)">执行计划</div>` +
      m.plan.map((p) => {
        const icon = (p.status === 'completed' || p.status === 'done') ? '✅' : (p.status === 'in_progress' ? '🔄' : '⬜');
        return `<div class="plan-item"><span>${icon}</span><span>${esc(p.content)}</span></div>`;
      }).join('') + `</div>`;
  }

  $('heroCard').innerHTML = `
    <div class="hero-row">
      <div>
        <div class="hero-title">
          <span class="dot ${dotCls}"></span>
          <h1>${esc(m.caller_label || m.caller || '主助手')} → ${esc(m.short || m.member)} · ${esc(m.scene_name || m.scene)}</h1>
          <span class="badge ${stColor}">${esc(stLabel)}</span>
          <span class="badge">${m.remote ? '💻 远程推送 · ' + esc(m.host_name || 'PC') : '🖥️ 本机直跑'}</span>
          <span class="badge">${m.write ? '可改目录' : '只看不改'}</span>
          ${m.model ? `<span class="badge">${esc(m.model)}</span>` : ''}
          ${m.effort ? `<span class="badge">深度 ${esc(m.effort)}</span>` : ''}
        </div>
        <div class="hero-phase" style="margin-top:4px">${esc(m.phase || '')}</div>
        <div class="hero-sub">目录：${esc(m.folder || '')}${m.session ? ` ｜ 会话：${esc(m.session)}` : ''}</div>
      </div>
      <div class="hero-actions">
        <button class="btn" id="btnToggleTask">${state.showTask ? '隐藏任务' : '查看任务'}</button>
        ${cancelBtn}
      </div>
    </div>
    <div class="kpi-bar">
      <div class="kpi">已用时 <b id="heroElapsed">${fmtDur(elapsed)}</b></div>
      ${m.active ? `<div class="kpi" style="${idleWarn ? 'border-color:var(--red);color:var(--red)' : (idleMild ? 'border-color:var(--amber);color:var(--amber)' : '')}">最近活动 <b id="heroIdle">${fmtDur(idle)}前</b></div>` : ''}
      <div class="kpi">工具调用 <b>${m.tool_count || 0}</b></div>
      <div class="kpi">改动文件 <b>${(m.changed_files || []).length}</b></div>
      <div class="kpi">事件 <b>${m.event_count || state.events.length}</b></div>
      ${tokParts.length ? `<div class="kpi">用量 <b>${esc(tokParts.join(' · '))}</b></div>` : ''}
    </div>
    ${idleWarn ? `<div class="stall-banner">⚠ 已静默 ${fmtDur(idle)}（超过 2 分钟无新事件），可能在深度思考、等待 API 响应，或子进程已卡住；你可以查看「原始日志」确认，或点击「停止任务」。</div>` : ''}
    ${m.error ? `<div class="err-banner">错误：${esc(m.error)}</div>` : ''}
    ${(m.problems && m.problems.length) ? `<div class="stall-banner">护栏提醒：${esc(m.problems.join('；'))}</div>` : ''}
    ${state.showTask && m.task_preview ? `<div class="task-box">${esc(m.task_preview)}</div>` : ''}
    ${planHtml}
  `;

  $('cntEvents').textContent = state.events.length;
  $('cntFiles').textContent = (m.changed_files || []).length;

  $('btnToggleTask').onclick = () => { state.showTask = !state.showTask; renderHero(); };
  if ($('btnCancel')) $('btnCancel').onclick = () => { state.confirmCancelId = m.run_id; renderHero(); };
  if ($('btnAbortCancel')) $('btnAbortCancel').onclick = () => { state.confirmCancelId = ''; renderHero(); };
  if ($('btnConfirmCancel')) $('btnConfirmCancel').onclick = async () => {
    state.confirmCancelId = '';
    await fetch(`/api/runs/${encodeURIComponent(m.run_id)}/cancel`, { method: 'POST' });
    renderHero();
  };
  if ($('btnDelete')) $('btnDelete').onclick = async () => {
    await fetch(`/api/runs/${encodeURIComponent(m.run_id)}/delete`, { method: 'POST' });
    state.selectedId = '';
    state.meta = null;
    state.events = [];
    connectSSE();
  };
}

function eventMatchesFilter(ev) {
  if (state.eventFilter === 'all') return true;
  if (state.eventFilter === 'tool') return ['tool_start', 'tool_update', 'tool_end', 'permission'].includes(ev.type);
  if (state.eventFilter === 'thought') return ev.type === 'thought';
  if (state.eventFilter === 'message') return ev.type === 'message' || ev.type === 'done';
  if (state.eventFilter === 'files') return ev.type === 'files';
  return true;
}

function eventIcon(type, meta) {
  if (type === 'thought') return '💭';
  if (type === 'tool_start') return '🔧';
  if (type === 'tool_update') return '⚙️';
  if (type === 'tool_end') return (meta && meta.ok === false) ? '❌' : '✅';
  if (type === 'permission') return '🔓';
  if (type === 'plan') return '📋';
  if (type === 'message') return '💬';
  if (type === 'files') return '📝';
  if (type === 'usage') return '📊';
  if (type === 'stderr') return '🖥️';
  if (type === 'heartbeat') return '💓';
  if (type === 'error') return '🚨';
  if (type === 'done') return '🏁';
  return '⚡';
}

function renderTimeline() {
  const pane = $('paneTimeline');
  const list = state.events.filter(eventMatchesFilter);
  if (!list.length) {
    pane.innerHTML = '<div style="padding:24px;text-align:center;color:var(--text-3)">等待实时事件…</div>';
    return;
  }
  pane.innerHTML = list.map((ev) => {
    const isErr = ev.type === 'error' || (ev.type === 'tool_end' && ev.meta && ev.meta.ok === false);
    const mono = ['tool_start', 'tool_update', 'tool_end', 'stderr'].includes(ev.type);
    const body = ev.detail
      ? `<pre class="ev-body${mono ? ' mono' : ''}${(!mono && ev.detail.length > 260) ? ' clamped' : ''}" onclick="this.classList.toggle('clamped')">${esc(ev.detail)}</pre>`
      : '';
    return `<div class="ev type-${esc(ev.type)}${isErr ? ' is-err' : ''}">
      <div class="ev-head">
        <div class="ev-title"><span>${eventIcon(ev.type, ev.meta)}</span><span>${esc(ev.title || ev.type)}</span></div>
        <span class="ev-time">#${ev.seq} · ${fmtClock(ev.ts)}</span>
      </div>
      ${body}
    </div>`;
  }).join('');

  if (state.pinnedBottom) {
    pane.scrollTop = pane.scrollHeight;
  }
}

function renderFiles() {
  const m = state.meta;
  const pane = $('paneFiles');
  const files = (m && m.changed_files) || [];
  const warn = (m && !m.write && files.length)
    ? `<div class="err-banner">⚠ 警告：当前为只读场景「${esc(m.scene_name)}」，但检测到目录中有文件变动！</div>`
    : '';
  if (!files.length) {
    pane.innerHTML = warn + '<div style="padding:24px;text-align:center;color:var(--text-3)">暂未检测到工作目录文件变动</div>';
    return;
  }
  pane.innerHTML = warn + files.map((f) => `<div class="file-row"><span>📄 ${esc(f)}</span></div>`).join('');
}

function renderOutput() {
  const pane = $('paneOutput');
  const text = state.answer || (state.meta && state.meta.answer_preview) || '';
  if (!text) {
    pane.innerHTML = '<div style="padding:24px;text-align:center;color:var(--text-3)">任务完成后将在此显示完整回复内容</div>';
    return;
  }
  pane.innerHTML = `<div style="display:flex;justify-content:flex-end"><button class="btn sm" id="btnCopyAns">复制回复</button></div><div class="answer-box">${esc(text)}</div>`;
  $('btnCopyAns').onclick = () => navigator.clipboard && navigator.clipboard.writeText(text);
}

async function loadRawLog() {
  if (!state.selectedId) return;
  const pane = $('paneLog');
  pane.innerHTML = '<div style="color:var(--text-3)">正在加载原始日志…</div>';
  try {
    const res = await fetch(`/api/runs/${encodeURIComponent(state.selectedId)}/log`);
    const data = await res.json();
    state.rawLog = data.text || data.error || '（日志为空）';
    state.rawLogPath = data.log_path || '';
  } catch (e) {
    state.rawLog = '读取日志失败：' + e.message;
  }
  pane.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
      <span class="hero-sub">${esc(state.rawLogPath)}</span>
      <button class="btn sm" id="btnRefreshLog">刷新日志</button>
    </div>
    <div class="log-box">${esc(state.rawLog || '（暂无输出）')}</div>`;
  $('btnRefreshLog').onclick = loadRawLog;
}

function switchTab(tab) {
  state.tab = tab;
  $('tabBtns').querySelectorAll('.tab-btn').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab));
  $('evFilters').style.display = tab === 'timeline' ? 'flex' : 'none';
  $('paneTimeline').style.display = tab === 'timeline' ? 'flex' : 'none';
  $('paneFiles').style.display = tab === 'files' ? 'flex' : 'none';
  $('paneOutput').style.display = tab === 'output' ? 'flex' : 'none';
  $('paneLog').style.display = tab === 'log' ? 'flex' : 'none';
  if (tab === 'log') loadRawLog();
  if (tab === 'files') renderFiles();
  if (tab === 'output') renderOutput();
}

function selectRun(runId, fromAuto) {
  if (!runId) return;
  const changed = runId !== state.selectedId;
  state.viewMode = 'detail';
  state.selectedId = runId;
  if (changed) {
    state.events = [];
    state.lastSeq = 0;
    state.answer = '';
    state.confirmCancelId = '';
    state.pinnedBottom = true;
  }
  if (!fromAuto) {
    const u = new URL(location.href);
    u.searchParams.set('run', runId);
    history.replaceState(null, '', u.toString());
  }
  renderRunList();
  if (changed) connectSSE();
}

function connectSSE() {
  if (state.es) { state.es.close(); state.es = null; }
  const q = new URLSearchParams();
  if (state.selectedId) q.set('run', state.selectedId);
  if (state.lastSeq) q.set('after', String(state.lastSeq));
  const es = new EventSource('/api/stream?' + q.toString());
  state.es = es;

  es.onopen = () => {
    $('connDot').className = 'dot live';
    $('connText').textContent = '已实时连接';
  };
  es.onerror = () => {
    $('connDot').className = 'dot warn';
    $('connText').textContent = '重连中…';
  };

  es.addEventListener('runs', (e) => {
    const d = JSON.parse(e.data);
    state.runs = d.runs || [];
    state.members = d.members || [];
    if ($('btnLogout')) $('btnLogout').style.display = d.auth_required ? 'inline-flex' : 'none';
    if (!state.selectedId && state.runs.length) {
      state.selectedId = state.runs[0].run_id;
      connectSSE();
      return;
    }
    if (state.autoFollow && state.runs.length) {
      const newestActive = state.runs.find((r) => r.active);
      if (newestActive && newestActive.run_id !== state.selectedId && (!state.meta || !state.meta.active)) {
        selectRun(newestActive.run_id, true);
        return;
      }
    }
    renderRunList();
  });

  es.addEventListener('delta', (e) => {
    const d = JSON.parse(e.data);
    if (state.selectedId && d.run_id !== state.selectedId) return;
    if (!state.selectedId) state.selectedId = d.run_id;
    state.meta = d.meta;
    if (d.events && d.events.length) {
      for (const ev of d.events) {
        if (ev.seq > state.lastSeq) {
          state.events.push(ev);
          state.lastSeq = ev.seq;
        }
      }
    }
    if (d.answer) state.answer = d.answer;
    renderHero();
    renderTimeline();
    if (state.tab === 'files') renderFiles();
    if (state.tab === 'output') renderOutput();
  });
}

// Wire controls
if ($('btnOverview')) {
  $('btnOverview').onclick = () => {
    state.viewMode = 'overview';
    const u = new URL(location.href);
    u.searchParams.delete('run');
    history.replaceState(null, '', u.toString());
    renderRunList();
  };
}
$('runFilters').querySelectorAll('.chip').forEach((b) => {
  b.onclick = () => {
    state.runFilter = b.dataset.rf;
    $('runFilters').querySelectorAll('.chip').forEach((x) => x.classList.toggle('active', x === b));
    renderRunList();
  };
});
$('evFilters').querySelectorAll('.chip').forEach((b) => {
  b.onclick = () => {
    state.eventFilter = b.dataset.ef;
    $('evFilters').querySelectorAll('.chip').forEach((x) => x.classList.toggle('active', x === b));
    renderTimeline();
  };
});
$('tabBtns').querySelectorAll('.tab-btn').forEach((b) => {
  b.onclick = () => switchTab(b.dataset.tab);
});
$('autoFollow').onchange = (e) => { state.autoFollow = e.target.checked; };
$('btnClear').onclick = async () => {
  await fetch('/api/runs/clear', { method: 'POST' });
  connectSSE();
};
if ($('btnLogout')) {
  $('btnLogout').onclick = async () => {
    await fetch('/api/logout', { method: 'POST' });
    location.reload();
  };
}
$('paneTimeline').onscroll = () => {
  const p = $('paneTimeline');
  const nearBottom = (p.scrollHeight - p.scrollTop - p.clientHeight) < 48;
  state.pinnedBottom = nearBottom;
  $('jumpBottom').classList.toggle('show', !nearBottom && state.tab === 'timeline');
};
$('jumpBottom').onclick = () => {
  state.pinnedBottom = true;
  const p = $('paneTimeline');
  p.scrollTop = p.scrollHeight;
  $('jumpBottom').classList.remove('show');
};

// Live 1s ticking timers
let lastIdleBucket = 0;
setInterval(() => {
  if (state.meta && state.meta.active) {
    const el = $('heroElapsed');
    if (el) el.textContent = fmtDur(liveElapsed(state.meta));
    const idle = liveIdle(state.meta);
    const idleEl = $('heroIdle');
    if (idleEl) idleEl.textContent = fmtDur(idle) + '前';
    const bucket = idle >= 120 ? 2 : (idle >= 45 ? 1 : 0);
    if (bucket !== lastIdleBucket) {
      lastIdleBucket = bucket;
      renderHero();
    }
  }
  for (const r of state.runs) {
    if (!r.active) continue;
    const node = document.querySelector(`[data-timer="${CSS.escape(r.run_id)}"]`);
    if (node) node.textContent = fmtDur(liveElapsed(r));
  }
}, 1000);

connectSSE();
</script>
</body>
</html>
"""


def main() -> None:
    parser = argparse.ArgumentParser(description="agent-cast local/cloud Web Live Dashboard")
    parser.add_argument("--serve", action="store_true", help="Run HTTP+SSE server in foreground")
    parser.add_argument("--config", default=os.environ.get("AGENT_CAST_CONFIG") or os.path.expanduser("~/.config/agent-cast/config.json"))
    parser.add_argument("--host", default=os.environ.get("AGENT_CAST_WEB_HOST") or "127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("AGENT_CAST_WEB_PORT") or DEFAULT_PORT))
    parser.add_argument("--token", default=os.environ.get("AGENT_CAST_WEB_TOKEN") or "", help="Access token for remote/public deployment")
    parser.add_argument("--open", action="store_true", help="Ensure server is running and open browser")
    parser.add_argument("--stop", action="store_true", help="Stop background server")
    parser.add_argument("--run", default="", help="Optional run_id to focus")
    args = parser.parse_args()
    if args.stop:
        stop_server(args.config)
        return
    if args.serve:
        serve_forever(args.config, host=args.host, port=args.port, token=args.token)
        return
    info = ensure_server(args.config, port=args.port, open_browser=args.open, run_id=args.run)
    print(info.get("run_url") or info.get("url"))


if __name__ == "__main__":
    main()
