import os
import subprocess
from pathlib import Path


def directory_link(link: Path, target: Path) -> None:
    if os.name == "nt":
        subprocess.run([os.environ["ComSpec"], "/c", "mklink", "/J", str(link), str(target)],
                       check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


def is_directory_link(link: Path) -> bool:
    return link.is_symlink() or (os.name == "nt" and link.is_junction())


def remove_directory_link(link: Path) -> None:
    if os.name == "nt" and link.is_junction():
        link.rmdir()
    else:
        link.unlink()
