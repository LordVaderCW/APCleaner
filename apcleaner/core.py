"""Filesystem operations, independent of the interface.

Scanning never follows reparse points. Destructive operations are restricted to
validated roots, revalidate previews, and persist a journal before any rename.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from contextlib import closing
import hashlib
import errno
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import threading
import time
from typing import Callable
import uuid

from . import windows

VAULT = ".APCleaner-recovery"
PROTECTED = {"microsoft", "windows", "packages", "programs", "apcleaner", "temp",
             "application data", "connecteddevicesplatform", "comms", "credentials",
             "crypto", "d3dscache", "fonts", "intel", "nvidia", "nvidia corporation",
             "package cache", "publishers", "virtualstore", "microsoft shared"}
# A narrow allowlist; administrator mode is not a blanket protection override.
PROTECTED_MOVABLE = {("Local", "temp"), ("Local", "d3dscache")}
CACHE_NAMES = {"cache", "code cache", "gpucache", "dawncache", "shadercache",
               "grshadercache", "graphitedawncache", "cache2"}
KNOWN_APPS = {"google", "bravesoftware", "mozilla", "discord", "discordcanary",
              "discordptb", "slack", "spotify", "code", "code - insiders",
              "microsoft", "opera software", "vivaldi"}


class SafetyError(Exception):
    """An operation cannot be completed without risking user data."""


class VerificationBlocked(SafetyError):
    def __init__(self, issues, source, base, protected_mode):
        super().__init__(f"{len(issues)} files or folders need attention before moving. No move was started.")
        self.issues = issues
        self.source, self.base, self.protected_mode = source, base, protected_mode


class Cancelled(Exception):
    pass


def check_cancel(cancel: threading.Event | None) -> None:
    if cancel and cancel.is_set():
        raise Cancelled("Scan cancelled. No files were changed.")


def absolute(path: Path) -> Path:
    return Path(os.path.abspath(path))  # Do not resolve a link before checking it.


def linked(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def plain_path(path: Path, *, missing: bool = False) -> Path:
    path = absolute(path)
    for part in [*reversed(path.parents), path]:
        try:
            if linked(part):
                raise SafetyError(f"Linked or cloud-managed paths are not supported: {part}")
        except FileNotFoundError:
            if not missing:
                raise
    return path


def within(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def format_size(size: int) -> str:
    amount = float(size)
    for suffix in ("B", "KB", "MB", "GB", "TB"):
        if amount < 1024 or suffix == "TB":
            return f"{amount:,.0f} {suffix}" if suffix == "B" else f"{amount:,.1f} {suffix}"
        amount /= 1024
    return "0 B"


@dataclass(frozen=True)
class Root:
    name: str
    path: Path
    writable: bool = True


def excluded_location(path: Path) -> bool:
    """ProgramData is outside the product's scope, including relocation targets."""
    path = absolute(path)
    program_data = absolute(Path(os.environ.get("ProgramData", "C:/ProgramData")))
    return within(path, program_data) or any(part.casefold() == "programdata" for part in path.parts)


def appdata_root(root: Root) -> bool:
    return (root.name in {"Local", "Roaming", "LocalLow"}
            and root.path.name == root.name and root.path.parent.name.casefold() == "appdata"
            and not excluded_location(root.path))


def roots_for(profile: Path) -> list[Root]:
    roots = [Root(name, absolute(profile / "AppData" / name))
             for name in ("Local", "Roaming", "LocalLow")]
    return [root for root in roots if appdata_root(root) and root.path.is_dir()]


@dataclass
class Folder:
    path: Path
    root: Root
    size: int = 0
    files: int = 0
    skipped: int = 0
    is_link: bool = False

    @property
    def protected(self) -> bool:
        return not self.root.writable or self.path.name.casefold() in PROTECTED

    @property
    def protected_movable(self) -> bool:
        return self.root.writable and (self.root.name, self.path.name.casefold()) in PROTECTED_MOVABLE


@dataclass(frozen=True)
class Candidate:
    path: Path
    root: Root
    size: int
    modified_ns: int
    reason: str


@dataclass
class Scan:
    folders: list[Folder] = field(default_factory=list)
    candidates: list[Candidate] = field(default_factory=list)
    skipped: int = 0
    loose_bytes: int = 0


def cache_reason(root: Root, relative: Path) -> str | None:
    parts = [part.casefold() for part in relative.parts]
    if not root.writable or not parts:
        return None
    if root.name == "Local" and parts[0] == "temp":
        return "Temporary file · unchanged for at least 7 days"
    if root.name == "Local" and parts[0] == "crashdumps" and relative.suffix.lower() == ".dmp":
        return "Old crash report"
    if parts[0] not in KNOWN_APPS or not CACHE_NAMES.intersection(parts[1:-1]):
        return None
    if parts[0] == "microsoft" and (len(parts) < 3 or parts[1] != "edge"):
        return None
    return "Recognized app cache · unchanged for at least 7 days"


def scan_roots(roots: list[Root], cancel: threading.Event | None = None,
               progress: Callable[[str], None] = lambda _: None,
               overall: Callable[[float], None] = lambda _: None) -> Scan:
    result = Scan()
    cutoff = time.time_ns() - 7 * 86400 * 1_000_000_000
    for root_index, root in enumerate(roots):
        check_cancel(cancel)
        if not appdata_root(root):
            continue
        try:
            plain_path(root.path)
            children = list(root.path.iterdir())
        except (OSError, SafetyError):
            result.skipped += 1
            continue
        for child_index, top in enumerate(children):
            overall(100 * (root_index + child_index / max(len(children), 1)) / max(len(roots), 1))
            check_cancel(cancel)
            if top.name.casefold() in {VAULT.casefold(), "apcleaner"}:
                continue
            progress(f"Scanning {root.name} / {top.name}…")
            try:
                if linked(top):
                    result.folders.append(Folder(top, root, is_link=True, skipped=1))
                    result.skipped += 1
                    continue
                if not top.is_dir():
                    result.loose_bytes += top.stat().st_size
                    continue
                folder = Folder(top, root)
                result.folders.append(folder)
                stack = [top]
                while stack:
                    check_cancel(cancel)
                    current = stack.pop()
                    try:
                        if linked(current):
                            folder.skipped += 1
                            continue
                        with os.scandir(current) as entries:
                            for entry in entries:
                                check_cancel(cancel)
                                path = Path(entry.path)
                                try:
                                    info = entry.stat(follow_symlinks=False)
                                    attrs = getattr(info, "st_file_attributes", 0)
                                    if stat.S_ISLNK(info.st_mode) or attrs & (0x400 | 0x1000 | 0x4000):
                                        folder.skipped += 1
                                        continue
                                    if stat.S_ISDIR(info.st_mode):
                                        stack.append(path)
                                    elif stat.S_ISREG(info.st_mode):
                                        folder.size += info.st_size
                                        folder.files += 1
                                        reason = cache_reason(root, path.relative_to(root.path))
                                        # Windows DirEntry.stat may report zero for
                                        # st_nlink. A full stat is checked before any move.
                                        if reason and max(info.st_mtime_ns, info.st_ctime_ns) < cutoff and info.st_nlink <= 1:
                                            result.candidates.append(Candidate(path, root, info.st_size, info.st_mtime_ns, reason))
                                except OSError:
                                    folder.skipped += 1
                    except OSError:
                        folder.skipped += 1
                result.skipped += folder.skipped
            except OSError:
                result.skipped += 1
    result.folders.sort(key=lambda item: item.size, reverse=True)
    result.candidates.sort(key=lambda item: item.size, reverse=True)
    overall(100)
    return result


def fingerprint(path: Path) -> dict:
    plain_path(path)
    before = path.stat()
    attrs = getattr(before, "st_file_attributes", 0)
    if attrs & (0x4000 | 0x1000) or before.st_nlink > 1 or windows.has_extra_streams(path):
        raise SafetyError(f"Encrypted, offline, hard-linked or alternate-stream data is not supported: {path}")
    if path.is_dir():
        return {"kind": "dir"}
    if not stat.S_ISREG(before.st_mode):
        raise SafetyError(f"Not a regular file: {path}")
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    after = path.stat()
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
        raise SafetyError(f"A file changed while being checked. Close its app: {path}")
    return {"kind": "file", "size": after.st_size, "sha256": digest.hexdigest()}


def manifest(path: Path, progress: Callable[[str], None] = lambda _: None, *,
             issues: list | None = None, check_delete: bool = False) -> dict:
    """Strict by default; preflight may collect all blockers without mutating data."""
    result = {}
    def blocked(current, exc):
        if issues is None:
            if isinstance(exc, OSError) and not exc.filename:
                exc.filename = str(current)
            raise exc
        issues.append({"path": str(current), "reason": str(exc), "users": []})
    def check(current):
        try:
            record = fingerprint(current)
            result[str(current.relative_to(path))] = record
        except (OSError, SafetyError) as exc:
            blocked(current, exc)
            return False
        if check_delete:
            try:
                windows.check_relocation_access(current)
            except OSError as exc:
                blocked(current, exc)
        return record["kind"] == "dir"
    stack = [path] if check(path) else []
    while stack:
        current = stack.pop()
        try:
            for child in current.iterdir():
                progress(f"Checking {child.name}…")
                if check(child):
                    stack.append(child)
        except OSError as exc:
            blocked(current, exc)
    return result


def manifest_size(data: dict) -> int:
    return sum(item.get("size", 0) for item in data.values())


def can_discard(record: dict) -> bool:
    """Whether a journal entry represents original data awaiting deletion."""
    return (record.get("kind") in {"cleanup", "removed folder", "relocation"}
            and record.get("status") in {"stored", "relocated · cleanup pending", "deleting"})


def recovery_size(record: dict) -> int:
    return record.get("remaining_size", record.get("size", 0)) if can_discard(record) else 0


def completed_history(record: dict) -> bool:
    return record.get("status") in {"relocated", "retried", "backup removed", "restored", "not moved", "registry updated", "junction added"}


class Store:
    def __init__(self, path: Path):
        self.path = plain_path(path, missing=True)
        self.path.mkdir(parents=True, exist_ok=True)
        self.file = self.path / "history.sqlite3"
        self.records: list[dict] = []
        plain_path(self.file, missing=True)
        try:
            with closing(sqlite3.connect(self.file)) as connection, connection:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version not in (0, 1):
                    raise ValueError("Unsupported journal version")
                connection.execute("CREATE TABLE IF NOT EXISTS operations (id TEXT PRIMARY KEY, body TEXT NOT NULL)")
                connection.execute("PRAGMA user_version=1")
                self.records = [json.loads(row[0]) for row in connection.execute("SELECT body FROM operations ORDER BY rowid")]
        except (sqlite3.DatabaseError, ValueError, KeyError, TypeError) as exc:
            raise SafetyError(f"Recovery history could not be read. Keep {self.file} and restore it from backup.") from exc

    def save(self, record: dict | None = None) -> None:
        plain_path(self.path)
        plain_path(self.file)
        # One durable row per operation, not a rewrite of all earlier files.
        # Each worker opens its own connection; sqlite handles crash recovery.
        records = [record] if record is not None else self.records
        try:
            with closing(sqlite3.connect(self.file)) as connection, connection:
                connection.execute("PRAGMA synchronous=FULL")
                connection.executemany(
                    "INSERT INTO operations(id,body) VALUES (?,?) ON CONFLICT(id) DO UPDATE SET body=excluded.body",
                    [(item["id"], json.dumps(item)) for item in records])
        except sqlite3.DatabaseError as exc:
            raise SafetyError(f"Could not save recovery history. The operation was stopped: {exc}") from exc

    def add(self, record: dict) -> dict:
        self.records.append(record)
        self.save(record)
        return record

    def remove(self, records: list[dict]) -> None:
        """Remove journal rows transactionally; never remove operation data files."""
        plain_path(self.path)
        plain_path(self.file)
        try:
            with closing(sqlite3.connect(self.file)) as connection, connection:
                connection.execute("PRAGMA synchronous=FULL")
                for record in records:
                    result = connection.execute("DELETE FROM operations WHERE id=? AND body=?",
                                                (record["id"], json.dumps(record)))
                    if result.rowcount != 1:
                        raise SafetyError("History changed after the preview. Nothing was cleared. Reopen APCleaner and review it again.")
        except sqlite3.DatabaseError as exc:
            raise SafetyError(f"Could not clear history. No files were deleted: {exc}") from exc
        ids = {record["id"] for record in records}
        self.records[:] = [record for record in self.records if record["id"] not in ids]


class Manager:
    def __init__(self, roots: list[Root], store: Store,
                 progress: Callable[[str], None] = lambda _: None,
                 overall: Callable[[float], None] = lambda _: None):
        self.roots = [root for root in roots if appdata_root(root)]
        self.store, self.progress = store, progress
        self.overall = overall

    def clearable_history(self) -> list[dict]:
        result = []
        for record in self.store.records:
            if not completed_history(record):
                continue
            if record.get("backup") and os.path.lexists(self._backup_path(record)):
                continue  # Even a completed-looking row must not orphan recovery data.
            result.append(record)
        return result

    def clear_history(self, records: list[dict]) -> int:
        allowed = self.clearable_history()
        if any(record not in allowed for record in records):
            raise SafetyError("Only completed history without remaining recovery data can be cleared. Nothing was cleared.")
        self.store.remove(records)
        return len(records)

    def validate_source(self, path: Path, *, whole: bool = False, missing: bool = False,
                        protected_mode: bool = False) -> Root:
        path = plain_path(path, missing=missing)
        for root in self.roots:
            if root.writable and path != root.path and within(path, root.path):
                relative = path.relative_to(root.path)
                if relative.parts[0].casefold() in {VAULT.casefold(), "apcleaner"}:
                    break
                if whole:
                    allowed = protected_mode and (root.name, relative.parts[0].casefold()) in PROTECTED_MOVABLE
                    if len(relative.parts) != 1 or (relative.parts[0].casefold() in PROTECTED and not allowed):
                        raise SafetyError("This Windows-managed folder is protected. Protected relocation supports Local/Temp and Local/D3DSCache only.")
                return root
        raise SafetyError("This path is outside the managed, writable app-data folders.")

    def _new_record(self, kind: str, source: Path, root: Root) -> dict:
        operation_id = uuid.uuid4().hex
        return {"id": operation_id, "kind": kind, "source": str(source), "root": str(root.path),
                "backup": str(root.path / VAULT / operation_id / "data"),
                "created": time.strftime("%Y-%m-%d %H:%M:%S"), "status": "preparing"}

    def _backup_path(self, record: dict) -> Path:
        root = next((root for root in self.roots if str(root.path) == record["root"] and root.writable), None)
        if not root or len(record["id"]) != 32 or any(c not in "0123456789abcdef" for c in record["id"]):
            raise SafetyError("Invalid recovery location in history.")
        expected = root.path / VAULT / record["id"] / "data"
        if str(expected) != record["backup"]:
            raise SafetyError("Recovery location does not match its recorded operation.")
        return plain_path(expected, missing=True)

    def quarantine(self, source: Path, *, candidate: Candidate | None = None) -> dict:
        source = absolute(source)
        root = self.validate_source(source, whole=candidate is None)
        if candidate:
            info = source.stat()
            if (source != candidate.path or root != candidate.root or
                    not cache_reason(root, source.relative_to(root.path)) or
                    (info.st_size, info.st_mtime_ns) != (candidate.size, candidate.modified_ns) or
                    max(info.st_mtime_ns, info.st_ctime_ns) >= time.time_ns() - 7 * 86400 * 1_000_000_000):
                raise SafetyError("This file has changed since the preview. Scan again.")
        elif not source.is_dir():
            raise SafetyError("Choose an app folder.")
        record = self._new_record("cleanup" if candidate else "removed folder", source, root)
        record["manifest"] = manifest(source, self.progress)
        record["size"] = manifest_size(record["manifest"])
        backup = self._backup_path(record)
        backup.parent.mkdir(parents=True, exist_ok=False)
        self.store.add(record)
        plain_path(source)
        source.rename(backup)
        record["status"] = "stored"
        self.store.save(record)
        return record

    def clean(self, candidates: list[Candidate]) -> dict:
        report = {"count": 0, "bytes": 0, "skipped": []}
        for index, candidate in enumerate(candidates):
            self.progress(f"Storing {candidate.path.name} in Recovery…")
            try:
                self.quarantine(candidate.path, candidate=candidate)
                report["count"] += 1
                report["bytes"] += candidate.size
            except (OSError, SafetyError) as exc:
                report["skipped"].append(f"{candidate.path}: {exc}")
            self.overall(100 * (index + 1) / max(len(candidates), 1))
        return report

    def junction_preview(self, source: Path, target: Path, *, protected_mode: bool = False) -> dict:
        source = absolute(source)
        root = self.validate_source(source, whole=True, missing=True, protected_mode=protected_mode)
        if protected_mode and not windows.is_admin():
            raise SafetyError("Enable Administrator mode for a protected folder junction.")
        plain_path(source.parent)
        if os.path.lexists(source):
            raise SafetyError("The original path already exists. Add a junction only after the folder has been moved. Use Relocate to move existing data and create its junction together.")
        target = plain_path(target)
        if not target.is_dir():
            raise SafetyError("Junctions require a destination folder, not an individual file.")
        if excluded_location(target) or target == Path(target.anchor):
            raise SafetyError("Choose an app-data destination folder, not ProgramData or a drive root.")
        if any(within(target, item.path) or within(item.path, target) for item in self.roots):
            raise SafetyError("Choose a destination outside the managed AppData folders.")
        windows.check_local_ntfs(source.parent)
        windows.check_local_ntfs(target)
        info = target.stat()
        return {"source": str(source), "target": str(target), "root": str(root.path),
                "target_identity": [info.st_dev, info.st_ino], "protected_mode": protected_mode}

    def add_junction(self, source: Path, target: Path, *, protected_mode: bool = False, preview: dict) -> dict:
        plan = self.junction_preview(source, target, protected_mode=protected_mode)
        if plan != preview:
            raise SafetyError("The junction paths changed after review. Nothing was linked.")
        self.overall(25)
        source, target = Path(plan["source"]), Path(plan["target"])
        record = {**plan, "id": uuid.uuid4().hex, "kind": "junction", "size": 0,
                  "status": "linking", "created": time.strftime("%Y-%m-%d %H:%M:%S")}
        self.store.add(record)
        try:
            windows.create_junction(source, target)
            self.overall(75)
            if not source.is_junction() or source.resolve() != target.resolve():
                raise SafetyError("The junction could not be verified. Review both paths.")
            record["status"] = "junction added"
        except (OSError, SafetyError) as exc:
            record["status"] = "needs attention" if os.path.lexists(source) else "not moved"
            record["error"] = str(exc)
            self.store.save(record)
            raise
        self.store.save(record)
        self.overall(100)
        return record

    def relocation_preview(self, source: Path, destination_parent: Path, *, protected_mode: bool = False,
                           verify_copies: bool = True) -> dict:
        source = absolute(source)
        root = self.validate_source(source, whole=True, protected_mode=protected_mode)
        runtime_issue = None
        if protected_mode:
            if not windows.is_admin():
                raise SafetyError("Enable Administrator mode before using protected relocation.")
            try:
                windows.check_runtime_outside(source)
            except OSError as exc:
                runtime_issue = {"path": exc.filename or str(source), "reason": str(exc),
                                 "users": [{"name": "APCleaner (this process)", "pid": os.getpid()}]}
        if not source.is_dir():
            raise SafetyError("Choose an app folder.")
        base = plain_path(destination_parent)
        if not base.is_dir():
            raise SafetyError("Choose an existing destination folder.")
        if excluded_location(base):
            raise SafetyError("ProgramData is excluded. Choose an AppData relocation destination.")
        if any(within(base, item.path) or within(item.path, base) for item in self.roots):
            raise SafetyError("Choose a separate folder outside AppData, such as D:\\AppDataMoved.")
        parent = plain_path(base / root.name, missing=True)
        windows.check_local_ntfs(source)
        windows.check_local_ntfs(base)
        target = parent / source.name
        self._validate_destination(target)
        self.overall(5)
        self.progress("Checking the original files before copying…")
        try:
            issues = [runtime_issue] if runtime_issue else []
            before = manifest(source, self.progress, issues=issues, check_delete=True)
            existing = manifest(target, self.progress, issues=issues) if target.exists() else None
        except OSError as exc:
            raise SafetyError(f"A file could not be read for verification. No move was started. Close affected apps and background processes, or restart Windows and retry. Administrator mode may help with access restrictions.\n{exc}") from exc
        if issues:
            for issue in issues:
                self.progress(f"Identifying apps using {Path(issue['path']).name}…")
                try:
                    if not issue["users"]:
                        issue["users"] = windows.file_users(Path(issue["path"]))
                except OSError:
                    pass
            raise VerificationBlocked(issues, source, destination_parent, protected_mode)
        self.overall(20)
        conflicts = [key for key, value in before.items()
                     if existing is not None and key in existing and existing[key] != value]
        return {"source": str(source), "base": str(base), "target": str(target),
                "source_manifest": before, "target_manifest": existing,
                "conflicts": conflicts, "protected_mode": protected_mode, "verify_copies": verify_copies}

    def _validate_destination(self, target: Path) -> None:
        target = plain_path(target, missing=True)
        if excluded_location(target):
            raise SafetyError("ProgramData is excluded from APCleaner.")
        if target.exists() and not target.is_dir():
            raise SafetyError("The destination is a file. Choose a different destination folder.")
        # Never modify data used by another known relocation, even if its junction
        # was removed or the app-folder scan has not been run in this session.
        for record in self.store.records:
            if record.get("kind") == "Temp redirection" and record.get("status") not in {"restored", "not moved"}:
                live = absolute(Path(record["target"]))
                if within(target, live) or within(live, target):
                    raise SafetyError("This destination is used by active Temp settings. Undo that Temp redirection in Recovery before reusing it for a full move.")
            if record.get("kind") == "relocation" and record.get("status") in {
                    "relocated", "relocated · cleanup pending", "deleting", "switching", "needs attention"}:
                live = absolute(Path(record["target"]))
                if within(target, live) or within(live, target):
                    raise SafetyError("This destination is used by another relocation. Choose a different folder.")
        for root in self.roots:
            plain_path(root.path)
            for child in root.path.iterdir():
                if linked(child):
                    live = child.resolve()
                    if within(target, live) or within(live, target):
                        raise SafetyError(f"This destination is already used by the folder link {child}.")

    @staticmethod
    def destination_changes(plan: dict, mode: str) -> tuple[dict, set[str]]:
        """Return the expected combined tree and exact entries approved for removal."""
        if mode not in {"new", "merge", "overwrite", "restart"}:
            raise SafetyError("Choose merge, replace conflicting files, or clear and restart.")
        before, existing = plan["source_manifest"], plan["target_manifest"]
        if existing is None:
            return dict(before), set()
        if mode == "new":
            raise SafetyError("The destination already exists. Review it and choose merge, replace conflicting files, or clear and restart.")
        conflicts = plan["conflicts"]
        if mode == "merge" and conflicts:
            names = "\n".join(conflicts[:5])
            raise SafetyError(f"Merge found {len(conflicts)} different files or file/folder conflicts. Nothing was changed. Choose Replace conflicting files or Clear and restart.\n{names}")
        if mode == "restart":
            return dict(before), set(existing) - {"."}
        removed = set()
        for key in conflicts:
            removed.add(key)
            if existing[key]["kind"] == "dir" and before[key]["kind"] == "file":
                removed.update(name for name in existing if Path(key) in Path(name).parents)
        expected = {key: value for key, value in existing.items() if key not in removed}
        expected.update(before)
        return expected, removed

    def _prepare_destination(self, target: Path, existing: dict, removed: set[str]) -> None:
        # No rmtree or shell deletion. All paths are confined to the exact app
        # destination, and every entry must still match the approved preview.
        self._validate_destination(target)
        if manifest(target, self.progress) != existing:
            raise SafetyError("The destination changed after the preview. Review it again.")
        for relative in sorted(removed, key=lambda name: len(Path(name).parts), reverse=True):
            path = absolute(target / relative)
            if path == target or not within(path, target):
                raise SafetyError("Invalid destination cleanup path.")
            plain_path(path)
            if fingerprint(path) != existing[relative]:
                raise SafetyError(f"A destination item changed and was kept: {path}")
            self.progress(f"Removing approved destination item: {relative}…")
            if existing[relative]["kind"] == "dir":
                path.rmdir()  # Fails if unrecognized content appeared.
            else:
                windows.delete_recovery_file(path)

    def relocate(self, source: Path, destination_parent: Path, *, mode: str = "new",
                 protected_mode: bool = False, preview: dict | None = None,
                 verify_copies: bool = True) -> dict:
        plan = self.relocation_preview(source, destination_parent, protected_mode=protected_mode,
                                       verify_copies=verify_copies)
        if preview is not None and plan != preview:
            raise SafetyError("The source or destination changed after the preview. Review the move again.")
        source, base, target = (Path(plan[key]) for key in ("source", "base", "target"))
        root = self.validate_source(source, whole=True, protected_mode=protected_mode)
        before, existing = plan["source_manifest"], plan["target_manifest"]
        expected, removed = self.destination_changes(plan, mode)
        required = manifest_size(before)
        needed = sum(value["size"] for key, value in before.items() if value["kind"] == "file"
                     and (existing is None or mode == "restart" or existing.get(key) != value))
        released = sum(existing[key].get("size", 0) for key in removed) if existing else 0
        if shutil.disk_usage(base).free + released < needed + 64 * 1024 * 1024:
            raise SafetyError("The destination needs room for the pending files plus 64 MB of working space.")
        record = self._new_record("relocation", source, root)
        record.update(target=str(target), manifest=before, size=required,
                      destination_mode=mode, destination_before=existing, destination_removed=sorted(removed),
                      protected_mode=protected_mode, copy_permissions="destination", verify_copies=verify_copies)
        backup = self._backup_path(record)
        backup.parent.mkdir(parents=True, exist_ok=False)
        self.store.add(record)
        try:
            if existing is None:
                target.parent.mkdir(exist_ok=True)
                target.mkdir()  # Exclusive reservation; a new folder cannot appear unnoticed.
            else:
                self._prepare_destination(target, existing, removed)
            self.progress("Copying files using destination access permissions…")
            self.overall(25)
            windows.copy_folder(source, target, self.store.path / f"copy-{record['id']}.log")
            self.overall(65)
            if verify_copies:
                self.progress("Verifying copied data…")
                if manifest(target, self.progress) != expected:
                    raise SafetyError("The copied data did not match the expected contents. The original was kept.")
            else:
                self.progress("Copied-data verification skipped as requested. Checking original files…")
            self.overall(75)
            if manifest(source, self.progress) != before:
                raise SafetyError("Data changed during the copy. Close the app before trying again.")
            self.overall(82)
            record["status"] = "switching"
            self.store.save(record)
            plain_path(source)
            source.rename(backup)
            if manifest(backup, self.progress) != before:
                raise SafetyError("The original changed during relocation. The switch was stopped.")
            windows.create_junction(source, target)
            if not linked(source) or source.resolve() != target.resolve():
                raise SafetyError("The new folder link could not be verified.")
            record["status"] = "relocated · cleanup pending"
            self.store.save(record)
            self.overall(90)
        except Exception as exc:
            # Remove only our verified junction; never recursively delete a path here.
            try:
                if os.path.lexists(source) and linked(source) and source.resolve() == target.resolve():
                    source.rmdir()
                if backup.exists() and not os.path.lexists(source):
                    backup.rename(source)
                record["status"] = "copy failed" if source.exists() and not linked(source) else "needs attention"
            except OSError:
                record["status"] = "needs attention"
            record["error"] = str(exc)
            self.store.save(record)
            raise SafetyError(f"Relocation stopped: {exc}\nAny copied data was kept at {target}. Select Retry copy in Recovery to merge, replace conflicts, or clear and restart. See Recovery for details.") from exc
        # The link and verified destination are now committed. From this point a
        # failure must never restore a partially deleted original directory.
        for previous in self.store.records:
            if (previous is not record and previous.get("kind") == "relocation"
                    and previous.get("status") == "copy failed"
                    and previous.get("source") == str(source) and previous.get("target") == str(target)):
                previous.update(status="retried", retry_id=record["id"])
                self.store.save(previous)
        try:
            self.progress(("Verified. " if verify_copies else "Copy verification skipped. ") + "Removing the original data to release space…")
            self.discard(record, progress_start=90)
        except (OSError, SafetyError) as exc:
            record["error"] = str(exc)
            self.store.save(record)
            raise SafetyError(f"The app is now at {target}, but some original data could not be removed. Use Free space in Recovery to retry. {exc}") from exc
        return record

    def restore(self, record: dict) -> None:
        if record["kind"] not in {"cleanup", "removed folder"}:
            raise SafetyError("Only cleanup files can be restored here. Relocations keep no original backup; use Undo registry edits to restore saved registry values separately.")
        source = absolute(Path(record["source"]))
        backup = self._backup_path(record)
        if record["kind"] == "relocation":
            raise SafetyError("Relocations do not retain the original data. Registry changes can be undone separately. The new location is the live data folder.")
        else:
            self.validate_source(source, whole=record["kind"] != "cleanup", missing=True)
            if os.path.lexists(source):
                raise SafetyError("The app has recreated this item. Nothing was overwritten. Use Open backup to recover it manually.")
            if not backup.exists():
                raise SafetyError("This backup is no longer available.")
            if manifest(backup, self.progress) != record["manifest"]:
                raise SafetyError("The recovery copy changed. It has been kept for manual recovery.")
            source.parent.mkdir(parents=True, exist_ok=True)
            record["status"] = "restoring"
            self.store.save(record)
            backup.rename(source)
        record["status"] = "restored"
        self.store.save(record)

    def discard(self, record: dict, *, progress_start: float = 0) -> int:
        """Delete only the recorded backup, never original or relocated live data."""
        if not can_discard(record):
            raise SafetyError("This operation is not ready for permanent backup removal.")
        backup = self._backup_path(record)
        actual = manifest(backup, self.progress)
        expected = record["manifest"]
        if record["status"] == "deleting":
            if any(expected.get(key) != value for key, value in actual.items()):
                raise SafetyError("The remaining backup has changed. It was not removed.")
        elif actual != expected:
            raise SafetyError("The backup changed after it was stored. It was not removed.")
        target = None
        if record["kind"] == "relocation":
            source, target = Path(record["source"]), plain_path(Path(record["target"]))
            plain_path(source.parent)
            if not target.is_dir() or not linked(source) or source.resolve() != target.resolve():
                raise SafetyError("The relocated folder link has changed. The backup was kept.")
            # On a retry, unrelated live data may have legitimately changed.
            # Every remaining original file must still have an identical copy.
            for relative, item in actual.items():
                if item["kind"] == "file" and record.get("verify_copies", True):
                    self._verify_relocated_file(target, relative, item)
        record["status"] = "deleting"
        record["remaining_size"] = manifest_size(actual)
        self.store.save(record)
        blocked = []
        # No recursive deletion: each exact file is checked again before unlinking.
        for index, (relative, item) in enumerate(actual.items()):
            path = backup if relative == "." else backup / relative
            if item["kind"] == "file":
                if fingerprint(path) != item:
                    raise SafetyError(f"A recovery file changed and was kept: {path}")
                if target is not None and record.get("verify_copies", True):
                    self._verify_relocated_file(target, relative, item)
                try:
                    windows.delete_recovery_file(path)
                    record["remaining_size"] -= item["size"]
                except OSError as exc:
                    blocked.append((path, exc))
            self.overall(progress_start + (99 - progress_start) * (index + 1) / max(len(actual), 1))
        dirs = [backup if name == "." else backup / name for name, value in actual.items() if value["kind"] == "dir"]
        for path in sorted(dirs, key=lambda item: len(item.parts), reverse=True):
            plain_path(path)
            try:
                path.rmdir()
            except OSError as exc:
                # Parents of retained files are expected to remain non-empty.
                if not (blocked and (exc.errno == errno.ENOTEMPTY or getattr(exc, "winerror", None) == 145)):
                    blocked.append((path, exc))
        if blocked:
            record["blocked_files"] = [str(path) for path, _ in blocked]
            details = "\n".join(windows.deletion_hint(path, error,
                                  Path(record["source"]) / path.relative_to(backup) if target is not None else None)
                                for path, error in blocked[:3])
            record["error"] = (f"Cleanup is incomplete: {len(blocked)} items could not be removed. "
                               "Other verified files were removed.\n" + details)
            self.store.save(record)
            raise SafetyError(record["error"])
        record["status"] = "relocated" if record["kind"] == "relocation" else "backup removed"
        record["remaining_size"] = 0
        record.pop("error", None)
        record.pop("blocked_files", None)
        self.store.save(record)
        self.overall(100)
        return manifest_size(actual)

    def _verify_relocated_file(self, target: Path, relative: str, item: dict) -> None:
        counterpart = target / relative
        try:
            matches = fingerprint(counterpart) == item
        except OSError as exc:
            raise SafetyError(f"The relocated copy cannot be checked: {counterpart}. The remaining original was kept.") from exc
        if not matches:
            raise SafetyError(f"The relocated copy differs from the remaining original: {counterpart}. The original was kept for manual review.")

    def reconcile(self) -> None:
        """Classify interrupted steps without guessing or deleting user files."""
        changed = False
        for record in self.store.records:
            if record.get("kind") == "junction" and record["status"] == "linking":
                source, target = Path(record["source"]), Path(record["target"])
                try:
                    plain_path(source.parent)
                    plain_path(target)
                    valid = source.is_junction() and source.resolve() == target.resolve() and target.is_dir()
                except (OSError, SafetyError):
                    valid = False
                record["status"] = "junction added" if valid else "needs attention"
                changed = True
                continue
            if record.get("kind") == "Temp redirection" and record["status"] == "redirecting":
                record["status"] = "needs attention"
                record["error"] = "Temp settings were interrupted. Use Undo saved registry edits before retrying. Existing files were not moved."
                changed = True
                continue
            if record["status"] not in {"preparing", "switching", "restoring", "deleting"}:
                continue
            backup = self._backup_path(record)
            source = Path(record["source"])
            status = record["status"]
            if status == "deleting":
                if not backup.exists():
                    record["status"] = "relocated" if record["kind"] == "relocation" else "backup removed"
                    record["remaining_size"] = 0
                    record.pop("error", None)
                    record.pop("blocked_files", None)
            elif status == "restoring" and not backup.exists() and source.exists() and not linked(source):
                record["status"] = "restored"
            elif record["kind"] != "relocation":
                record["status"] = "stored" if backup.exists() else "not moved"
            elif source.exists() and linked(source) and source.resolve() == Path(record["target"]).resolve():
                record["status"] = "relocated · cleanup pending" if backup.exists() else "relocated"
            elif backup.exists() and not os.path.lexists(source):
                self.validate_source(source, whole=True, missing=True,
                                     protected_mode=record.get("protected_mode", False))
                backup.rename(source)
                record["status"] = "copy failed"
            else:
                record["status"] = "copy failed" if source.exists() and not linked(source) else "needs attention"
            changed = changed or record["status"] != status
        if changed:
            self.store.save()
