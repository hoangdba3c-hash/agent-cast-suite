#!/usr/bin/env python3
"""Windowless desktop launcher for Agent Cast Live Monitor.

Double-click via Windows Desktop shortcut (`pythonw.exe launch_monitor.pyw`):
1. Ensures the local 127.0.0.1:18429 monitor server is running (reusing Antigravity's
   persistent server if open, or starting cast_web.py silently in background).
2. Opens the dashboard in a clean standalone app window (Edge/Chrome --app mode),
   falling back to the default browser.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import webbrowser

HERE = os.path.dirname(os.path.realpath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import cast_monitor  # noqa: E402
import cast_web  # noqa: E402


def find_app_browser() -> str | None:
    pf86 = os.environ.get("PROGRAMFILES(X86)") or r"C:\Program Files (x86)"
    pf = os.environ.get("PROGRAMFILES") or r"C:\Program Files"
    local = os.environ.get("LOCALAPPDATA") or ""
    candidates = [
        os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
        os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(local, "Google", "Chrome", "Application", "chrome.exe"),
        shutil.which("msedge") or "",
        shutil.which("chrome") or "",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def show_error(msg: str) -> None:
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, msg, "Agent Cast 实时监控", 0x10)
            return
        except Exception:
            pass
    print(msg, file=sys.stderr)


def open_standalone(url: str) -> str:
    browser = find_app_browser()
    if browser:
        kwargs = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            kwargs["creationflags"] = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        subprocess.Popen([browser, f"--app={url}", "--window-size=1280,840"], **kwargs)
        return browser
    webbrowser.open(url, new=2)
    return "default-browser"


def main() -> int:
    dry_run = "--dry-run" in sys.argv[1:]
    config_file = os.environ.get("AGENT_CAST_CONFIG") or os.path.expanduser("~/.config/agent-cast/config.json")
    prefs = cast_monitor.load_ui_prefs(config_file)
    port = int(prefs.get("port") or 18429)
    try:
        info = cast_web.ensure_server(config_file, port=port, open_browser=False)
        url = str(info.get("url") or f"http://127.0.0.1:{port}")
        if dry_run:
            print(f"URL={url}")
            print(f"BROWSER={find_app_browser() or 'default-browser'}")
            return 0
        open_standalone(url)
        return 0
    except Exception as err:
        if dry_run:
            print(f"ERROR={err}", file=sys.stderr)
            return 1
        show_error(f"无法启动 Agent Cast 监控看板：\n{err}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
