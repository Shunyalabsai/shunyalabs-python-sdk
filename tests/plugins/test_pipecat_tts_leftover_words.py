"""Words of a stopped reply that arrive after the interruption are not spoken with the next reply.

The caller speaks again just as the reply "ठीक है, आपका" starts. Its first words reach the voice step
after the interruption has cleared it, and the next reply was spoken as "ठीक है, आपकायह प्लान आज से
चालू है". Run on a real pipecat pipeline, no network.

    pip install -e . -e plugins/pipecat && pytest tests/plugins
"""

import asyncio

import pytest

pytest.importorskip("pipecat", reason="pipecat-shunyalabsai plugin not installed")

from pipecat.frames.frames import (  # noqa: E402
    EndFrame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
)
from pipecat.pipeline.pipeline import Pipeline  # noqa: E402
from pipecat.pipeline.runner import PipelineRunner  # noqa: E402
from pipecat.pipeline.task import PipelineParams, PipelineTask  # noqa: E402
from pipecat.processors.frame_processor import FrameProcessor  # noqa: E402
from pipecat.services.tts_service import TTSService  # noqa: E402

from pipecat_shunyalabs.tts import ShunyalabsTTSService  # noqa: E402

OLD = "ठीक है, आपका"
NEW = "यह प्लान आज से चालू है, धन्यवाद जी। मैं इसकी जानकारी अभी भेजती हूँ।"
START, END, STOP = "start", "end", "interrupt"


def _said(*steps, **kw):
    """Everything spoken, as one text: older pipecat speaks both sentences in one piece, newer in two."""
    said = []

    class Voice(ShunyalabsTTSService):
        async def start(self, frame):
            await TTSService.start(self, frame)

        async def discard_current_turn(self):
            pass

        async def _close_transport(self):
            pass

        async def run_tts(self, text, *args, **kwargs):
            said.append(text.strip())
            yield TTSAudioRawFrame(b"\0" * 320, 16000, 1)

    class Source(FrameProcessor):
        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            await self.push_frame(frame, direction)

    async def run():
        source = Source()
        task = PipelineTask(
            Pipeline([source, Voice(api_key="test-key", voice="Meera", language="hi", **kw)]),
            params=PipelineParams(),
        )

        async def feed():
            await asyncio.sleep(0.3)
            for step in steps:
                if step == START:
                    await source.push_frame(LLMFullResponseStartFrame())
                elif step == END:
                    await source.push_frame(LLMFullResponseEndFrame())
                elif step == STOP:
                    await source.push_frame(InterruptionFrame())
                    await asyncio.sleep(0.1)
                elif isinstance(step, str):
                    await source.push_frame(LLMTextFrame(step))
                else:
                    await source.push_frame(step)
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.3)
            await task.queue_frame(EndFrame())

        await asyncio.gather(PipelineRunner(handle_sigint=False).run(task), feed())

    asyncio.run(run())
    return " ".join(" ".join(said).split())


@pytest.mark.parametrize("join", [True, False])
def test_words_after_the_interruption_are_dropped_when_the_next_reply_starts(join):
    assert _said(START, STOP, OLD, START, NEW, END, join_short_sentences=join) == NEW


def test_words_before_the_interruption_are_dropped_as_before():
    assert _said(START, OLD, STOP, START, NEW, END) == NEW


def test_a_held_short_sentence_after_the_interruption_is_dropped_too():
    assert _said(START, STOP, "ठीक है। आपका", START, NEW, END) == NEW


def test_without_an_interruption_nothing_is_dropped():
    said = _said(START, "आपका plan चालू है। और ", START, "यह कल तक चलेगा।", END)
    assert said == "आपका plan चालू है। और यह कल तक चलेगा।"


def test_a_bot_that_never_marks_the_start_of_a_reply_still_speaks():
    assert _said(STOP, NEW, END) == NEW


def test_the_next_replies_after_one_interruption_are_spoken_whole():
    assert _said(STOP, START, NEW, END, START, NEW, END) == f"{NEW} {NEW}"


def test_a_fixed_line_after_an_interruption_is_spoken():
    assert _said(START, OLD, STOP, TTSSpeakFrame("धन्यवाद, आपका दिन शुभ हो!")) == "धन्यवाद, आपका दिन शुभ हो!"
