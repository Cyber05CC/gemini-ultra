# -*- coding: utf-8 -*-
"""
Persistent ADB, root, frida-server, Billing 9.1.0, and Play library.db session manager.
Optimized so environment setup and Frida attach happen once per session, keeping Steps 1->2->3 fast.
"""
from __future__ import annotations

import base64
import glob
import lzma
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from module_910_b64 import MODULE_910_B64, MODULE_910_SIZE
from plan_a_core import FRIDA_JS, StateError, library_row_to_purchase

if getattr(sys, "frozen", False):
    BUNDLE_DIR = Path(sys._MEIPASS)
    HERE = Path(sys.executable).resolve().parent
else:
    BUNDLE_DIR = Path(__file__).resolve().parent
    HERE = BUNDLE_DIR

PKG_ONE = "com.google.android.apps.subscriptions.red"
PKG_PLAY = "com.android.vending"
DEX_REMOTE = "/data/local/tmp/module_910.apk"
EMU_PORTS = (16384, 16416, 16448, 16480, 7555, 5555, 5554, 62001, 21503)

ANSI_CYAN = "\033[96m"
ANSI_GREEN = "\033[92m"
ANSI_YELLOW = "\033[93m"
ANSI_RED = "\033[91m"
ANSI_WHITE = "\033[97m"
ANSI_DIM = "\033[90m"
ANSI_RESET = "\033[0m"


_LOG_CALLBACK = None


def set_log_callback(cb):
    global _LOG_CALLBACK
    _LOG_CALLBACK = cb


def _emit_log(level: str, msg: str):
    if _LOG_CALLBACK is not None:
        try:
            _LOG_CALLBACK(level, msg)
        except Exception:
            pass


def info(msg: str):
    _emit_log("info", msg)
    if _LOG_CALLBACK is None:
        print(f"{ANSI_CYAN}[*]{ANSI_RESET} {msg}", flush=True)


def ok(msg: str):
    _emit_log("ok", msg)
    if _LOG_CALLBACK is None:
        print(f"{ANSI_GREEN}[+]{ANSI_RESET} {msg}", flush=True)


def warn(msg: str):
    _emit_log("warn", msg)
    if _LOG_CALLBACK is None:
        print(f"{ANSI_YELLOW}[!]{ANSI_RESET} {msg}", flush=True)


def fail(msg: str):
    _emit_log("fail", msg)
    if _LOG_CALLBACK is None:
        print(f"{ANSI_RED}[x]{ANSI_RESET} {msg}", flush=True)


def _port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.16) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def get_assets_cache_dir() -> Path:
    candidates = []
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidates.append(Path(local_app) / "GeminiUltra" / "assets")
    candidates.append(HERE / "assets")
    candidates.append(Path(tempfile.gettempdir()) / "GeminiUltra" / "assets")
    for c in candidates:
        try:
            c.mkdir(parents=True, exist_ok=True)
            probe = c / f".w_{os.getpid()}.tmp"
            probe.write_bytes(b"1")
            probe.unlink(missing_ok=True)
            return c
        except OSError:
            continue
    return Path(tempfile.gettempdir())


def find_adb_exe() -> str:
    env_adb = (os.environ.get("ADB_PATH") or "").strip()
    if env_adb and os.path.isfile(env_adb):
        return str(Path(env_adb).resolve())
    found = shutil.which("adb")
    if found and os.path.isfile(found):
        return str(Path(found).resolve())

    adb_name = "adb.exe" if os.name == "nt" else "adb"
    candidates = []
    for p in [HERE, *HERE.parents]:
        for sub in ("shell", "nx_main", "platform-tools", "bin", ""):
            cand = (p / sub / adb_name) if sub else (p / adb_name)
            candidates.append(str(cand))

    for key in ("ANDROID_HOME", "ANDROID_SDK_ROOT", "ANDROID_SDK"):
        root = os.environ.get(key)
        if root:
            candidates.append(str(Path(root) / "platform-tools" / adb_name))

    candidates.append(os.path.expandvars(r"%LOCALAPPDATA%\Android\Sdk\platform-tools\adb.exe"))
    for drive in ("E:", "C:", "D:", "F:"):
        candidates += [
            rf"{drive}\MuMuPlayerGlobal\nx_device\12.0\shell\adb.exe",
            rf"{drive}\MuMuPlayerGlobal\nx_main\adb.exe",
            rf"{drive}\MuMu\MuMuPlayer\nx_device\12.0\shell\adb.exe",
            rf"{drive}\MuMu\MuMuPlayer\nx_main\adb.exe",
            rf"{drive}\Program Files\Netease\MuMuPlayerGlobal-12.0\shell\adb.exe",
            rf"{drive}\Program Files\Netease\MuMuPlayer-12.0\shell\adb.exe",
            rf"{drive}\Program Files\Netease\MuMuPlayer\nx_main\adb.exe",
            rf"{drive}\Program Files (x86)\Netease\MuMuPlayer-12.0\shell\adb.exe",
            rf"{drive}\LDPlayer\LDPlayer9\adb.exe",
            rf"{drive}\LDPlayer\LDPlayer4.0\adb.exe",
            rf"{drive}\Program Files\Nox\bin\adb.exe",
            rf"{drive}\Program Files\BlueStacks_nxt\HD-Adb.exe",
        ]
    for p in candidates:
        if p and os.path.isfile(p):
            return str(Path(p).resolve())
    for drive in ("E:", "C:", "D:", "F:"):
        for pat in (rf"{drive}\MuMu*\**\adb.exe", rf"{drive}\Program Files\Netease\**\adb.exe"):
            for p in glob.glob(pat, recursive=True):
                if p and os.path.isfile(p):
                    return str(Path(p).resolve())
    raise StateError("adb.exe not found. Ensure MuMu Player or Android platform-tools is installed.")


class AdbClient:
    def __init__(self, serial: str = ""):
        self._exe = ""
        self.serial = serial or os.environ.get("ANDROID_SERIAL") or ""
        self.direct_root = False

    @property
    def exe(self) -> str:
        if not self._exe:
            self._exe = find_adb_exe()
        return self._exe

    def run(self, args: list[str], serial: str | None = None, timeout: int = 20) -> subprocess.CompletedProcess:
        cmd = [self.exe]
        s = self.serial if serial is None else serial
        if s:
            cmd += ["-s", s]
        kwargs = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = 0x08000000
        try:
            return subprocess.run(cmd + args, **kwargs)
        except subprocess.TimeoutExpired:
            return subprocess.CompletedProcess(cmd + args, 124, "", "adb timed out")
        except OSError as exc:
            raise StateError(f"Failed running adb ({self.exe}): {exc}") from exc

    def shell(self, *parts: str, timeout: int = 15) -> str:
        r = self.run(["shell", *parts], timeout=timeout)
        return ((r.stdout or "") + (r.stderr or "")).strip()

    def root_sh(self, cmd: str, timeout: int = 20) -> str:
        escaped = cmd.replace("'", "'\\''")
        if self.direct_root:
            r = self.run(["shell", f"sh -c '{escaped}'"], timeout=timeout)
            return ((r.stdout or "") + (r.stderr or "")).strip()
        r = self.run(["shell", f"su -c '{escaped}'"], timeout=timeout)
        txt = ((r.stdout or "") + (r.stderr or "")).strip()
        bad = r.returncode != 0 or "inaccessible" in txt or "invalid option" in txt.lower()
        if bad:
            r = self.run(["shell", f"su 0 sh -c '{escaped}'"], timeout=timeout)
            txt = ((r.stdout or "") + (r.stderr or "")).strip()
        return txt

    def devices(self) -> list[str]:
        r = self.run(["devices"], serial="", timeout=10)
        rows = []
        for ln in (r.stdout or "").splitlines()[1:]:
            bits = ln.split()
            if len(bits) >= 2 and bits[-1] == "device":
                rows.append(bits[0])
        return rows

    def _connect_open_emulators(self):
        for port in EMU_PORTS:
            if _port_open(port):
                r = self.run(["connect", f"127.0.0.1:{port}"], serial="", timeout=5)
                out = ((r.stdout or "") + (r.stderr or "")).lower()
                if port >= 16384 and ("connected to" in out or "already connected" in out):
                    return

    def _is_responsive(self, serial: str) -> bool:
        r = self.run(["shell", "echo", "__ok__"], serial=serial, timeout=5)
        return r.returncode == 0 and "__ok__" in (r.stdout or "")

    def _fingerprint(self, serial: str) -> str:
        r = self.run(["shell", "settings", "get", "secure", "android_id"], serial=serial, timeout=5)
        aid = (r.stdout or "").strip()
        if r.returncode == 0 and aid and aid not in ("null", "error") and "error:" not in aid.lower():
            return aid
        r = self.run(["shell", "getprop", "ro.serialno"], serial=serial, timeout=5)
        ser = (r.stdout or "").strip()
        if r.returncode == 0 and ser and "error:" not in ser.lower():
            return ser
        return serial

    @staticmethod
    def _serial_rank(serial: str) -> int:
        # MuMu Player 12 primary ports (16384+) stay stable; emulator-5554 flaps offline during reconnects.
        if serial.startswith("127.0.0.1:16"):
            return 4
        if serial.startswith("127.0.0.1:7555"):
            return 3
        if serial.startswith("127.0.0.1:"):
            return 2
        if serial.startswith("emulator-"):
            return 1
        return 2

    def _dedupe(self, serials: list[str]) -> list[str]:
        best: dict[str, str] = {}
        order: list[str] = []
        dropped: list[str] = []
        for s in serials:
            if not self._is_responsive(s):
                dropped.append(s)
                continue
            key = self._fingerprint(s)
            if key not in best:
                best[key] = s
                order.append(key)
                continue
            cur = best[key]
            if self._serial_rank(s) > self._serial_rank(cur):
                dropped.append(cur)
                best[key] = s
            else:
                dropped.append(s)
        for dup in dropped:
            if dup.startswith("127.0.0.1:"):
                self.run(["disconnect", dup], serial="", timeout=4)
        return [best[k] for k in order]

    def _has_pending_devices(self) -> bool:
        r = self.run(["devices"], serial="", timeout=6)
        for ln in (r.stdout or "").splitlines()[1:]:
            bits = ln.split()
            if len(bits) >= 2 and bits[-1] in ("offline", "connecting", "authorizing"):
                return True
        return False

    def _wait_online_devices(self, max_wait_s: float = 3.5) -> list[str]:
        rows = self.devices()
        if rows:
            return rows
        deadline = time.monotonic() + max_wait_s
        while time.monotonic() < deadline:
            time.sleep(0.25)
            rows = self.devices()
            if rows:
                return rows
            if not self._has_pending_devices():
                # Give one short beat after daemon start before giving up
                time.sleep(0.25)
                rows = self.devices()
                if rows or not self._has_pending_devices():
                    return rows
        return self.devices()

    def pick(self) -> str:
        self.run(["start-server"], serial="", timeout=12)
        self._connect_open_emulators()
        rows = self._wait_online_devices(3.5)
        if not rows:
            self._connect_open_emulators()
            rows = self._wait_online_devices(2.5)
        if not rows:
            info("Restarting ADB server and scanning emulator ports...")
            self.run(["kill-server"], serial="", timeout=8)
            time.sleep(0.6)
            self.run(["start-server"], serial="", timeout=12)
            self._connect_open_emulators()
            rows = self._wait_online_devices(4.0)
        rows = self._dedupe(rows)
        if not rows:
            raise StateError("No online ADB device detected. Start MuMu Player and enable ADB debugging.")
        if self.serial and self.serial in rows:
            return self.serial
        self.serial = rows[0]
        os.environ["ANDROID_SERIAL"] = self.serial
        return self.serial


def ensure_root(adb: AdbClient) -> bool:
    last_out = ""
    for attempt in range(4):
        out = adb.shell("id", timeout=6)
        last_out = out
        if "uid=0" in out:
            adb.direct_root = True
            return True
        low = out.lower()
        if attempt < 3 and ("offline" in low or "not found" in low or "timed out" in low or not out):
            adb.run(["wait-for-device"], timeout=5)
            time.sleep(0.35)
            continue
        break
    r = adb.run(["root"], timeout=10)
    if r.returncode == 0 and "cannot run as root" not in ((r.stdout or "") + (r.stderr or "")).lower():
        time.sleep(0.8)
        if adb.serial.startswith("127.0.0.1:"):
            adb.run(["connect", adb.serial], serial="", timeout=6)
        if "uid=0" in adb.shell("id", timeout=6):
            adb.direct_root = True
            return True
    adb.direct_root = False
    su_out = adb.root_sh("id", timeout=8)
    if "uid=0" in su_out:
        return True
    low = (last_out + " " + su_out).lower()
    if "offline" in low or "not found" in low or "timed out" in low:
        raise StateError("ADB device went offline while checking root. Click Refresh to reconnect.")
    raise StateError("Device is not rooted. Open MuMu Settings -> Other -> Enable Root, then restart.")


def get_device_info(adb: AdbClient) -> dict:
    props = ("ro.product.brand", "ro.product.model", "ro.product.cpu.abi", "ro.build.version.release")
    cmd = "; ".join(f"echo {k}=$(getprop {k})" for k in props)
    raw = adb.shell("sh", "-c", cmd, timeout=6)
    vals = {}
    for ln in raw.splitlines():
        if "=" in ln:
            k, v = ln.split("=", 1)
            vals[k.strip()] = v.strip()
    accts_out = adb.shell("dumpsys", "account", timeout=8)
    accts = re.findall(r"Account \{name=([^,}]+),\s*type=com\.google", accts_out or "")
    if not accts:
        accts = re.findall(r"type=com\.google[^\n]*name=([^\s,\}]+)", accts_out or "")
    return {
        "brand": vals.get("ro.product.brand", ""),
        "model": vals.get("ro.product.model", ""),
        "abi": vals.get("ro.product.cpu.abi", "") or "x86_64",
        "android": vals.get("ro.build.version.release", ""),
        "accounts": [a.strip() for a in accts if a.strip()],
    }


def ensure_module_910(adb: AdbClient):
    sz = adb.shell("stat", "-c", "%s", DEX_REMOTE, timeout=6)
    if sz.strip() == str(MODULE_910_SIZE):
        return False
    info(f"Pushing Billing 9.1.0 module ({MODULE_910_SIZE // 1024} KB)...")
    tmp = Path(tempfile.gettempdir()) / f"module_910_{os.getpid()}.apk"
    tmp.write_bytes(base64.b64decode(MODULE_910_B64))
    try:
        r = adb.run(["push", str(tmp), DEX_REMOTE], timeout=30)
        if r.returncode != 0:
            raise StateError(f"Failed pushing module_910.apk: {(r.stderr or r.stdout or '').strip()}")
    finally:
        tmp.unlink(missing_ok=True)
    adb.root_sh(f"chmod 644 {DEX_REMOTE}", timeout=6)
    return True


def _download_frida_server(ver: str, abi_tag: str) -> Path:
    cache = get_assets_cache_dir()
    name = f"frida-server-{ver}-{abi_tag}.xz"
    dest = cache / f"frida-server-{ver}-{abi_tag}"
    if dest.is_file() and dest.stat().st_size > 1024 * 1024:
        return dest
    xz = cache / name
    part = cache / f"{name}.part"
    url = f"https://github.com/frida/frida/releases/download/{ver}/{name}"
    if not (xz.is_file() and xz.stat().st_size > 1024 * 1024):
        info(f"Downloading frida-server {ver} ({abi_tag})...")
        req = urllib.request.Request(url, headers={"User-Agent": "GeminiUltra/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                cl = resp.headers.get("Content-Length")
                total = int(cl) if cl and cl.isdigit() else 0
                written = 0
                with part.open("wb") as out:
                    while True:
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
                        written += len(chunk)
                        mb = written / (1024 * 1024)
                        if total > 0:
                            pct = min(100.0, written * 100.0 / total)
                            filled = int(20 * pct / 100.0)
                            bar = "█" * filled + "░" * (20 - filled)
                            print(f"\r{ANSI_CYAN}[*]{ANSI_RESET} [{ANSI_GREEN}{bar}{ANSI_RESET}] {pct:5.1f}% ({mb:.1f} MB) ", end="", flush=True)
            print()
            os.replace(part, xz)
        except Exception as exc:
            print()
            part.unlink(missing_ok=True)
            raise StateError(f"Failed downloading frida-server {ver}: {exc}") from exc
    info(f"Extracting {name}...")
    raw_part = dest.with_name(dest.name + ".part")
    try:
        with lzma.open(xz, "rb") as src, raw_part.open("wb") as out:
            shutil.copyfileobj(src, out, length=1024 * 1024)
        os.replace(raw_part, dest)
        return dest
    except Exception as exc:
        raw_part.unlink(missing_ok=True)
        xz.unlink(missing_ok=True)
        raise StateError(f"Failed extracting frida-server archive: {exc}") from exc


def _pick_free_port(preferred: int = 27042) -> int:
    for p in (preferred, 0):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", p))
                return s.getsockname()[1]
        except OSError:
            continue
    return preferred


class FridaSession:
    """Manages one persistent frida-server + Google One Frida session across all 3 Plan A stages."""

    def __init__(self, adb: AdbClient):
        self.adb = adb
        self.frida_ver = ""
        self.frida_proc: subprocess.Popen | None = None
        self.forwarded_port: int | None = None
        self.session = None
        self.script = None
        self.g1_pid: int = 0
        self._lock = threading.Lock()
        self._events: dict[str, threading.Event] = {}
        self._payloads: dict[str, dict] = {}
        self._last_purchase_cb: dict | None = None
        self._purchase_cb_ev = threading.Event()
        self._cached_offers: list[dict] = []
        self._remote_bin: str = ""

    def _launch_frida_daemon(self, remote_bin: str):
        self.adb.root_sh("pkill -9 -f frida-server || true", timeout=6)
        time.sleep(0.25)
        # -P disables zygote preload injection (prevents fork pthread_join deadlock in Play Store on MuMu Android 12)
        self.adb.root_sh(
            f"{remote_bin} -D -P -C -l 0.0.0.0:27042 >/data/local/tmp/frida.log 2>&1",
            timeout=10,
        )
        for _ in range(28):
            if ":27042" in (self.adb.root_sh("ss -ltn | grep 27042", timeout=5) or ""):
                return
            time.sleep(0.25)
        raise StateError("frida-server failed to start on port 27042.")

    def ensure_environment(self, dev_info: dict):
        import frida
        self.frida_ver = frida.__version__

        # Ensure Play Store & Google One are installed (avoid dumping full package list)
        for pkg, missing_msg in (
            (PKG_PLAY, "Google Play Store (com.android.vending) is not installed."),
            (PKG_ONE, "Google One is not installed. Install it from Play Store first."),
        ):
            r_pkg = self.adb.run(["shell", "pm", "path", pkg], timeout=12)
            pkg_out = ((r_pkg.stdout or "") + (r_pkg.stderr or "")).strip()
            if "package:" not in pkg_out:
                low = pkg_out.lower()
                if r_pkg.returncode == 124 or "offline" in low or "not found" in low or not pkg_out:
                    raise StateError(f"ADB transport error while checking {pkg}: {pkg_out or 'no output'}")
                raise StateError(missing_msg)

        # Clear http_proxy or Clash if active so Play checkout doesn't stall
        proxy = self.adb.shell("settings", "get", "global", "http_proxy", timeout=6)
        if proxy and proxy not in ("null", ":0"):
            self.adb.shell("settings", "put", "global", "http_proxy", ":0", timeout=6)
            warn(f"Cleared blocking device proxy ({proxy})")

        ensure_module_910(self.adb)

        abi_map = {
            "arm64-v8a": "android-arm64",
            "armeabi-v7a": "android-arm",
            "armeabi": "android-arm",
            "x86_64": "android-x86_64",
            "x86": "android-x86",
        }
        abi = dev_info.get("abi") or "x86_64"
        abi_tag = abi_map.get(abi, "android-x86_64")
        remote_bin = f"/data/local/tmp/frida-server-{self.frida_ver}"
        self._remote_bin = remote_bin

        # Reuse already running matching frida-server if listening on 27042
        bin_name = f"frida-server-{self.frida_ver}"
        running_pid = (self.adb.root_sh(f"pidof {bin_name}", timeout=5) or "").strip()
        listening = ":27042" in (self.adb.root_sh("ss -ltn | grep 27042", timeout=5) or "")
        if running_pid and listening:
            return

        exists = self.adb.shell("ls", remote_bin, timeout=5)
        if "No such" in exists or bin_name not in exists:
            local_bin = _download_frida_server(self.frida_ver, abi_tag)
            info(f"Pushing {local_bin.name} -> {remote_bin}...")
            r = self.adb.run(["push", str(local_bin), remote_bin], timeout=120)
            if r.returncode != 0:
                raise StateError(f"Failed pushing frida-server: {(r.stderr or r.stdout or '').strip()}")
            self.adb.root_sh(f"chmod 755 {remote_bin}", timeout=6)

        self._launch_frida_daemon(remote_bin)

    def _get_java_bridge_prefix(self) -> str:
        try:
            import frida
            major = int(str(frida.__version__).split(".", 1)[0])
        except Exception:
            major = 16
        if major < 17:
            return ""
        try:
            import frida_tools
            p = Path(frida_tools.__file__).resolve().parent / "bridges" / "java.js"
            if p.is_file():
                return p.read_text(encoding="utf-8") + "\n;var Java = bridge;\n"
        except Exception:
            pass
        if getattr(sys, "frozen", False):
            p = BUNDLE_DIR / "frida_tools" / "bridges" / "java.js"
            if p.is_file():
                return p.read_text(encoding="utf-8") + "\n;var Java = bridge;\n"
        return ""

    def _on_message(self, message, _data):
        if message.get("type") != "send":
            payload = {"ev": "error", "where": "frida", "message": message.get("description") or str(message)}
        else:
            payload = message.get("payload") or {}
        if isinstance(payload, dict) and payload.get("type") == "frida:load-bridge":
            return
        ev = payload.get("ev", "") if isinstance(payload, dict) else ""
        if not ev:
            return
        with self._lock:
            self._payloads[ev] = payload
            if ev == "purchase_cb":
                self._last_purchase_cb = payload
                self._purchase_cb_ev.set()
            if ev in self._events:
                self._events[ev].set()
            if ev == "error":
                for waiter in self._events.values():
                    waiter.set()

    def _wait_event(self, ev: str, timeout: float = 35.0) -> dict:
        waiter = None
        with self._lock:
            if ev in self._payloads or "error" in self._payloads:
                if "error" in self._payloads:
                    err = self._payloads.pop("error")
                    raise StateError(f"{err.get('where', 'Frida')}: {err.get('message', err)}")
                return self._payloads[ev]
            waiter = self._events.setdefault(ev, threading.Event())
        if not waiter.wait(timeout):
            raise StateError(f"Timed out waiting for Frida event '{ev}'")
        with self._lock:
            if "error" in self._payloads:
                err = self._payloads.pop("error")
                raise StateError(f"{err.get('where', 'Frida')}: {err.get('message', err)}")
            return self._payloads.get(ev) or {}

    def attach(self, restart_g1: bool = True) -> int:
        import frida
        self.detach_script()

        # Ensure Play Store is awake without ever force-stopping it (force-stop mid-fork can wedge zygote64 on MuMu)
        if not (self.adb.shell("pidof", PKG_PLAY, timeout=5) or "").strip():
            self.adb.shell("monkey", "-p", PKG_PLAY, "-c", "android.intent.category.LAUNCHER", "1", timeout=10)
            for _ in range(24):
                time.sleep(0.25)
                if (self.adb.shell("pidof", PKG_PLAY, timeout=4) or "").strip():
                    time.sleep(0.8)
                    break

        self.adb.shell("input", "keyevent", "224", timeout=5)
        self.adb.shell("wm", "dismiss-keyguard", timeout=5)

        pid_str = (self.adb.shell("pidof", PKG_ONE, timeout=5) or "").split()
        if restart_g1 or not pid_str:
            self.adb.shell("am", "force-stop", PKG_ONE, timeout=6)
            time.sleep(0.4)
            self.adb.shell("monkey", "-p", PKG_ONE, "-c", "android.intent.category.LAUNCHER", "1", timeout=8)
            pid_str = []
            for _ in range(36):
                time.sleep(0.25)
                got = (self.adb.shell("pidof", PKG_ONE, timeout=4) or "").split()
                if got and got[0].isdigit():
                    pid_str = got
                    break
            if not pid_str:
                self.adb.shell("am", "start", "-n", f"{PKG_ONE}/{PKG_ONE}.LauncherActivity", timeout=8)
                for _ in range(20):
                    time.sleep(0.25)
                    got = (self.adb.shell("pidof", PKG_ONE, timeout=4) or "").split()
                    if got and got[0].isdigit():
                        pid_str = got
                        break
            if not pid_str:
                raise StateError("Failed to start Google One on device.")
            time.sleep(1.0)

        self.g1_pid = int(pid_str[0])

        for frida_try in range(2):
            port = _pick_free_port(27042)
            self._clear_forward()
            r = self.adb.run(["forward", f"tcp:{port}", "tcp:27042"], timeout=8)
            if r.returncode != 0:
                raise StateError(f"adb forward tcp:{port}->27042 failed")
            self.forwarded_port = port

            try:
                remote = frida.get_device_manager().add_remote_device(f"127.0.0.1:{port}")
                self.session = remote.attach(self.g1_pid)
                with self._lock:
                    self._payloads.clear()
                    self._events.clear()
                js_src = self._get_java_bridge_prefix() + FRIDA_JS
                self.script = self.session.create_script(js_src)
                self.script.on("message", self._on_message)
                self.script.load()
                self._wait_event("ready", timeout=18.0)
                return self.g1_pid
            except Exception as exc:
                self.detach_script()
                msg = str(exc).lower()
                if frida_try == 0 and self._remote_bin and (
                    "connection closed" in msg or "unable to connect" in msg or "timed out" in msg or "transport" in msg
                ):
                    info("Frida transport dropped; restarting frida-server cleanly...")
                    self._launch_frida_daemon(self._remote_bin)
                    continue
                raise

    def is_alive(self) -> bool:
        if not self.script:
            return False
        try:
            with self._lock:
                self._payloads.pop("pong", None)
                self._events.setdefault("pong", threading.Event()).clear()
            self.script.post({"type": "command", "action": "ping"})
            res = self._wait_event("pong", timeout=3.0)
            return bool(res.get("ready"))
        except Exception:
            return False

    def ensure_attached(self):
        if not self.is_alive():
            info("Re-attaching Frida to Google One...")
            self.attach(restart_g1=True)

    def query_offers(self, products: list[str]) -> list[dict]:
        for attempt in range(2):
            self.ensure_attached()
            with self._lock:
                self._events.setdefault("offers", threading.Event()).clear()
                self._payloads.pop("offers", None)
                self._payloads.pop("error", None)
            self.script.post({"type": "command", "action": "query", "products": list(products)})
            try:
                rows = list(self._wait_event("offers", timeout=25.0).get("rows") or [])
                self._cached_offers = rows
                return rows
            except StateError:
                if attempt == 0:
                    warn("Offer query interrupted; re-attaching Google One...")
                    self.attach(restart_g1=True)
                    continue
                raise
        return []

    def acknowledge_purchase(self, token: str) -> bool:
        """Best-effort Billing 9.1.0 acknowledgePurchase so Step 1 settles before Step 2 replacement."""
        if not token:
            return False
        try:
            self.ensure_attached()
            with self._lock:
                self._events.setdefault("acknowledged", threading.Event()).clear()
                self._payloads.pop("acknowledged", None)
            self.script.post({"type": "command", "action": "acknowledge", "token": token})
            res = self._wait_event("acknowledged", timeout=6.0)
            return res.get("code") == 0
        except Exception:
            return False

    def _bring_g1_front(self):
        self.adb.shell("input", "keyevent", "224", timeout=5)
        self.adb.shell("wm", "dismiss-keyguard", timeout=5)
        self.adb.shell("am", "start", "-n", f"{PKG_ONE}/{PKG_ONE}.LauncherActivity", timeout=8)
        time.sleep(0.8)

    def launch(self, message: dict) -> dict:
        for attempt in range(2):
            self.ensure_attached()
            self._bring_g1_front()
            with self._lock:
                self._events.setdefault("launched", threading.Event()).clear()
                self._payloads.pop("launched", None)
                self._payloads.pop("error", None)
                self._last_purchase_cb = None
                self._purchase_cb_ev.clear()
            self.script.post({"type": "command", **message})
            try:
                res = self._wait_event("launched", timeout=30.0)
                if res.get("code") != 0:
                    raise StateError(f"launchBillingFlow failed (code={res.get('code')}): {res.get('message', '')}")
                return res
            except StateError as exc:
                if attempt == 0 and "No active Activity found" in str(exc):
                    info("Google One Activity was backgrounded; bringing to front and retrying...")
                    self.attach(restart_g1=True)
                    continue
                raise
        raise StateError("Failed to launch Play checkout flow.")

    def poll_purchase_cb(self) -> dict | None:
        with self._lock:
            if not self._purchase_cb_ev.is_set():
                return None
            cb = self._last_purchase_cb
            self._purchase_cb_ev.clear()
            return cb

    def query_purchases(self) -> tuple[bool, list[dict]]:
        """Query live Play subscriptions directly for the active Google One account."""
        try:
            self.ensure_attached()
            with self._lock:
                self._events.setdefault("purchases", threading.Event()).clear()
                self._payloads.pop("purchases", None)
                self._payloads.pop("error", None)
            self.script.post({"type": "command", "action": "query_purchases"})
            res = self._wait_event("purchases", timeout=6.0)
            if res.get("code") != 0:
                return False, []
            for tok in res.get("unackTokens") or ():
                self.acknowledge_purchase(tok)
            parsed = [library_row_to_purchase(raw) for raw in (res.get("rawRows") or ())]
            return True, [p for p in parsed if p]
        except Exception:
            return False, []

    def read_purchases(self) -> list[dict]:
        ok_live, live_rows = self.query_purchases()
        if ok_live:
            return live_rows
        remote = "/data/local/tmp/plan_a_lib_live.db"
        local = Path(tempfile.gettempdir()) / f"plan_a_lib_{os.getpid()}.db"
        self.adb.root_sh(f"cp /data/data/com.android.vending/databases/library.db {remote} 2>/dev/null; chmod 666 {remote}", timeout=10)
        r = self.adb.run(["pull", remote, str(local)], timeout=15)
        if r.returncode != 0 or not local.is_file():
            return []
        try:
            con = sqlite3.connect(str(local))
            try:
                raw_rows = con.execute("select inapp_purchase_data from ownership where doc_id like '%g1.%'").fetchall()
            finally:
                con.close()
        except Exception:
            return []
        finally:
            local.unlink(missing_ok=True)
        parsed = [library_row_to_purchase(raw) for (raw,) in raw_rows]
        return [p for p in parsed if p]

    def open_play_subscriptions(self):
        self.adb.shell(
            "am", "start", "-a", "android.intent.action.VIEW",
            "-d", "https://play.google.com/store/account/subscriptions",
            timeout=10,
        )

    def _clear_forward(self):
        if self.forwarded_port:
            try:
                self.adb.run(["forward", "--remove", f"tcp:{self.forwarded_port}"], timeout=5)
            except Exception:
                pass
            self.forwarded_port = None

    def detach_script(self):
        if self.script:
            try:
                with self._lock:
                    self._events.setdefault("cleaned", threading.Event()).clear()
                self.script.post({"type": "command", "action": "cleanup"})
                self._events["cleaned"].wait(timeout=0.6)
            except Exception:
                pass
            try:
                self.script.unload()
            except Exception:
                pass
            self.script = None
        if self.session:
            try:
                self.session.detach()
            except Exception:
                pass
            self.session = None
        self._clear_forward()

    def close(self, stop_server: bool = True):
        self.detach_script()
        if stop_server:
            if self.frida_proc and self.frida_proc.poll() is None:
                try:
                    self.frida_proc.terminate()
                    self.frida_proc.wait(timeout=2)
                except Exception:
                    try:
                        self.frida_proc.kill()
                    except Exception:
                        pass
            self.frida_proc = None
            try:
                self.adb.root_sh("pkill -9 -f frida-server || true", timeout=5)
            except Exception:
                pass
