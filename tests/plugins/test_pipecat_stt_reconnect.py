"""pipecat-shunyalabsai 1.1.14: a failed send closes the old socket before the plugin reconnects.

Up to 1.1.13 a failed send opened a new socket and left the old one open, so the old session kept
running on the server and its receiver kept handing results to the service. New-build only.
"""

import logging

import pytest

pytest.importorskip("pipecat", reason="pipecat-shunyalabsai plugin not installed")

import pipecat_shunyalabs.stt as stt_mod  # noqa: E402
from pipecat_shunyalabs.stt import ShunyalabsSTTService  # noqa: E402
from tests.plugins.test_pipecat_stt_turn_commit import (  # noqa: E402
    FRAME,
    _audio,
    _FakeAuth,
    _FakeConn,
    _run,
)


class _BrokenConn(_FakeConn):
    """A socket whose sends fail, as one does after the network drops."""

    async def send_audio(self, b):
        raise ConnectionError("socket gone")


class _SeqStreaming:
    """Hands out the next connection on each connect; an Exception in the list fails that connect."""

    plan = []
    svc = None
    dispatch_at_reconnect = []

    def __init__(self, **kw):
        pass

    async def stream(self, config):
        if _SeqStreaming.svc is not None and _SeqStreaming.svc._dispatch_task is not None:
            _SeqStreaming.dispatch_at_reconnect.append(_SeqStreaming.svc._dispatch_task)
        nxt = _SeqStreaming.plan.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def _service(monkeypatch, plan):
    _SeqStreaming.plan = list(plan)
    _SeqStreaming.dispatch_at_reconnect = []
    monkeypatch.setattr(stt_mod, "AsyncStreamingASR", _SeqStreaming)
    svc = ShunyalabsSTTService(api_key="test-key", language="en", log_timing=True)
    svc._auth = _FakeAuth()
    _SeqStreaming.svc = svc
    return svc


def _events(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("ShunyalabsSTTService event")]


def _audio_bytes(conn):
    return sum(n for kind, n in conn.sent if kind == "audio")


@pytest.mark.asyncio
async def test_a_failed_send_closes_the_old_socket_and_sends_on_a_new_one(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="pipecat_shunyalabs.stt")
    old, new = _BrokenConn(answer=None), _FakeConn(answer=None)
    old.session_id, new.session_id = "old1", "new1"
    svc = _service(monkeypatch, [old, new])
    await _run(svc, _audio(10))
    assert old.is_closed
    # Nothing lost: every byte reached the new socket, the failed chunk included.
    assert _audio_bytes(new) == 10 * len(FRAME)
    ev = _events(caplog)
    assert any("send failed, reconnecting" in e for e in ev)
    assert any("old connection closed old_session=old1" in e for e in ev)
    # The pipeline totals wait for the end frame to leave the pipeline: the audio held up by the
    # reconnect is counted as reaching the STT, and no false "no audio" warning is logged.
    ended = [e for e in ev if " pipeline ended " in e]
    assert len(ended) == 1 and "audio_in_s=0.2" in ended[0] and "audio_at_stt_s=0.2" in ended[0], ended
    assert not any("no_audio_reached_the_STT" in e for e in ev)
    # The old connection's dispatcher was stopped, not left waiting on a queue nothing feeds.
    assert _SeqStreaming.dispatch_at_reconnect and _SeqStreaming.dispatch_at_reconnect[0].done()


@pytest.mark.asyncio
async def test_a_failed_reconnect_keeps_the_audio_for_the_next_one(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="pipecat_shunyalabs.stt")
    old, new = _BrokenConn(answer=None), _FakeConn(answer=None)
    svc = _service(monkeypatch, [old, ConnectionError("still down"), new])
    await _run(svc, _audio(10))
    assert old.is_closed
    assert _audio_bytes(new) == 10 * len(FRAME)
    ev = _events(caplog)
    assert any(" reconnect failed error=ConnectionError" in e for e in ev)


@pytest.mark.asyncio
async def test_a_good_socket_is_never_replaced(monkeypatch):
    conn = _FakeConn(answer=None)
    svc = _service(monkeypatch, [conn])
    await _run(svc, _audio(10))
    assert _SeqStreaming.plan == []
    assert _audio_bytes(conn) == 10 * len(FRAME)
