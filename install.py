"""Unified Windows/cross-platform installer for Agent Cast Suite (Skill + Antigravity Monitor Plugin).
Standard library only. No credentials included.
"""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parent
REQUIRED_SKILL = [
    'SKILL.md', 'cast.py', 'cast_monitor.py', 'cast_web.py',
    'launch_monitor.pyw', 'agent-cast.ico', 'agents.json', 'references/extend.md',
    'scenes/ask.md', 'scenes/check.md', 'scenes/plan.md', 'scenes/review.md', 'scenes/work.md',
]
REQUIRED_PLUGIN = [
    'plugin.json', 'mcp_config.json', 'server/mcp-server.mjs',
    'server/dashboard.html', 'dist/monitor-app.html', 'rules/AGENTS.md',
]


def verify():
    manifest = json.loads((ROOT / 'manifest.json').read_text(encoding='utf-8'))
    for relative, expected in manifest['sha256'].items():
        path = ROOT / relative
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise RuntimeError('安装包文件缺失或校验失败：' + relative)
    for relative in REQUIRED_SKILL:
        if not (ROOT / 'payload' / 'agent-cast' / relative).is_file():
            raise RuntimeError('缺少必要技能文件：' + relative)
    for relative in REQUIRED_PLUGIN:
        if not (ROOT / 'payload' / 'agent-cast-monitor' / relative).is_file():
            raise RuntimeError('缺少必要插件文件：' + relative)
    print('安装包完整性校验通过（含 agent-cast 技能与 agent-cast-monitor 插件）。', flush=True)


def install_copy(source, target, backups):
    target.parent.mkdir(parents=True, exist_ok=True)
    is_reparse = target.exists() and bool(getattr(target.lstat(), 'st_file_attributes', 0) & 0x400)
    if target.is_symlink() or is_reparse:
        raise RuntimeError('安装目标是链接，为避免改动链接指向的文件，请先手动处理：' + str(target))
    if target.exists() and not target.is_dir():
        raise RuntimeError('安装目标不是文件夹：' + str(target))
    temporary = target.parent / ('.agent-cast-install-' + uuid.uuid4().hex)
    previous = None
    try:
        shutil.copytree(source, temporary, ignore=shutil.ignore_patterns('__pycache__', 'node_modules', '*.pyc'))
        if target.exists():
            backups.mkdir(parents=True, exist_ok=True)
            previous = backups / (target.name + '-' + uuid.uuid4().hex[:8])
            print('原版本备份：' + str(previous), flush=True)
            target.rename(previous)
        try:
            temporary.rename(target)
        except Exception:
            if previous is not None and not target.exists():
                previous.rename(target)
            raise
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    print('已安装：' + str(target), flush=True)


def create_desktop_shortcut(target):
    if os.name != 'nt':
        return
    launcher = target / 'launch_monitor.pyw'
    icon = target / 'agent-cast.ico'
    if not launcher.is_file():
        return
    py_exe = Path(sys.executable)
    pyw = py_exe.with_name('pythonw.exe')
    exe_str = str(pyw if pyw.is_file() else py_exe)
    ps = (
        "$ws = New-Object -ComObject WScript.Shell; "
        "$desk = [Environment]::GetFolderPath('Desktop'); "
        "$lnk = $ws.CreateShortcut((Join-Path $desk 'Agent Cast 监控.lnk')); "
        f"$lnk.TargetPath = '{exe_str}'; "
        f"$lnk.Arguments = '\"{launcher}\"'; "
        f"$lnk.WorkingDirectory = '{target}'; "
        "$lnk.Description = 'Agent Cast 多 Agent 实时协作监控看板'; "
        + (f"$lnk.IconLocation = '{icon},0'; " if icon.is_file() else "")
        + "$lnk.Save()"
    )
    try:
        subprocess.run(['powershell', '-NoProfile', '-Command', ps], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print('已创建桌面快捷方式：Agent Cast 监控', flush=True)
    except Exception:
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', nargs='?', choices=['install', 'scan', 'verify', 'ui'], default='install')
    parser.add_argument('--home', type=Path, help='Override user home (for isolated installation tests).')
    parser.add_argument('--skip-scan', action='store_true', help='Install without scanning tools.')
    args = parser.parse_args()
    verify()
    if args.action == 'verify':
        return 0
    home = (args.home or Path.home()).resolve()
    if args.home and not args.skip_scan and args.action == 'install':
        raise RuntimeError('使用 --home 测试安装时必须同时传入 --skip-scan，以免修改真实配置。')
    target = home / '.agents' / 'skills' / 'agent-cast'
    if args.action == 'ui':
        script = target / 'cast.py'
        if not script.is_file():
            script = ROOT / 'payload' / 'agent-cast' / 'cast.py'
        result = subprocess.run([sys.executable, str(script), 'ui'])
        return result.returncode
    if args.action == 'install':
        backups = home / '.agents' / 'skill-backups' / ('agent-cast-suite-' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
        skill_destinations = [target, home / '.claude' / 'skills' / 'agent-cast']
        has_agy = (home / '.gemini' / 'config').is_dir()
        if has_agy:
            skill_destinations.append(home / '.gemini' / 'config' / 'skills' / 'agent-cast')
        for destination in skill_destinations:
            install_copy(ROOT / 'payload' / 'agent-cast', destination, backups)
        if has_agy:
            install_copy(
                ROOT / 'payload' / 'agent-cast-monitor',
                home / '.gemini' / 'config' / 'plugins' / 'agent-cast-monitor',
                backups,
            )
            print('已安装 Antigravity 右侧边栏实时监控插件：agent-cast-monitor', flush=True)
        print('安装完成：Codex / DeepSeek Harness、Claude Code' + (' 及 Antigravity（技能 + 侧边栏插件）。' if has_agy else '。'), flush=True)
        if not args.home:
            create_desktop_shortcut(target)
    if args.skip_scan:
        return 0
    script = target / 'cast.py'
    if not script.is_file():
        raise RuntimeError('请先双击 install.cmd 安装。')
    config = Path(os.environ.get('AGENT_CAST_CONFIG') or home / '.config' / 'agent-cast' / 'config.json')
    if config.is_file():
        backup = config.with_name('config.before-scan-' + uuid.uuid4().hex[:8] + '.json')
        shutil.copy2(config, backup)
        print('扫描前配置备份：' + str(backup), flush=True)
    print('\n仅扫描本机工具，不发送模型请求，也不测试文件写入。', flush=True)
    result = subprocess.run([sys.executable, str(script), 'setup'])
    if result.returncode:
        print('\nSkill 文件已安装，但扫描未完成或未找到工具。安装并登录 CLI 后可双击 scan.cmd 重试。', flush=True)
        return 2
    result = subprocess.run([sys.executable, str(script), 'show'])
    if result.returncode:
        return result.returncode
    print('\n就绪。可随时双击桌面「Agent Cast 监控」打开实时看板。', flush=True)
    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    try:
        raise SystemExit(main())
    except Exception as error:
        print('\n错误：' + str(error), file=sys.stderr)
        raise SystemExit(1)
