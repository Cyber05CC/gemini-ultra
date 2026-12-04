# -*- coding: utf-8 -*-
"""
Build standalone release/Gemini.exe (GUI + Space Grotesk + Billing 9.1.0 + Auto-Updater).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RELEASE_DIR = ROOT / "release"
OUT_EXE = RELEASE_DIR / "Gemini.exe"
MANIFEST_PATH = RELEASE_DIR / "manifest.json"
BUILD_INFO_PATH = ROOT / "build_info.json"
ICON_PATH = ROOT / "app.ico"


def git_info() -> tuple[str, str]:
    try:
        full = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, stderr=subprocess.DEVNULL, text=True).strip()
        short = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, stderr=subprocess.DEVNULL, text=True).strip()
        return full, short
    except Exception:
        return "", ""


def ensure_icon():
    try:
        from PIL import Image, ImageDraw, ImageFont
        img = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle([8, 8, 248, 248], radius=56, fill=(9, 9, 11, 255), outline=(255, 255, 255, 255), width=8)
        font_file = ROOT / "fonts" / "SpaceGrotesk-Bold.ttf"
        font = ImageFont.truetype(str(font_file), 108) if font_file.is_file() else ImageFont.load_default()
        bbox = d.textbbox((0, 0), "G1", font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        d.text(((256 - tw) / 2 - bbox[0], (256 - th) / 2 - bbox[1]), "G1", fill=(255, 255, 255, 255), font=font)
        img.save(ICON_PATH, format="ICO", sizes=[(256, 256), (128, 128), (64, 64), (32, 32), (16, 16)])
        print(f"[*] Generated icon: {ICON_PATH.name}")
    except Exception as exc:
        print(f"[!] Icon generation skipped: {exc}")


def main():
    print("=" * 64)
    print("  Building Standalone Gemini.exe (Minimalist UI - arslon.ai)")
    print("=" * 64)

    try:
        import PyInstaller.__main__ as pyi
    except ImportError:
        print("[x] PyInstaller is not installed! Install with: pip install pyinstaller")
        sys.exit(1)

    ensure_icon()
    full_sha, short_sha = git_info()
    stamp = datetime.now(timezone.utc).strftime("%Y.%m.%d-%H%M")
    version = f"1.0.{stamp}" + (f"-{short_sha}" if short_sha else "")
    built_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    build_info = {
        "name": "Gemini.exe",
        "version": version,
        "commit": full_sha,
        "short_commit": short_sha,
        "built_at": built_at,
        "author": "arslon.ai",
        "telegram": "@darken_ai",
    }
    BUILD_INFO_PATH.write_text(json.dumps(build_info, indent=2), encoding="utf-8")
    print(f"[*] Build version: {version}")

    extra_datas = [
        "--add-data", f"{BUILD_INFO_PATH}{os.pathsep}.",
    ]
    fonts_dir = ROOT / "fonts"
    if fonts_dir.is_dir():
        extra_datas.extend(["--add-data", f"{fonts_dir}{os.pathsep}fonts"])
        print(f"[*] Space Grotesk fonts: {fonts_dir}")

    try:
        import frida_tools
        bridges = Path(frida_tools.__file__).resolve().parent / "bridges"
        if bridges.is_dir():
            extra_datas.extend(["--add-data", f"{bridges}{os.pathsep}frida_tools/bridges"])
            print(f"[*] frida_tools bridges: {bridges}")
    except Exception:
        pass

    icon_args = ["--icon", str(ICON_PATH)] if ICON_PATH.is_file() else []

    RELEASE_DIR.mkdir(parents=True, exist_ok=True)
    args = [
        str(ROOT / "main.py"),
        "--name", "Gemini",
        "--onefile",
        "--windowed",
        "--clean",
        "--noconfirm",
        "--distpath", str(ROOT / "dist"),
        "--workpath", str(ROOT / "build"),
        "--specpath", str(ROOT),
        "--hidden-import", "frida",
        "--hidden-import", "frida_tools",
        "--hidden-import", "plan_a_core",
        "--hidden-import", "device_bridge",
        "--hidden-import", "module_910_b64",
        "--hidden-import", "updater",
        "--hidden-import", "ui_app",
        "--hidden-import", "PyQt6",
        *icon_args,
        *extra_datas,
    ]
    print("[*] Running PyInstaller...")
    pyi.run(args)

    built = ROOT / "dist" / "Gemini.exe"
    if not built.is_file():
        print("[x] Build failed: dist/Gemini.exe not found!")
        sys.exit(1)

    shutil.copy2(built, OUT_EXE)
    raw = OUT_EXE.read_bytes()
    sha256 = hashlib.sha256(raw).hexdigest()
    size_mb = len(raw) / (1024 * 1024)

    manifest = {
        **build_info,
        "sha256": sha256,
        "size": len(raw),
    }
    MANIFEST_PATH.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    for junk in (ROOT / "build", ROOT / "dist", ROOT / "Gemini.spec"):
        try:
            if junk.is_dir():
                shutil.rmtree(junk, ignore_errors=True)
            elif junk.is_file():
                junk.unlink(missing_ok=True)
        except OSError:
            pass

    print()
    print("=" * 64)
    print(f"[+] Build SUCCESSFUL: {OUT_EXE} ({size_mb:.1f} MB)")
    print(f"[+] Version         : {version}")
    print(f"[+] SHA-256         : {sha256}")
    print(f"[+] Manifest        : {MANIFEST_PATH}")
    print("=" * 64)


if __name__ == "__main__":
    main()
