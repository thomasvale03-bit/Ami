#!/usr/bin/env python3
"""Print just the LIV line of the Daily Guestlist Report, read from Speakeasy.

For a report that is posted from a Slack draft card instead of through
tools/post_daily_report.py: replace the "LIV:" line in Jarvis's
"XS and LIV (urvenue)" block with this output, and relabel the heading
"XS (urvenue) and LIV (Speakeasy)".

  python3 tools/liv_speakeasy_line.py --date 2026-12-13

Prints one line, for example "LIV: 4|0" (guest list | checked in), or
"LIV: unavailable (<short reason>)" when Speakeasy cannot be read. Never
prints a login, password, or token. Reads FOOTFALL LLC, Active events only.
"""
from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from slack_worker.daily_report import format_liv_counts  # noqa: E402


def _load_post_module():
    script = Path(__file__).resolve().with_name('post_daily_report.py')
    spec = importlib.util.spec_from_file_location('post_daily_report_for_liv_line', script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def liv_line(night=None, loader=None):
    post = _load_post_module()
    day = post.parse_night(night)
    load = loader or post.load_liv_counts
    return format_liv_counts(load(day))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--date', help='Night to count (YYYY-MM-DD). Default: yesterday America/Phoenix')
    args = parser.parse_args(argv)
    print(liv_line(args.date))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
