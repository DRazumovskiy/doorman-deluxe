"""Barge-in: echo gate switch and AI-audio flush on Gemini 'interrupted'."""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import audio_bridge as ab  # noqa: E402
import doorman  # noqa: E402
import doorman_config as dc  # noqa: E402


def test_gate_off_never_mutes_but_tracks_active():
    async def run():
        s = ab.SpeakingState(gate=False)
        await s.mark_active()
        return await s.muted(), s._active

    assert asyncio.run(run()) == (False, True)


def test_gate_on_mutes_while_active():
    async def run():
        s = ab.SpeakingState()
        await s.mark_active()
        return await s.muted()

    assert asyncio.run(run()) is True


def test_echo_gate_config(monkeypatch):
    monkeypatch.setenv("DOORMAN_ECHO_GATE", "false")
    assert dc.load()["DOORMAN_ECHO_GATE"] is False
    monkeypatch.delenv("DOORMAN_ECHO_GATE")
    assert dc.load()["DOORMAN_ECHO_GATE"] is True


def test_flush_ai_audio():
    q = asyncio.Queue()
    q.put_nowait(b"\x01\x00" * 100)
    q.put_nowait(b"\x01\x00" * 50)
    tr = SimpleNamespace(_in_buf=bytearray(b"ab"), _out_buf=bytearray(b"cdef"))
    assert doorman.flush_ai_audio(q, tr) == 300 + 2 + 4
    assert q.empty() and not tr._in_buf and not tr._out_buf
    assert doorman.flush_ai_audio(asyncio.Queue(), None) == 0
