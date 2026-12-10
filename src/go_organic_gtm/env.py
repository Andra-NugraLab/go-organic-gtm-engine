"""Lightweight stdlib .env loader (zero external dependencies, never logs values)."""

from __future__ import annotations

import os
from pathlib import Path


def load_local_env(extra_paths: tuple[Path, ...] = ()) -> list[str]:
    """Load KEY=VALUE pairs from local .env files using os.environ.setdefault.

    Returns the list of loaded key names only (never values).
    """
    candidates: list[Path] = list(extra_paths)
    cwd = Path.cwd()
    candidates.extend([
        cwd / ".env",
        cwd.parent / ".env",
        Path(__file__).resolve().parents[3] / ".env",
        Path(__file__).resolve().parents[2] / ".env",
    ])

    loaded_keys: list[str] = []
    seen_paths: set[Path] = set()
    for path in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen_paths or not resolved.is_file():
            continue
        seen_paths.add(resolved)
        for raw_line in resolved.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if not key:
                continue
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if key not in os.environ:
                os.environ.setdefault(key, val)
                loaded_keys.append(key)
    return loaded_keys
