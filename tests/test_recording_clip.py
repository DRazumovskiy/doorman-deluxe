"""Recording-window clips: cut the session window, wait for segments to flush."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import frigate_clips as fc  # noqa: E402

S = {"started_at": "2026-12-10T18:17:56+00:00", "ended_at": "2026-12-10T18:18:41+00:00"}
T0 = 1796926676.0  # 2026-12-10T18:17:56Z


def test_window_padded():
    a, b = fc.recording_window(S, now=T0 + 3600)
    assert a == T0 - 5 and b == T0 + 45 + 5


def test_not_finished_or_too_recent():
    assert fc.recording_window(dict(S, ended_at=None), now=T0 + 3600) is None
    assert fc.recording_window(S, now=T0 + 50) is None
    assert fc.recording_window(None) is None


def test_window_capped():
    long = dict(S, ended_at="2026-12-10T22:00:00+00:00")
    a, b = fc.recording_window(long, now=T0 + 86400)
    assert b - a == fc._REC["max_s"]
