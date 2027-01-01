"""OpenAI Realtime adapter: Gemini-shaped messages over a scripted WebSocket."""

import asyncio
import base64
import json
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import doorman  # noqa: E402
import doorman_tools  # noqa: E402
import openai_realtime as oa  # noqa: E402


class WS:
    """recv() replays events (a callable is run, then skipped); then the socket closes."""

    def __init__(self, *events):
        self.events, self.sent = list(events), []

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def recv(self):
        while self.events:
            e = self.events.pop(0)
            if callable(e):
                e()
                continue
            return json.dumps(e)
        raise ConnectionError("closed")

    def types(self):
        return [e["type"] for e in self.sent]


def audio(ms, item="i1"):
    pcm = b"\1\0" * (oa.RATE * ms // 1000)
    return {"type": "response.output_audio.delta", "item_id": item, "delta": base64.b64encode(pcm).decode()}


def done(*calls, status="completed"):
    out = [
        {"type": "function_call", "name": n, "call_id": "c_" + n, "arguments": "{}", "status": s} for n, s in calls
    ]
    return {"type": "response.done", "response": {"status": status, "output": out}}


CREATED = {"type": "response.created"}
STARTED = {"type": "input_audio_buffer.speech_started"}
STOPPED = {"type": "input_audio_buffer.speech_stopped"}


def run(ws, on_tool=None):
    """Drive the session like receive_loop_with_tools; return a compact event log."""
    s, log = oa.RealtimeSession(ws), []

    async def go():
        try:
            async for m in s.receive():
                if m.tool_call:
                    log.append("tool:" + ",".join(c.name for c in m.tool_call.function_calls))
                    await s.send_tool_response(
                        function_responses=[
                            SimpleNamespace(
                                name=c.name,
                                id=c.id,
                                response={"result": "{}"},
                                scheduling="SILENT" if c.name == "end_call" else None,
                            )
                            for c in m.tool_call.function_calls
                        ]
                    )
                    continue
                c = m.server_content
                for k in ("interrupted", "turn_complete"):
                    if getattr(c, k):
                        log.append(k)
                if c.input_transcription:
                    log.append("V:" + c.input_transcription.text)
                if c.output_transcription:
                    log.append("D:" + c.output_transcription.text)
        except ConnectionError:
            pass

    asyncio.run(go())
    return s, log


def test_tools_schema_matches_declarations():
    decls = doorman_tools.tool_declarations()
    tools = {t["name"]: t for t in oa.tools_schema(decls)}
    assert set(tools) == {d.name for d in decls}
    p = tools["notify_owner"]["parameters"]
    assert p["type"] == "object" and p["required"] == ["message"]
    assert p["properties"]["message"]["type"] == "string"
    json.dumps(list(tools.values()))


def test_voice_list_and_default():
    def voice(v):
        return oa.session_config({"DOORMAN_OPENAI_VOICE": v}, "p", [])["audio"]["output"]["voice"]

    assert {voice("cedar, ash") for _ in range(200)} == {"cedar", "ash"}
    assert voice("") == "marin"


def test_resample_16k_to_24k_keeps_duration():
    up = oa.Upsampler()
    n = sum(len(up(b"\0\0" * 1600)) for _ in range(20))
    assert abs(n - 2 * oa.RATE * 2) < 200  # 2 s


def test_plain_turn():
    ws = WS(CREATED, audio(10), done())
    assert run(ws)[1] == ["turn_complete"] and ws.sent == []


def test_tool_result_asks_for_a_reply_and_turn_goes_on():
    ws = WS(CREATED, audio(10), done(("notify_owner", "completed")), CREATED, audio(10), done())
    _, log = run(ws)
    assert log == ["tool:notify_owner", "turn_complete"]
    assert ws.types() == ["conversation.item.create", "response.create"]
    assert ws.sent[0]["item"]["call_id"] == "c_notify_owner"


def test_end_call_after_goodbye_does_not_speak_again():
    ws = WS(CREATED, audio(10), done(("end_call", "completed")))
    assert run(ws)[1] == ["tool:end_call", "turn_complete"]
    assert ws.types() == ["conversation.item.create"]


def test_end_call_without_a_word_lets_it_say_goodbye():
    ws = WS(CREATED, audio(10), STARTED, STOPPED, CREATED, done(("end_call", "completed")), CREATED, audio(10), done())
    _, log = run(ws)
    assert log[-2:] == ["tool:end_call", "turn_complete"]
    assert ws.types()[-1] == "response.create"


def test_wait_for_user_is_handled_inside():
    ws = WS(CREATED, done(("wait_for_user", "completed")))
    assert run(ws)[1] == ["turn_complete"]  # no tool for the consumer, no reply
    assert ws.types() == ["conversation.item.create"]
    assert ws.sent[0]["item"]["call_id"] == "c_wait_for_user"


def test_interrupted_half_written_call_is_not_executed():
    ws = WS(CREATED, done(("open_gate", "incomplete"), status="cancelled"))
    assert run(ws)[1] == ["turn_complete"]


def test_barge_in_truncates_unheard_audio():
    ws = WS(CREATED, audio(5000), STARTED, done(status="cancelled"))
    _, log = run(ws)
    assert log == ["interrupted", "turn_complete"]
    t = ws.sent[0]
    assert t["type"] == "conversation.item.truncate" and t["item_id"] == "i1" and t["audio_end_ms"] < 500


def test_speech_after_playback_is_not_an_interruption():
    import time

    ws = WS(CREATED, audio(20), done(), lambda: time.sleep(0.05), STARTED)
    assert run(ws)[1] == ["turn_complete"] and ws.sent == []


def test_visitor_line_goes_before_the_reply_to_it():
    ws = WS(
        {"type": "input_audio_buffer.committed", "item_id": "v1"},
        CREATED,
        {"type": "response.output_audio_transcript.done", "transcript": "Buonasera"},
        done(),
        {"type": "conversation.item.input_audio_transcription.completed", "item_id": "v1", "transcript": "Ciao"},
    )
    assert run(ws)[1] == ["turn_complete", "V:Ciao", "D:Buonasera"]


def test_reply_request_waits_for_the_active_response():
    err = {"type": "error", "error": {"code": "conversation_already_has_active_response"}}
    ws = WS(CREATED, done(("house_status", "completed")), err, done(), CREATED, done())
    assert run(ws)[1] == ["tool:house_status", "turn_complete"]
    assert ws.types().count("response.create") == 2


def test_hangup_through_the_real_receive_loop():
    """end_call over the adapter ends the visit exactly as with Gemini."""
    ws = WS(CREATED, audio(10), done(("end_call", "completed")))

    async def go():
        end, q = asyncio.Event(), asyncio.Queue()
        speaking = SimpleNamespace(mark_active=_noop, mark_idle=_noop)
        await asyncio.wait_for(
            doorman.receive_loop_with_tools(
                oa.RealtimeSession(ws), q, asyncio.Event(), speaking, end_call_ev=end
            ),
            5,
        )
        return end.is_set(), q.qsize()

    assert asyncio.run(go()) == (True, 1)
    assert ws.types() == ["conversation.item.create"]


async def _noop():
    pass
