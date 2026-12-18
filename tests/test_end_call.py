"""end_call tool: declared, dispatched, and the hangup waits for the goodbye to play."""
import asyncio
import json
import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import doorman  # noqa: E402
import doorman_tools  # noqa: E402


def test_end_call_declared_non_blocking():
    from google.genai import types

    d = {x.name: x for x in doorman_tools.tool_declarations()}["end_call"]
    assert d.behavior == types.Behavior.NON_BLOCKING


def test_end_call_dispatch():
    r = asyncio.run(doorman_tools.run_tool_call(SimpleNamespace(name="end_call", args={}), cfg={}))
    assert json.loads(r["result"])["ok"] is True


def _track():
    return SimpleNamespace(_in_buf=bytearray(), _out_buf=bytearray())


def test_wait_returns_after_quiet_plus_tail():
    q = asyncio.Queue()
    t0 = time.monotonic()
    waited = asyncio.run(
        doorman.wait_goodbye_played(q, _track(), SimpleNamespace(_active=False), tail_s=0.2, quiet_s=0.2, poll_s=0.02)
    )
    assert 0.35 <= waited < 1.0
    assert time.monotonic() - t0 < 1.0


def test_wait_holds_while_audio_pending():
    async def run():
        q = asyncio.Queue()
        tr = _track()
        tr._out_buf.extend(b"\x01\x00" * 10)

        async def drain():
            await asyncio.sleep(0.5)
            tr._out_buf.clear()

        asyncio.create_task(drain())
        return await doorman.wait_goodbye_played(
            q, tr, SimpleNamespace(_active=False), tail_s=0.1, quiet_s=0.2, poll_s=0.02
        )

    waited = asyncio.run(run())
    assert waited >= 0.75  # 0.5 pending + 0.2 quiet + 0.1 tail


def test_wait_capped():
    waited = asyncio.run(
        doorman.wait_goodbye_played(
            asyncio.Queue(), _track(), SimpleNamespace(_active=True), tail_s=0.0, quiet_s=0.2, cap_s=0.3, poll_s=0.02
        )
    )
    assert waited < 0.6


def test_end_call_ev_set_on_turn_complete_after_tool():
    """Tool call -> response sent; end_call_ev is set only at the following turn_complete."""
    fc = SimpleNamespace(name="end_call", id="1", args={})
    msgs = [
        SimpleNamespace(server_content=None, tool_call=SimpleNamespace(function_calls=[fc])),
        SimpleNamespace(
            server_content=SimpleNamespace(
                input_transcription=None,
                interim_input_transcription=None,
                output_transcription=None,
                model_turn=None,
                turn_complete=True,
            ),
            tool_call=None,
        ),
    ]
    state = {}

    class Sess:
        async def send_tool_response(self, function_responses):
            state["sent"] = True
            state["scheduling"] = function_responses[0].scheduling
            state["ev_at_send"] = ev.is_set()

        async def _gen(self):
            for m in msgs:
                yield m
            stop.set()

        def receive(self):
            return self._gen()

    class Speaking:
        async def mark_idle(self):
            pass

        async def mark_active(self):
            pass

    async def run():
        global ev, stop
        ev = asyncio.Event()
        stop = asyncio.Event()
        await doorman.receive_loop_with_tools(Sess(), asyncio.Queue(), stop, Speaking(), None, ev)
        return ev.is_set()

    assert asyncio.run(run()) is True
    assert state["sent"] is True
    assert state["ev_at_send"] is False
    from google.genai import types

    assert state["scheduling"] == types.FunctionResponseScheduling.SILENT
