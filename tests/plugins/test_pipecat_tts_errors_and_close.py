"""A sentence the service rejects ends only that utterance, and the socket closes when the call ends.

run_tts used to raise SynthesisError on an `error` event. pipecat speaks a sentence from inside
its loop over the LLM token that completed it, so the raise dropped the rest of that token and
the next sentence lost its first letters. Runs the real run_tts in virtual time, as
test_pipecat_tts_lookahead does. Skipped unless pipecat is installed.
"""

import asyncio
import types

import pytest

pytest.importorskip("pipecat", reason="pipecat-shunyalabsai plugin not installed")

from pipecat.frames.frames import ErrorFrame, TTSStoppedFrame  # noqa: E402

import pipecat_shunyalabs.tts as tts_mod  # noqa: E402
from pipecat_shunyalabs.tts import ShunyalabsTTSService  # noqa: E402
from shunyalabs._core._exceptions import SynthesisError, TransportError  # noqa: E402

CHUNK = 9600          # 200 ms of 24 kHz int16 mono


class _VLoop(asyncio.SelectorEventLoop):
    def __init__(self):
        super().__init__()
        self._vt = 100.0

    def time(self):
        return self._vt

    def _run_once(self):
        if not self._ready and self._scheduled:
            self._vt = max(self._vt, self._scheduled[0]._when)
        super()._run_once()


class _Server:
    """Answers each flush per plan. A message already sent stays sent: `cancel` only stops what
    has not been sent yet, then acknowledges, as the real service does."""

    def __init__(self, loop, plans, ack_cancel=True):
        self.loop, self.plans, self.ack_cancel = loop, list(plans), ack_cancel
        self.q = asyncio.Queue()
        self.sent, self.handles = [], []
        self._closed = False
        self.is_connected = True

    def _at(self, t, msg):
        self.handles.append(self.loop.call_at(self.loop.time() + t, self.q.put_nowait, msg))

    async def send_message(self, msg):
        self.sent.append(msg)
        if isinstance(msg, dict) and msg.get("type") == "flush":
            plan = self.plans.pop(0)
            if plan == "reject":                    # the SSML is rejected: error, and no done
                self._at(0.05, {"type": "error", "code": "invalid_ssml", "error": "Malformed XML"})
            elif plan == "fail_then_done":          # a synthesis failure: error, then the done
                self._at(0.05, {"type": "error", "error": "synthesis failed for a segment"})
                self._at(0.0501, {"type": "done", "audio_ms": 0})
            else:
                for i in range(plan):
                    self._at(0.25 + i * 1e-6, b"\x00" * CHUNK)
                self._at(0.251, {"type": "done"})
        elif isinstance(msg, dict) and msg.get("type") == "cancel":
            for h in self.handles:
                h.cancel()
            if self.ack_cancel:
                self._at(0.05, {"type": "cancelled"})

    async def receive_message(self):
        return await self.q.get()

    async def close(self):
        self._closed = True
        self.is_connected = False


def _run(plans, body, **server_kw):
    loop = _VLoop()
    saved = tts_mod.time
    tts_mod.time = types.SimpleNamespace(monotonic=loop.time)
    try:
        svc = ShunyalabsTTSService(api_key="test-key")
        svc._sample_rate = 24000
        server = _Server(loop, plans, **server_kw)
        svc._transport, svc._session_ready = server, True
        return loop.run_until_complete(body(svc, server, loop))
    finally:
        tts_mod.time = saved
        loop.close()


async def _speak(svc, text="x"):
    frames = []
    async for f in svc.run_tts(text, "ctx"):
        frames.append(f)
    audio = sum(len(f.audio) for f in frames if hasattr(f, "audio"))
    return frames, audio


def test_a_rejected_sentence_does_not_raise_and_the_next_one_is_spoken_whole():
    async def body(svc, server, loop):
        frames, audio = await _speak(svc, "<speak>Hi there.")
        assert audio == 0
        assert any(isinstance(f, ErrorFrame) and not f.fatal for f in frames)
        assert isinstance(frames[-1], TTSStoppedFrame)
        assert {"type": "cancel"} in server.sent, "the socket is put back in step"
        _, audio = await _speak(svc, "Is this a good time?")
        assert audio == 10 * CHUNK
        assert svc._transport is server and svc._session_ready, "same session, no reconnect"
        assert not svc._transport_lock.locked()

    _run(["reject", 10], body)


def test_a_done_after_an_error_does_not_end_the_next_sentence():
    # The done of the failed sentence is already on its way when the error is read. Read as the
    # end of the next sentence, it would cut that sentence off with no audio at all.
    async def body(svc, server, loop):
        frames, _ = await _speak(svc, "one")
        assert any(isinstance(f, ErrorFrame) for f in frames)
        _, audio = await _speak(svc, "two")
        assert audio == 10 * CHUNK

    _run(["fail_then_done", 10], body)


def test_no_cancel_acknowledgement_drops_the_socket_instead_of_waiting():
    async def body(svc, server, loop):
        t0 = loop.time()
        frames, _ = await _speak(svc, "one")
        assert loop.time() - t0 < 2.0, "bounded wait"
        assert any(isinstance(f, ErrorFrame) for f in frames)
        assert server._closed and svc._transport is None, "dropped; the next sentence reconnects"

    _run(["reject"], body, ack_cancel=False)


def test_a_socket_that_fails_mid_sentence_does_not_raise():
    async def body(svc, server, loop):
        async def broken():
            raise TransportError("Receive message failed: connection closed")
        server.receive_message = broken
        frames, _ = await _speak(svc, "one")
        assert any(isinstance(f, ErrorFrame) for f in frames)
        assert isinstance(frames[-1], TTSStoppedFrame)
        assert svc._transport is None

    _run([10], body)


def test_the_end_of_the_call_closes_the_socket_and_no_new_one_opens():
    async def body(svc, server, loop):
        await _speak(svc, "one")
        await svc._end_session()
        assert server._closed and "end" in server.sent
        with pytest.raises(SynthesisError):
            await svc._ensure_transport()
        frames, audio = await _speak(svc, "late text")       # spoken after the end: nothing, no raise
        assert audio == 0 and not any(isinstance(f, ErrorFrame) for f in frames)

    _run([10], body)

