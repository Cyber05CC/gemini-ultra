# gemini-ultra

Standalone desktop application for the Google AI Ultra 3-step Play Billing 9.1.0 multi-item replacement flow.

- **Author:** `arslon.ai`
- **Telegram:** `@darken_ai`

## Features

- **Minimalist Monochrome UI (Space Grotesk):** Clean black & white interface with instant Dark/Light toggle, embedded `Space Grotesk` fonts, and zero console popups.
- **Zero Dependencies Standalone Binary:** Built as a single `Gemini.exe` bundling `module_910.apk`, Frida bridge, ADB/emulator auto-discovery, and `frida-server` auto-provisioning.
- **Persistent Frida & Live Order Watcher:** Attaches once per session and detects completed checkouts directly in Google Play `library.db` across Steps 1 -> 2 -> 3.
- **Auto-Update Across All Devices:** Checks the rolling `latest` GitHub Release on startup, verifies binary size, PE header (`MZ`), and SHA-256, swaps atomically, and relaunches automatically.

## Development & Release

Run isolated unit tests:

```bash
python -m unittest discover -s tests -v
```

Build standalone `release/Gemini.exe` locally:

```bash
python build_exe.py
```

Pushing commits to `main` triggers `.github/workflows/auto-release.yml`, which compiles `Gemini.exe` on `windows-latest` and updates the `latest` GitHub Release so all client installations update automatically on launch.
