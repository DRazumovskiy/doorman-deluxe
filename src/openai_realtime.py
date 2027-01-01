"""OpenAI Realtime voice session with the surface of a Gemini Live session.

DOORMAN_VOICE_ENGINE=openai. The rest of the pipeline (mic loops, receive loop, tools,
talkback) talks to a session through three methods only: `send_realtime_input`,
`receive` and `send_tool_response`. This adapter implements them over the Realtime
WebSocket and yields messages shaped like Gemini's `LiveServerMessage`, so nothing
downstream knows which provider is speaking.

What the provider does not do for us over a WebSocket, and is handled here:
  - playback position: the server cannot know what the visitor has heard, so on
    barge-in the unheard tail of the reply is truncated from the conversation by clock;
  - replies after tools: a tool result does not start a reply by itself;
  - transcript order: the visitor's transcript is made by a separate model and often
    arrives after the reply to it, so the reply's text waits for it.
"""

import asyncio
import base64
import json
import logging
import random
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

log = logging.getLogger("openai_realtime")

URL = "wss://api.openai.com/v1/realtime?model=%s"
RATE = 24000  # the only pcm rate Realtime speaks; equal to Gemini's output rate
BYTES_PER_MS = RATE * 2 // 1000
TRANSCRIPT_WAIT_S = 3.0  # how long a reply's text waits for the visitor's transcript
CONNECT_TIMEOUT_S = 15

# The VAD starts a reply to everything it hears, including visitors chatting with each
# other, and the model cannot answer with nothing. This no-op tool (the pattern from
# OpenAI's Realtime prompting guide) is its way to stay silent; it is handled here and
# never reaches doorman_tools.
SILENCE_TOOL = {
    "type": "function",
    "name": "wait_for_user",
    "description": (
        "Call this when the latest audio does not need a spoken response: visitors talking to each "
        "other, laughter, noise, silence, or speech not addressed to you. It ends the turn without "
        "a spoken reply."
    ),
    "parameters": {"type": "object", "properties": {}, "required": []},
}
# Provider-specific habits; the persona and the rules live in prompts.json.
ENGINE_NOTES = """

# PREAMBLES
Never use preambles. In the commentary channel only call tools, silently: no spoken text there. Never say \
that you are listening, thinking, checking, trying to understand or about to do something ("Un momento, \
cerco di capire", "Un attimo, verifico", "Ascolto bene"). Speak only in the final channel, and only what \
the visitor needs to hear.

# SIDE CONVERSATION AND UNCLEAR AUDIO
- Several people may stand at the gate and talk among themselves. If the latest audio is a side \
conversation, laughter, noise or silence, call wait_for_user and say nothing.
- If it is addressed to you but unclear, ask once, briefly, to repeat. Do not guess, do not reason about it.
- Do not repeat a sentence you have already said in this visit: call wait_for_user instead.
- Unclear audio, noise or a few odd words are never a reason to change language: keep the language used \
so far, Italian at the start."""


def split_list(value):
    return [v.strip() for v in str(value or "").split(",") if v.strip()]


def tools_schema(declarations):
    """Gemini FunctionDeclarations -> Realtime `tools` (one source of tool texts)."""

    def conv(s):
        out = {"type": str(getattr(s.type, "value", s.type)).lower()}
        if s.description:
            out["description"] = s.description
        if out["type"] == "object":
            out["properties"] = {k: conv(v) for k, v in (s.properties or {}).items()}
            out["required"] = list(s.required or [])
        return out

    empty = {"type": "object", "properties": {}, "required": []}
    return [
        {
            "type": "function",
            "name": d.name,
            "description": d.description or "",
            "parameters": conv(d.parameters) if d.parameters else empty,
        }
        for d in declarations
    ]


def session_config(cfg, system_prompt, declarations):
    names = split_list(cfg.get("DOORMAN_OPENAI_VOICE")) or ["marin"]
    voice = random.choice(names)
    log.info("voice: %s", voice)
    return {
        "type": "realtime",
        "instructions": system_prompt + ENGINE_NOTES,
        "output_modalities": ["audio"],
        "reasoning": {"effort": "low"},
        "tools": tools_schema(declarations) + [SILENCE_TOOL],
        "tool_choice": "auto",
        "audio": {
            "input": {
                "format": {"type": "audio/pcm", "rate": RATE},
                "transcription": {"model": cfg.get("DOORMAN_OPENAI_TRANSCRIBE_MODEL") or "gpt-transcribe"},
                # Off on purpose: on the doorbell's recordings far_field ate words
                # ("C'e' un bug nel sistema" -> "Sistema") and made it answer noise.
                "noise_reduction": None,
                "turn_detection": {
                    "type": "semantic_vad",
                    "eagerness": cfg.get("DOORMAN_OPENAI_EAGERNESS") or "high",
                    "create_response": True,
                    "interrupt_response": True,
                },
            },
            "output": {"format": {"type": "audio/pcm", "rate": RATE}, "voice": voice},
        },
    }


class Upsampler:
    """Streaming s16 mono 16 kHz -> 24 kHz (libswresample keeps state between chunks)."""

    def __init__(self, rate_in=16000):
        import av

        self._rate_in = rate_in
        self._rs = av.AudioResampler(format="s16", layout="mono", rate=RATE)

    def __call__(self, pcm):
        import av
        import numpy as np

        frame = av.AudioFrame.from_ndarray(np.frombuffer(pcm, dtype=np.int16).reshape(1, -1), "s16", "mono")
        frame.sample_rate = self._rate_in
        return b"".join(f.to_ndarray().tobytes() for f in self._rs.resample(frame))


def _content(**kw):
    base = dict(
        input_transcription=None,
        interim_input_transcription=None,
        output_transcription=None,
        model_turn=None,
        interrupted=False,
        turn_complete=False,
    )
    base.update(kw)
    return SimpleNamespace(server_content=SimpleNamespace(**base), tool_call=None)


def _text(t):
    return SimpleNamespace(text=t)


class RealtimeSession:
    def __init__(self, ws):
        self._ws = ws
        self._up = Upsampler()
        self._active = False  # a response is being generated
        self._visitor_speaking = False
        self._want_reply = False  # create a response as soon as the current one is done
        self._spoke = False  # the doorbell has said something since the visitor's last words
        self._item = None  # audio item being played: [id, content_index, start, bytes]
        self._play_end = 0.0  # when everything received so far will have been played
        self._awaiting = set()  # visitor audio items without a transcript yet
        self._held = []  # [(monotonic, doorman text)] waiting for those transcripts
        self.usage = []  # raw usage of every response, for cost accounting

    async def _send(self, **ev):
        await self._ws.send(json.dumps(ev))

    # ---------------------------------------------------------------- towards the model
    async def send_realtime_input(self, audio=None, text=None):
        if audio is not None:
            pcm = self._up(audio.data)
            if pcm:
                await self._send(type="input_audio_buffer.append", audio=base64.b64encode(pcm).decode())
        if text is not None:
            # Facts about the visit, not the visitor's words: hence the system role.
            await self._send(
                type="conversation.item.create",
                item={"type": "message", "role": "system", "content": [{"type": "input_text", "text": text}]},
            )
            await self._reply()

    async def send_tool_response(self, function_responses):
        silent = False
        for fr in function_responses:
            result = (fr.response or {}).get("result", "")
            await self._send(
                type="conversation.item.create",
                item={
                    "type": "function_call_output",
                    "call_id": fr.id,
                    "output": result if isinstance(result, str) else json.dumps(result),
                },
            )
            sched = getattr(fr, "scheduling", None)
            silent = silent or str(getattr(sched, "value", sched)).upper() == "SILENT"
        # SILENT (end_call) = the goodbye has been said, do not say it twice. If the model
        # hung up without a word, let it speak: leaving in silence would be rude.
        if not (silent and self._spoke):
            await self._reply()

    async def _reply(self):
        """Ask for a reply. At most one response can be active; and while the visitor is
        speaking the VAD will create one anyway, with everything sent so far in context."""
        if self._active:
            self._want_reply = True
        elif not self._visitor_speaking:
            self._active = True
            await self._send(type="response.create")

    # ---------------------------------------------------------------- from the model
    async def receive(self):
        """Yield Gemini-shaped messages until the socket closes (then raise)."""
        while True:
            try:
                raw = await asyncio.wait_for(self._ws.recv(), timeout=0.5 if self._held else None)
            except asyncio.TimeoutError:
                raw = None
            if raw is not None:
                async for m in self._handle(json.loads(raw)):
                    yield m
            for m in self._release_held():
                yield m

    def _release_held(self, force=False):
        out = []
        now = time.monotonic()
        while self._held and (force or not self._awaiting or now - self._held[0][0] > TRANSCRIPT_WAIT_S):
            out.append(_content(output_transcription=_text(self._held.pop(0)[1])))
        return out

    async def _handle(self, ev):
        t = ev.get("type", "")
        if t == "response.output_audio.delta":
            data = base64.b64decode(ev["delta"])
            self._note_audio(ev.get("item_id"), ev.get("content_index", 0), len(data))
            self._spoke = True
            part = SimpleNamespace(inline_data=SimpleNamespace(data=data))
            yield _content(model_turn=SimpleNamespace(parts=[part]))
        elif t == "response.output_audio_transcript.done":
            if ev.get("transcript"):
                self._held.append((time.monotonic(), ev["transcript"]))
        elif t == "response.created":
            self._active = True
        elif t == "input_audio_buffer.speech_started":
            self._visitor_speaking = True
            self._spoke = False
            # keeps the idle watchdog quiet while the visitor is in mid-sentence
            yield _content(interim_input_transcription=_text("…"))
            if await self._truncate():
                yield _content(interrupted=True)
        elif t == "input_audio_buffer.speech_stopped":
            self._visitor_speaking = False
        elif t == "input_audio_buffer.committed":
            self._visitor_speaking = False
            self._awaiting.add(ev.get("item_id"))
        elif t == "conversation.item.input_audio_transcription.completed":
            self._awaiting.discard(ev.get("item_id"))
            text = (ev.get("transcript") or "").strip()
            if text:
                yield _content(input_transcription=_text(text))
        elif t == "conversation.item.input_audio_transcription.failed":
            self._awaiting.discard(ev.get("item_id"))
            log.warning("visitor transcription failed: %s", (ev.get("error") or {}).get("message"))
        elif t == "response.done":
            async for m in self._response_done(ev.get("response") or {}):
                yield m
        elif t == "error":
            err = ev.get("error") or {}
            if err.get("code") == "conversation_already_has_active_response":
                self._active = self._want_reply = True
            else:
                log.warning("realtime error: %s %s", err.get("code"), err.get("message"))

    async def _response_done(self, resp):
        self._active = False
        self.usage.append(resp.get("usage") or {})
        status = resp.get("status")
        if status not in ("completed", "cancelled"):
            log.warning("response %s: %s", status, json.dumps(resp.get("status_details"))[:300])
        # A call completed before the visitor interrupted still counts; a half-written does not.
        calls = [
            SimpleNamespace(name=i.get("name"), id=i.get("call_id"), args=_args(i.get("arguments")))
            for i in resp.get("output") or []
            if i.get("type") == "function_call" and i.get("status", "completed") == "completed"
        ]
        quiet = [c for c in calls if c.name == SILENCE_TOOL["name"]]
        for c in quiet:
            log.info("wait_for_user: staying silent")
            await self._send(
                type="conversation.item.create",
                item={"type": "function_call_output", "call_id": c.id, "output": "ok"},
            )
        calls = [c for c in calls if c not in quiet]
        if calls:
            # The consumer runs the tools and calls send_tool_response before we resume.
            yield SimpleNamespace(server_content=None, tool_call=SimpleNamespace(function_calls=calls))
        if self._want_reply and not self._active:
            self._want_reply = False
            await self._reply()
        if not self._active:  # otherwise the turn goes on with the reply to the tool result
            yield _content(turn_complete=True)

    # ---------------------------------------------------------------- playback clock
    def _note_audio(self, item_id, index, nbytes):
        now = time.monotonic()
        start = max(now, self._play_end)
        if self._item is None or self._item[0] != item_id:
            self._item = [item_id, index, start, 0]
        self._item[3] += nbytes
        self._play_end = start + nbytes / BYTES_PER_MS / 1000

    async def _truncate(self):
        """Drop the unheard tail of the reply from the conversation. True if there was one."""
        now = time.monotonic()
        if self._item is None or now >= self._play_end:
            return False
        item_id, index, start, nbytes = self._item
        heard = int(min(max(0.0, now - start) * 1000, nbytes // BYTES_PER_MS))
        self._item, self._play_end = None, 0.0
        await self._send(
            type="conversation.item.truncate", item_id=item_id, content_index=index, audio_end_ms=heard
        )
        return True


def _args(raw):
    try:
        v = json.loads(raw or "{}")
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


@asynccontextmanager
async def connect(cfg, system_prompt, declarations):
    """Open a configured session: `async with connect(...) as session`."""
    import websockets

    key = cfg.get("OPENAI_API_KEY")
    if not key:
        raise RuntimeError("no OPENAI_API_KEY")
    model = cfg.get("DOORMAN_OPENAI_MODEL") or "gpt-realtime-2.1"
    async with websockets.connect(
        URL % model,
        additional_headers={"Authorization": "Bearer " + key},
        max_size=None,
        max_queue=None,
        open_timeout=CONNECT_TIMEOUT_S,
        close_timeout=2,
    ) as ws:
        await ws.send(
            json.dumps({"type": "session.update", "session": session_config(cfg, system_prompt, declarations)})
        )
        async with asyncio.timeout(CONNECT_TIMEOUT_S):
            while True:
                ev = json.loads(await ws.recv())
                if ev.get("type") == "session.updated":
                    break
                if ev.get("type") == "error":
                    raise RuntimeError("realtime session rejected: %s" % (ev.get("error") or {}).get("message"))
        session = RealtimeSession(ws)
        try:
            yield session
        finally:
            for m in session._release_held(force=True):
                log.info("unsaved reply text: %s", m.server_content.output_transcription.text)
            tot = sum(u.get("total_tokens", 0) for u in session.usage)
            log.info("session usage: %d responses, %d tokens", len(session.usage), tot)
