import os
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from apcleaner import windows


class LockDiagnosticsTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows copy command")
    def test_copy_uses_destination_permissions_and_keeps_precise_error(self):
        with tempfile.TemporaryDirectory(prefix="APCleaner-copy-log-") as temp:
            log = Path(temp) / "copy.log"
            log.write_text("ERROR 5 (0x00000005) Copying File\nAccess is denied.\n", encoding="utf-16")
            with patch.object(windows.subprocess, "run", return_value=SimpleNamespace(returncode=8)) as run:
                with self.assertRaisesRegex(OSError, "Access is denied"):
                    windows.copy_folder(Path(temp) / "source", Path(temp) / "target", log)
            command = run.call_args.args[0]
            self.assertIn("/COPY:DAT", command)
            self.assertNotIn("/COPY:DATS", command)
            self.assertNotIn("/MIR", command)
            self.assertNotIn("/MOVE", command)

    def test_protected_move_refuses_own_extracted_runtime(self):
        with tempfile.TemporaryDirectory(prefix="APCleaner-runtime-test-") as temp:
            source = Path(temp)
            with patch.object(sys, "_MEIPASS", str(source / "_MEI123"), create=True):
                with self.assertRaisesRegex(OSError, "running from inside"):
                    windows.check_runtime_outside(source)

    def test_loaded_module_lookup_uses_original_path_when_restart_manager_misses_it(self):
        path, original = Path("recovery/module.dll"), Path("original/module.dll")
        with patch.object(windows, "_restart_manager_users", return_value=[]), patch.object(windows, "_module_users", return_value=[{"name": "Camera host", "pid": 12}]) as modules:
            result = windows.file_users(path, original)
        modules.assert_called_once_with([path, original])
        self.assertEqual(result[0]["pid"], 12)

    def test_restart_manager_result_does_not_require_process_scan(self):
        with patch.object(windows, "_restart_manager_users", return_value=[{"name": "App", "pid": 3}]), patch.object(windows, "_module_users") as modules:
            self.assertEqual(windows.file_users(Path("file.dll"))[0]["pid"], 3)
        modules.assert_not_called()

    def test_unavailable_diagnostics_still_provide_retry_guidance(self):
        with tempfile.TemporaryDirectory(prefix="APCleaner-lock-test-") as temp:
            path = Path(temp) / "file.dll"
            path.write_text("data")
            with patch.object(windows, "file_users", side_effect=OSError("Unavailable")):
                message = windows.deletion_hint(path, PermissionError("Access denied"))
            self.assertIn("restart Windows", message)
            self.assertIn("Administrator mode", message)

    @unittest.skipUnless(os.name == "nt", "Windows integration")
    def test_native_module_lookup_finds_current_process(self):
        found = windows._module_users([Path(sys.executable)])
        self.assertTrue(any(item["pid"] == os.getpid() for item in found))

    @unittest.skipUnless(os.name == "nt", "Windows integration")
    def test_restart_manager_accepts_an_unlocked_test_file(self):
        with tempfile.TemporaryDirectory(prefix="APCleaner-lock-test-") as temp:
            path = Path(temp) / "file.txt"
            path.write_text("data")
            self.assertEqual(windows._restart_manager_users(path), [])

    @unittest.skipUnless(os.name == "nt", "Windows file-sharing and owner lookup")
    def test_real_lock_reports_holder_and_releases_when_test_process_exits(self):
        with tempfile.TemporaryDirectory(prefix="APCleaner-owner-test-") as temp:
            path = Path(temp) / "held.txt"
            path.write_text("isolated test data")
            child = subprocess.Popen([sys.executable, "-u", "-c",
                                      'import sys; f=open(sys.argv[1], "rb"); print("ready", flush=True); sys.stdin.readline(); f.close()',
                                      str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
            try:
                self.assertEqual(child.stdout.readline().strip(), "ready")
                with self.assertRaises(OSError):
                    windows.check_relocation_access(path)
                self.assertTrue(any(user["pid"] == child.pid for user in windows.file_users(path)))
                self.assertEqual(path.read_text(), "isolated test data")
            finally:
                child.communicate("\n", timeout=10)
            windows.check_relocation_access(path)
            self.assertEqual(path.read_text(), "isolated test data")


if __name__ == "__main__":
    unittest.main()
