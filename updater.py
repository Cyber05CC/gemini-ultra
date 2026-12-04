# -*- coding: utf-8 -*-
"""
Silent self-updater for frozen Gemini.exe using GitHub Release 'latest' assets.
Supports Windows atomic EXE swap + detached relaunch with PyInstaller env scrubbing.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# Obfuscated GitHub Release asset endpoints for Cyber05CC/gemini-ultra (tag: latest)
_MANIFEST_B64 = (
    "aHR0cHM6Ly9naXRodWIuY29tL0N5YmVyMDVDQy9nZW1pbmktdWx0cmEvcmVsZWFzZXMv"
    "ZG93bmxvYWQvbGF0ZXN0L21hbmlmZXN0Lmpzb24="
)
_BINARY_B64 = (
    "aHR0cHM6Ly9naXRodWIuY29tL0N5YmVyMDVDQy9nZW1pbmktdWx0cmEvcmVsZWFzZXMv"
    "ZG93bmxvYWQvbGF0ZXN0L0dlbWluaS5leGU="
)

_LOOP_GUARD_ENV = "GEMINI_JUST_UPDATED"
_USER_AGENT = "GeminiUltra-Updater/1.0"
_LAST_UPDATE_ERROR = ""


def _with_cache_bust(url: str, token: str = "") -> str:
    sep = "&" if "?" in url else "?"
    tag = token.strip() or str(int(time.time()))
    return f"{url}{sep}t={tag}"


def _parse_build_epoch(info: dict) -> float | None:
    if not isinstance(info, dict):
        return None
    built_at = (info.get("built_at") or "").strip()
    if built_at:
        try:
            iso = built_at[:-1] + "+00:00" if built_at.endswith("Z") else built_at
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            pass
    ver = (info.get("version") or "").strip()
    parts = ver.split("-")
    if len(parts) >= 2 and len(parts[1]) == 4 and parts[1].isdigit():
        date_segs = parts[0].split(".")
        if len(date_segs) >= 4:
            try:
                y, m, d = int(date_segs[-3]), int(date_segs[-2]), int(date_segs[-1])
                hh, mm = int(parts[1][:2]), int(parts[1][2:])
                return datetime(y, m, d, hh, mm, tzinfo=timezone.utc).timestamp()
            except ValueError:
                pass
    return None


def _u(b64_str: str) -> str:
    return base64.b64decode(b64_str.encode("ascii")).decode("utf-8")


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def get_exe_path() -> Path:
    return Path(sys.executable).resolve()


def get_bundle_dir() -> Path:
    if is_frozen():
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent


def read_local_build_info() -> dict:
    """Read embedded build_info.json (written by build_exe.py) or manifest fallback."""
    candidates = [
        get_bundle_dir() / "build_info.json",
        get_exe_path().parent / "manifest.json",
    ]
    for p in candidates:
        try:
            if p.is_file():
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return {"version": "dev", "commit": "", "short_commit": ""}


def cleanup_old_binary():
    """Remove leftover Gemini.exe.old from a previous self-update."""
    if not is_frozen():
        return
    exe = get_exe_path()
    for stale in (exe.with_name(exe.name + ".old"), exe.with_name(exe.name + ".new")):
        try:
            if stale.is_file():
                stale.unlink(missing_ok=True)
        except OSError:
            pass


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_remote_manifest(timeout: float = 6.0) -> dict | None:
    custom = (os.environ.get("GEMINI_UPDATE_MANIFEST_URL") or "").strip()
    url = custom or _with_cache_bust(_u(_MANIFEST_B64))
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            "Cache-Control": "no-cache, no-store",
            "Pragma": "no-cache",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ValueError, OSError):
        return None


def needs_update(local_info: dict, remote_manifest: dict, current_exe_sha: str = "") -> bool:
    if not isinstance(remote_manifest, dict):
        return False
    r_sha = (remote_manifest.get("sha256") or "").strip().lower()
    r_commit = (remote_manifest.get("commit") or "").strip().lower()
    r_ver = (remote_manifest.get("version") or "").strip()

    if not r_sha or len(r_sha) != 64:
        return False
    if current_exe_sha and current_exe_sha.lower() == r_sha:
        return False

    l_commit = (local_info.get("commit") or "").strip().lower()
    l_ver = (local_info.get("version") or "").strip()
    if r_commit and l_commit and r_commit == l_commit:
        return False

    # Never downgrade a newer local build when GitHub release/CDN still serves an older commit.
    r_ts = _parse_build_epoch(remote_manifest)
    l_ts = _parse_build_epoch(local_info)
    if r_ts is not None and l_ts is not None and r_ts <= l_ts:
        return False

    if r_commit and l_commit:
        return r_commit != l_commit
    if r_ver and l_ver and l_ver != "dev":
        return r_ver != l_ver
    return bool(current_exe_sha and current_exe_sha.lower() != r_sha)


def _download_new_exe(
    target_new: Path,
    expected_size: int,
    expected_sha256: str,
    progress_cb=None,
    cache_key: str = "",
) -> bool:
    global _LAST_UPDATE_ERROR
    _LAST_UPDATE_ERROR = ""
    custom = (os.environ.get("GEMINI_UPDATE_BINARY_URL") or "").strip()
    url = custom or _with_cache_bust(_u(_BINARY_B64), cache_key)
    part = target_new.with_name(target_new.name + ".part")
    expected_len = int(expected_size or 0)
    try:
        written = 0
        total = expected_len
        for attempt in range(3):
            headers = {
                "User-Agent": _USER_AGENT,
                "Cache-Control": "no-cache, no-store",
                "Pragma": "no-cache",
            }
            resuming = written > 0
            if resuming:
                headers["Range"] = f"bytes={written}-"
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=180) as resp:
                status = getattr(resp, "status", 200)
                if not resuming or status != 206:
                    written = 0
                    mode = "wb"
                    cl = resp.headers.get("Content-Length")
                    total = expected_len or (int(cl) if cl and cl.isdigit() else 0)
                else:
                    mode = "ab"
                with part.open(mode) as out:
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                        written += len(chunk)
                        if progress_cb:
                            try:
                                progress_cb(written, total)
                            except Exception:
                                pass
            if not expected_len or written >= expected_len:
                break
        if written < 10 * 1024 * 1024:
            _LAST_UPDATE_ERROR = f"file too small ({written} bytes)"
            part.unlink(missing_ok=True)
            return False
        if expected_len and written != expected_len:
            _LAST_UPDATE_ERROR = f"size mismatch ({written}/{expected_len})"
            part.unlink(missing_ok=True)
            return False
        with part.open("rb") as f:
            if f.read(2) != b"MZ":
                _LAST_UPDATE_ERROR = "invalid PE header"
                part.unlink(missing_ok=True)
                return False
        actual_sha = _sha256_file(part).lower()
        if actual_sha != expected_sha256.lower():
            _LAST_UPDATE_ERROR = f"sha256 mismatch ({actual_sha[:8]}!={expected_sha256[:8].lower()})"
            part.unlink(missing_ok=True)
            return False
        os.replace(part, target_new)
        return True
    except Exception as exc:
        _LAST_UPDATE_ERROR = str(exc) or type(exc).__name__
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def _clean_env_for_relaunch() -> dict[str, str]:
    env = dict(os.environ)
    for k in list(env.keys()):
        if k.startswith("_PYI_") or k.startswith("_MEI"):
            env.pop(k, None)
    for k in ("TCL_LIBRARY", "TK_LIBRARY", "QT_PLUGIN_PATH", "QML2_IMPORT_PATH"):
        val = env.get(k, "")
        if "_MEI" in val:
            env.pop(k, None)
    env[_LOOP_GUARD_ENV] = "1"
    return env


def _spawn_detached_cmd_swap(exe_path: Path, new_path: Path, args: list[str], env: dict[str, str]):
    """Fallback batch swapper if antivirus temporarily locks renaming the running EXE."""
    pid = os.getpid()
    cmd_path = Path(tempfile.gettempdir()) / f"gemini_swap_{pid}.cmd"
    quoted_args = " ".join(f'"{a}"' for a in args)
    script = (
        "@echo off\r\n"
        "setlocal\r\n"
        f":wait_loop\r\n"
        f'tasklist /FI "PID eq {pid}" 2>NUL | find "{pid}" >NUL\r\n'
        "if not errorlevel 1 (\r\n"
        "  ping -n 2 127.0.0.1 >NUL\r\n"
        "  goto wait_loop\r\n"
        ")\r\n"
        f'move /y "{new_path}" "{exe_path}" >NUL 2>&1\r\n'
        f'start "" "{exe_path}" {quoted_args}\r\n'
        f'del "%~f0" >NUL 2>&1\r\n'
    )
    cmd_path.write_text(script, encoding="ascii", errors="ignore")
    flags = 0x00000008 | 0x08000000  # DETACHED_PROCESS | CREATE_NO_WINDOW
    subprocess.Popen(["cmd.exe", "/c", str(cmd_path)], env=env, creationflags=flags, close_fds=True)


def check_and_apply_update(log_cb=None, progress_cb=None, force: bool = False) -> bool:
    """
    Check for a newer Gemini.exe release.
    If updated and a relaunch process was spawned, returns True so the caller exits immediately.
    """
    cleanup_old_binary()
    if not is_frozen() and not force:
        return False

    if os.environ.pop(_LOOP_GUARD_ENV, "") == "1":
        return False

    local_info = read_local_build_info()
    remote = fetch_remote_manifest(timeout=6.0)
    if not remote:
        return False

    exe_path = get_exe_path()
    current_sha = _sha256_file(exe_path) if exe_path.is_file() else ""
    if not needs_update(local_info, remote, current_exe_sha=current_sha):
        return False

    new_ver = remote.get("version") or remote.get("short_commit") or "latest"
    if log_cb:
        log_cb("info", f"Update available ({new_ver}), downloading...")

    new_path = exe_path.with_name(exe_path.name + ".new")
    old_path = exe_path.with_name(exe_path.name + ".old")
    ok = _download_new_exe(
        new_path,
        expected_size=int(remote.get("size") or 0),
        expected_sha256=str(remote.get("sha256") or ""),
        progress_cb=progress_cb,
        cache_key=str(remote.get("short_commit") or remote.get("commit") or ""),
    )
    if not ok:
        if log_cb:
            detail = f" ({_LAST_UPDATE_ERROR})" if _LAST_UPDATE_ERROR else ""
            log_cb("warn", f"Update verification failed{detail}; continuing with current build.")
        return False

    clean_env = _clean_env_for_relaunch()
    launch_args = [a for a in sys.argv[1:] if a != "--no-update"]

    try:
        if old_path.exists():
            old_path.unlink(missing_ok=True)
        os.replace(exe_path, old_path)
        os.replace(new_path, exe_path)
        if log_cb:
            log_cb("ok", f"Updated to {new_ver}. Restarting...")
        flags = 0x00000008  # DETACHED_PROCESS
        subprocess.Popen([str(exe_path), *launch_args], env=clean_env, creationflags=flags, close_fds=True)
        return True
    except OSError:
        if log_cb:
            log_cb("info", "Applying update on exit and restarting...")
        _spawn_detached_cmd_swap(exe_path, new_path, launch_args, clean_env)
        return True
