# APCleaner

A local Windows desktop utility for understanding app-data usage, reviewing old caches, relocating app folders, and updating registry path references. Python 3.12+, Tkinter, and built-in Windows tools; no runtime packages or network services.

The compact utility opens on the **Folders** tab at 720 × 500 logical pixels and can shrink to 640 × 440. **Clean up**, **Recovery** and **Summary** are separate tabs. All action buttons show SVG-derived icons only: hover over a button or focus it with Tab to read its tooltip, then use Enter/Space to activate it. Tooltips retain the full action names used in this guide. Long paths and history details can be selected, copied and scrolled without pushing the toolbars out of the window. Fonts, row heights and icon sizes account for Windows display scaling.

The footer has two progress bars: an animated current-step indicator and an overall **0–100%** bar. Overall progress estimates completed stages/items, not elapsed time or a byte-accurate transfer percentage; a large copy or verification step may hold one percentage while the first bar stays active. It resets for each job and reaches 100% only after that job finishes, including its registry changes. Errors retain the last reached percentage.

## Start

Double-click **dist\APCleaner-0.4.0.exe** for this release's portable build. Python is not needed on that machine. The executable is not code-signed. The generic build script produces `dist\APCleaner.exe`.

For moving all existing Temp files, use **dist\APCleaner-0.4.0-Folder\APCleaner-0.4.0-Folder.exe**. Keep that entire folder together. This build runs its libraries from its own folder instead of extracting them to Temp. Run it from outside the folder you intend to move. The generic build script produces `dist\APCleaner-Folder\APCleaner-Folder.exe`.

For the source version, double-click **Start APCleaner.vbs**, or run `python main.py`. **Start APCleaner.bat** shows startup errors in a console if needed. Python must include Tcl/Tk and the Windows Python launcher for these launchers.

The **Administrator mode** button restarts the app through the normal Windows UAC prompt. Standard mode is sufficient for many user-folder operations. Administrator mode enables access where Windows allows it and includes machine-wide registry references in previews. It does not bypass locks, take ownership, or disable protections. When elevation uses another account, the original profile is retained and its loaded registry hive is used.

## Everyday use

1. **Scan my app data.** Read-only scan of the selected profile's Local, Roaming and LocalLow directories. ProgramData is excluded from scans, file operations and relocation destinations. Sizes are logical file sizes, not allocated disk space. Linked, unavailable, encrypted and cloud-managed items are skipped and reported; totals can be partial.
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

Choose an app in **App folders**, review the destination and registry references, then confirm relocation. Both source and destination must be on fixed local NTFS volumes. Existing junctions are shown as linked and can use **Registry references** independently.

If the app's destination folder already exists, choose:

- **Merge / resume copy:** reuse identical files, copy missing files, and preserve destination-only files and folders. Different contents or file/folder conflicts stop the merge before any change.
- **Replace conflicting files:** the original AppData version wins conflicts. Destination-only files remain, except contents of a directory that must be replaced by a source file.
- **Clear this destination and start again:** permanently clear the contents of this exact app's destination, then copy the original again. Sibling app folders are not cleared.

The preview shows conflicts and the number and size of destination items to remove. Deletion requires typing the app folder name and confirming the operation. Approved destination deletions happen **before** copying and have no backup or undo; a later copy failure does not restore deleted destination contents. The source remains available unless the verified move has been committed. Files and folders are rechecked against the preview, and linked, unsupported, changed, or known live relocation destinations are refused. Close apps using either tree during the operation.

The engine checks the original tree, copies it with Robocopy, compares SHA-256 content manifests and empty-directory structure (including any retained destination-only content), rechecks the original, temporarily renames the original, and creates a Windows junction at the original path. Copies preserve file attributes and timestamps and use **destination access permissions**; they do not copy source security descriptors or take ownership. This avoids failures caused solely by attempting to copy NTFS security information without the required rights. Actual file access restrictions still stop a copy and appear in its log.

**Skip copy verification** is an explicit option on the Folders toolbar and is **off by default**. Enabling it skips reading/comparing the copied destination data after copying and during original cleanup. The copy tool must still report success; original-file consistency, path, lock and existing-destination conflict checks remain. The destination review and final confirmation warn that **the original will be permanently deleted without verifying the copied contents**. A damaged or incomplete copy that reports success may therefore cause permanent data loss. The choice is saved per operation and applies to later cleanup retries for that operation; Recovery labels successful moves **Relocated · verification skipped**. Existing history without this flag retains full verification. This option does not release locked files or bypass Windows access permissions.

With verification enabled, once the link and destination have been verified, it permanently removes the original data. With verification explicitly skipped, removal follows the copy tool's success result and the original/link checks. **Successful relocations retain no original data backup.** The small junction remains so old paths continue working. There is no one-click file relocation undo.

A temporary original copy exists only during the transaction. If copying or link creation fails, the engine attempts to restore the original path and retains the attempted destination for inspection. If deleting the original fails after the link is committed, the destination remains live; Recovery shows remaining original data so removal can be retried. With verification enabled, each remaining original file must still match its relocated copy: a missing or different counterpart is kept for manual review. With verification skipped, cleanup does not compare the destination contents. Changes to unrelated live files do not block a retry. A successful operation has no original data left in recovery storage.

For a partial copy (including copies made by an earlier APCleaner version), select its **copy failed** row in **Recovery → Retry copy**. Review the same three destination choices. **Open destination** lets you inspect what arrived. Merge resumes a copy if existing files are identical; use replacement or restart for incomplete/different files after reviewing the deletion preview. Successfully retried operations mark the earlier failed row as **retried**.

If Windows denies deletion, APCleaner removes other verified files and keeps the blocked items for retry. It reports apps using the file when Windows can identify them, including loaded DLL references to the original path. Those references are diagnostic hints; an app may have loaded the new copy at the same path. Fully exit the listed apps, including background processes, then use **Recovery → Free selected space** again. If a lock persists, restart Windows and retry. Administrator mode can help with actual access restrictions, but cannot reliably solve an in-use DLL lock. The app never kills processes or changes ownership/ACLs. Read-only flags are cleared only on verified recovery files being deleted, and restored if deletion fails.

Close the app **and its background processes** first. Checks detect many concurrent changes, but cannot freeze every app or guarantee every app/update supports relocation. This utility is not a replacement for a normal backup of valuable data. Do not remove or rename the live destination or its drive after moving an app.

## Protected relocation

Enable **Administrator mode**, then tick **Protected mode** in Folders. This permits moving **Local\Temp** and **Local\D3DSCache** through the verified workflow. It does not enable whole-folder removal. Microsoft, Packages, Programs, credentials, AppData area roots and other critical Windows-managed folders remain blocked.

Temp offers two explicit choices:

- **Redirect future temporary files:** review changes to this user's `TEMP` and `TMP` settings, normally pointing both to `G:\AppData\Local\Temp`. Existing files and destination contents stay untouched. This works without reading or moving locked Temp files, but **frees no space immediately and creates no junction**. Hardcoded paths and running processes may keep using the original folder. Sign out and back in after applying or undoing; then review old unused Temp files under Clean up. Only the selected user's two Environment values change, with durable originals and guarded undo in Recovery. Destination read/write access is tested with the same user's non-elevated token when available. Another administrator's credentials cannot be used for this option. Active redirection records stay in Recovery until undone, preventing reuse of their live destinations by destructive relocation choices.
- **Move all existing files and create a junction:** use the folder build and close applications and background processes first. No unreadable, locked or changing data is silently skipped. A failed check or copy leaves the original in place; a failure during the switch attempts to restore it. The junction preserves the original path without changing environment variables, and successful moves keep no original backup.

Before copying, APCleaner collects unreadable and unsupported paths and probes whether Windows permits rename/delete sharing without deleting anything. **Files need releasing** lists full paths, reasons, and process names/PIDs reported by Windows. Select a row for guidance, copy the report, open the file location or Task Manager, then use **Recheck and continue relocation** after exiting the affected apps. The latest report is also saved as `relocation-blockers.txt` in the history folder. Owner discovery is best effort: permissions, system handles, or unreadable directories may prevent identifying every blocker. The dialog never claims that an unknown owner means the file is unused.

Protected mode does not force-stop programs, close other processes' handles, schedule an unverified move at reboot, or remove ACL protection. APCleaner's own extracted runtime appears as a blocker if it is inside the source tree. No live move can prevent an unrelated process from modifying files concurrently; keep affected apps closed throughout.

## Add a junction for already-moved folders

Use the chain-link icon (**Add folder junction**) in Folders. Enter the missing original app folder under Local, Roaming or LocalLow, choose the existing destination folder, and review both paths before creating the link. For example, a missing `C:\Users\You\AppData\Local\ExampleApp` can point to `G:\AppData\Local\ExampleApp`. The target may use an existing layout; it does not have to be copied again.

This action copies or deletes no data and never replaces an existing source folder. Use normal Relocate when the original data still exists; that workflow already adds its junction. Targets must be on fixed local NTFS drives, outside the managed AppData roots and ProgramData. Protected source names retain their existing restrictions. Junctions are directory links; individual-file links are not supported. A successful link is recorded in Recovery, and existing linked folders can use the registry-reference preview separately.

## Registry updates

Registry previews inspect 32-bit and 64-bit `Software` trees in the selected user's hive and, in administrator mode, `HKLM`. They include `REG_SZ`, `REG_EXPAND_SZ` and `REG_MULTI_SZ` values whose text starts with the exact original folder path or a descendant path, including an opening quote. Environment-variable paths are recognized where they expand in the current process environment.

Select the specific values to update. Updates occur after a successful relocation, or independently for an existing junction. Original values and types are saved before writing. Each value is re-read immediately before editing; changed or inaccessible values are skipped. Registry undo also checks the current value before restoring the old one. Original registry values are kept even though original relocated files are not.

This is deliberately not an unrestricted registry search-and-replace. The generic preview excludes Classes trees, non-string/binary values, paths embedded later in command strings, other users' unloaded hives, and references outside the inspected Software trees. The separate Temp redirection option edits only the selected user's Environment `TEMP` and `TMP` values. Some applications store paths in configuration files or databases; those are not modified. The junction preserves the original path for references left unchanged after a full relocation. Review errors and original/new values in exported history. Registry updates are per value, not a global atomic transaction; a failed Temp settings pair attempts to undo any partial change and retains details for recovery.

## Recovery and operation records

- History and copy logs: `<profile>\AppData\Local\APCleaner`.
- The Recovery list's **To free** column shows remaining original/recovery data, not the historical operation size. Completed moves show **0 B** and **Relocated · original removed**; select the row to see its original size. **Free selected space** processes only pending recovery copies and leaves completed history entries alone. Failed or uncertain operations show **Review** rather than an estimated amount available for deletion.
- **Clear completed history** removes finished entries from the Recovery list without deleting app files or changing registry values. Pending, failed, uncertain operations and entries with remaining recovery data are retained. The confirmation warns if saved registry undo information will also be removed; export history first to retain a readable record. Copy log files are kept for diagnostics.
- Recovery data: `<AppData area>\.APCleaner-recovery\<operation id>\data`.
- `history.sqlite3` records file manifests, paths, transaction states and original registry values using durable per-operation transactions. Keep it if you need recovery; do not hand-edit it. **Export history** creates a readable JSON copy. History can contain personal paths and registry value contents.
- Interrupted operations are reconciled at startup. No unverified destination is automatically deleted. Check Recovery for `needs attention`, `copy failed`, `deleting`, or `relocated · cleanup pending` entries. Open the recovery folder and inspect the original/destination paths before manually resolving exceptional cases.
- Unrecognized recovery contents, changed files, reparse points, alternate streams, hard links, offline files and encrypted files are refused by mutating operations. Windows-managed app-data roots and critical folders are protected; only Temp and D3DSCache have the explicit guarded relocation option above.
- Only one instance per managed profile is allowed. Scans can be cancelled. File operations finish before the window closes.

## Development and verification

```powershell
python -m unittest discover -s tests -v
python main.py --demo
```

Tests use disposable directories and a fake registry backend. Windows integration tests exercise real Robocopy and NTFS junctions, rollback, stream/link exclusions, file locks, cleanup restore, failed-copy resume, conflict policies, stale previews, ProgramData exclusion, protected Temp moves and verification failures. No existing app data or real registry values are changed by the tests. Demo mode uses temporary sample folders and does not edit the registry.

Build a standalone Windows executable with PyInstaller installed in your build environment:

```powershell
python -m PyInstaller --noconfirm --clean --onefile --windowed --name APCleaner --manifest app.manifest main.py
python -m PyInstaller --noconfirm --clean --onedir --windowed --name APCleaner-Folder --manifest app.manifest main.py
```

The source is split into `core.py` (validation, scan, journal, transactions), `windows.py` (Windows integration), `registry.py` (preview and reversible updates), `temp_redirect.py` (guarded per-user Temp settings), and `ui.py` (background work and desktop UI). The CPython Windows `_winapi.CreateJunction` helper is used and verified by integration tests. Validate again when changing Python versions.

Original SVG button artwork is in `assets/icons.svg`. Tk 8.6 does not display SVG directly, so `tools/build_icons.py` renders it into the embedded `apcleaner/icon_data.py` image set at multiple sizes and colors. No SVG renderer is required by the shipped application. To regenerate after changing artwork, install the optional build dependency with `python -m pip install --target build/icon-tools resvg-py==0.6.0`, then run `python tools/build_icons.py`. Ordinary executable builds use the checked-in generated images automatically.

Windows behavior references: [Robocopy copy flags and return codes](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/robocopy), [reparse point operations](https://learn.microsoft.com/en-us/windows/win32/fileio/reparse-point-operations), [Restart Manager file users](https://learn.microsoft.com/en-us/windows/win32/api/restartmanager/nf-restartmanager-rmgetlist), [loaded module enumeration](https://learn.microsoft.com/en-us/windows/win32/api/psapi/nf-psapi-enumprocessmodulesex).

Temp behavior references: [Windows environment variables](https://learn.microsoft.com/en-us/windows/win32/procthread/environment-variables), [environment change notifications](https://learn.microsoft.com/en-us/windows/win32/winmsg/wm-settingchange), [temporary-path selection](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-gettemppatha).
