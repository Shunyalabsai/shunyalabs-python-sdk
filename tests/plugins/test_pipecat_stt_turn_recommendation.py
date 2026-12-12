"""The STT service recommends the user turn strategies (pipecat 1.16+), as other STT services do.

A bot moving from another provider's pipecat service often sets no ``user_turn_strategies``, because that
service recommended its own. Recommending nothing left such a bot on pipecat's defaults, whose Smart Turn
fallback waits 3 s of silence when the model calls a finished sentence unfinished. These tests pin the
contract: what is recommended, that it is pipecat's default with only the fallback changed, that the bot's
own strategies still win, and that nothing here can break a call. Whether 1.5 s is the RIGHT fallback is a
measurement (see the module comment on ``_SMART_TURN_STOP_SECS``), not a unit test.

Skipped unless pipecat is installed:

    pip install -e . -e plugins/pipecat && pytest tests/plugins
"""

import logging
import sys

import pytest

pytest.importorskip("pipecat", reason="pipecat-shunyalabsai plugin not installed")

import pipecat_shunyalabs.stt as stt_mod  # noqa: E402
from pipecat_shunyalabs.stt import ShunyalabsSTTService  # noqa: E402

needs_recommendation = pytest.mark.skipif(
    not stt_mod._CAN_RECOMMEND_TURNS, reason="this pipecat has no turn strategy recommendation"
)


def _svc(**kw):
    return ShunyalabsSTTService(api_key="test-key", language="en", **kw)


@needs_recommendation
def test_default_recommends_smart_turn_with_a_short_fallback():
    from pipecat.turns.user_start import TranscriptionUserTurnStartStrategy, VADUserTurnStartStrategy
    from pipecat.turns.user_stop import TurnAnalyzerUserTurnStopStrategy

    frame = _svc().service_metadata_frame()
    s = frame.user_turn_strategies
    assert [type(x) for x in s.start] == [VADUserTurnStartStrategy, TranscriptionUserTurnStartStrategy]
    assert len(s.stop) == 1 and isinstance(s.stop[0], TurnAnalyzerUserTurnStopStrategy)
    assert s.stop[0]._turn_analyzer.params.stop_secs == 1.5
    assert frame.ttfs_p99_latency == 1.5   # the transcript wait is untouched


@needs_recommendation
def test_only_the_fallback_differs_from_pipecats_default():
    from pipecat.turns.user_turn_strategies import (
        default_user_turn_start_strategies,
        default_user_turn_stop_strategies,
    )

    ours = _svc().service_metadata_frame().user_turn_strategies
    theirs_stop = default_user_turn_stop_strategies()
    assert [type(x) for x in ours.start] == [type(x) for x in default_user_turn_start_strategies()]
    assert [type(x) for x in ours.stop] == [type(x) for x in theirs_stop]
    a, b = ours.stop[0]._turn_analyzer, theirs_stop[0]._turn_analyzer
    assert type(a) is type(b)
    pa, pb = a.params.model_dump(), b.params.model_dump()
    assert pb["stop_secs"] == 3 and pa.pop("stop_secs") == 1.5
    pb.pop("stop_secs")
    assert pa == pb


@needs_recommendation
def test_the_fallback_can_be_set_or_the_recommendation_turned_off():
    s = _svc(smart_turn_stop_secs=2.0).service_metadata_frame().user_turn_strategies
    assert s.stop[0]._turn_analyzer.params.stop_secs == 2.0
    frame = _svc(smart_turn_stop_secs=None).service_metadata_frame()
    assert frame.user_turn_strategies is None
    assert frame.ttfs_p99_latency == 1.5


@pytest.mark.parametrize("bad", [0, -1.0])
def test_a_fallback_of_zero_or_less_is_refused(bad):
    with pytest.raises(ValueError):
        _svc(smart_turn_stop_secs=bad)


@needs_recommendation
def test_emit_turn_frames_recommends_the_external_strategies_it_needs():
    from pipecat.turns.user_turn_strategies import ExternalUserTurnStrategies

    s = _svc(emit_turn_frames=True).service_metadata_frame().user_turn_strategies
    assert isinstance(s, ExternalUserTurnStrategies)
    s = _svc(emit_turn_frames=True, smart_turn_stop_secs=None).service_metadata_frame().user_turn_strategies
    assert isinstance(s, ExternalUserTurnStrategies)


@needs_recommendation
def test_a_missing_smart_turn_never_breaks_the_call(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "pipecat.audio.turn.smart_turn.local_smart_turn_v3", None)
    with caplog.at_level(logging.WARNING, logger=stt_mod.__name__):
        frame = _svc().service_metadata_frame()
    assert frame is not None and frame.user_turn_strategies is None
    assert "not recommending turn strategies" in caplog.text


async def _adopted_stop_secs(user_params):
    """Run the bot's user aggregator, hand it our metadata frame, return the active Smart Turn fallback."""
    from pipecat.processors.aggregators.llm_context import LLMContext
    from pipecat.processors.aggregators.llm_response_universal import LLMContextAggregatorPair
    from pipecat.tests.utils import run_test

    user = LLMContextAggregatorPair(LLMContext(), user_params=user_params).user()
    await run_test(user, frames_to_send=[_svc().service_metadata_frame()])
    stop = user._user_turn_controller.user_turn_strategies.stop
    return stop[0]._turn_analyzer.params.stop_secs


@needs_recommendation
@pytest.mark.asyncio
async def test_a_bot_that_sets_no_strategies_adopts_the_recommendation():
    from pipecat.processors.aggregators.llm_response_universal import LLMUserAggregatorParams

    assert await _adopted_stop_secs(LLMUserAggregatorParams()) == 1.5


@needs_recommendation
@pytest.mark.asyncio
async def test_a_bots_own_strategies_still_win():
    from pipecat.processors.aggregators.llm_response_universal import LLMUserAggregatorParams
    from pipecat.turns.user_turn_strategies import UserTurnStrategies

    assert await _adopted_stop_secs(LLMUserAggregatorParams(user_turn_strategies=UserTurnStrategies())) == 3
