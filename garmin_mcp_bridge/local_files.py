"""Write health data to local files without losing or publishing it."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


def enclosing_git_repository(folder: Path) -> Path | None:
    """The repository a folder belongs to. Health data must not end up in one."""
    return next((f for f in (folder, *folder.parents) if (f / ".git").exists()), None)


def write_json(path: Path, content: object, *, sort_keys: bool = False) -> None:
    """Write atomically, so an interrupted run leaves the old file intact."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # mkstemp creates the file readable by the owner only.
    handle, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(content, stream, indent=1, sort_keys=sort_keys, ensure_ascii=False)
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise
