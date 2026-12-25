"""Redirect future per-user temporary files without touching a live Temp tree.

Only TEMP and TMP in the selected user's Environment key are editable here.
Every write has a durable undo record. No machine settings or file copies.
"""
from __future__ import annotations

from pathlib import Path
import re
import time
import uuid

from . import registry, windows
from .core import SafetyError, absolute, excluded_location, plain_path, within


def _key(sid):
    if not re.fullmatch(r"S-1-[0-9]+(?:-[0-9]+)+", sid):
        raise SafetyError("Invalid Windows user identity in Temp history.")
    return sid + r"\Environment"


def _read(key, name):
    try:
        value, kind = registry.winreg.QueryValueEx(key, name)
    except FileNotFoundError:
        return None
    if kind not in (registry.winreg.REG_SZ, registry.winreg.REG_EXPAND_SZ) or not isinstance(value, str):
        raise SafetyError(f"{name} has an unsupported registry value type. It was left unchanged.")
    return {"value": value, "type": kind}


def preview(manager, source: Path, base: Path) -> dict:
    source = absolute(source)
    root = manager.validate_source(source, whole=True, protected_mode=True)
    if root.name != "Local" or source.name.casefold() != "temp" or not source.is_dir():
        raise SafetyError("Temp redirection is available only for AppData/Local/Temp.")
    if not windows.is_admin():
        raise SafetyError("Enable Administrator mode before using protected Temp settings.")
    profile = root.path.parent.parent
    if profile != absolute(Path.home()):
        raise SafetyError("Sign in as the selected profile's user to redirect their Temp folder. Do not use another administrator's credentials.")
    base = plain_path(base)
    if not base.is_dir() or excluded_location(base):
        raise SafetyError("Choose an existing destination outside ProgramData.")
    if any(within(base, item.path) or within(item.path, base) for item in manager.roots):
        raise SafetyError("Choose a separate destination outside the managed AppData folders.")
    windows.check_local_ntfs(base)
    target = plain_path(base / "Local" / "Temp", missing=True)
    manager._validate_destination(target)
    # Do not enumerate, hash, rename or delete anything in the live Temp tree.
    sid = registry.profile_sid(profile)
    backend = registry.winreg
    with backend.OpenKey(backend.HKEY_USERS, _key(sid), 0, backend.KEY_QUERY_VALUE) as key:
        changes = [{"name": name, "old": _read(key, name),
                    "new": {"value": str(target), "type": backend.REG_SZ},
                    "status": "preview"} for name in ("TEMP", "TMP")]
    return {"source": str(source), "target": str(target), "sid": sid,
            "temp_registry": changes}


def _write(record, store, *, undo=False) -> dict:
    backend = registry.winreg
    if record.get("kind") != "Temp redirection":
        raise SafetyError("This is not a Temp redirection record.")
    changes = record["temp_registry"]
    if len(changes) != 2 or {item["name"] for item in changes} != {"TEMP", "TMP"}:
        raise SafetyError("Invalid Temp setting names in history.")
    for change in changes:
        for value in (change["old"], change["new"]):
            if value is not None and (value["type"] not in (backend.REG_SZ, backend.REG_EXPAND_SZ)
                                      or not isinstance(value["value"], str)):
                raise SafetyError("Invalid Temp setting type in history.")
        if change["new"] is None or change["new"]["value"] != record["target"]:
            raise SafetyError("Temp setting does not match its recorded destination.")
    report = {"changed": 0, "skipped": []}
    with backend.OpenKey(backend.HKEY_USERS, _key(record["sid"]), 0,
                         backend.KEY_QUERY_VALUE | backend.KEY_SET_VALUE) as key:
        # Check BOTH settings before the first write. A stale preview changes neither.
        if not undo:
            if any(_read(key, item["name"]) != item["old"] for item in changes):
                raise SafetyError("Temp settings changed after the preview. Review them again.")
        for change in changes:
            if undo and change["status"] not in {"pending", "applied", "undo pending"}:
                continue
            expected, replacement = ((change["new"], change["old"]) if undo else
                                     (change["old"], change["new"]))
            try:
                current = _read(key, change["name"])
                if current != replacement:
                    if current != expected:
                        raise SafetyError("Setting changed since review; it was left untouched.")
                    change["status"] = "undo pending" if undo else "pending"
                    store.save(record)
                    if replacement is None:
                        backend.DeleteValue(key, change["name"])
                    else:
                        backend.SetValueEx(key, change["name"], 0, replacement["type"], replacement["value"])
                    report["changed"] += 1
                change["status"] = "restored" if undo else "applied"
                change.pop("error", None)
                store.save(record)
            except (OSError, SafetyError) as exc:
                change["error"] = str(exc)
                report["skipped"].append(f"{change['name']}: {exc}")
                store.save(record)
                if not undo:
                    break
    return report


def redirect(manager, source: Path, base: Path, reviewed: dict) -> dict:
    plan = preview(manager, source, base)
    if plan != reviewed:
        raise SafetyError("Temp settings changed after the preview. Nothing was redirected.")
    manager.overall(20)
    target = plain_path(Path(plan["target"]), missing=True)
    target.mkdir(parents=True, exist_ok=True)
    plain_path(target)
    windows.check_user_writable(target)
    manager.overall(45)
    record = {**plan, "id": uuid.uuid4().hex, "kind": "Temp redirection", "size": 0,
              "created": time.strftime("%Y-%m-%d %H:%M:%S"), "status": "redirecting"}
    manager.store.add(record)
    try:
        report = _write(record, manager.store)
        if report["skipped"]:
            raise SafetyError("; ".join(report["skipped"]))
    except (OSError, SafetyError) as exc:
        record["error"] = str(exc)
        # Roll back a partial TEMP/TMP pair, without overwriting intervening edits.
        try:
            rollback = _write(record, manager.store, undo=True)
            record["status"] = "needs attention" if rollback["skipped"] else "not moved"
        except (OSError, SafetyError):
            record["status"] = "needs attention"
        manager.store.save(record)
        windows.notify_environment()
        raise SafetyError(f"Temp redirection stopped: {exc}. Review its Recovery entry; use Undo saved registry edits if needed. No original files were moved or deleted.") from exc
    record["status"] = "Temp redirected"
    manager.store.save(record)
    manager.overall(90)
    windows.notify_environment()
    manager.overall(100)
    return record


def undo(record, store) -> dict:
    report = _write(record, store, undo=True)
    record["status"] = "needs attention" if report["skipped"] else "restored"
    if not report["skipped"]:
        record.pop("error", None)
    store.save(record)
    windows.notify_environment()
    return report
