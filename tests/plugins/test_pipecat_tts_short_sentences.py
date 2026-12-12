"""A one to three word sentence is spoken with the next sentence, not on its own.

Synthesised alone, "Sure!" or "యువర్ వెల్కమ్!" sometimes comes out as a laugh or
garbled sound, so the plugin joins it to the sentence after it. Skipped unless
pipecat 0.0.100 or later is installed:

    pip install -e . -e plugins/pipecat && pytest tests/plugins
"""

import asyncio

import pytest

pytest.importorskip("pipecat", reason="pipecat-shunyalabsai plugin not installed")

import pipecat_shunyalabs.tts as tts_mod  # noqa: E402
from pipecat_shunyalabs.tts import ShunyalabsTTSService  # noqa: E402

if tts_mod._Aggregation is None:
    pytest.skip("pipecat older than 0.0.100", allow_module_level=True)


def _svc(**kw):
    return ShunyalabsTTSService(api_key="test-key", voice="Meera", language="te", **kw)


def _speak(svc, *chunks):
    """What the service would synthesise: each released sentence, then the end-of-reply flush."""

    async def run():
        out = []
        for chunk in chunks:
            async for agg in svc._text_aggregator.aggregate(chunk):
                out.append(agg.text)
        rest = await svc._text_aggregator.flush()
        if rest is not None and rest.text.strip():
            out.append(rest.text)
        return out

    return asyncio.run(run())


def test_the_reply_that_laughed_is_spoken_as_one_piece():
    # A customer call, 17 Nov 2026: the laugh came on "యువర్ వెల్కమ్!" synthesised alone.
    said = _speak(_svc(), "యువర్ వెల్కమ్! హావ్ ఏ గ్రేట్ డే! Thank you for calling. Have a great day!")
    assert said == ["యువర్ వెల్కమ్! హావ్ ఏ గ్రేట్ డే!", "Thank you for calling.", "Have a great day!"]


def test_streamed_tokens_are_joined_the_same_way():
    tokens = ["Sure", "!", " Let", " me", " check", " that", " for", " you", ".", " One", " moment", "."]
    assert _speak(_svc(), *tokens) == ["Sure! Let me check that for you.", "One moment."]


def test_several_short_sentences_in_a_row_wait_for_a_long_one():
    said = _speak(_svc(), "Yes! Sure! Your plan renews on the first of December.")
    assert said == ["Yes! Sure! Your plan renews on the first of December."]


def test_a_short_last_sentence_is_still_spoken():
    said = _speak(_svc(), "Your booking for Friday morning is confirmed. Thank you!")
    assert said == ["Your booking for Friday morning is confirmed.", "Thank you!"]


def test_a_reply_that_is_only_a_short_sentence_is_still_spoken():
    assert _speak(_svc(), "అవును!") == ["అవును!"]


def test_normal_sentences_are_unchanged():
    text = "Your balance is two hundred rupees. Would you like to recharge now?"
    assert _speak(_svc(), text) == _speak(_svc(join_short_sentences=False), text)


def test_switched_off_speaks_short_sentences_alone():
    said = _speak(_svc(join_short_sentences=False), "Sure! Let me check that for you. ")
    assert said[0] == "Sure!"


def test_an_interruption_drops_a_held_sentence():
    svc = _svc()

    async def run():
        out = [a.text async for a in svc._text_aggregator.aggregate("Okay! The next")]
        await svc._text_aggregator.handle_interruption()
        out += [a.text async for a in svc._text_aggregator.aggregate("New answer here. ")]
        rest = await svc._text_aggregator.flush()
        return out + ([rest.text] if rest is not None and rest.text.strip() else [])

    said = asyncio.run(run())
    assert all("Okay" not in s for s in said)
    assert said == ["New answer here."]


def test_language_calls_reach_pipecats_aggregator():
    svc = _svc()
    inner = svc._text_aggregator._inner
    if not hasattr(inner, "set_language"):
        pytest.skip("pipecat before 1.x has no aggregator language")
    svc._text_aggregator.set_language("hi")
    assert svc._text_aggregator.language == inner.language


def test_token_aggregation_is_left_alone():
    try:
        from pipecat.services.tts_service import TextAggregationMode
    except ImportError:
        pytest.skip("pipecat without TextAggregationMode")
    svc = _svc(text_aggregation_mode=TextAggregationMode.TOKEN)
    assert not isinstance(svc._text_aggregator, tts_mod._JoinShortSentences)


def test_text_with_markup_is_never_joined():
    # EnableX, 3 Dec 2026: "<speak> Great!" was refused by the service, and joined to it the
    # sentence after it went unspoken too. A piece with markup is spoken on its own.
    said = _speak(_svc(), "<speak> Great! I see you were looking at Nexa Greens in Hinjewadi. ")
    assert said == ["<speak> Great!", "I see you were looking at Nexa Greens in Hinjewadi."]
    # " Got" with its leading space, as a model streams it. Without the space, pipecat before 1.0 does
    # not see "Okay.Got" as two sentences at all, so the test would check pipecat, not this plugin.
    tokens = [" Got", " it", ",", " a", " <emphasis", ' level="moderate">', "3 BHK", "</emphasis>", "."]
    said = _speak(_svc(), "Great!", " Got it, investment.", " Sure.", ' <emphasis level="moderate">Hi</emphasis> there.')
    assert said == ["Great! Got it, investment.", "Sure.", '<emphasis level="moderate">Hi</emphasis> there.']
    said = _speak(_svc(), "Okay.", *tokens)
    assert said == ["Okay.", 'Got it, a <emphasis level="moderate">3 BHK</emphasis>.']
