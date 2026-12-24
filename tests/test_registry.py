import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from apcleaner.core import Store
from apcleaner.registry import apply, preview, replace_reference


class ReferenceTests(unittest.TestCase):
    def test_exact_and_descendant(self):
        self.assertEqual(replace_reference(r"C:\AppData\Foo", r"C:\AppData\Foo", r"G:\AppData\Foo"), r"G:\AppData\Foo")
        self.assertEqual(replace_reference(r"c:\appdata\foo\config", r"C:\AppData\Foo", r"G:\AppData\Foo"), r"G:\AppData\Foo\config")

    def test_does_not_replace_similar_name_or_embedded_reference(self):
        for value in [r"C:\AppData\Foobar", r"prefix C:\AppData\Foo", r"C:\AppData\Foo Extra"]:
            self.assertEqual(replace_reference(value, r"C:\AppData\Foo", r"G:\AppData\Foo"), value)

    def test_quoted_executable(self):
        self.assertEqual(replace_reference(r'"C:\AppData\Foo\app.exe" --start', r"C:\AppData\Foo", r"G:\AppData\Foo"), r'"G:\AppData\Foo\app.exe" --start')

    def test_environment_reference(self):
        with patch.dict(os.environ, {"APC_TEST_PATH": r"C:\AppData"}):
            value = r"%APC_TEST_PATH%\Foo\settings"
            self.assertEqual(replace_reference(value, r"C:\AppData\Foo", r"G:\AppData\Foo", expand=True), r"G:\AppData\Foo\settings")


class FakeRegistry:
    HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE, HKEY_USERS = 1, 2, 3
    KEY_WOW64_64KEY, KEY_WOW64_32KEY, KEY_QUERY_VALUE, KEY_SET_VALUE = 256, 512, 1, 2
    REG_SZ, REG_EXPAND_SZ, REG_MULTI_SZ = 1, 2, 7

    def __init__(self):
        self.value = (r"C:\old", 1)

    def OpenKey(self, *args):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def QueryValueEx(self, *args):
        return self.value

    def SetValueEx(self, key, name, reserved, kind, value):
        self.value = value, kind


class PreviewRegistry(FakeRegistry):
    KEY_READ = 0x20019

    def __init__(self, values):
        self.values = values

    def OpenKey(self, hive, name, *args):
        from contextlib import nullcontext
        return nullcontext(name)

    def QueryInfoKey(self, key):
        return (1, len(self.values), 0) if key == "Software" else (0, 1, 0)

    def EnumValue(self, key, index):
        if key == "Software":
            return self.values[index]
        return "ChildPath", r"C:\old\child", self.REG_SZ

    def EnumKey(self, key, index):
        return "Example"

    def SetValueEx(self, *args):
        raise AssertionError("A registry preview must never write values")


class RegistryPreviewTests(unittest.TestCase):
    def scan_after(self, values):
        backend = PreviewRegistry([*values, ("ValidPath", r"C:\old\data", FakeRegistry.REG_SZ)])
        with patch("apcleaner.registry.winreg", backend):
            matches, skipped = preview(Path(r"C:\old"), Path(r"G:\new"))
        self.assertEqual(skipped, 0)
        self.assertEqual([item["name"] for item in matches],
                         ["ValidPath", "ChildPath", "ValidPath", "ChildPath"])
        self.assertEqual(matches[0]["new"], r"G:\new\data")
        return matches

    def test_empty_multi_string_does_not_abort_values_or_child_keys(self):
        self.scan_after([("Empty", None, FakeRegistry.REG_MULTI_SZ)])

    def test_empty_scalar_strings_do_not_abort_preview(self):
        self.scan_after([("EmptyString", None, FakeRegistry.REG_SZ),
                         ("EmptyExpandedString", None, FakeRegistry.REG_EXPAND_SZ)])

    def test_empty_and_malformed_payloads_are_left_untouched(self):
        self.scan_after([("EmptyList", [], FakeRegistry.REG_MULTI_SZ),
                         ("BlankList", [""], FakeRegistry.REG_MULTI_SZ),
                         ("BadList", [None], FakeRegistry.REG_MULTI_SZ),
                         ("WrongListType", r"C:\old", FakeRegistry.REG_MULTI_SZ),
                         ("WrongStringType", b"C:\\old", FakeRegistry.REG_SZ)])

    def test_valid_multi_string_keeps_unmatched_items(self):
        old = ["", r"C:\old\data", r"C:\other"]
        backend = PreviewRegistry([("Paths", old, FakeRegistry.REG_MULTI_SZ)])
        with patch("apcleaner.registry.winreg", backend):
            matches, skipped = preview(Path(r"C:\old"), Path(r"G:\new"))
        self.assertEqual(matches[0]["old"], old)
        self.assertEqual(matches[0]["new"], ["", r"G:\new\data", r"C:\other"])
        self.assertEqual(old, ["", r"C:\old\data", r"C:\other"])
        self.assertEqual(skipped, 0)


class RegistryTransactionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="APCleaner-registry-test-")
        self.store = Store(Path(self.temp.name))
        self.fake = FakeRegistry()
        self.change = {"hive": "HKCU", "key": r"Software\Example", "view": "64", "name": "Path",
                       "type": 1, "old": r"C:\old", "new": r"G:\new", "status": "preview"}
        self.record = {"id": "test"}
        self.store.add(self.record)

    def tearDown(self):
        self.temp.cleanup()

    def test_apply_and_undo_preserve_type_and_original(self):
        with patch("apcleaner.registry.winreg", self.fake):
            report = apply(self.record, [self.change], self.store)
            self.assertEqual(report["changed"], 1)
            self.assertEqual(self.fake.value, (r"G:\new", 1))
            saved = Store(self.store.path).records[0]
            self.assertEqual(saved["registry"][0]["old"], r"C:\old")
            report = apply(self.record, [], self.store, undo=True)
            self.assertEqual(self.fake.value, (r"C:\old", 1))

    def test_stale_value_not_overwritten(self):
        self.fake.value = ("another app changed this", 1)
        with patch("apcleaner.registry.winreg", self.fake):
            report = apply(self.record, [self.change], self.store)
        self.assertEqual(report["changed"], 0)
        self.assertEqual(len(report["skipped"]), 1)
        self.assertEqual(self.fake.value[0], "another app changed this")

    def test_undo_does_not_overwrite_later_change(self):
        with patch("apcleaner.registry.winreg", self.fake):
            apply(self.record, [self.change], self.store)
            self.fake.value = ("newer value", 1)
            report = apply(self.record, [], self.store, undo=True)
        self.assertEqual(report["changed"], 0)
        self.assertEqual(self.fake.value[0], "newer value")

    def test_journal_written_before_registry_edit(self):
        def checked_set(key, name, reserved, kind, value):
            saved = Store(self.store.path).records[0]
            self.assertEqual(saved["registry"][0]["status"], "pending")
            self.assertEqual(saved["registry"][0]["old"], r"C:\old")
            self.fake.value = value, kind
        self.fake.SetValueEx = checked_set
        with patch("apcleaner.registry.winreg", self.fake):
            apply(self.record, [self.change], self.store)


if __name__ == "__main__":
    unittest.main()
