"""Preview and reversible editing of explicit registry path references.

No registry cleaner, broad text replacement, key deletion or ownership changes.
Unrecognized value types and indirect/embedded references are left alone.
"""
from __future__ import annotations

import os
from pathlib import Path
import threading
from typing import Callable

from .core import SafetyError, Store, check_cancel

try:
    import winreg
except ImportError:
    winreg = None


def replace_reference(value: str, source: str, target: str, *, expand: bool = False) -> str:
    """Match a complete path or descendant, optionally inside opening quotes.

Avoid replacing Foo in Foobar, and avoid guessing about embedded commands.
REG_EXPAND_SZ values can safely become absolute strings of the same type.
"""
    text = os.path.expandvars(value) if expand else value
    quote = '"' if text.startswith('"') else ""
    body = text[1:] if quote else text
    old = source.rstrip("\\/")
    normalized = body.replace("/", "\\").casefold()
    prefix = old.replace("/", "\\").casefold()
    if not normalized.startswith(prefix):
        return value
    suffix = body[len(old):]
    if suffix and suffix[0] not in "\\/" and not (quote and suffix.startswith('"')):
        return value
    return quote + target.rstrip("\\/") + suffix


def preview(source: Path, target: Path, *, machine: bool = False, profile: Path | None = None,
            cancel: threading.Event | None = None,
            progress: Callable[[str], None] = lambda _: None) -> tuple[list[dict], int]:
    if winreg is None:
        raise SafetyError("Registry editing requires Windows.")
    scopes = [("HKCU", winreg.HKEY_CURRENT_USER, "Software")]
    if profile and os.path.normcase(str(profile.absolute())) != os.path.normcase(str(Path.home())):
        # UAC can use a different administrator's credentials. Never edit that
        # administrator's HKCU when managing the original user's folders.
        sid = profile_sid(profile)
        scopes = [("HKU", winreg.HKEY_USERS, sid + "\\Software")]
    if machine:
        scopes.append(("HKLM", winreg.HKEY_LOCAL_MACHINE, "Software"))
    matches, skipped = [], 0
    for label, hive, scope in scopes:
        views = [("64", winreg.KEY_WOW64_64KEY), ("32", winreg.KEY_WOW64_32KEY)]
        for view_name, view_flag in views:
            stack = [scope]
            while stack:
                check_cancel(cancel)
                key_name = stack.pop()
                progress(f"Checking registry: {label}\\{key_name}")
                try:
                    with winreg.OpenKey(hive, key_name, 0, winreg.KEY_READ | view_flag) as key:
                        subkeys, values, _ = winreg.QueryInfoKey(key)
                        for index in range(values):
                            name, old, kind = winreg.EnumValue(key, index)
                            if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                                if not isinstance(old, str):
                                    continue
                                new = replace_reference(old, str(source), str(target), expand=kind == winreg.REG_EXPAND_SZ)
                            elif kind == winreg.REG_MULTI_SZ:
                                # Empty Windows values can be returned as None.
                                # Leave unsupported payloads untouched rather than
                                # coercing them or aborting the entire preview.
                                if not isinstance(old, list) or not all(isinstance(item, str) for item in old):
                                    continue
                                new = [replace_reference(item, str(source), str(target)) for item in old]
                            else:
                                continue
                            if new != old:
                                matches.append({"hive": label, "key": key_name, "view": view_name,
                                                "name": name, "type": kind, "old": old, "new": new,
                                                "status": "preview"})
                        for index in range(subkeys):
                            child = winreg.EnumKey(key, index)
                            # Registry symbolic links and enormous volatile class
                            # databases are not a reason to broaden file access.
                            if key_name.casefold() == scope.casefold() and child.casefold() == "classes":
                                continue
                            stack.append(key_name + "\\" + child)
                except OSError:
                    skipped += 1
    return matches, skipped


def profile_sid(profile: Path) -> str:
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                        r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList",
                        0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as profiles:
        for index in range(winreg.QueryInfoKey(profiles)[0]):
            sid = winreg.EnumKey(profiles, index)
            with winreg.OpenKey(profiles, sid) as entry:
                location, _ = winreg.QueryValueEx(entry, "ProfileImagePath")
            if os.path.normcase(os.path.expandvars(location)) == os.path.normcase(str(profile.absolute())):
                with winreg.OpenKey(winreg.HKEY_USERS, sid + r"\Software"):
                    return sid
    raise SafetyError("The selected Windows profile has no loaded registry hive. Sign in as that user before updating registry references.")


def apply(record: dict, changes: list[dict], store: Store, *, undo: bool = False) -> dict:
    if winreg is None:
        raise SafetyError("Registry editing requires Windows.")
    if not undo:
        record["registry"] = [dict(change) for change in changes]
        store.save(record)
    report = {"changed": 0, "skipped": []}
    for change in record.get("registry", []):
        if undo and change["status"] not in {"applied", "pending"}:
            continue
        hive = {"HKCU": winreg.HKEY_CURRENT_USER, "HKLM": winreg.HKEY_LOCAL_MACHINE, "HKU": winreg.HKEY_USERS}.get(change["hive"])
        key_scope = change["key"].casefold()
        if change["hive"] == "HKU":
            import re
            if not re.match(r"^s-1-[0-9-]+\\software(?:\\|$)", key_scope):
                raise SafetyError("Invalid user registry backup scope.")
        elif hive is None or not (key_scope == "software" or key_scope.startswith("software\\")):
            raise SafetyError("Invalid registry backup scope.")
        flag = winreg.KEY_WOW64_64KEY if change["view"] == "64" else winreg.KEY_WOW64_32KEY
        expected, replacement = (change["new"], change["old"]) if undo else (change["old"], change["new"])
        try:
            with winreg.OpenKey(hive, change["key"], 0, winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE | flag) as key:
                current, kind = winreg.QueryValueEx(key, change["name"])
                if current == replacement and kind == change["type"]:
                    # 32/64-bit views sometimes alias the same physical value.
                    change["status"] = "restored" if undo else "applied"
                    store.save(record)
                    continue
                if current != expected or kind != change["type"]:
                    raise SafetyError("Value changed since preview; it was left untouched.")
                if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ, winreg.REG_MULTI_SZ):
                    raise SafetyError("Unsupported registry value type.")
                change["status"] = "pending"
                store.save(record)  # Durable original value before writing to the registry.
                winreg.SetValueEx(key, change["name"], 0, kind, replacement)
                change["status"] = "restored" if undo else "applied"
                report["changed"] += 1
                store.save(record)
        except (OSError, SafetyError) as exc:
            change["error"] = str(exc)
            report["skipped"].append(f"{change['hive']}\\{change['key']}\\{change['name']}: {exc}")
            store.save(record)
    return report
