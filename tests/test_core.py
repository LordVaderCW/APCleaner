from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from apcleaner import windows
from apcleaner.core import (Cancelled, Manager, Root, SafetyError, Store, VAULT,
                           linked, manifest, scan_roots)


class FilesystemTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="APCleaner-test-")
        self.base = Path(self.temp.name)
        self.local = self.base / "profile" / "AppData" / "Local"
        self.local.mkdir(parents=True)
        self.root = Root("Local", self.local)
        self.store = Store(self.local / "APCleaner")
        self.manager = Manager([self.root], self.store)
        self.destination = self.base / "Destination"
        self.destination.mkdir()

    def tearDown(self):
        # TemporaryDirectory owns this exact test root; all junction targets used
        # in this suite are contained inside it.
        self.temp.cleanup()

    def file(self, relative="ExampleApp/data.txt", content="important user data"):
        path = self.local / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def aged_scan(self):
        with patch("apcleaner.core.time.time_ns", return_value=time.time_ns() + 8 * 86400 * 10**9):
            return scan_roots([self.root])

    def test_scan_sizes_and_conservative_candidates(self):
        self.file("Google/Chrome/User Data/Default/Cache/old", "cache")
        self.file("Unknown/Cache/important", "keep")
        self.file("Microsoft/Credentials/Cache/important", "secret")
        self.file("Temp/scratch", "temp")
        self.file("ExampleApp/database", "database")
        result = self.aged_scan()
        self.assertEqual(len(result.candidates), 2)
        self.assertEqual(sum(folder.size for folder in result.folders), 27)

    def test_recent_files_not_suggested(self):
        self.file("Temp/recent")
        self.assertFalse(scan_roots([self.root]).candidates)

    def test_cancel_scan(self):
        event = threading.Event()
        event.set()
        with self.assertRaises(Cancelled):
            scan_roots([self.root], event)

    def test_quarantine_restore_and_conflict(self):
        path = self.file()
        folder = path.parent
        record = self.manager.quarantine(folder)
        self.assertFalse(folder.exists())
        self.assertTrue(Path(record["backup"]).exists())
        folder.mkdir()
        with self.assertRaises(SafetyError):
            self.manager.restore(record)
        folder.rmdir()
        self.manager.restore(record)
        self.assertEqual(path.read_text(), "important user data")
        self.assertEqual(record["status"], "restored")

    def test_discard_only_backup(self):
        path = self.file()
        record = self.manager.quarantine(path.parent)
        recreated = self.file(content="new data")
        self.manager.discard(record)
        self.assertFalse(Path(record["backup"]).exists())
        self.assertEqual(recreated.read_text(), "new data")

    def test_clear_history_removes_only_finished_rows_and_preserves_files(self):
        done = self.manager.quarantine(self.file("Finished/old").parent)
        self.manager.discard(done)
        pending = self.manager.quarantine(self.file("Pending/keep").parent)
        live = self.file("Finished/new", "live data")
        failed = self.manager._new_record("relocation", self.local / "Failed", self.root)
        failed.update(status="copy failed", target=str(self.destination / "Local" / "Failed"))
        self.store.add(failed)
        self.assertEqual(self.manager.clearable_history(), [done])
        self.assertEqual(self.manager.clear_history([done]), 1)
        self.assertEqual({row["id"] for row in Store(self.store.path).records}, {pending["id"], failed["id"]})
        self.assertTrue(Path(pending["backup"]).exists())
        self.assertEqual(live.read_text(), "live data")

    def test_clear_history_refuses_rows_with_remaining_recovery_data(self):
        record = self.manager.quarantine(self.file().parent)
        record["status"] = "relocated"
        self.store.save(record)
        self.assertFalse(self.manager.clearable_history())
        with self.assertRaises(SafetyError):
            self.manager.clear_history([record])
        self.assertTrue(Path(record["backup"]).exists())
        self.assertEqual(len(Store(self.store.path).records), 1)

    def test_clear_history_rolls_back_all_rows_if_journal_changed(self):
        records = []
        for name in ["First", "Second"]:
            record = self.manager.quarantine(self.file(f"{name}/old").parent)
            self.manager.discard(record)
            records.append(record)
        other = Store(self.store.path)
        other.records[1]["status"] = "needs attention"
        other.save(other.records[1])
        with self.assertRaisesRegex(SafetyError, "History changed"):
            self.manager.clear_history(records)
        self.assertEqual(len(self.store.records), 2)
        self.assertEqual(len(Store(self.store.path).records), 2)

    def test_changed_backup_not_deleted(self):
        path = self.file()
        record = self.manager.quarantine(path.parent)
        backup_file = Path(record["backup"]) / path.name
        backup_file.write_text("new data")
        with self.assertRaises(SafetyError):
            self.manager.discard(record)
        self.assertEqual(backup_file.read_text(), "new data")

    def test_blocked_file_does_not_stop_other_cleanup_and_retry_clears_error(self):
        path = self.file("ExampleApp/blocked.dll", "loaded library")
        self.file("ExampleApp/free.txt", "disposable")
        record = self.manager.quarantine(path.parent)
        backup = Path(record["backup"])
        real_delete = windows.delete_recovery_file
        def delete(candidate):
            if candidate.name == "blocked.dll":
                raise PermissionError("File is in use")
            real_delete(candidate)
        with patch.object(windows, "delete_recovery_file", side_effect=delete), patch.object(windows, "file_users", return_value=[{"name": "Logi Tune", "pid": 123}]):
            with self.assertRaisesRegex(SafetyError, "Logi Tune"):
                self.manager.discard(record)
        self.assertTrue((backup / "blocked.dll").exists())
        self.assertFalse((backup / "free.txt").exists())
        self.assertEqual(record["remaining_size"], len("loaded library"))
        self.assertEqual(record["status"], "deleting")
        self.assertEqual(Store(self.store.path).records[0]["blocked_files"], [str(backup / "blocked.dll")])
        self.manager.discard(record)
        self.assertEqual(record["status"], "backup removed")
        self.assertEqual(record["remaining_size"], 0)
        self.assertNotIn("error", record)
        self.assertNotIn("blocked_files", record)
        self.assertFalse(backup.exists())

    @unittest.skipUnless(os.name == "nt", "Windows integration")
    def test_readonly_recovery_file_is_removed(self):
        path = self.file()
        path.chmod(stat.S_IREAD)
        record = self.manager.quarantine(path.parent)
        self.manager.discard(record)
        self.assertFalse(Path(record["backup"]).exists())

    @unittest.skipUnless(os.name == "nt", "Windows integration")
    def test_readonly_flag_restored_if_delete_is_still_blocked(self):
        path = self.file()
        path.chmod(stat.S_IREAD)
        with patch.object(Path, "unlink", side_effect=PermissionError("Still locked")):
            with self.assertRaises(PermissionError):
                windows.delete_recovery_file(path)
        self.assertTrue(path.stat().st_file_attributes & 1)

    def pending_relocation(self):
        source = self.file("ExampleApp/blocked.dll", "library").parent
        self.file("ExampleApp/settings", "old settings")
        with patch.object(self.manager, "discard", side_effect=SafetyError("Simulated cleanup interruption")):
            with self.assertRaises(SafetyError):
                self.manager.relocate(source, self.destination)
        record = self.store.records[-1]
        record["status"] = "deleting"
        # Simulate a file already removed by the interrupted cleanup.
        (Path(record["backup"]) / "settings").unlink()
        self.store.save(record)
        return record

    @unittest.skipUnless(os.name == "nt", "Windows integration")
    def test_relocation_retry_allows_unrelated_live_data_changes(self):
        record = self.pending_relocation()
        target = Path(record["target"])
        (target / "settings").write_text("new user settings")
        (target / "new file").write_text("new data")
        self.manager.discard(record)
        self.assertEqual(record["status"], "relocated")
        self.assertFalse(Path(record["backup"]).exists())
        self.assertEqual((target / "settings").read_text(), "new user settings")
        self.assertEqual((target / "new file").read_text(), "new data")
        self.assertTrue(Path(record["source"]).is_junction())

    @unittest.skipUnless(os.name == "nt", "Windows integration")
    def test_relocation_retry_keeps_original_if_counterpart_changed(self):
        record = self.pending_relocation()
        (Path(record["target"]) / "blocked.dll").write_text("changed library")
        with self.assertRaisesRegex(SafetyError, "differs"):
            self.manager.discard(record)
        self.assertEqual((Path(record["backup"]) / "blocked.dll").read_text(), "library")

    @unittest.skipUnless(os.name == "nt", "Windows integration")
    def test_relocation_retry_keeps_original_if_counterpart_missing(self):
        record = self.pending_relocation()
        (Path(record["target"]) / "blocked.dll").unlink()
        with self.assertRaisesRegex(SafetyError, "cannot be checked"):
            self.manager.discard(record)
        self.assertTrue((Path(record["backup"]) / "blocked.dll").exists())

    @unittest.skipUnless(os.name == "nt", "Windows integration")
    def test_relocation_retry_rejects_linked_counterpart(self):
        record = self.pending_relocation()
        target = Path(record["target"])
        (target / "blocked.dll").unlink()
        windows.create_junction(target / "blocked.dll", self.base)
        with self.assertRaises(SafetyError):
            self.manager.discard(record)
        (target / "blocked.dll").rmdir()
        self.assertTrue((Path(record["backup"]) / "blocked.dll").exists())

    def test_protected_and_outside_paths(self):
        for path in [self.local, self.local / "Microsoft", self.base / "outside", self.local / VAULT]:
            path.mkdir(exist_ok=True)
            with self.assertRaises(SafetyError):
                self.manager.quarantine(path)

    def test_shared_is_read_only(self):
        path = self.file()
        manager = Manager([Root("Shared", self.local, False)], self.store)
        with self.assertRaises(SafetyError):
            manager.quarantine(path.parent)

    def test_stale_cleanup_preview(self):
        path = self.file("Temp/old")
        candidate = self.aged_scan().candidates[0]
        path.write_text("changed")
        with self.assertRaises(SafetyError):
            self.manager.quarantine(path, candidate=candidate)

    def test_cleanup_candidate_success(self):
        path = self.file("Temp/old")
        candidate = self.aged_scan().candidates[0]
        with patch("apcleaner.core.time.time_ns", return_value=time.time_ns() + 8 * 86400 * 10**9):
            report = self.manager.clean([candidate])
        self.assertEqual(report["count"], 1)
        self.assertFalse(path.exists())
        self.manager.restore(self.store.records[0])
        self.assertTrue(path.exists())

    def test_corrupt_journal_does_not_silently_reset(self):
        self.store.file.write_text("broken JSON")
        with self.assertRaises(SafetyError):
            Store(self.store.path)

    def test_tampered_recovery_location_refused(self):
        path = self.file()
        record = self.manager.quarantine(path.parent)
        record["backup"] = str(self.base)
        with self.assertRaises(SafetyError):
            self.manager.discard(record)

    def test_interrupted_quarantine_reconciled(self):
        path = self.file()
        record = self.manager.quarantine(path.parent)
        record["status"] = "preparing"
        self.store.save()
        self.manager.reconcile()
        self.assertEqual(record["status"], "stored")

    def test_reconcile_clears_stale_errors_after_deletion_finished(self):
        record = self.manager.quarantine(self.file().parent)
        self.manager.discard(record)
        record.update(status="deleting", remaining_size=19, error="Old access-denied error", blocked_files=["old path"])
        self.store.save(record)
        self.manager.reconcile()
        self.assertEqual(record["status"], "backup removed")
        self.assertEqual(record["remaining_size"], 0)
        self.assertNotIn("error", record)
        self.assertNotIn("blocked_files", record)

    def test_hard_links_refused(self):
        path = self.file()
        os.link(path, path.parent / "second.txt")
        with self.assertRaises(SafetyError):
            self.manager.quarantine(path.parent)

    def test_destination_conflict_preserved(self):
        path = self.file()
        target = self.destination / "Local" / path.parent.name
        target.mkdir(parents=True)
        (target / "existing").write_text("keep")
        with patch.object(windows, "check_local_ntfs"):
            with self.assertRaises(SafetyError):
                self.manager.relocate(path.parent, self.destination)
        self.assertEqual((target / "existing").read_text(), "keep")
        self.assertTrue(path.exists())

    def test_copy_failure_preserves_original(self):
        path = self.file()
        with patch.object(windows, "check_local_ntfs"), patch.object(windows, "copy_folder", side_effect=OSError("locked")):
            with self.assertRaises(SafetyError):
                self.manager.relocate(path.parent, self.destination)
        self.assertEqual(path.read_text(), "important user data")
        self.assertEqual(self.store.records[0]["status"], "copy failed")

    def test_changed_copy_prevents_switch(self):
        path = self.file()
        def bad_copy(source, target, _):
            shutil.copytree(source, target, dirs_exist_ok=True)
            (target / path.name).write_text("wrong contents")
        with patch.object(windows, "check_local_ntfs"), patch.object(windows, "copy_folder", side_effect=bad_copy):
            with self.assertRaises(SafetyError):
                self.manager.relocate(path.parent, self.destination)
        self.assertFalse(linked(path.parent))
        self.assertEqual(path.read_text(), "important user data")

    @unittest.skipUnless(os.name == "nt", "Windows integration")
    def test_real_relocation_leaves_junction_and_no_original_backup(self):
        path = self.file()
        (path.parent / "empty directory").mkdir()
        before = manifest(path.parent)
        record = self.manager.relocate(path.parent, self.destination)
        self.assertEqual(record["status"], "relocated")
        self.assertTrue(path.parent.is_junction())
        self.assertEqual(path.read_text(), "important user data")
        self.assertEqual(manifest(Path(record["target"])), before)
        self.assertFalse(Path(record["backup"]).exists())
        self.assertEqual(path.parent.resolve(), Path(record["target"]))
        self.assertEqual(Path(record["target"]), self.destination / "Local" / "ExampleApp")

    @unittest.skipUnless(os.name == "nt", "Windows integration")
    def test_junction_creation_failure_rolls_back(self):
        path = self.file()
        with patch.object(windows, "create_junction", side_effect=OSError("injected junction failure")):
            with self.assertRaises(SafetyError):
                self.manager.relocate(path.parent, self.destination)
        self.assertFalse(path.parent.is_junction())
        self.assertEqual(path.read_text(), "important user data")

    @unittest.skipUnless(os.name == "nt", "Windows integration")
    def test_links_not_followed_or_deleted(self):
        outside = self.destination / "other"
        outside.mkdir()
        (outside / "keep").write_text("safe")
        link = self.local / "LinkedApp"
        windows.create_junction(link, outside)
        result = scan_roots([self.root])
        self.assertTrue(result.folders[0].is_link)
        self.assertEqual(result.folders[0].size, 0)
        with self.assertRaises(SafetyError):
            self.manager.quarantine(link)
        self.assertEqual((outside / "keep").read_text(), "safe")

    @unittest.skipUnless(os.name == "nt", "Windows integration")
    def test_nested_junction_blocks_whole_folder(self):
        path = self.file()
        windows.create_junction(path.parent / "linked", self.destination)
        with self.assertRaises(SafetyError):
            self.manager.quarantine(path.parent)
        self.assertTrue(path.exists())

    @unittest.skipUnless(os.name == "nt", "Windows integration")
    def test_alternate_stream_refused(self):
        path = self.file()
        Path(str(path) + ":metadata").write_text("extra stream")
        with self.assertRaises(SafetyError):
            self.manager.quarantine(path.parent)

    @unittest.skipUnless(os.name == "nt", "Windows integration")
    def test_open_file_is_preserved_on_cleanup_failure(self):
        path = self.file()
        with path.open("rb"):
            with self.assertRaises(OSError):
                self.manager.quarantine(path.parent)
        self.assertTrue(path.exists())

    @unittest.skipUnless(os.name == "nt", "Windows integration")
    def test_interrupted_switch_restores_original(self):
        path = self.file()
        record = self.manager._new_record("relocation", path.parent, self.root)
        record.update(target=str(self.destination / "ExampleApp"), status="switching", manifest=manifest(path.parent), size=19)
        backup = self.manager._backup_path(record)
        backup.parent.mkdir(parents=True)
        self.store.add(record)
        path.parent.rename(backup)
        self.manager.reconcile()
        self.assertEqual(record["status"], "copy failed")
        self.assertTrue(path.exists())


if __name__ == "__main__":
    unittest.main()
