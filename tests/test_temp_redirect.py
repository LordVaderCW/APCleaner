"""All environment changes use an in-memory registry, never real TEMP/TMP."""
import copy
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from apcleaner import registry, temp_redirect, windows
from apcleaner.core import Manager, Root, SafetyError, Store


class EnvironmentRegistry:
    HKEY_USERS, KEY_QUERY_VALUE, KEY_SET_VALUE = 3, 1, 2
    REG_SZ, REG_EXPAND_SZ = 1, 2

    def __init__(self):
        self.values = {"TEMP": (r"%USERPROFILE%\AppData\Local\Temp", 2), "TMP": (r"C:\old-temp", 1)}
        self.fail_new_tmp = False
        self.writes = []

    def OpenKey(self, hive, key, *args):
        assert hive == self.HKEY_USERS and key == r"S-1-5-21-123\Environment"
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def QueryValueEx(self, key, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        return self.values[name]

    def SetValueEx(self, key, name, reserved, kind, value):
        if self.fail_new_tmp and name == "TMP" and value != r"C:\old-temp":
            raise PermissionError("Injected TMP write failure")
        self.writes.append((name, value))
        self.values[name] = value, kind

    def DeleteValue(self, key, name):
        del self.values[name]


@unittest.skipUnless(os.name == "nt", "Windows destination validation")
class TempRedirectTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="APCleaner-temp-settings-test-")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.profile = self.base / "profile"
        self.local = self.profile / "AppData" / "Local"
        self.source = self.local / "Temp"
        self.source.mkdir(parents=True)
        (self.source / "in-use.txt").write_text("keep original")
        self.destination = self.base / "AppDataMoved"
        self.destination.mkdir()
        self.target = self.destination / "Local" / "Temp"
        self.store = Store(self.local / "APCleaner")
        self.manager = Manager([Root("Local", self.local)], self.store)
        self.fake = EnvironmentRegistry()
        for patcher in (patch.object(registry, "winreg", self.fake),
                        patch.object(registry, "profile_sid", return_value="S-1-5-21-123"),
                        patch.object(windows, "is_admin", return_value=True),
                        patch.object(windows, "notify_environment"),
                        patch.object(Path, "home", return_value=self.profile)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def redirect(self):
        plan = temp_redirect.preview(self.manager, self.source, self.destination)
        return temp_redirect.redirect(self.manager, self.source, self.destination, plan)

    def test_locked_original_is_not_read_moved_or_deleted_and_settings_undo(self):
        before = copy.deepcopy(self.fake.values)
        with (self.source / "in-use.txt").open("rb"), patch("apcleaner.core.fingerprint", side_effect=AssertionError("Must not read live Temp")):
            record = self.redirect()
        self.assertEqual(record["status"], "Temp redirected")
        self.assertFalse(self.source.is_junction())
        self.assertEqual((self.source / "in-use.txt").read_text(), "keep original")
        self.assertFalse((self.target / "in-use.txt").exists())
        self.assertTrue(all(value[0] == str(self.target) for value in self.fake.values.values()))
        self.assertEqual(record["size"], 0)
        self.assertNotIn(record, self.manager.clearable_history())
        report = temp_redirect.undo(record, self.store)
        self.assertEqual(report["changed"], 2)
        self.assertEqual(self.fake.values, before)
        self.assertEqual(record["status"], "restored")

    def test_missing_user_setting_is_created_and_removed_on_undo(self):
        del self.fake.values["TMP"]
        record = self.redirect()
        temp_redirect.undo(record, self.store)
        self.assertNotIn("TMP", self.fake.values)

    def test_existing_destination_contents_are_preserved(self):
        self.target.mkdir(parents=True)
        (self.target / "keep.txt").write_text("existing temp")
        self.redirect()
        self.assertEqual((self.target / "keep.txt").read_text(), "existing temp")

    def test_stale_preview_changes_neither_setting(self):
        plan = temp_redirect.preview(self.manager, self.source, self.destination)
        self.fake.values["TMP"] = ("changed elsewhere", 1)
        before = copy.deepcopy(self.fake.values)
        with self.assertRaisesRegex(SafetyError, "changed after the preview"):
            temp_redirect.redirect(self.manager, self.source, self.destination, plan)
        self.assertEqual(self.fake.values, before)
        self.assertFalse(self.fake.writes)

    def test_second_write_failure_rolls_back_first(self):
        before = copy.deepcopy(self.fake.values)
        self.fake.fail_new_tmp = True
        with self.assertRaisesRegex(SafetyError, "Injected TMP write failure"):
            self.redirect()
        self.assertEqual(self.fake.values, before)
        self.assertEqual(self.store.records[-1]["status"], "not moved")

    def test_undo_preserves_later_setting_changes(self):
        record = self.redirect()
        self.fake.values["TEMP"] = ("later location", 1)
        report = temp_redirect.undo(record, self.store)
        self.assertEqual(len(report["skipped"]), 1)
        self.assertEqual(self.fake.values["TEMP"], ("later location", 1))
        self.assertEqual(self.fake.values["TMP"], (r"C:\old-temp", 1))
        self.assertEqual(record["status"], "needs attention")

    def test_unwritable_destination_never_updates_registry(self):
        with patch.object(windows, "check_user_writable", side_effect=PermissionError("No normal user access")):
            with self.assertRaises(PermissionError):
                self.redirect()
        self.assertFalse(self.fake.writes)
        self.assertFalse(self.store.records)

    def test_requires_same_profile_and_admin(self):
        with patch.object(Path, "home", return_value=self.base / "other"):
            with self.assertRaisesRegex(SafetyError, "selected profile"):
                self.redirect()
        with patch.object(windows, "is_admin", return_value=False):
            with self.assertRaisesRegex(SafetyError, "Administrator"):
                self.redirect()
        self.assertFalse(self.fake.writes)

    def test_reparse_destination_rejected(self):
        outside = self.base / "other"
        outside.mkdir()
        self.target.parent.mkdir()
        windows.create_junction(self.target, outside)
        with self.assertRaises(SafetyError):
            self.redirect()
        self.assertFalse(self.fake.writes)

    def test_journal_precedes_each_registry_write(self):
        original = self.fake.SetValueEx
        def checked(key, name, reserved, kind, value):
            saved = Store(self.store.path).records[-1]
            item = next(item for item in saved["temp_registry"] if item["name"] == name)
            self.assertEqual(item["status"], "pending")
            self.assertIsNotNone(item["old"])
            return original(key, name, reserved, kind, value)
        self.fake.SetValueEx = checked
        self.redirect()

    def test_interruption_keeps_undo_and_blocks_destination_reuse(self):
        record = self.redirect()
        record["status"] = "redirecting"
        self.store.save(record)
        self.manager.reconcile()
        self.assertEqual(record["status"], "needs attention")
        with self.assertRaisesRegex(SafetyError, "active Temp settings"):
            self.manager._validate_destination(self.target)
        temp_redirect.undo(record, self.store)
        self.manager._validate_destination(self.target)

    def test_invalid_registry_names_rejected_before_writes(self):
        record = self.redirect()
        self.fake.writes.clear()
        record["temp_registry"][0]["name"] = "PATH"
        with self.assertRaises(SafetyError):
            temp_redirect.undo(record, self.store)
        self.assertFalse(self.fake.writes)
