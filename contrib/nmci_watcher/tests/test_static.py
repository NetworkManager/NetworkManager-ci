import pathlib
import subprocess
import sys

import bot


def test_repro_summary_all_branches():
    """_repro_summary crashed with NameError on its first live use (the
    not-reproduced branch); cover every branch so report formatting can
    never take a repro result down again."""
    reproduced = {
        "test": "bond_active-backup_primary_set",
        "project": "main-rhel10.x",
        "build": 2874,
        "compose": "RHEL-10.2-updates-20261216.1",
        "host": "10.30.84.60",
        "request_id": "abc",
        "attempts": 2,
        "reproduced": True,
        "conn_note": None,
        "output_tail": "tail",
    }
    text = bot._repro_summary(reproduced)
    assert "reproduced" in text
    assert "2 passing attempt(s)" in text

    # not reproduced with attempts=None (the TF result-line verdict):
    # this exact shape blew up live with NameError: MAX_ATTEMPTS
    not_reproduced = dict(reproduced, attempts=None, reproduced=False)
    text = bot._repro_summary(not_reproduced)
    assert "did not reproduce" in text
    assert "10" in text  # repro.MAX_ATTEMPTS as the fallback count
    assert "tail" in text

    # conn_note is part of the report
    with_note = dict(reproduced, conn_note="something happened")
    assert "something happened" in bot._repro_summary(with_note)


def test_pyflakes_clean():
    """Static analysis over every watcher module - an undefined name is
    a guaranteed crash in production, and the plain import of a module
    or a single happy-path test never catches it. pyflakes does, in
    milliseconds."""
    package = pathlib.Path(__file__).resolve().parent.parent
    try:
        import pyflakes  # noqa: F401
    except ImportError:
        import pytest

        pytest.skip("pyflakes not installed")
    modules = [str(p) for p in package.glob("*.py")]
    proc = subprocess.run(
        [sys.executable, "-m", "pyflakes"] + modules,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
