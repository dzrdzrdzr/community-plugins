"""Resolve a native plugin by its exact cache identity, including after upgrades.

A copy of this file is the opt-in desktop entrypoint for native installations.
Keep it standard-library-only and independent of a versioned plugin directory.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import tomllib

NAME = "codex-memory-guard"
MARKER = b'"""Resolve a native plugin by its exact cache identity,'


def market_name(root: Path, home: Path) -> str | None:
    """Only a direct Codex cache installation carries a marketplace identity."""
    base = home.resolve() / "plugins" / "cache"
    try:
        rel = root.resolve().relative_to(base)
    except ValueError:
        return None
    if len(rel.parts) != 3 or rel.parts[1] != NAME:
        return None
    market = rel.parts[0]
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", market):
        raise ValueError("Unexpected Codex marketplace name")
    return market


def script_for(home: Path, market: str) -> Path | None:
    """Refuse to guess when two versions, unrelated data or links are present."""
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", market):
        return None
    base = home.resolve() / "plugins" / "cache" / market / NAME
    try:
        if base.resolve() != base or not base.is_dir():
            return None
        versions = [d for d in base.iterdir() if d.is_dir()]
        if len(versions) != 1:
            return None
        root = versions[0]
        manifest = root / ".codex-plugin" / "plugin.json"
        script = root / "scripts" / "codex_memory_guard.py"
        if manifest.resolve() != manifest or script.resolve() != script or not script.is_file():
            return None
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("name") != NAME or data.get("version") != root.name:
            return None
        return script
    except (OSError, ValueError):
        return None


def launch(entry: Path) -> int:
    if sys.platform != "win32" or sys.argv[1:] not in (["watch", "desktop"], ["watch", "desktop", "--no-notify"]):
        return 1
    import ctypes
    if ctypes.windll.shell32.IsUserAnAdmin():
        return 1
    home = entry.resolve().parent.parent
    source = entry.stem.removeprefix("desktop-")
    try:
        with (home / "config.toml").open("rb") as handle:
            config = tomllib.load(handle)
        plugin = config.get("plugins", {}).get(f"{NAME}@{source}", {})
        if not isinstance(plugin, dict) or plugin.get("enabled") is not True:
            return 0
    except (OSError, ValueError, AttributeError):
        return 0
    script = script_for(home, source)
    if not script:
        return 0
    os.environ["CODEX_HOME"] = str(home)
    sys.path.insert(0, str(script.parent))
    from codex_memory_guard import main
    return main(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(launch(Path(__file__)))
