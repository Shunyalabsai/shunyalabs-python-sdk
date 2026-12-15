"""StreamingConfig.boost_phrases: per-stream domain terms, sent as the server's "A||B" field (SDK 1.1.2).

Unset must leave the config frame exactly as before, so a caller who never uses it sees no change."""
import logging

import pytest
from pydantic import ValidationError

from shunyalabs.asr._models import BOOST_MAX_TERMS, StreamingConfig, normalize_boost_phrases


def test_unset_leaves_the_config_frame_as_before():
    cfg = StreamingConfig(language="auto", codeswitch=True, endpoint_silence_ms=700, vad="silero")
    assert cfg.to_ws_payload() == {
        "language": "auto", "sample_rate": 16000, "dtype": "int16", "chunk_size_sec": 1.0,
        "silence_threshold_sec": 0.5, "endpoint_silence_ms": 700, "vad": "silero", "codeswitch": True}


@pytest.mark.parametrize("empty", [None, [], "", "   ", ["", "  "], "||"])
def test_empty_lists_send_nothing(empty):
    assert "boost_phrases" not in StreamingConfig(boost_phrases=empty).to_ws_payload()


def test_list_and_string_forms_give_the_same_field():
    a = StreamingConfig(boost_phrases=["NEET", "JEE", "Aakash Digital"]).to_ws_payload()["boost_phrases"]
    b = StreamingConfig(boost_phrases="NEET||JEE||Aakash Digital").to_ws_payload()["boost_phrases"]
    c = StreamingConfig(boost_phrases="NEET\nJEE\nAakash Digital").to_ws_payload()["boost_phrases"]
    assert a == b == c == "NEET||JEE||Aakash Digital"


def test_blanks_spaces_and_repeats_are_cleaned():
    assert normalize_boost_phrases([" NEET ", "neet", "", "Aakash   Digital", "JEE||jee"]) == "NEET||Aakash Digital||JEE"


def test_keeps_the_first_ten_and_warns(caplog):
    terms = [f"term{i}" for i in range(13)]
    with caplog.at_level(logging.WARNING, logger="shunyalabs.asr"):
        out = normalize_boost_phrases(terms)
    assert out.split("||") == terms[:BOOST_MAX_TERMS] and BOOST_MAX_TERMS == 10
    assert any("keeping the first 10" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("bad", [123, ["NEET", 5], {"a": 1}])
def test_wrong_types_are_refused(bad):
    with pytest.raises((TypeError, ValidationError)):
        StreamingConfig(boost_phrases=bad)


def test_unknown_fields_are_still_refused():
    with pytest.raises(ValidationError):
        StreamingConfig(boost_phrase="NEET")
