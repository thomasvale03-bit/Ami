"""The Slack worker image holds only slack_worker/. Importing any module from
the repo root (booking_worker, queue_service, ...) crash-looped both Slack
services on Dec 5 2026. Offline; no network, no booking, no email."""
import ast
import pathlib
import subprocess
import sys
from datetime import datetime, timedelta

import booking_worker
from slack_worker import health

ROOT = pathlib.Path(__file__).resolve().parent.parent
ROOT_MODULES = {p.stem for p in ROOT.glob('*.py')} | {'config', 'tools', 'tests'}


def test_slack_worker_imports_nothing_from_repo_root():
    bad = []
    for path in (ROOT / 'slack_worker').glob('*.py'):
        for node in ast.walk(ast.parse(path.read_text())):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                mods = [node.module]
            bad += [f'{path.name}: {m}' for m in mods if m.split('.')[0] in ROOT_MODULES]
    assert not bad, bad


def test_pickup_allowed_matches_booking_worker_every_15_min_for_a_year():
    t = datetime(2026, 1, 1).timestamp()
    end = datetime(2027, 1, 1).timestamp()
    while t < end:
        assert health.pickup_allowed(t) == booking_worker.pickup_allowed(t), t
        t += 900


def test_slack_worker_imports_in_isolated_copy(tmp_path):
    """Copy ONLY slack_worker/ (like the Docker image) and import every module."""
    import shutil
    shutil.copytree(ROOT / 'slack_worker', tmp_path / 'slack_worker', ignore=shutil.ignore_patterns('__pycache__'))
    mods = sorted(p.stem for p in (tmp_path / 'slack_worker').glob('*.py') if p.stem not in ('__main__',))
    code = 'import importlib; [importlib.import_module("slack_worker." + m) for m in %r]' % mods
    out = subprocess.run([sys.executable, '-c', code], cwd=tmp_path, capture_output=True, text=True,
                         env={'PATH': '/usr/bin:/bin', 'PYTHONUSERBASE': '/home/box/.local', 'HOME': str(tmp_path)})
    assert out.returncode == 0, out.stderr[-1500:]
