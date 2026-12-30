"""play() must play audio at its own speed. sounddevice is replaced: nothing is heard."""

import sys
import types
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

from shunyalabs.extras import play  # noqa: E402
from shunyalabs.tts import TTSResult  # noqa: E402
from tests.tts.test_audio_info import DATA  # noqa: E402
from tests.tts.test_audio_info import wav  # noqa: E402


@pytest.fixture
def speaker(monkeypatch):
    played = []
    fake = types.ModuleType("sounddevice")
    fake.play = lambda data, samplerate: played.append((data, samplerate))
    fake.wait = lambda: None
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    return played


def test_wav_result_plays_at_its_rate_without_the_header(speaker):
    play(TTSResult.from_raw_audio(wav(seconds=0.5), format="wav"))
    data, rate = speaker[0]
    assert (len(data), rate) == (12000, 24000)
    assert set(data.tolist()) == {1}


def test_raw_pcm_plays_at_24000(speaker):
    pcm = b"\x01\x00" * 2400
    play(pcm)
    play(iter([pcm[:1000], pcm[1000:]]))
    play(TTSResult.from_raw_audio(pcm, format="pcm"))
    assert [(len(d), r) for d, r in speaker] == [(2400, 24000)] * 3


def test_a_rate_you_pass_is_used(speaker):
    play(b"\x01\x00" * 100, sample_rate=8000)
    play(TTSResult.from_raw_audio(wav(), format="wav"), sample_rate=12000)
    assert [r for _, r in speaker] == [8000, 12000]


def test_stereo_wav(speaker):
    play(wav(channels=2, seconds=0.1))
    assert speaker[0][0].shape == (2400, 2)


@pytest.mark.parametrize("fmt", ["mulaw", "alaw"])
def test_telephone_audio(speaker, fmt):
    play(TTSResult.from_raw_audio((DATA / f"tone.{fmt}").read_bytes(), format=fmt))
    data, rate = speaker[0]
    assert (len(data), rate) == (800, 8000)
    # a 440 Hz tone at 1/8 of full scale, back as 16-bit samples
    tone = 4096 * np.sin(2 * np.pi * 440 * np.arange(800) / 8000)
    assert np.abs(data - tone).max() < 150


@pytest.mark.parametrize("fmt,name", [("mp3", "tone.mp3"), ("flac", "tone.flac"), ("ogg_opus", "tone.ogg")])
def test_compressed_audio_is_refused_not_played_as_noise(speaker, fmt, name):
    audio = (DATA / name).read_bytes()
    for given in (audio, TTSResult.from_raw_audio(audio, format=fmt)):
        with pytest.raises(ValueError, match=fmt):
            play(given)
    assert speaker == []


def test_missing_packages_name_the_right_install(monkeypatch):
    monkeypatch.setitem(sys.modules, "sounddevice", None)
    with pytest.raises(ImportError, match=r"shunyalabsai\[extras\]"):
        play(b"\0\0")


def test_no_message_names_the_old_package():
    src = Path(__file__).resolve().parents[2] / "src" / "shunyalabs"
    assert not [str(p) for p in src.rglob("*.py") if "shunyalabs[" in p.read_text(encoding="utf-8")]
