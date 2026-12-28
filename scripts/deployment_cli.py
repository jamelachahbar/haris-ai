"""Resolve deployment CLI launchers from PATH on every platform."""

from shutil import which


def resolve_cli(name: str) -> str:
    path = which(name)
    if path is None:
        raise RuntimeError(f"Required deployment CLI {name} was not found on PATH.")
    return path
