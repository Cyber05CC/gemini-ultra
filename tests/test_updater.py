import hashlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import updater


class _FakeResponse:
    def __init__(self, data: bytes):
        self._bio = io.BytesIO(data)
        self.headers = {"Content-Length": str(len(data))}

    def read(self, n: int = -1) -> bytes:
        return self._bio.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class UpdaterTests(unittest.TestCase):
    def test_needs_update_checks_sha_and_commit(self):
        local = {"version": "1.0.20261204-aaa1111", "commit": "a" * 40}
        same = {"version": "1.0.20261204-aaa1111", "commit": "a" * 40, "sha256": "b" * 64}
        self.assertFalse(updater.needs_update(local, same, current_exe_sha="c" * 64))

        # Identical EXE sha -> never updates even if commit differs
        self.assertFalse(updater.needs_update(local, {"commit": "d" * 40, "sha256": "b" * 64}, current_exe_sha="b" * 64))

        # Newer commit & different sha -> updates
        newer = {"version": "1.0.20261204-eee2222", "commit": "e" * 40, "sha256": "f" * 64}
        self.assertTrue(updater.needs_update(local, newer, current_exe_sha="c" * 64))

        # Invalid/short sha rejected safely
        self.assertFalse(updater.needs_update(local, {"commit": "e" * 40, "sha256": "bad"}, current_exe_sha="c" * 64))

        # Newer local build never downgrades to an older remote build
        newer_local = {
            "version": "1.0.2026.12.04-1348-4274704",
            "commit": "4" * 40,
            "built_at": "2026-12-04T13:48:14Z",
        }
        older_remote = {
            "version": "1.0.2026.12.04-1337-870a40a",
            "commit": "8" * 40,
            "built_at": "2026-12-04T13:37:06Z",
            "sha256": "f" * 64,
        }
        self.assertFalse(updater.needs_update(newer_local, older_remote, current_exe_sha="c" * 64))
        newer_remote = {
            "version": "1.0.2026.12.04-1355-9999999",
            "commit": "9" * 40,
            "built_at": "2026-12-04T13:55:00Z",
            "sha256": "f" * 64,
        }
        self.assertTrue(updater.needs_update(newer_local, newer_remote, current_exe_sha="c" * 64))

    def test_download_new_exe_resumes_truncated_stream(self):
        payload = b"MZ" + (b"\xAB" * (11 * 1024 * 1024))
        sha = hashlib.sha256(payload).hexdigest()
        split = 6 * 1024 * 1024

        class _PartialResp(_FakeResponse):
            def __init__(self, chunk: bytes, status: int):
                super().__init__(chunk)
                self.status = status

        responses = [
            _PartialResp(payload[:split], 200),
            _PartialResp(payload[split:], 206),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "Gemini.exe.new"
            with patch("urllib.request.urlopen", side_effect=responses):
                self.assertTrue(updater._download_new_exe(dst, len(payload), sha, cache_key="test"))
                self.assertEqual(dst.read_bytes(), payload)

    def test_clean_env_removes_pyinstaller_vars_and_sets_guard(self):
        with patch.dict(os.environ, {
            "_PYI_APPLICATION_HOME_DIR": "C:\\Temp\\_MEI123",
            "_MEIPASS2": "C:\\Temp\\_MEI123",
            "QT_PLUGIN_PATH": "C:\\Temp\\_MEI123\\PyQt6\\Qt6\\plugins",
            "KEEP_ME": "hello",
        }, clear=False):
            env = updater._clean_env_for_relaunch()
            self.assertNotIn("_PYI_APPLICATION_HOME_DIR", env)
            self.assertNotIn("_MEIPASS2", env)
            self.assertNotIn("QT_PLUGIN_PATH", env)
            self.assertEqual(env["KEEP_ME"], "hello")
            self.assertEqual(env[updater._LOOP_GUARD_ENV], "1")

    def test_loop_guard_prevents_repeated_check(self):
        with patch.dict(os.environ, {updater._LOOP_GUARD_ENV: "1"}):
            with patch.object(updater, "fetch_remote_manifest") as mock_fetch:
                res = updater.check_and_apply_update(force=True)
                self.assertFalse(res)
                mock_fetch.assert_not_called()

    def test_download_new_exe_rejects_bad_magic_and_bad_sha(self):
        # 11 MB valid MZ payload vs corrupted SHA
        valid_payload = b"MZ" + (b"\x00" * (11 * 1024 * 1024))
        valid_sha = hashlib.sha256(valid_payload).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "Gemini.exe.new"
            with patch("urllib.request.urlopen", return_value=_FakeResponse(valid_payload)):
                self.assertTrue(updater._download_new_exe(dst, len(valid_payload), valid_sha))
                self.assertTrue(dst.is_file())
            dst.unlink()
            with patch("urllib.request.urlopen", return_value=_FakeResponse(valid_payload)):
                self.assertFalse(updater._download_new_exe(dst, len(valid_payload), "0" * 64))
                self.assertFalse(dst.exists())
            bad_magic = b"NO" + (b"\x00" * (11 * 1024 * 1024))
            bad_sha = hashlib.sha256(bad_magic).hexdigest()
            with patch("urllib.request.urlopen", return_value=_FakeResponse(bad_magic)):
                self.assertFalse(updater._download_new_exe(dst, len(bad_magic), bad_sha))
                self.assertFalse(dst.exists())


if __name__ == "__main__":
    unittest.main()
