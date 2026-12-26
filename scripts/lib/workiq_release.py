"""Shared WorkIQ release pin and launcher lookup."""

import os
import platform
import shutil

WORKIQ_VERSION_PIN = "0.4.1"


def find_npx() -> str | None:
    """Locate npx, supplementing the Windows PATH from the registry."""
    search_path = os.environ.get("PATH", "")
    if platform.system() == "Windows":
        try:
            import winreg
        except ImportError:
            pass
        else:
            for hive, subkey in (
                (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                (winreg.HKEY_CURRENT_USER, r"Environment"),
            ):
                try:
                    with winreg.OpenKey(hive, subkey) as key:
                        value, _ = winreg.QueryValueEx(key, "Path")
                    for path in value.split(";"):
                        if path and path not in search_path:
                            search_path += ";" + path
                except OSError:
                    pass
    return shutil.which("npx", path=search_path)
