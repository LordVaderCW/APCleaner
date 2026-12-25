"""Small Windows boundary. No shell-built commands or third-party dependencies."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys


def is_admin() -> bool:
    return os.name == "nt" and bool(ctypes.windll.shell32.IsUserAnAdmin())


def elevate(profile: Path) -> None:
    if os.name != "nt":
        raise OSError("Administrator mode is available on Windows only.")
    launcher = Path(__file__).resolve().parent.parent / "main.py"
    args = [str(launcher), "--profile", str(profile)]
    if getattr(sys, "frozen", False):
        args = ["--profile", str(profile)]
    directory = Path(sys.executable).parent if getattr(sys, "frozen", False) else launcher.parent
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    shell.ShellExecuteW.argtypes = [wintypes.HWND, wintypes.LPCWSTR,
                                  wintypes.LPCWSTR, wintypes.LPCWSTR,
                                  wintypes.LPCWSTR, ctypes.c_int]
    shell.ShellExecuteW.restype = ctypes.c_void_p
    result = shell.ShellExecuteW(None, "runas", sys.executable,
                                subprocess.list2cmdline(args), str(directory), 1)
    if not result or result <= 32:
        raise OSError("Administrator mode was cancelled or could not be started.")


def check_local_ntfs(path: Path) -> None:
    """Require a fixed local NTFS volume; removable/network targets are unsafe."""
    if os.name != "nt":
        raise OSError("Relocation requires Windows and an NTFS drive.")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    volume = ctypes.create_unicode_buffer(32768)
    if not kernel.GetVolumePathNameW(str(path), volume, len(volume)):
        raise ctypes.WinError(ctypes.get_last_error())
    if kernel.GetDriveTypeW(volume.value) != 3:
        raise OSError("Choose a fixed internal drive, not a removable or network drive.")
    filesystem = ctypes.create_unicode_buffer(64)
    if not kernel.GetVolumeInformationW(volume.value, None, 0, None, None, None,
                                        filesystem, len(filesystem)):
        raise ctypes.WinError(ctypes.get_last_error())
    if filesystem.value.upper() != "NTFS":
        raise OSError("Relocation requires NTFS on both drives.")


def has_extra_streams(path: Path) -> bool:
    """Refuse alternate streams rather than claim to verify only the main stream."""
    if os.name != "nt":
        return False

    class StreamData(ctypes.Structure):
        _fields_ = [("size", ctypes.c_longlong), ("name", wintypes.WCHAR * 296)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.FindFirstStreamW.argtypes = [wintypes.LPCWSTR, ctypes.c_int,
                                       ctypes.POINTER(StreamData), wintypes.DWORD]
    kernel.FindFirstStreamW.restype = wintypes.HANDLE
    kernel.FindNextStreamW.argtypes = [wintypes.HANDLE, ctypes.POINTER(StreamData)]
    kernel.FindClose.argtypes = [wintypes.HANDLE]
    data = StreamData()
    handle = kernel.FindFirstStreamW(str(path), 0, ctypes.byref(data), 0)
    if handle == ctypes.c_void_p(-1).value:
        error = ctypes.get_last_error()
        if error == 38:  # ERROR_HANDLE_EOF: no streams, typical for directories
            return False
        raise ctypes.WinError(error)
    try:
        while True:
            if data.name != "::$DATA":
                return True
            if not kernel.FindNextStreamW(handle, ctypes.byref(data)):
                error = ctypes.get_last_error()
                if error != 38:
                    raise ctypes.WinError(error)
                return False
    finally:
        kernel.FindClose(handle)


def copy_folder(source: Path, target: Path, log: Path) -> None:
    """Copy content, attributes and times; use the destination's access rules.

    Copying source DACLs (/COPY:S) requires additional privileges and can lock
    the user out of the new tree. Never fall back silently after a security error.
    """
    if os.name != "nt":
        raise OSError("Relocation is available on Windows only.")
    command = [str(Path(os.environ["SystemRoot"]) / "System32" / "robocopy.exe"),
               str(source), str(target), "/E", "/COPY:DAT", "/DCOPY:DAT",
               "/R:0", "/W:0", "/XJ", "/SL", "/NP", "/NFL", "/NDL",
               f"/UNILOG:{log}"]
    result = subprocess.run(command, creationflags=subprocess.CREATE_NO_WINDOW,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode >= 8:
        detail = ""
        try:
            lines = log.read_text(encoding="utf-16").splitlines()
            errors = [" ".join(lines[index:index + 2]).strip() for index, line in enumerate(lines)
                      if "ERROR " in line or "0x" in line]
            detail = "\n".join(errors[:3])
        except (OSError, UnicodeError):
            pass
        raise OSError(f"Copy incomplete (Robocopy code {result.returncode}). The original folder has not been switched. "
                      "Close apps for file locks; use Administrator mode or check the destination's access permissions for access-denied errors. "
                      f"Retry copy in Recovery can reuse completed files.\n{detail}\nLog: {log}")


def check_runtime_outside(source: Path) -> None:
    """A running portable executable cannot safely move its own extracted files."""
    paths = [Path(sys.executable), Path(__file__), Path.cwd()]
    if getattr(sys, "_MEIPASS", None):
        paths.append(Path(sys._MEIPASS))
    source = Path(os.path.abspath(source))
    for path in (Path(os.path.abspath(p)) for p in paths):
        if path == source or source in path.parents:
            raise OSError(13, "APCleaner is running from inside this folder. Close it and launch the source version or the folder build from outside this folder before moving it.", str(path))


def notify_environment() -> None:
    """Best-effort shell notification; existing processes still need restarting."""
    if os.name != "nt":
        return
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.SendMessageTimeoutW.argtypes = [wintypes.HWND, wintypes.UINT, ctypes.c_size_t,
                                       wintypes.LPCWSTR, wintypes.UINT, wintypes.UINT,
                                       ctypes.POINTER(ctypes.c_size_t)]
    user.SendMessageTimeoutW.restype = ctypes.c_ssize_t
    result = ctypes.c_size_t()
    user.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 1000, ctypes.byref(result))


def check_user_writable(path: Path) -> None:
    """Probe destination access using the same user's non-elevated token if present."""
    import tempfile
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    security = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    security.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    security.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                           wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    security.ImpersonateLoggedOnUser.argtypes = [wintypes.HANDLE]
    token, limited = wintypes.HANDLE(), wintypes.HANDLE()
    impersonating = False
    if not security.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        elevation, size = wintypes.DWORD(), wintypes.DWORD()
        if not security.GetTokenInformation(token, 18, ctypes.byref(elevation), ctypes.sizeof(elevation), ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        if elevation.value == 2:  # TokenElevationTypeFull: use the linked limited token.
            if not security.GetTokenInformation(token, 19, ctypes.byref(limited), ctypes.sizeof(limited), ctypes.byref(size)):
                raise ctypes.WinError(ctypes.get_last_error())
            if not security.ImpersonateLoggedOnUser(limited):
                raise ctypes.WinError(ctypes.get_last_error())
            impersonating = True
        # Only this newly-created, uniquely-named probe is deleted on close.
        with tempfile.TemporaryFile(dir=path, prefix=".APCleaner-access-", mode="w+b") as probe:
            probe.write(b"APCleaner access check")
            probe.flush()
            probe.seek(0)
            if probe.read() != b"APCleaner access check":
                raise OSError("The Temp destination failed its read/write check.")
    finally:
        if impersonating and not security.RevertToSelf():
            raise RuntimeError("Could not restore the worker's security context. Restart APCleaner.")
        if limited:
            kernel.CloseHandle(limited)
        kernel.CloseHandle(token)


def create_junction(link: Path, target: Path) -> None:
    if os.name != "nt":
        raise OSError("Windows is required to create a folder junction.")
    import _winapi
    _winapi.CreateJunction(str(target), str(link))


def check_relocation_access(path: Path) -> None:
    """Probe delete sharing without deleting, renaming or closing another handle."""
    if os.name != "nt":
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    # DELETE access, share read/write/delete, OPEN_EXISTING, BACKUP_SEMANTICS.
    # No DELETE_ON_CLOSE flag: this is strictly an access/sharing probe.
    handle = kernel.CreateFileW(str(path), 0x00010000, 7, None, 3, 0x02000000, None)
    if handle == ctypes.c_void_p(-1).value:
        error = ctypes.WinError(ctypes.get_last_error())
        error.filename = str(path)
        raise error
    kernel.CloseHandle(handle)


def _restart_manager_users(path: Path) -> list[dict]:
    """Ask Restart Manager who uses a file. Never stop or restart a process."""
    if os.name != "nt":
        return []

    class UniqueProcess(ctypes.Structure):
        _fields_ = [("pid", wintypes.DWORD), ("started", wintypes.FILETIME)]

    class ProcessInfo(ctypes.Structure):
        _fields_ = [("process", UniqueProcess), ("name", wintypes.WCHAR * 256),
                    ("service", wintypes.WCHAR * 64), ("kind", ctypes.c_int),
                    ("status", wintypes.ULONG), ("session", wintypes.DWORD),
                    ("restartable", wintypes.BOOL)]

    manager = ctypes.WinDLL("rstrtmgr", use_last_error=True)
    manager.RmStartSession.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD, wintypes.LPWSTR]
    manager.RmRegisterResources.argtypes = [wintypes.DWORD, wintypes.UINT,
                                          ctypes.POINTER(wintypes.LPCWSTR), wintypes.UINT,
                                          ctypes.POINTER(UniqueProcess), wintypes.UINT,
                                          ctypes.POINTER(wintypes.LPCWSTR)]
    manager.RmGetList.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.UINT),
                                ctypes.POINTER(wintypes.UINT), ctypes.POINTER(ProcessInfo),
                                ctypes.POINTER(wintypes.DWORD)]
    manager.RmEndSession.argtypes = [wintypes.DWORD]
    for name in ("RmStartSession", "RmRegisterResources", "RmGetList", "RmEndSession"):
        getattr(manager, name).restype = wintypes.DWORD
    handle = wintypes.DWORD()
    key = ctypes.create_unicode_buffer(33)
    error = manager.RmStartSession(ctypes.byref(handle), 0, key)
    if error:
        raise ctypes.WinError(error)
    try:
        names = (wintypes.LPCWSTR * 1)(str(path))
        error = manager.RmRegisterResources(handle, 1, names, 0, None, 0, None)
        if error:
            raise ctypes.WinError(error)
        needed, count, reason = wintypes.UINT(), wintypes.UINT(), wintypes.DWORD()
        entries = None
        for _ in range(4):  # Processes may appear between sizing and reading.
            error = manager.RmGetList(handle, ctypes.byref(needed), ctypes.byref(count),
                                      entries, ctypes.byref(reason))
            if error == 0:
                return [{"pid": entries[index].process.pid,
                         "name": entries[index].name or entries[index].service or "Unknown app"}
                        for index in range(count.value)]
            if error != 234:  # ERROR_MORE_DATA
                raise ctypes.WinError(error)
            count.value = needed.value
            entries = (ProcessInfo * count.value)()
        raise OSError("The list of apps using the file kept changing.")
    finally:
        manager.RmEndSession(handle)


def _module_users(paths: list[Path]) -> list[dict]:
    """Find loaded DLLs, which Restart Manager can miss after a folder rename.

Compare full recorded paths, never just a DLL basename. Inaccessible processes
are skipped. The original-path match is a diagnostic hint, not proof that the
process holds the old file rather than a new file at the same junction path.
    """
    if os.name != "nt":
        return []
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.K32EnumProcesses.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.K32EnumProcessModulesEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.HMODULE),
                                             wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.DWORD]
    kernel.K32GetModuleFileNameExW.argtypes = [wintypes.HANDLE, wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
    kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                ctypes.POINTER(wintypes.DWORD)]
    ids = (wintypes.DWORD * 16384)()
    used = wintypes.DWORD()
    if not kernel.K32EnumProcesses(ids, ctypes.sizeof(ids), ctypes.byref(used)):
        raise ctypes.WinError(ctypes.get_last_error())
    wanted = {os.path.normcase(os.path.abspath(path)) for path in paths}
    results = []
    for pid in ids[:used.value // ctypes.sizeof(wintypes.DWORD)]:
        handle = kernel.OpenProcess(0x0410, False, pid)  # Query information + read memory only.
        if not handle:
            continue
        try:
            modules = (wintypes.HMODULE * 256)()
            needed = wintypes.DWORD()
            for _ in range(3):
                if not kernel.K32EnumProcessModulesEx(handle, modules, ctypes.sizeof(modules), ctypes.byref(needed), 3):
                    break
                if needed.value > ctypes.sizeof(modules):
                    modules = (wintypes.HMODULE * (needed.value // ctypes.sizeof(wintypes.HMODULE) + 32))()
                    continue
                buffer = ctypes.create_unicode_buffer(32768)
                for module in modules[:needed.value // ctypes.sizeof(wintypes.HMODULE)]:
                    if kernel.K32GetModuleFileNameExW(handle, module, buffer, len(buffer)):
                        if os.path.normcase(os.path.abspath(buffer.value)) in wanted:
                            length = wintypes.DWORD(len(buffer))
                            name = "Unknown app"
                            if kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(length)):
                                name = Path(buffer.value).stem
                            results.append({"pid": pid, "name": name})
                            break
                break
        finally:
            kernel.CloseHandle(handle)
    return results


def file_users(path: Path, original_path: Path | None = None) -> list[dict]:
    try:
        users = _restart_manager_users(path)
    except OSError:
        users = []
    if not users and path.suffix.casefold() in {".dll", ".exe", ".pyd"}:
        paths = [path, original_path] if original_path else [path]
        users = _module_users(paths)
    return users


def deletion_hint(path: Path, error: OSError, original_path: Path | None = None) -> str:
    """Explain a blocked cleanup without changing ACLs or killing applications."""
    if isinstance(error, PermissionError) or getattr(error, "winerror", None) in (5, 32, 33):
        try:
            users = file_users(path, original_path) if path.is_file() else []
        except OSError:
            users = []
        if users:
            names = ", ".join(f"{item['name']} (PID {item['pid']})" for item in users)
            return (f"{path.name} could not be deleted. Apps using this file or its original path: {names}. "
                    "Fully exit these apps, including background processes, "
                    "then retry Free selected space in Recovery. If it remains locked, restart Windows and retry.")
        return (f"Windows blocked deletion of {path.name}. Close apps using it and retry. "
                "If necessary, restart Windows before retrying. For a folder permission restriction, "
                f"use Administrator mode. Details: {error}")
    return f"{path}: {error}"


def delete_recovery_file(path: Path) -> None:
    """Delete an already-verified recovery file, handling its read-only flag."""
    try:
        path.unlink()
        return
    except PermissionError:
        if os.name != "nt":
            raise
        info = path.lstat()
        attrs = getattr(info, "st_file_attributes", 0)
        if not attrs & 1 or attrs & 0x400 or info.st_nlink != 1:
            raise
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.SetFileAttributesW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    kernel.SetFileAttributesW.restype = wintypes.BOOL
    if not kernel.SetFileAttributesW(str(path), (attrs & ~1) or 0x80):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        path.unlink()
    except OSError:
        # Keep the original flag if the file is locked or otherwise undeletable.
        try:
            after = path.lstat()
            if (after.st_dev, after.st_ino) == (info.st_dev, info.st_ino):
                kernel.SetFileAttributesW(str(path), attrs)
        except OSError:
            pass
        raise


class InstanceLock:
    """Held for the process lifetime, including when a second instance is elevated."""

    def __init__(self, path: Path):
        self.file = path.open("a+b")
        self.file.seek(0)
        if not self.file.read(1):
            self.file.write(b"0")
            self.file.flush()
        self.file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            self.file.close()
            raise OSError("APCleaner is already open for this Windows profile.") from None

    def close(self) -> None:
        self.file.close()
