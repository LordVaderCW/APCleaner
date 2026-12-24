import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from apcleaner.core import Store
from apcleaner.windows import InstanceLock


@unittest.skipUnless(os.name == "nt", "Windows Tk smoke test")
class UITests(unittest.TestCase):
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
