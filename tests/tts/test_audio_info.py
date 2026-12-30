"""What a TTS result says about its audio must be what the audio is.

``sample_rate`` always said 16000 and ``duration_seconds`` always 0, whatever the
service sent: 24 kHz audio played at the rate the SDK named came out slow and deep.
"""

import asyncio
import base64
import io
import struct
import wave
from pathlib import Path

import pytest

from shunyalabs.tts import AsyncBatchTTS
from shunyalabs.tts import AsyncStreamingTTS
from shunyalabs.tts import SyncBatchTTS
from shunyalabs.tts import TTSChunk
from shunyalabs.tts import TTSConfig
from shunyalabs.tts import TTSResult
from shunyalabs.tts._audio_info import describe_audio
from shunyalabs.tts._audio_info import parse_wav

DATA = Path(__file__).parent / "data"


def wav(rate=24000, seconds=0.5, channels=1):
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x01\x00" * int(rate * seconds) * channels)
    return out.getvalue()


# As the live service answered on 30 Dec 2026: every format is 24 kHz, except mu-law and A-law,
# which are 8 kHz and come inside a WAV.
SERVICE = [
    ("wav", wav(), 24000, 0.5),
    ("pcm", b"\x01\x00" * 12000, 24000, 0.5),
    ("mp3", (DATA / "tone.mp3").read_bytes(), 24000, 0.5),
    ("flac", (DATA / "tone.flac").read_bytes(), 24000, 0.5),
    ("ogg_opus", (DATA / "tone.ogg").read_bytes(), 24000, 0.5),
    ("mulaw", (DATA / "tone.mulaw").read_bytes(), 8000, 0.1),
    ("alaw", (DATA / "tone.alaw").read_bytes(), 8000, 0.1),
]


class Transport:
    def __init__(self, audio):
        self.audio = audio

    def post_json_raw(self, path, json_data=None):
        return self.audio


class AsyncTransport(Transport):
    async def post_json_raw(self, path, json_data=None):
        return self.audio


@pytest.mark.parametrize("fmt,audio,rate,seconds", SERVICE, ids=[s[0] for s in SERVICE])
def test_result_names_the_audios_own_rate_and_length(fmt, audio, rate, seconds):
    config = TTSConfig(language="en", voice="Varun", response_format=fmt)
    results = [
        SyncBatchTTS(None, Transport(audio)).synthesize("Hi", config=config),
        asyncio.run(AsyncBatchTTS(None, AsyncTransport(audio)).synthesize("Hi", config=config)),
    ]
    for result in results:
        assert result.sample_rate == rate
        assert result.duration_seconds == pytest.approx(seconds, abs=0.08)  # mp3 pads to whole frames
        assert result.audio_data == audio  # untouched
        assert result.format == fmt


def test_a_new_rate_from_the_service_needs_no_new_sdk():
    assert TTSResult.from_raw_audio(wav(48000), format="wav").sample_rate == 48000
    assert TTSResult.from_raw_audio(wav(16000), format="wav").sample_rate == 16000


def test_a_rate_given_by_the_caller_is_kept():
    assert TTSResult.from_raw_audio(b"\0\0" * 10, format="pcm", sample_rate=8000).sample_rate == 8000


def test_json_answer():
    b64 = base64.b64encode(wav()).decode()
    base = {"request_id": "r", "audio_data": b64, "format": "wav"}
    assert TTSResult.from_api_response({**base, "sample_rate": 22050}).sample_rate == 22050
    assert TTSResult.from_api_response(base).sample_rate == 24000


@pytest.mark.parametrize("size", [0, 0xFFFFFFFF], ids=["zero", "unknown"])
def test_wav_written_as_a_stream(size):
    audio = bytearray(wav())
    struct.pack_into("<I", audio, 40, size)
    assert describe_audio(bytes(audio), "wav").duration_seconds == pytest.approx(0.5)


def test_wav_with_other_chunks_first():
    plain = wav()
    extra = plain[:12] + b"LIST" + struct.pack("<I", 3) + b"abc\0" + plain[12:]
    assert parse_wav(extra).data == parse_wav(plain).data
    assert describe_audio(extra, "wav") == describe_audio(plain, "wav")


def test_mp3_with_a_tag_first():
    mp3 = (DATA / "tone.mp3").read_bytes()
    tagged = b"ID3\x04\x00\x00\x00\x00\x01\x00" + b"\0" * 128 + mp3
    assert describe_audio(tagged, "mp3") == describe_audio(mp3, "mp3")


@pytest.mark.parametrize("fmt", ["wav", "pcm", "mp3", "flac", "ogg_opus", "mulaw", "alaw"])
def test_cut_or_broken_audio_never_raises(fmt):
    whole = {f: a for f, a, _, _ in SERVICE}[fmt]
    for audio in [whole[:n] for n in range(0, 200)] + [b"\xff" * 64, b"<html>502</html>"]:
        info = describe_audio(audio, fmt)
        assert info.sample_rate > 0
        assert info.duration_seconds >= 0


def test_stream_to_file_names_the_rate_the_server_said(tmp_path):
    class Stream(AsyncStreamingTTS):
        async def stream(self, text, *, config=None, detailed=False):
            for _ in range(4):
                pcm = b"\x01\x00" * 1000
                yield (TTSChunk(sample_rate=8000), pcm) if detailed else pcm

    out = tmp_path / "a" / "out.pcm"
    done = asyncio.run(Stream(None, "wss://x").stream_to_file("Hi", str(out)))
    assert out.stat().st_size == 8000
    assert (done.sample_rate, done.total_duration_seconds, done.total_chunks) == (8000, 0.5, 4)
