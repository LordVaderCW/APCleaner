"""Conflicts, failed-copy retries and protection boundaries use disposable data."""
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from apcleaner import windows
from apcleaner.core import Manager, Root, SafetyError, VerificationBlocked, Store, manifest, roots_for, scan_roots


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

    def test_preflight_reports_all_unreadable_paths_and_owners_without_deleting(self):
        from apcleaner import core
        (self.source / "second").write_text("blocked too")
        (self.target / "keep").write_text("destination kept")
        original = core.fingerprint
        def unreadable(path):
            if path in (self.source / "settings", self.source / "second"):
                raise PermissionError("Injected access denied without a filename")
            return original(path)
        with patch.object(core, "fingerprint", side_effect=unreadable), patch.object(windows, "file_users", return_value=[{"name": "Example App", "pid": 4321}]):
            with self.assertRaises(VerificationBlocked) as caught:
                self.manager.relocate(self.source, self.destination, mode="restart")
        issues = caught.exception.issues
        self.assertEqual({item["path"] for item in issues}, {str(self.source / "settings"), str(self.source / "second")})
        self.assertTrue(all(item["users"][0]["pid"] == 4321 for item in issues))
        self.assertFalse(self.store.records)
        self.assertEqual((self.target / "keep").read_text(), "destination kept")

    def test_readable_but_rename_locked_file_is_reported_then_recheck_succeeds(self):
        locked = self.source / "settings"
        with locked.open("rb"), patch.object(windows, "file_users", return_value=[]):
            with self.assertRaises(VerificationBlocked) as caught:
                self.manager.relocation_preview(self.source, self.destination)
        self.assertIn(str(locked), [item["path"] for item in caught.exception.issues])
        plan = self.manager.relocation_preview(self.source, self.destination)
        self.assertIn("settings", plan["source_manifest"])

    def test_failed_owner_lookup_keeps_file_reason(self):
        with (self.source / "settings").open("rb"), patch.object(windows, "file_users", side_effect=OSError("Unavailable")):
            with self.assertRaises(VerificationBlocked) as caught:
                self.manager.relocation_preview(self.source, self.destination)
        self.assertTrue(caught.exception.issues[0]["reason"])
        self.assertEqual(caught.exception.issues[0]["users"], [])

    def test_runtime_in_temp_is_in_blocker_report_with_own_pid(self):
        import sys
        source = self.temp_source()
        with patch.object(windows, "is_admin", return_value=True), patch.object(sys, "_MEIPASS", str(source / "_MEI123"), create=True):
            with self.assertRaises(VerificationBlocked) as caught:
                self.manager.relocation_preview(source, self.destination, protected_mode=True)
        self.assertEqual(caught.exception.issues[0]["path"], str(source / "_MEI123"))
        self.assertEqual(caught.exception.issues[0]["users"][0]["pid"], os.getpid())

    def test_manual_junction_preserves_target_and_links_missing_original(self):
        source = self.local / "AlreadyMoved"
        (self.target / "data").write_text("keep target")
        plan = self.manager.junction_preview(source, self.target)
        record = self.manager.add_junction(source, self.target, preview=plan)
        self.assertTrue(source.is_junction())
        self.assertEqual((source / "data").read_text(), "keep target")
        self.assertEqual(record["status"], "junction added")
        self.assertNotIn("backup", record)
        record["status"] = "linking"
        self.manager.reconcile()
        self.assertEqual(record["status"], "junction added")

    def test_manual_junction_never_replaces_existing_source(self):
        with self.assertRaisesRegex(SafetyError, "already exists"):
            self.manager.junction_preview(self.source, self.target)
        self.assertEqual((self.source / "settings").read_text(), "original settings")

    def test_manual_junction_stale_source_and_destination_are_rejected(self):
        source = self.local / "AlreadyMoved"
        plan = self.manager.junction_preview(source, self.target)
        source.mkdir()
        with self.assertRaises(SafetyError):
            self.manager.add_junction(source, self.target, preview=plan)
        source.rmdir()
        self.target.rename(self.target.with_name("OldTarget"))
        self.target.mkdir()
        with self.assertRaisesRegex(SafetyError, "changed after review"):
            self.manager.add_junction(source, self.target, preview=plan)
        self.assertFalse(source.exists())

    def test_manual_junction_failure_does_not_delete_target(self):
        source = self.local / "AlreadyMoved"
        (self.target / "data").write_text("keep")
        plan = self.manager.junction_preview(source, self.target)
        with patch.object(windows, "create_junction", side_effect=OSError("Injected link failure")):
            with self.assertRaises(OSError):
                self.manager.add_junction(source, self.target, preview=plan)
        self.assertFalse(source.exists())
        self.assertEqual((self.target / "data").read_text(), "keep")
        self.assertEqual(self.store.records[-1]["status"], "not moved")

    def test_manual_junction_respects_appdata_and_protection_boundaries(self):
        for source in (self.base / "Outside", self.local / "Microsoft", self.local):
            with self.assertRaises(SafetyError):
                self.manager.junction_preview(source, self.target, protected_mode=True)
        file = self.target / "file.txt"
        file.write_text("not a folder")
        with self.assertRaisesRegex(SafetyError, "individual file"):
            self.manager.junction_preview(self.local / "Missing", file)
        with patch.object(windows, "is_admin", return_value=False):
            with self.assertRaises(SafetyError):
                self.manager.junction_preview(self.local / "Temp", self.target, protected_mode=True)

    def test_skip_copy_verification_does_not_read_copied_contents(self):
        from apcleaner import core
        self.target.rmdir()
        fingerprint = core.fingerprint
        def no_destination_reads(path):
            if path == self.target or self.target in path.parents:
                raise AssertionError("Copied data must not be fingerprinted in skip mode")
            return fingerprint(path)
        progress = []
        self.manager.overall = progress.append
        with patch.object(core, "fingerprint", side_effect=no_destination_reads):
            record = self.manager.relocate(self.source, self.destination, verify_copies=False)
        self.assertFalse(record["verify_copies"])
        self.assertEqual(record["status"], "relocated")
        self.assertFalse(Path(record["backup"]).exists())
        self.assertEqual((self.target / "settings").read_text(), "original settings")
        self.assertEqual(progress, sorted(progress))
        self.assertEqual(progress[-1], 100)
        self.assertTrue(any(0 < value < 100 for value in progress))

    def test_skip_copy_verification_still_keeps_original_when_copy_reports_failure(self):
        self.target.rmdir()
        with patch.object(windows, "copy_folder", side_effect=OSError("Copy failed")):
            with self.assertRaises(SafetyError):
                self.manager.relocate(self.source, self.destination, verify_copies=False)
        self.assertFalse(self.source.is_junction())
        self.assertEqual((self.source / "settings").read_text(), "original settings")

    def test_verification_choice_cannot_change_after_review(self):
        plan = self.manager.relocation_preview(self.source, self.destination, verify_copies=True)
        with self.assertRaisesRegex(SafetyError, "changed after the preview"):
            self.manager.relocate(self.source, self.destination, mode="merge", preview=plan, verify_copies=False)
        self.assertFalse(self.store.records)

    def test_skip_mode_is_explicitly_unverified_even_if_a_copy_reports_false_success(self):
        self.target.rmdir()
        def bad_copy(source, target, log):
            (target / "settings").write_text("injected bad copy")
        with patch.object(windows, "copy_folder", side_effect=bad_copy):
            record = self.manager.relocate(self.source, self.destination, verify_copies=False)
        # This is the documented risk of the opt-in mode; default mode rejects it.
        self.assertFalse(record["verify_copies"])
        self.assertEqual((self.source / "settings").read_text(), "injected bad copy")
        self.assertFalse(Path(record["backup"]).exists())


if __name__ == "__main__":
    unittest.main()
