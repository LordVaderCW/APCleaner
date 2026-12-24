# APCleaner

A local Windows desktop utility for understanding app-data usage, reviewing old caches, relocating app folders, and updating registry path references. Python 3.12+, Tkinter, and built-in Windows tools; no runtime packages or network services.

## Start

Double-click **dist\APCleaner.exe** for the portable build. Python is not needed on that machine. The executable is not code-signed.

For the source version, double-click **Start APCleaner.vbs**, or run `python main.py`. **Start APCleaner.bat** shows startup errors in a console if needed. Python must include Tcl/Tk and the Windows Python launcher for these launchers.

The **Administrator mode** button restarts the app through the normal Windows UAC prompt. Standard mode is sufficient for many user-folder operations. Administrator mode enables access where Windows allows it and includes machine-wide registry references in previews. It does not bypass locks, take ownership, or disable protections. When elevation uses another account, the original profile is retained and its loaded registry hive is used.

## Everyday use

1. **Scan my app data.** Read-only scan of the selected profile's Local, Roaming and LocalLow directories. Shared ProgramData is optionally visible but remains read-only. Sizes are logical file sizes, not allocated disk space. Linked, unavailable, encrypted and cloud-managed items are skipped and reported; totals can be partial.
2. **Clean up → Review cleanup.** Review recognized caches, old crash dumps and temporary files. Files must be at least seven days old by both creation/change and modification time. This is a conservative suggestion, not proof that a file is redundant. Close affected apps before continuing. Caches belonging to unrecognized apps are not suggested automatically.
3. **Recovery → Free selected space.** Cleanup initially moves files into recovery storage on the same drive; that alone does **not** reclaim space. Permanently removing those copies releases space without using the Recycle Bin. Ctrl/Shift selects multiple rows; Ctrl+A selects all. Cleanup can be restored before permanent removal, provided the app has not recreated the original item. Restore never overwrites a current file.

**Remove app data** is an explicit whole-folder action for apps you have uninstalled or intentionally want to reset. It requires typing the folder name. The tool does not infer that an app is uninstalled from its folder name or age. Whole-folder removal can include personal work, saves and settings.

## Relocation to your existing G:\AppData

The destination base defaults to **G:\AppData** and preserves the existing area layout:

```text
C:\Users\You\AppData\Local\ExampleApp
    → G:\AppData\Local\ExampleApp
C:\Users\You\AppData\Roaming\ExampleApp
    → G:\AppData\Roaming\ExampleApp
```

Choose an app in **App folders**, review registry references, then confirm relocation. Both source and destination must be on fixed local NTFS volumes. Destination folders must not already exist. Nothing in your existing relocation tree is merged or overwritten. Existing junctions are shown as linked and can use **Registry references** independently.

The engine checks the original tree, copies it with Robocopy (including NTFS access permissions), compares SHA-256 content manifests and empty-directory structure, rechecks the original, temporarily renames the original, and creates a Windows junction at the original path. Once the link and destination have been verified, it permanently removes the original data. **Successful relocations retain no original data backup.** The small junction remains so old paths continue working. There is no one-click file relocation undo.

A temporary original copy exists only during the transaction. If copying or link creation fails, the engine attempts to restore the original path and retains the attempted destination for inspection. If deleting the original fails after the link is committed, the destination remains live; Recovery shows remaining original data so removal can be retried. Each remaining original file must still match its relocated copy. Changes to unrelated live files do not block a retry. A missing or different counterpart is kept for manual review. A successful operation has no original data left in recovery storage.

If Windows denies deletion, APCleaner removes other verified files and keeps the blocked items for retry. It reports apps using the file when Windows can identify them, including loaded DLL references to the original path. Those references are diagnostic hints; an app may have loaded the new copy at the same path. Fully exit the listed apps, including background processes, then use **Recovery → Free selected space** again. If a lock persists, restart Windows and retry. Administrator mode can help with actual access restrictions, but cannot reliably solve an in-use DLL lock. The app never kills processes or changes ownership/ACLs. Read-only flags are cleared only on verified recovery files being deleted, and restored if deletion fails.

Close the app **and its background processes** first. Checks detect many concurrent changes, but cannot freeze every app or guarantee every app/update supports relocation. This utility is not a replacement for a normal backup of valuable data. Do not remove or rename the live destination or its drive after moving an app.

## Registry updates

Registry previews inspect 32-bit and 64-bit `Software` trees in the selected user's hive and, in administrator mode, `HKLM`. They include `REG_SZ`, `REG_EXPAND_SZ` and `REG_MULTI_SZ` values whose text starts with the exact original folder path or a descendant path, including an opening quote. Environment-variable paths are recognized where they expand in the current process environment.

Select the specific values to update. Updates occur after a successful relocation, or independently for an existing junction. Original values and types are saved before writing. Each value is re-read immediately before editing; changed or inaccessible values are skipped. Registry undo also checks the current value before restoring the old one. Original registry values are kept even though original relocated files are not.

This is deliberately not an unrestricted registry search-and-replace. It excludes Classes trees, non-string/binary values, paths embedded later in command strings, other users' unloaded hives, and references outside the inspected Software trees. Some applications store paths in configuration files or databases; those are not modified. The junction preserves the original path for references left unchanged. Review errors and original/new values in exported history. Registry updates are per value, not a global atomic transaction.

## Recovery and operation records

- History and copy logs: `<profile>\AppData\Local\APCleaner`.
- Recovery data: `<AppData area>\.APCleaner-recovery\<operation id>\data`.
- `history.sqlite3` records file manifests, paths, transaction states and original registry values using durable per-operation transactions. Keep it if you need recovery; do not hand-edit it. **Export history** creates a readable JSON copy. History can contain personal paths and registry value contents.
- Interrupted operations are reconciled at startup. No unverified destination is automatically deleted. Check Recovery for `needs attention`, `copy failed`, `deleting`, or `relocated · cleanup pending` entries. Open the recovery folder and inspect the original/destination paths before manually resolving exceptional cases.
- Unrecognized recovery contents, changed files, reparse points, alternate streams, hard links, offline files and encrypted files are refused by mutating operations. Windows-managed app-data roots and critical folders are protected from whole-folder removal or relocation.
- Only one instance per managed profile is allowed. Scans can be cancelled. File operations finish before the window closes.

## Development and verification

```powershell
python -m unittest discover -s tests -v
python main.py --demo
```

Tests use disposable directories and a fake registry backend. Windows integration tests exercise real Robocopy and NTFS junctions, rollback, stream/link exclusions, file locks, cleanup restore, and verification failures. No existing app data or real registry values are changed by the tests. Demo mode uses temporary sample folders and does not edit the registry.

Build a standalone Windows executable with PyInstaller installed in your build environment:

```powershell
python -m PyInstaller --noconfirm --clean --onefile --windowed --name APCleaner --manifest app.manifest main.py
```

The source is split into `core.py` (validation, scan, journal, transactions), `windows.py` (Windows integration), `registry.py` (preview and reversible updates), and `ui.py` (background work and desktop UI). The CPython Windows `_winapi.CreateJunction` helper is used and verified by integration tests. Validate again when changing Python versions.

Windows behavior references: [Robocopy copy flags and return codes](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/robocopy), [reparse point operations](https://learn.microsoft.com/en-us/windows/win32/fileio/reparse-point-operations), [Restart Manager file users](https://learn.microsoft.com/en-us/windows/win32/api/restartmanager/nf-restartmanager-rmgetlist), [loaded module enumeration](https://learn.microsoft.com/en-us/windows/win32/api/psapi/nf-psapi-enumprocessmodulesex).
