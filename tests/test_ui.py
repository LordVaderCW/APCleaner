import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from apcleaner.core import Store, Manager, Root
from apcleaner.windows import InstanceLock


@unittest.skipUnless(os.name == "nt", "Windows Tk smoke test")
class UITests(unittest.TestCase):
    def recovery_app(self):
        from apcleaner.ui import App
        temporary = tempfile.TemporaryDirectory(prefix="APCleaner-recovery-ui-")
        self.addCleanup(temporary.cleanup)
        profile = Path(temporary.name)
        store = Store(profile / "AppData" / "Local" / "APCleaner")
        app = App(profile, store, InstanceLock(store.path / "instance.lock"), demo=True)
        app.withdraw()
        self.addCleanup(app.close)
        app.work = lambda job, done, **kwargs: done(job())
        return app

    def test_blocker_report_shows_full_paths_owners_and_recheck(self):
        from apcleaner.core import VerificationBlocked
        from apcleaner.ui import BlockersDialog
        app = self.recovery_app()
        source = app.profile / "AppData" / "Local" / "Temp"
        error = VerificationBlocked([
            {"path": str(source / "locked.bin"), "reason": "Access denied", "users": [{"name": "Example App", "pid": 1234}]},
            {"path": str(source / "unknown.bin"), "reason": "Sharing violation", "users": []},
        ], source, Path(app.destination.get()), True)
        dialog = BlockersDialog(app, error)
        self.addCleanup(lambda: dialog.destroy() if dialog.winfo_exists() else None)
        self.assertIn("Example App (PID 1234)", dialog.report)
        self.assertIn(str(source / "locked.bin"), dialog.report)
        self.assertIn("Not identified", dialog.report)
        self.assertEqual(len(dialog.tree.get_children()), 2)
        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)
        retry = next(widget for widget in descendants(dialog) if widget.winfo_class() == "TButton" and widget.cget("text") == "Recheck and continue relocation")
        with patch.object(app, "begin_relocation") as recheck:
            retry.invoke()
        recheck.assert_called_once_with(source, error.base, protected_mode=True, full=True)

    def test_temp_opens_choice_before_manifest_and_demo_cannot_edit_settings(self):
        app = self.recovery_app()
        source = app.profile / "AppData" / "Local" / "Temp"
        with patch.object(app, "temp_options") as options, patch.object(app.manager, "relocation_preview") as inspect:
            app.begin_relocation(source, Path(app.destination.get()), protected_mode=True)
        options.assert_called_once()
        inspect.assert_not_called()
        with patch("apcleaner.ui.messagebox.showinfo"), patch("apcleaner.ui.temp_redirect.preview") as preview:
            app.redirect_temp(source, Path(app.destination.get()))
        preview.assert_not_called()

    def test_copy_verification_defaults_on_and_skip_requires_visible_confirmation(self):
        app = self.recovery_app()
        self.assertFalse(app.skip_copy_verification.get())
        source = app.profile / "AppData" / "Local" / "Example"
        target = Path(app.destination.get()) / "Local" / "Example"
        plan = {"source_manifest": {".": {"kind": "dir"}}, "target_manifest": None, "verify_copies": False}
        with patch("apcleaner.ui.messagebox.askyesno", return_value=False) as confirm, patch.object(app.manager, "relocate") as move:
            app.registry_flow(source, target, relocation=True, preview=plan)
        self.assertIn("VERIFICATION IS OFF", confirm.call_args.args[1])
        self.assertIn("permanent data loss", confirm.call_args.args[1])
        move.assert_not_called()

    def test_overall_progress_is_separate_monotonic_and_reaches_100_only_on_done(self):
        app = self.recovery_app()
        self.assertEqual(str(app.overallbar.cget("mode")), "determinate")
        self.assertEqual(str(app.progressbar.cget("mode")), "indeterminate")
        app.busy = True
        def tick():
            app.after_cancel(app._poll_id)
            app.poll()
        app.overall(45)
        app.overall(20)
        tick()
        self.assertEqual(app.overall_text.get(), "45%")
        app.overall(100)
        tick()
        self.assertEqual(app.overall_text.get(), "99%")
        app.events.put(("done", lambda _: None, None))
        tick()
        self.assertEqual(app.overall_text.get(), "100%")

    def test_compact_window_keeps_all_icon_actions_visible_at_minimum_size(self):
        app = self.recovery_app()
        self.assertEqual(app.current_page, "App folders")
        app.attributes("-alpha", 0)
        app.deiconify()
        width, height = app.minsize()
        app.geometry(f"{width}x{height}")
        for name, page in app.pages.items():
            app.show_page(name)
            app.update()
            for button in app.action_buttons:
                if not str(button).startswith(str(page) + "."):
                    continue
                with self.subTest(page=name, action=button.cget("text")):
                    self.assertTrue(button.winfo_ismapped())
                    self.assertEqual(str(button.cget("compound")), "image")
                    self.assertTrue(button.cget("image"))
                    self.assertTrue(button.tooltip.text)
                    self.assertGreaterEqual(button.winfo_rootx(), app.winfo_rootx())
                    self.assertLessEqual(button.winfo_rootx() + button.winfo_width(), app.winfo_rootx() + app.winfo_width())
                    self.assertLessEqual(button.winfo_rooty() + button.winfo_height(), app.winfo_rooty() + app.winfo_height())
        app.show_page("Recovery")
        app.update()
        clear = next(button for button in app.action_buttons if button.cget("text") == "Clear completed history…")
        clear.tooltip.show()
        self.assertTrue(clear.tooltip.window.winfo_exists())
        self.assertEqual(clear.tooltip.window.winfo_children()[0].cget("text"), "Clear completed history")
        clear.tooltip.hide()

    def test_mixed_selection_deletes_only_pending_originals(self):
        app = self.recovery_app()
        local = app.profile / "AppData" / "Local"
        source = local / "RemoveMe"
        source.mkdir()
        (source / "data").write_text("old")
        pending = app.manager.quarantine(source)
        completed = {"id": "history-only", "kind": "relocation", "status": "relocated",
                     "source": str(local / "MovedApp"), "target": str(app.profile / "Relocated" / "MovedApp"),
                     "size": 9 * 1024**3, "created": "2026-12-25"}
        target = Path(completed["target"])
        target.mkdir()
        (target / "live").write_text("live app data")
        app.store.add(completed)
        app.refresh_history()
        app.history_tree.selection_set(app.history_tree.get_children())
        with patch("apcleaner.ui.messagebox.askyesno", return_value=True) as confirm, patch("apcleaner.ui.messagebox.showinfo"), patch.object(app.manager, "discard", wraps=app.manager.discard) as discard:
            app.discard()
        discard.assert_called_once_with(pending)
        self.assertIn("3 B", confirm.call_args.args[1])
        self.assertNotIn("9.0 GB", confirm.call_args.args[1])
        self.assertIn("1 other selected", confirm.call_args.args[1])
        self.assertEqual(pending["status"], "backup removed")
        self.assertFalse(Path(pending["backup"]).exists())
        self.assertEqual((target / "live").read_text(), "live app data")
        self.assertEqual(app.history_tree.set("1", "size"), "0 B")

    def test_empty_pending_folder_is_still_eligible_and_failed_copy_is_not(self):
        app = self.recovery_app()
        local = app.profile / "AppData" / "Local"
        source = local / "EmptyApp"
        source.mkdir()
        record = app.manager.quarantine(source)
        app.refresh_history()
        app.history_tree.selection_set("0")
        with patch("apcleaner.ui.messagebox.askyesno", return_value=True), patch("apcleaner.ui.messagebox.showinfo"):
            app.discard()
        self.assertFalse(Path(record["backup"]).exists())
        failed = {"id": "failed", "kind": "relocation", "status": "copy failed",
                  "source": str(local / "FailedApp"), "size": 1000, "created": "2026-12-25"}
        app.store.add(failed)
        app.refresh_history()
        self.assertEqual(app.history_tree.set("1", "size"), "Review")
        app.history_tree.selection_set("1")
        with patch("apcleaner.ui.messagebox.askyesno") as confirm, patch("apcleaner.ui.messagebox.showinfo") as info, patch.object(app.manager, "discard") as discard:
            app.discard()
        discard.assert_not_called()
        confirm.assert_not_called()
        self.assertIn("Retry copy", info.call_args.args[1])

    def test_clear_completed_history_confirms_undo_loss_and_keeps_pending(self):
        app = self.recovery_app()
        local = app.profile / "AppData" / "Local"
        completed = {"id": "completed", "kind": "registry update", "status": "registry updated",
                     "source": str(local / "ExampleApp"), "size": 0, "created": "2026-12-25",
                     "registry": [{"old": "saved original value"}]}
        app.store.add(completed)
        source = local / "PendingApp"
        source.mkdir()
        pending = app.manager.quarantine(source)
        with patch("apcleaner.ui.messagebox.askyesno", return_value=False) as confirm:
            app.clear_history()
        self.assertIn("registry undo information", confirm.call_args.args[1])
        self.assertEqual(len(app.store.records), 2)
        with patch("apcleaner.ui.messagebox.askyesno", return_value=True), patch("apcleaner.ui.messagebox.showinfo"):
            app.clear_history()
        self.assertEqual(app.store.records, [pending])
        self.assertEqual(len(Store(app.store.path).records), 1)
        self.assertTrue(Path(pending["backup"]).exists())
        self.assertEqual(len(app.history_tree.get_children()), 1)

    def test_destination_dialog_requires_conflict_choice_and_typed_confirmation(self):
        import tkinter as tk
        from apcleaner.ui import RelocationDialog
        with tempfile.TemporaryDirectory(prefix="APCleaner-dialog-test-") as directory:
            base = Path(directory)
            local = base / "profile" / "AppData" / "Local"
            source = local / "ExampleApp"
            source.mkdir(parents=True)
            (source / "settings").write_text("source")
            target = base / "Moved" / "Local" / "ExampleApp"
            target.mkdir(parents=True)
            (target / "settings").write_text("target")
            manager = Manager([Root("Local", local)], Store(local / "APCleaner"))
            plan = manager.relocation_preview(source, base / "Moved")
            parent = tk.Tk()
            parent.withdraw()
            accepted = []
            try:
                dialog = RelocationDialog(parent, plan, accepted.append)
                self.assertEqual(str(dialog.continue_button.cget("state")), "disabled")
                dialog.mode.set("overwrite")
                dialog.accept()
                self.assertFalse(accepted)
                dialog.confirm_name.set("ExampleApp")
                self.assertEqual(str(dialog.continue_button.cget("state")), "normal")
                dialog.accept()
                self.assertEqual(accepted, ["overwrite"])
                self.assertEqual((target / "settings").read_text(), "target")
            finally:
                parent.destroy()

    def test_pages_and_demo_destination(self):
        from apcleaner.ui import App, SelectionDialog
        with tempfile.TemporaryDirectory(prefix="APCleaner-ui-test-") as directory:
            profile = Path(directory)
            store = Store(profile / "AppData" / "Local" / "APCleaner")
            lock = InstanceLock(store.path / "instance.lock")
            app = App(profile, store, lock, demo=True)
            app.withdraw()
            try:
                for name in app.pages:
                    app.show_page(name)
                    app.update()
                    self.assertEqual(app.current_page, name)
                self.assertEqual(app.destination.get(), str(profile / "Relocated"))
                source = profile / "AppData" / "Local" / "ExampleApp"
                source.mkdir()
                (source / "data").write_text("sample")
                # Exercise the full dialog-to-engine destination mapping without
                # showing confirmation boxes or touching the real registry.
                app.work = lambda job, done, **kwargs: done(job())
                with patch("apcleaner.ui.messagebox.askyesno", return_value=True), patch("apcleaner.ui.messagebox.showinfo"):
                    app.registry_flow(source, profile / "Relocated" / "Local" / "ExampleApp", relocation=True)
                self.assertTrue(source.is_junction())
                self.assertEqual((source / "data").read_text(), "sample")
                self.assertFalse(Path(store.records[0]["backup"]).exists())
                self.assertEqual(app.history_tree.heading("size", "text"), "To free")
                self.assertEqual(app.history_tree.set("0", "size"), "0 B")
                self.assertEqual(app.history_tree.set("0", "status"), "Relocated · original removed")
                app.history_tree.selection_set("0")
                app.history_detail()
                self.assertIn("already removed", app.history_info.get())
                with patch("apcleaner.ui.messagebox.askyesno") as confirm, patch("apcleaner.ui.messagebox.showinfo") as info, patch.object(app.manager, "discard") as discard:
                    app.discard()
                discard.assert_not_called()
                confirm.assert_not_called()
                self.assertEqual(info.call_args.args[0], "Nothing to free")
                self.assertEqual((source / "data").read_text(), "sample")
                with patch("apcleaner.ui.messagebox.showwarning") as warning:
                    app.batch_done((0, ["Close Chrome before retrying cleanup."]))
                    self.assertIn("Close Chrome", warning.call_args.args[1])
                dialog = SelectionDialog(app, "Test", "Preview", [("x", "y")], ["Old", "New"], lambda _: None)
                dialog.update()
                dialog.set_all(False)
                self.assertFalse(dialog.selected)
                dialog.destroy()
            finally:
                app.close()


if __name__ == "__main__":
    unittest.main()
