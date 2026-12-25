"""Conflicts, failed-copy retries and protection boundaries use disposable data."""
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from apcleaner import windows
from apcleaner.core import Manager, Root, SafetyError, Store, manifest, roots_for, scan_roots


@unittest.skipUnless(os.name == "nt", "Windows relocation integration")
class RelocationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="APCleaner-relocation-test-")
        self.base = Path(self.temporary.name)
        self.profile = self.base / "profile"
        self.local = self.profile / "AppData" / "Local"
        self.local.mkdir(parents=True)
        self.store = Store(self.local / "APCleaner")
        self.root = Root("Local", self.local)
        self.manager = Manager([self.root], self.store)
        self.source = self.local / "ExampleApp"
        self.source.mkdir()
        (self.source / "settings").write_text("original settings")
        self.destination = self.base / "AppDataMoved"
        self.target = self.destination / "Local" / "ExampleApp"
        self.target.mkdir(parents=True)

    def tearDown(self):
        # All links and their targets belong to this exact disposable test root.
        self.temporary.cleanup()

    def test_partial_copy_failure_can_be_resumed(self):
        self.target.rmdir()
        (self.source / "second").write_text("more data")
        def partial(source, target, _):
            shutil.copy2(source / "settings", target / "settings")
            raise OSError("Injected copy interruption")
        with patch.object(windows, "copy_folder", side_effect=partial):
            with self.assertRaisesRegex(SafetyError, "Retry copy"):
                self.manager.relocate(self.source, self.destination)
        failed = self.store.records[-1]
        self.assertFalse(self.source.is_junction())
        self.assertFalse((self.target / "second").exists())
        record = self.manager.relocate(self.source, self.destination, mode="merge")
        self.assertEqual(record["status"], "relocated")
        self.assertEqual(failed["status"], "retried")
        self.assertEqual((self.target / "second").read_text(), "more data")
        self.assertFalse(Path(record["backup"]).exists())

    def test_merge_preserves_destination_only_files_and_empty_directories(self):
        (self.target / "other").write_text("keep")
        (self.target / "empty").mkdir()
        shutil.copy2(self.source / "settings", self.target / "settings")
        self.manager.relocate(self.source, self.destination, mode="merge")
        self.assertEqual((self.source / "other").read_text(), "keep")
        self.assertTrue((self.source / "empty").is_dir())

    def test_merge_conflict_changes_nothing(self):
        (self.target / "settings").write_text("destination settings")
        before = manifest(self.target)
        with self.assertRaisesRegex(SafetyError, "Merge found"):
            self.manager.relocate(self.source, self.destination, mode="merge")
        self.assertEqual(manifest(self.target), before)
        self.assertFalse(self.source.is_junction())
        self.assertFalse(self.store.records)

    def test_overwrite_replaces_even_same_size_and_timestamp_conflicts(self):
        source = self.source / "settings"
        target = self.target / "settings"
        target.write_bytes(b"X" * source.stat().st_size)
        os.utime(target, ns=(source.stat().st_atime_ns, source.stat().st_mtime_ns))
        (self.target / "keep").write_text("destination only")
        record = self.manager.relocate(self.source, self.destination, mode="overwrite")
        self.assertEqual(target.read_text(), "original settings")
        self.assertEqual((self.target / "keep").read_text(), "destination only")
        self.assertEqual(record["destination_removed"], ["settings"])

    def test_overwrite_handles_file_directory_conflicts(self):
        (self.target / "settings").mkdir()
        (self.target / "settings" / "old").write_text("old")
        (self.source / "folder").mkdir()
        (self.source / "folder" / "new").write_text("new")
        (self.target / "folder").write_text("file")
        self.manager.relocate(self.source, self.destination, mode="overwrite")
        self.assertTrue((self.target / "settings").is_file())
        self.assertEqual((self.target / "folder" / "new").read_text(), "new")

    def test_restart_clears_only_exact_app_destination(self):
        (self.target / "old").mkdir()
        (self.target / "old" / "file").write_text("clear")
        sibling = self.target.parent / "OtherApp"
        sibling.mkdir()
        (sibling / "keep").write_text("safe")
        expected = manifest(self.source)
        self.manager.relocate(self.source, self.destination, mode="restart")
        self.assertEqual(manifest(self.target), expected)
        self.assertEqual((sibling / "keep").read_text(), "safe")

    def test_stale_destination_preview_prevents_deletion(self):
        plan = self.manager.relocation_preview(self.source, self.destination)
        (self.target / "new").write_text("arrived after review")
        with self.assertRaisesRegex(SafetyError, "changed after the preview"):
            self.manager.relocate(self.source, self.destination, mode="restart", preview=plan)
        self.assertEqual((self.target / "new").read_text(), "arrived after review")

    def test_stale_source_preview_prevents_destination_deletion(self):
        (self.target / "keep").write_text("keep")
        plan = self.manager.relocation_preview(self.source, self.destination)
        (self.source / "settings").write_text("changed source")
        with self.assertRaisesRegex(SafetyError, "changed after the preview"):
            self.manager.relocate(self.source, self.destination, mode="restart", preview=plan)
        self.assertEqual((self.target / "keep").read_text(), "keep")

    def test_unreadable_source_prevents_restart(self):
        (self.target / "keep").write_text("keep")
        with patch("apcleaner.core.manifest", side_effect=PermissionError("locked source")):
            with self.assertRaisesRegex(SafetyError, "No move was started"):
                self.manager.relocate(self.source, self.destination, mode="restart")
        self.assertEqual((self.target / "keep").read_text(), "keep")

    def test_nested_destination_junction_prevents_restart(self):
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "keep").write_text("safe")
        junction = self.target / "link"
        windows.create_junction(junction, outside)
        with self.assertRaises(SafetyError):
            self.manager.relocate(self.source, self.destination, mode="restart")
        self.assertEqual((outside / "keep").read_text(), "safe")
        junction.rmdir()

    def test_live_destination_from_another_junction_is_refused(self):
        junction = self.local / "OtherApp"
        windows.create_junction(junction, self.target)
        with self.assertRaisesRegex(SafetyError, "already used"):
            self.manager.relocate(self.source, self.destination, mode="restart")
        junction.rmdir()

    def test_known_live_destination_refused_even_without_junction(self):
        self.store.add({"id": "123", "kind": "relocation", "status": "relocated", "target": str(self.target)})
        with self.assertRaisesRegex(SafetyError, "another relocation"):
            self.manager.relocate(self.source, self.destination, mode="restart")

    def test_failed_restart_keeps_source_and_can_be_retried(self):
        (self.target / "old").write_text("delete approved")
        with patch.object(windows, "copy_folder", side_effect=OSError("Injected interruption")):
            with self.assertRaises(SafetyError):
                self.manager.relocate(self.source, self.destination, mode="restart")
        self.assertFalse((self.target / "old").exists())
        self.assertEqual((self.source / "settings").read_text(), "original settings")
        self.manager.relocate(self.source, self.destination, mode="merge")
        self.assertTrue(self.source.is_junction())

    def test_failed_destination_delete_does_not_switch_source(self):
        (self.target / "old").write_text("keep locked")
        with patch.object(windows, "delete_recovery_file", side_effect=PermissionError("locked")):
            with self.assertRaises(SafetyError):
                self.manager.relocate(self.source, self.destination, mode="restart")
        self.assertFalse(self.source.is_junction())
        self.assertEqual((self.target / "old").read_text(), "keep locked")

    def test_programdata_is_never_a_root_or_destination(self):
        program_data = self.base / "ProgramData"
        program_data.mkdir()
        (program_data / "App").mkdir()
        with patch.dict(os.environ, {"ProgramData": str(program_data)}):
            self.assertEqual([root.name for root in roots_for(self.profile)], ["Local"])
            self.assertFalse(scan_roots([Root("Shared", program_data)]).folders)
            self.assertFalse(Manager([Root("Shared", program_data)], self.store).roots)
            with self.assertRaisesRegex(SafetyError, "ProgramData"):
                self.manager.relocate(self.source, program_data)

    def temp_source(self):
        source = self.local / "Temp"
        source.mkdir()
        (source / "scratch").write_text("temporary contents")
        return source

    def test_temp_requires_explicit_mode_and_admin(self):
        source = self.temp_source()
        with self.assertRaises(SafetyError):
            self.manager.relocate(source, self.destination)
        with patch.object(windows, "is_admin", return_value=False):
            with self.assertRaisesRegex(SafetyError, "Administrator"):
                self.manager.relocate(source, self.destination, protected_mode=True)
        self.assertFalse(source.is_junction())

    def test_guarded_temp_move_keeps_link_and_no_original_backup(self):
        source = self.temp_source()
        with patch.object(windows, "is_admin", return_value=True):
            record = self.manager.relocate(source, self.destination, protected_mode=True)
        self.assertTrue(source.is_junction())
        self.assertEqual((source / "scratch").read_text(), "temporary contents")
        self.assertFalse(Path(record["backup"]).exists())
        self.assertTrue(record["protected_mode"])

    def test_temp_lock_preserves_original_and_does_not_switch(self):
        source = self.temp_source()
        with (source / "scratch").open("rb"), patch.object(windows, "is_admin", return_value=True):
            with self.assertRaises(SafetyError):
                self.manager.relocate(source, self.destination, protected_mode=True)
        self.assertFalse(source.is_junction())
        self.assertEqual((source / "scratch").read_text(), "temporary contents")

    def test_protected_mode_never_unlocks_critical_folders_or_removal(self):
        for name in ["Microsoft", "Packages", "Programs", "Credentials"]:
            source = self.local / name
            source.mkdir()
            with patch.object(windows, "is_admin", return_value=True):
                with self.assertRaises(SafetyError):
                    self.manager.relocate(source, self.destination, protected_mode=True)
        with self.assertRaises(SafetyError):
            self.manager.quarantine(self.temp_source())

    def test_interrupted_protected_switch_restores_original(self):
        source = self.temp_source()
        record = self.manager._new_record("relocation", source, self.root)
        record.update(target=str(self.destination / "Local" / "Temp"), status="switching",
                      manifest=manifest(source), protected_mode=True)
        backup = self.manager._backup_path(record)
        backup.parent.mkdir(parents=True)
        self.store.add(record)
        source.rename(backup)
        self.manager.reconcile()
        self.assertEqual(record["status"], "copy failed")
        self.assertEqual((source / "scratch").read_text(), "temporary contents")


if __name__ == "__main__":
    unittest.main()
