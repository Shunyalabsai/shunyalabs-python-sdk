"""pipecat-shunyalabsai 1.1.14: log_timing also logs the rest of the pipeline, end to end.

The STT service adds one observer to its pipeline. A fake bot behind the service answers each
transcription the way a real one does (LLM request, LLM text, TTS audio, bot speaking, a metrics
frame), and the log must show each step with its time, and never the words. New-build only.
"""

import asyncio
from types import SimpleNamespace
import logging

import pytest

pytest.importorskip("pipecat", reason="pipecat-shunyalabsai plugin not installed")

from pipecat.frames.frames import (  # noqa: E402
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    MetricsFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
)
from pipecat.metrics.metrics import TTFBMetricsData  # noqa: E402
from pipecat.pipeline.pipeline import Pipeline  # noqa: E402
from pipecat.pipeline.task import PipelineParams  # noqa: E402
from pipecat.processors.aggregators.llm_context import LLMContext  # noqa: E402
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor  # noqa: E402
from pipecat.tests.utils import SleepFrame, run_test  # noqa: E402
from shunyalabs.asr._models import StreamingMessageType as MT  # noqa: E402

from tests.plugins.test_pipecat_stt_turn_commit import (  # noqa: E402
    _FakeConn,
    _service,
    _turn,
)

SAID = "I want to go to Delhi"
REPLY = "SECRETREPLY ticket booked"


class _UtteranceEndConn(_FakeConn):
    """Answers a commit with the final, then utterance_end three times (the server repeats it in silence)."""

    async def commit(self):
        await super().commit()
        loop = asyncio.get_running_loop()
        for i in range(3):
            loop.call_later(0.05 * (i + 1), lambda: loop.create_task(
                self.handlers[MT.UTTERANCE_END](type("M", (), {"segment_id": 0})())))


class _FakeBot(FrameProcessor):
    """Stands in for the aggregator, LLM, TTS and output transport behind the STT."""

    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame) and direction == FrameDirection.DOWNSTREAM:
            ctx = LLMContext(messages=[{"role": "system", "content": "be brief"},
                                       {"role": "user", "content": frame.text}])
            await self.push_frame(LLMContextFrame(context=ctx))
            await asyncio.sleep(0.05)
            await self.push_frame(MetricsFrame(data=[TTFBMetricsData(processor="FakeLLM#0", value=0.25)]))
            await self.push_frame(LLMFullResponseStartFrame())
            await self.push_frame(LLMTextFrame(REPLY))
            await self.push_frame(LLMFullResponseEndFrame())
            await self.push_frame(TTSStartedFrame())
            await asyncio.sleep(0.05)
            for _ in range(2):
                await self.push_frame(TTSAudioRawFrame(audio=b"\x00\x00" * 1600, sample_rate=16000, num_channels=1))
            await self.push_frame(TTSStoppedFrame())
            await self.push_frame(BotStartedSpeakingFrame())
            await asyncio.sleep(0.05)
            await self.push_frame(BotStoppedSpeakingFrame())


async def _run(svc, frames):
    await run_test(Pipeline([svc, _FakeBot()]), frames_to_send=[SleepFrame(sleep=0.2), *frames],
                   pipeline_params=PipelineParams(audio_in_sample_rate=16000))


def _events(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("ShunyalabsSTTService event")]


def _one(lines, needle):
    hits = [ln for ln in lines if needle in ln]
    assert hits, f"no line with {needle!r} in:\n" + "\n".join(lines)
    return hits[0]


@pytest.mark.asyncio
async def test_the_whole_turn_is_logged_with_times_and_no_words(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="pipecat_shunyalabs.stt")
    conn = _UtteranceEndConn(answer=SAID)
    svc = _service(monkeypatch, conn, vad=False, log_timing=True)
    await _run(svc, _turn(after_stop=1.5))
    ev = _events(caplog)

    assert " pipeline started" in _one(ev, " pipeline started")
    first_in = _one(ev, " pipeline first audio in ")
    assert "sample_rate=16000" in first_in and "channels=1" in first_in
    assert "ShunyalabsSTTService" in _one(ev, " pipeline first audio reached the STT ")
    _one(ev, " pipeline transcription handed on to=_FakeBot")
    assert "messages=2" in _one(ev, " pipeline LLM request ")
    _one(ev, " pipeline LLM first text ")
    assert f"chars={len(REPLY)}" in _one(ev, " pipeline LLM response ended ")
    _one(ev, " pipeline TTS first audio ")
    assert "audio_s=0.2" in _one(ev, " pipeline TTS stopped ")
    turn = _one(ev, " pipeline turn n=1 ")
    for key in ("measured_from=speech_end", "stt_final_ms=", "llm_request_ms=", "llm_first_text_ms=",
                "tts_first_audio_ms=", "bot_speaking_ms="):
        assert key in turn, turn
    assert "value_ms=250.0" in _one(ev, " pipeline metrics TTFB processor=FakeLLM#0")
    ended = _one(ev, " pipeline ended ")
    assert "llm_requests=1" in ended and "turns=1" in ended and "audio_in_s=" in ended

    # The repeated utterance_end: one line for the one that closed the line, the rest counted.
    assert sum(" server utterance_end" in e for e in ev) == 1
    assert "idle_utterance_ends=2" in _one(ev, " disconnected ")

    # Numbers only: neither what the caller said nor what the bot answered is in any log line.
    for r in caplog.records:
        msg = r.getMessage()
        assert "Delhi" not in msg and "SECRETREPLY" not in msg, msg


@pytest.mark.asyncio
async def test_log_timing_off_by_default_adds_no_observer(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="pipecat_shunyalabs.stt")
    conn = _FakeConn(answer=SAID)
    svc = _service(monkeypatch, conn, vad=False)
    await _run(svc, _turn(after_stop=1.5))
    assert svc._pipeline_log is None
    assert not _events(caplog)


class _StillTalkingConn(_FakeConn):
    """The caller keeps talking quietly after the VAD stop: two partials, then the final."""

    async def commit(self):
        self.sent.append(("commit", None))
        for words in ("I want", "I want to go"):
            await self.handlers[MT.PARTIAL](SimpleNamespace(text=words, language="en"))
            await asyncio.sleep(0.05)
        self.final(self._answer)


@pytest.mark.asyncio
async def test_partials_after_the_vad_stop_are_counted(monkeypatch, caplog):
    # A long wait from the VAD stop to the final is the caller still speaking when partials came in
    # between; the final line and the turn line say how many, so the wait is not read as STT delay.
    caplog.set_level(logging.INFO, logger="pipecat_shunyalabs.stt")
    conn = _StillTalkingConn(answer=SAID)
    svc = _service(monkeypatch, conn, vad=False, log_timing=True)
    await _run(svc, _turn(after_stop=1.5))
    ev = _events(caplog)
    final = _one(ev, " server final ")
    assert "partials_after_vad_stop=2" in final and "after_last_partial_ms=" in final, final
    assert "stt_partials_after_speech_end=2" in _one(ev, " pipeline turn n=1 ")
    for r in caplog.records:
        assert "Delhi" not in r.getMessage() and "want" not in r.getMessage(), r.getMessage()


@pytest.mark.asyncio
async def test_no_partials_after_the_stop_adds_no_field(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="pipecat_shunyalabs.stt")
    conn = _UtteranceEndConn(answer=SAID)
    svc = _service(monkeypatch, conn, vad=False, log_timing=True)
    await _run(svc, _turn(after_stop=1.5))
    ev = _events(caplog)
    assert "partials_after_vad_stop" not in _one(ev, " server final ")
    assert "stt_partials_after_speech_end" not in _one(ev, " pipeline turn n=1 ")
