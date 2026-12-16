"""livekit-plugins-shunyalabsai 1.1.8: STT(boost_phrases=...) reaches the init frame; unset changes nothing."""
import asyncio

import pytest

pytest.importorskip("livekit.agents", reason="livekit-plugins-shunyalabsai not installed")
pytest.importorskip("websockets")

from livekit.plugins import shunyalabs  # noqa: E402

from tests.plugins.test_livekit_init_and_dispatch import AsrGateway, _stt, _transcribe  # noqa: E402


def _init(**kw):
    async def main():
        async with AsrGateway(partials=1) as gw:
            await _transcribe(_stt(gw, **kw))
            return gw.inits[0]
    return asyncio.run(main())


def test_boost_list_reaches_the_init_frame():
    init = _init(codeswitch=True, boost_phrases=["Rohit Sharma", "BCCI", "IPL"])
    assert init["boost_phrases"] == "Rohit Sharma||BCCI||IPL"


def test_unset_sends_no_boost_field():
    init = _init(codeswitch=True)
    assert "boost_phrases" not in init


def test_more_than_ten_keeps_ten():
    init = _init(boost_phrases=[f"t{i}" for i in range(12)])
    assert init["boost_phrases"].split("||") == [f"t{i}" for i in range(10)]


def test_wrong_type_fails_when_the_stt_is_built():
    with pytest.raises(TypeError):
        shunyalabs.STT(api_key="test-key", boost_phrases=[3])


def test_vad_false_reaches_the_init_frame():
    init = _init(codeswitch=True, vad=False)
    assert init["vad"] is False


def test_unset_sends_no_vad_field():
    assert "vad" not in _init(codeswitch=True)
