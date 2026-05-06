#!/usr/bin/env python3
"""Install (or reinstall) the loose-feeds launchd agent for the current user.

Usage:
    scripts/install_launchd.py
    LOOSE_FEEDS_LABEL=local.loose-feeds.dev scripts/install_launchd.py

Re-running unloads any existing agent with the same label and reinstalls
it, so this script doubles as the upgrade path.

Stdlib-only. Builds the plist via `plistlib` so no template / placeholder
substitution / XML escaping is needed; calls `launchctl bootstrap` /
`bootout` (the modern replacement for the deprecated `load` / `unload`).
"""

from __future__ import annotations

import logging
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger("loose-feeds.install-launchd")


def build_plist(
    *,
    label: str,
    uv_bin: Path,
    project_dir: Path,
    log_dir: Path,
    path_env: str,
) -> dict[str, object]:
    """Build the launchd property-list payload.

    Pure function so it can be unit-tested without touching the filesystem
    or `launchctl`.
    """
    return {
        "Label": label,
        "ProgramArguments": [
            str(uv_bin),
            "run",
            "--directory",
            str(project_dir),
            "loose-feeds",
        ],
        "WorkingDirectory": str(project_dir),
        "RunAtLoad": True,
        "KeepAlive": True,
        # Background hints to launchd's resource manager that this is not a
        # user-interactive process; lowers default I/O and CPU priority.
        "ProcessType": "Background",
        "StandardOutPath": str(log_dir / "loose-feeds.out.log"),
        "StandardErrorPath": str(log_dir / "loose-feeds.err.log"),
        "EnvironmentVariables": {"PATH": path_env},
    }


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    label = os.environ.get("LOOSE_FEEDS_LABEL", "local.loose-feeds")

    project_dir = Path(__file__).resolve().parent.parent

    uv_bin_str = shutil.which("uv")
    if uv_bin_str is None:
        logger.error("'uv' not found on PATH; install uv before running this script")
        return 1
    uv_bin = Path(uv_bin_str)

    log_dir = Path(
        os.environ.get(
            "LOOSE_FEEDS_LOG_DIR",
            str(Path.home() / "Library" / "Logs" / "loose-feeds"),
        )
    )
    log_dir.mkdir(parents=True, exist_ok=True)

    launch_agents_dir = Path.home() / "Library" / "LaunchAgents"
    launch_agents_dir.mkdir(parents=True, exist_ok=True)
    plist_path = launch_agents_dir / f"{label}.plist"

    # `shutil.which` already proved PATH is non-empty for the calling
    # shell; `or os.defpath` is belt-and-braces against an exotic
    # invocation (e.g. via `env -i`) that nulled it out between the
    # which-call and here.
    path_env = os.environ.get("PATH") or os.defpath

    payload = build_plist(
        label=label,
        uv_bin=uv_bin,
        project_dir=project_dir,
        log_dir=log_dir,
        path_env=path_env,
    )

    # Atomic write: produce the full plist on a sibling temp path, then
    # `os.replace` (rename) it over `plist_path`. Avoids leaving a
    # truncated file behind if `plistlib.dump` is interrupted mid-write,
    # which would force the operator to delete the corrupt plist by hand
    # before bootstrap could succeed.
    tmp_path = plist_path.with_name(plist_path.name + ".tmp")
    try:
        with tmp_path.open("wb") as f:
            plistlib.dump(payload, f)
        os.replace(tmp_path, plist_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

    domain = f"gui/{os.getuid()}"
    # bootout is allowed to fail on fresh install (no prior service in
    # the domain). We capture stderr rather than DEVNULL'ing it so a
    # genuine failure (permission denied on a stale plist owned by
    # another user, malformed plist, ...) surfaces in the next bootstrap
    # attempt's diagnostics rather than going silently into the void.
    subprocess.run(
        ["launchctl", "bootout", domain, str(plist_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    bootstrap = subprocess.run(
        ["launchctl", "bootstrap", domain, str(plist_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    if bootstrap.returncode != 0:
        # `check=True` would dump a Python traceback that buries
        # launchctl's actual diagnostic. Surface stderr directly.
        logger.error(
            "launchctl bootstrap failed (exit %d): %s",
            bootstrap.returncode,
            (bootstrap.stderr or bootstrap.stdout or "").strip() or "<no diagnostic>",
        )
        return 1

    logger.info("installed: %s", plist_path)
    logger.info("logs:      %s", log_dir)
    logger.info("status:    launchctl print %s/%s", domain, label)
    return 0


if __name__ == "__main__":
    sys.exit(main())
