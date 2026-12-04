import os
import unittest
from unittest.mock import patch

import updater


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


if __name__ == "__main__":
    unittest.main()
