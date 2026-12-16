"""pipecat-shunyalabsai 1.1.14: the recommended Smart Turn analyzer gets the pipeline's sample rate.

The user aggregator applies a service's recommended turn strategies after the StartFrame has passed it.
pipecat 1.8+ then sets the analyzer's rate itself; pipecat up to 1.7 set it only from the StartFrame, so the
recommended analyzer stayed at 0 Hz and raised "float division by zero" on every silent frame after
speech: the silence fallback never counted. Measured from a laptop on pipecat 1.7 (16 Dec): 2462 pipeline
errors in 10 sessions and the LLM asked 5.9 s after the end of speech at p90, against 0 errors and 1.7 s
with the rate set. New-build only.
"""

import pytest

pytest.importorskip("pipecat", reason="pipecat-shunyalabsai plugin not installed")

import pipecat_shunyalabs.stt as stt_mod  # noqa: E402
from pipecat_shunyalabs.stt import ShunyalabsSTTService  # noqa: E402
from tests.plugins.test_pipecat_stt_turn_commit import _FakeConn, _run, _service, _turn  # noqa: E402

needs_recommendation = pytest.mark.skipif(not stt_mod._CAN_RECOMMEND_TURNS,
                                          reason="this pipecat has no turn recommendation")


def _smart_turn_available():
    try:
        import pipecat.audio.turn.smart_turn.local_smart_turn_v3  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


needs_smart_turn = pytest.mark.skipif(not _smart_turn_available(), reason="Smart Turn not installed")


@needs_recommendation
@needs_smart_turn
def test_the_analyzer_built_after_start_gets_the_rate():
    svc = ShunyalabsSTTService(api_key="test-key", language="en")
    svc._pipeline_in_rate = 16000                 # as start() records it from the StartFrame
    strategies = svc._recommended_turn_strategies()
    assert strategies is not None
    assert svc._recommended_analyzer.sample_rate == 16000


@needs_recommendation
@needs_smart_turn
def test_the_analyzer_built_before_start_gets_the_rate_at_start():
    svc = ShunyalabsSTTService(api_key="test-key", language="en")
    svc._recommended_turn_strategies()
    assert svc._recommended_analyzer.sample_rate == 0
    svc._pipeline_in_rate = 8000
    svc._rate_recommended_analyzer()
    assert svc._recommended_analyzer.sample_rate == 8000


@needs_recommendation
@needs_smart_turn
@pytest.mark.asyncio
async def test_a_pipeline_start_rates_the_recommended_analyzer(monkeypatch):
    svc = _service(monkeypatch, _FakeConn(answer=None))
    await _run(svc, _turn())
    if svc._recommended_analyzer is not None:     # the recommendation was broadcast in this pipeline
        assert svc._recommended_analyzer.sample_rate == 16000
    assert svc._pipeline_in_rate == 16000


def test_no_recommendation_no_analyzer():
    svc = ShunyalabsSTTService(api_key="test-key", language="en", smart_turn_stop_secs=None)
    assert svc._recommended_turn_strategies() is None
    assert svc._recommended_analyzer is None
    svc._pipeline_in_rate = 16000
    svc._rate_recommended_analyzer()              # nothing to rate: no error
