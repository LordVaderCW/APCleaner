"""Launch APCleaner with Python 3.12+ on Windows 10/11."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import tempfile


def main():
    parser = argparse.ArgumentParser(description="APCleaner — Windows app-data manager")
    parser.add_argument("--profile", type=Path, default=Path.home(), help="Windows user profile to manage")
    parser.add_argument("--demo", action="store_true", help="Use isolated sample folders instead of real app data")
    args = parser.parse_args()
    if os.name != "nt":
        print("APCleaner requires Windows 10 or 11 and Python 3.12 or later.", file=sys.stderr)
        return 1
    if sys.version_info < (3, 12):
        print("Python 3.12 or later is required.", file=sys.stderr)
        return 1
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (OSError, AttributeError):
        pass
    from apcleaner.core import Manager, Store, roots_for
    from apcleaner.windows import InstanceLock
    from apcleaner.ui import App
    profile = args.profile.absolute()
    temporary = None
    if args.demo:
        temporary = tempfile.TemporaryDirectory(prefix="APCleaner-demo-")
        profile = Path(temporary.name)
        for name, size in [("Local/Example Studio/projects.db", 3_000_000),
                           ("Local/Google/Chrome/User Data/Default/Cache/old-cache", 1_000_000),
                           ("Roaming/discord/Cache/data", 600_000),
                           ("LocalLow/Example Game/save.dat", 200_000)]:
            path = profile / "AppData" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"0" * size)
    try:
        store = Store(profile / "AppData" / "Local" / "APCleaner")
        lock = InstanceLock(store.path / "instance.lock")
        Manager(roots_for(profile, True), store).reconcile()
        app = App(profile, store, lock, demo=args.demo)
        app.mainloop()
    except Exception as exc:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("APCleaner could not start", str(exc), parent=root)
        root.destroy()
        return 1
    finally:
        if temporary:
            temporary.cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
