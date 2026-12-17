"""pipecat-shunyalabsai 1.1.14: vad=False turns the server's line ending off and the plugin commits.

The server no longer ends a line on silence, so the plugin commits at each VAD stop once the silence
has lasted as long as the server would have waited (endpoint_silence_ms, 700 ms by default, counting
the VAD's own stop_secs). New-build only: the published 1.1.13 has no such option.
"""

import inspect

import pytest

pytest.importorskip("pipecat", reason="pipecat-shunyalabsai plugin not installed")

from pipecat.audio.turn.base_turn_analyzer import EndOfTurnState  # noqa: E402

import pipecat_shunyalabs.stt as stt_mod  # noqa: E402
from pipecat_shunyalabs.stt import ShunyalabsSTTService  # noqa: E402
from tests.plugins.test_pipecat_stt_turn_commit import (  # noqa: E402
    FRAME,
    _audio,
    _FakeAuth,
    _FakeConn,
    _FakeStreaming,
    _FakeTurn,
    _run,
    _service,
    _turn,
    _vad_start,
)


class _CapturingStreaming(_FakeStreaming):
    configs = []

    async def stream(self, config):
        _CapturingStreaming.configs.append(config.to_ws_payload())
        return _FakeStreaming.conn


class TestVadOff:
    """vad=False: the server no longer ends lines on silence, so the plugin commits at the VAD stop,
    after the rest of the silence the server would have waited (700 ms by default)."""

    def test_false_turns_commit_on_and_waits_out_the_server_silence(self):
        svc = ShunyalabsSTTService(api_key="test-key", language="en", vad=False)
        assert svc._commit_on_vad_stop is True
        assert svc._commit_delay_s is None
        assert svc._line_silence_s == pytest.approx(0.7)

    @pytest.mark.parametrize("value", ["false", "off", "OFF", "0"])
    def test_the_strings_mean_off_too(self, value):
        assert ShunyalabsSTTService(api_key="test-key", language="en", vad=value)._commit_on_vad_stop

    @pytest.mark.parametrize("value", [None, True, "silero"])
    def test_anything_else_keeps_the_server_line_ending(self, value):
        svc = ShunyalabsSTTService(api_key="test-key", language="en", vad=value)
        assert svc._commit_on_vad_stop is False
        assert svc._commit_delay_s == stt_mod._COMMIT_DELAY_S

    def test_endpoint_silence_sets_the_wait(self):
        svc = ShunyalabsSTTService(api_key="test-key", language="en", vad=False, endpoint_silence_ms=1000)
        assert svc._line_silence_s == pytest.approx(1.0)

    def test_commit_on_turn_end_stays_the_bots_choice(self):
        svc = ShunyalabsSTTService(api_key="test-key", language="en", vad=False, commit_on_turn_end=True,
                                   turn_analyzer=_FakeTurn(EndOfTurnState.COMPLETE))
        assert svc._commit_on_vad_stop is False
        assert svc._turn_analyzer is not None

    @pytest.mark.skipif("ttfs_p99_latency" not in inspect.signature(stt_mod.STTService.__init__).parameters,
                        reason="pipecat without ttfs_p99_latency (before 1.0)")
    def test_keeps_the_default_paths_safety_net(self):
        svc = ShunyalabsSTTService(api_key="test-key", language="en", vad=False)
        assert getattr(svc, "_ttfs_p99_latency", None) == stt_mod._TTFS_P99_DEFAULT_S

    @pytest.mark.asyncio
    async def test_the_server_is_told_false(self, monkeypatch):
        _CapturingStreaming.configs = []
        _FakeStreaming.conn = _FakeConn()
        monkeypatch.setattr(stt_mod, "AsyncStreamingASR", _CapturingStreaming)
        svc = ShunyalabsSTTService(api_key="test-key", language="en", vad=False)
        svc._auth = _FakeAuth()
        await _run(svc, _turn())
        assert _CapturingStreaming.configs and _CapturingStreaming.configs[0].get("vad") is False

    @pytest.mark.asyncio
    async def test_unset_sends_no_vad_field(self, monkeypatch):
        _CapturingStreaming.configs = []
        _FakeStreaming.conn = _FakeConn()
        monkeypatch.setattr(stt_mod, "AsyncStreamingASR", _CapturingStreaming)
        svc = ShunyalabsSTTService(api_key="test-key", language="en")
        svc._auth = _FakeAuth()
        await _run(svc, _turn())
        assert _CapturingStreaming.configs and "vad" not in _CapturingStreaming.configs[0]

    @pytest.mark.asyncio
    async def test_commits_once_the_silence_has_lasted(self, monkeypatch):
        conn = _FakeConn(answer="book a ticket to Delhi")
        svc = _service(monkeypatch, conn, vad=False)
        out = await _run(svc, _turn(after_stop=0.9, silence_frames=0))
        commits = [i for i, s in enumerate(conn.sent) if s[0] == "commit"]
        assert len(commits) == 1
        assert sum(n for kind, n in conn.sent[:commits[0]] if kind == "audio") >= 3 * len(FRAME)
        want = True if stt_mod._HAS_FINALIZED else None
        assert [(f.text, getattr(f, "finalized", None)) for f in out] == [("book a ticket to Delhi", want)]

    @pytest.mark.asyncio
    async def test_no_commit_before_the_silence_has_lasted(self, monkeypatch):
        conn = _FakeConn()
        svc = _service(monkeypatch, conn, vad=False)
        # 0.2 s after a VAD stop that counted 0.2 s: 0.4 s of the 0.7 s, so nothing yet.
        await _run(svc, [*_turn(after_stop=0.2, silence_frames=0), _vad_start(), *_audio(2)])
        assert ("commit", None) not in conn.sent

    @pytest.mark.asyncio
    async def test_an_explicit_delay_wins(self, monkeypatch):
        conn = _FakeConn()
        svc = _service(monkeypatch, conn, vad=False, commit_delay_s=0.0)
        await _run(svc, _turn(after_stop=0.2, silence_frames=0))
        assert ("commit", None) in conn.sent


@pytest.mark.asyncio
async def test_events_show_the_vad_stop_the_commit_and_the_final(monkeypatch, caplog):
    import logging
    conn = _FakeConn(answer="book a ticket to Delhi")
    svc = _service(monkeypatch, conn, vad=False, log_timing=True)
    with caplog.at_level(logging.INFO, logger="pipecat_shunyalabs.stt"):
        await _run(svc, _turn(after_stop=0.9, silence_frames=0))
    ev = [r.getMessage() for r in caplog.records if r.getMessage().startswith("ShunyalabsSTTService event")]
    stop = [e for e in ev if "pipeline VADUserStoppedSpeaking" in e]
    commit = [e for e in ev if "commit sent reason=vad stop" in e]
    final = [e for e in ev if " server final " in e]
    assert stop and commit and len(final) == 1
    assert "chars=22" in final[0] and "after_vad_stop_ms=" in final[0]
    assert ev.index(stop[0]) < ev.index(commit[0]) < ev.index(final[0])
    assert not any("Delhi" in e for e in ev)          # lengths only, never the text
