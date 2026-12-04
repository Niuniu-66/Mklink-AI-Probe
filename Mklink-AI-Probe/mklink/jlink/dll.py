"""Locate the SEGGER J-Link library and make pylink use it.

pyOCD's J-Link probe and our own transport both call ``pylink.JLink()``
without a library path.  pylink only searches ``/opt/SEGGER`` and the system
linker cache, so a normal per-user SEGGER install (or a bundled J-Link) is
invisible.  This module resolves the library once and configures pylink's
default so every caller gets the same working instance.
"""

from __future__ import annotations

import ctypes
import glob
import os
import shutil
import sys
import threading
from pathlib import Path
from typing import Iterable, Optional

_LINUX_NAMES = ("libjlinkarm.so",)
_DARWIN_NAMES = ("libjlinkarm.dylib",)
_WINDOWS_NAMES = ("JLink_x64.dll", "JLinkARM.dll")

_configured = False
_library_path: Optional[str] = None
_CONFIG_LOCK = threading.RLock()


def _names() -> tuple[str, ...]:
    if sys.platform.startswith("win"):
        return _WINDOWS_NAMES
    if sys.platform == "darwin":
        return _DARWIN_NAMES
    return _LINUX_NAMES


def _candidate_directories() -> Iterable[Path]:
    for variable in ("MKLINK_JLINK_DIR", "JLINK_DIR", "SEGGER_JLINK_DIR"):
        value = os.environ.get(variable, "").strip()
        if value:
            yield Path(value).expanduser()
    for executable in ("JLinkExe", "JLinkExe.exe", "JLinkGDBServerCLExe"):
        found = shutil.which(executable)
        if found:
            # Resolve symlinks so a distro wrapper in ~/.local/bin still
            # points at the real installation directory.
            yield Path(os.path.realpath(found)).parent
    roots = [
        Path("/opt/SEGGER"),
        Path("/usr/local/SEGGER"),
        Path.home() / "opt",
        Path.home() / "SEGGER",
        Path.home() / "segger",
    ]
    for root in roots:
        if root.is_dir():
            yield root
            try:
                for child in sorted(root.iterdir()):
                    if child.is_dir() and child.name.lower().startswith("jlink"):
                        yield child
            except OSError:
                continue
    if sys.platform.startswith("win"):
        for variable in ("ProgramFiles", "ProgramFiles(x86)"):
            base = os.environ.get(variable)
            if base:
                yield Path(base) / "SEGGER"
                try:
                    for child in (Path(base) / "SEGGER").iterdir():
                        if child.is_dir() and child.name.lower().startswith("jlink"):
                            yield child
                except OSError:
                    pass
    if sys.platform == "darwin":
        segger = Path("/Applications/SEGGER")
        yield segger
        if segger.is_dir():
            try:
                for child in sorted(segger.iterdir()):
                    if child.is_dir() and child.name.lower().startswith("jlink"):
                        yield child
            except OSError:
                pass


def _explicit_candidates() -> Iterable[str]:
    for variable in ("MKLINK_JLINK_LIB", "JLINK_DLL_PATH"):
        value = os.environ.get(variable, "").strip()
        if value:
            yield os.path.expanduser(value)


def _loadable(path: str) -> bool:
    try:
        ctypes.CDLL(path)
        return True
    except OSError:
        return False
    except Exception:
        return False


def find_library() -> Optional[str]:
    """Return a loadable J-Link shared library path, or ``None``."""
    global _library_path
    if _library_path is not None and os.path.isfile(_library_path):
        return _library_path
    for path in _explicit_candidates():
        if os.path.isfile(path) and _loadable(path):
            _library_path = path
            return path
    for directory in _candidate_directories():
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            continue
        for name in _names():
            for entry in entries:
                if entry.name.lower() in (name.lower(), name.lower() + ".9"):
                    if entry.is_file() and _loadable(str(entry)):
                        _library_path = str(entry)
                        return _library_path
        for pattern in ("libjlinkarm.so*", "libjlinkarm*.dylib", "JLink*.dll"):
            for path in sorted(glob.glob(str(directory / pattern))):
                if os.path.isfile(path) and _loadable(path):
                    _library_path = path
                    return path
    # Final fallback: let pylink try its own platform search.
    try:
        from pylink.library import Library

        if sys.platform == "darwin":
            found = next(iter(Library.find_library_darwin()), None)
        elif sys.platform.startswith("win"):
            found = next(iter(Library.find_library_windows()), None)
        else:
            found = next(iter(Library.find_library_linux()), None)
    except Exception:
        found = None
    if found and _loadable(found):
        _library_path = found
        return found
    return None


def configure_pylink() -> bool:
    """Configure ``pylink.JLink()`` to use the discovered J-Link library.

    Returns ``True`` when a usable library is configured.  Safe to call from
    several threads; only the first call patches pylink.
    """
    global _configured
    with _CONFIG_LOCK:
        if _configured:
            return _library_path is not None
        try:
            import pylink
            from pylink.library import Library
        except ImportError:
            _configured = True
            return False
        path = find_library()
        if path is None:
            _configured = True
            return False

        original = pylink.JLink

        class JLink(original):
            """pylink.JLink with a default library path that actually exists."""

            def __init__(self, lib=None, **kwargs):
                if lib is None:
                    lib = Library(path, use_tmpcpy=kwargs.get("use_tmpcpy"))
                super().__init__(lib=lib, **kwargs)

        JLink.__name__ = "JLink"
        JLink.__qualname__ = "JLink"
        pylink.JLink = JLink
        _configured = True
        return True


def library_path() -> Optional[str]:
    """Return the configured library path, or discover it without patching."""
    configure_pylink()
    return _library_path
