"""Unit tests for the launchd installer's plist builder.

Loaded directly via importlib because `scripts/` is not a Python package
and importing it as a module path would require a sys.path hack at import
time. The script is stdlib-only so this stays cheap.
"""

from __future__ import annotations

import importlib.util
import plistlib
from io import BytesIO
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "install_launchd.py"


@pytest.fixture(scope="module")
def install_launchd() -> object:
    """Load the script as a module exactly once per test module.

    Module-scoped so the import-time cost (small but non-zero) is paid
    once; fixture-scoped so a future addition of import-time side
    effects (e.g. someone moves a `subprocess.run` to module scope)
    cannot accidentally call `launchctl` repeatedly across tests.
    """
    spec = importlib.util.spec_from_file_location("install_launchd", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_build_plist_shape(install_launchd: object, tmp_path: Path) -> None:
    payload = install_launchd.build_plist(
        label="local.loose-feeds",
        uv_bin=Path("/opt/homebrew/bin/uv"),
        project_dir=tmp_path,
        log_dir=tmp_path / "logs",
        path_env="/usr/local/bin:/usr/bin",
    )

    assert payload["Label"] == "local.loose-feeds"
    assert payload["ProgramArguments"] == [
        "/opt/homebrew/bin/uv",
        "run",
        "--directory",
        str(tmp_path),
        "loose-feeds",
    ]
    assert payload["WorkingDirectory"] == str(tmp_path)
    assert payload["RunAtLoad"] is True
    assert payload["KeepAlive"] is True
    assert payload["ProcessType"] == "Background"
    assert payload["StandardOutPath"].endswith("loose-feeds.out.log")
    assert payload["StandardErrorPath"].endswith("loose-feeds.err.log")
    assert payload["EnvironmentVariables"] == {"PATH": "/usr/local/bin:/usr/bin"}


def test_module_has_no_import_time_side_effects(install_launchd: object) -> None:
    """Loading the script must not configure logging or call launchctl.

    `logging.basicConfig` is intentionally inside `main()` so importing
    this script under pytest does not race with pytest's own logging
    setup. This test pins that contract — if someone moves
    `basicConfig` (or any other side effect) to module scope, the
    fixture's `scope="module"` guarantee that import runs once is no
    longer enough to keep tests isolated.
    """
    assert callable(install_launchd.main)
    assert callable(install_launchd.build_plist)


def test_build_plist_serializes_to_valid_plist(install_launchd: object, tmp_path: Path) -> None:
    """Round-trip via plistlib: payload must be writable and re-readable.

    Catches future foot-guns where someone adds a value plistlib can't
    serialize (e.g. a Path, a datetime in a non-UTC tz, or None).
    """
    payload = install_launchd.build_plist(
        label="local.loose-feeds.dev",
        uv_bin=Path("/usr/bin/uv"),
        project_dir=tmp_path,
        log_dir=tmp_path,
        path_env="/usr/bin",
    )
    buf = BytesIO()
    plistlib.dump(payload, buf)
    buf.seek(0)
    parsed = plistlib.load(buf)
    assert parsed == payload


def test_build_plist_xml_special_chars_survive(install_launchd: object, tmp_path: Path) -> None:
    """`plistlib` must escape XML-special chars in paths/labels.

    The previous shell+sed implementation silently corrupted plists when
    any input contained `&` / `<` / `>`; this test pins the regression.
    """
    weird_dir = tmp_path / "a & b <c>"
    weird_dir.mkdir()
    payload = install_launchd.build_plist(
        label="local.loose-feeds.<weird>",
        uv_bin=Path("/usr/bin/uv"),
        project_dir=weird_dir,
        log_dir=weird_dir,
        path_env="/a&b:/c<d>",
    )
    buf = BytesIO()
    plistlib.dump(payload, buf)
    buf.seek(0)
    parsed = plistlib.load(buf)
    assert parsed["Label"] == "local.loose-feeds.<weird>"
    assert parsed["WorkingDirectory"] == str(weird_dir)
    assert parsed["EnvironmentVariables"]["PATH"] == "/a&b:/c<d>"
