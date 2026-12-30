"""Reads the sample rate and length out of synthesised audio.

The gateway returns the audio alone, with no field or header naming its sample rate, and the rate
depends on the format: telephone formats (mu-law, A-law) are 8 kHz, the others 24 kHz. Every
container format names its own rate, so it is read from the audio itself. Raw PCM has nothing to
read, and is always :data:`PCM_SAMPLE_RATE`.
"""

from __future__ import annotations

import struct
from typing import NamedTuple
from typing import Optional

#: Raw PCM from the gateway, batch and streaming: 24 kHz, mono, 16-bit little-endian.
PCM_SAMPLE_RATE = 24000
#: mu-law and A-law, should they ever arrive without their WAV header.
TELEPHONY_SAMPLE_RATE = 8000

WAVE_PCM, WAVE_ALAW, WAVE_MULAW, WAVE_EXTENSIBLE = 0x0001, 0x0006, 0x0007, 0xFFFE

_MP3_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}
_MP3_KBPS_V1 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
_MP3_KBPS_V2 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)


class AudioInfo(NamedTuple):
    """What a piece of audio says about itself."""

    sample_rate: int
    duration_seconds: float


class Wav(NamedTuple):
    """A WAV file taken apart: its format, and where its samples are."""

    encoding: int
    channels: int
    sample_rate: int
    bits: int
    data: bytes


def parse_wav(audio: bytes) -> Optional[Wav]:
    """The WAV's format and samples, or ``None`` when *audio* is not a readable WAV."""
    if audio[:4] != b"RIFF" or audio[8:12] != b"WAVE":
        return None
    fmt = None
    pos = 12
    while pos + 8 <= len(audio):
        name, size = audio[pos : pos + 4], struct.unpack_from("<I", audio, pos + 4)[0]
        body = pos + 8
        if name == b"fmt " and body + 16 <= len(audio):
            encoding, channels, rate, _, _, bits = struct.unpack_from("<HHIIHH", audio, body)
            if encoding == WAVE_EXTENSIBLE and size >= 26 and body + 26 <= len(audio):
                encoding = struct.unpack_from("<H", audio, body + 24)[0]
            fmt = (encoding, channels, rate, bits)
        elif name == b"data":
            if fmt is None or not fmt[1] or not fmt[2] or not fmt[3]:
                return None
            # A WAV written as a stream carries 0 or 0xFFFFFFFF here: then the samples run to the end.
            end = body + size if 0 < size <= len(audio) - body else len(audio)
            return Wav(*fmt, data=audio[body:end])
        pos = body + size + (size & 1)
    return None


def _flac(audio: bytes) -> Optional[AudioInfo]:
    if audio[:4] != b"fLaC" or len(audio) < 26:
        return None
    packed = int.from_bytes(audio[18:26], "big")  # 20 bits rate, 3 channels, 5 bits per sample, 36 samples
    rate, samples = packed >> 44, packed & 0xFFFFFFFFF
    return AudioInfo(rate, samples / rate) if rate else None


def _opus(audio: bytes) -> Optional[AudioInfo]:
    head = audio.find(b"OpusHead", 0, 512)
    if audio[:4] != b"OggS" or head < 0 or len(audio) < head + 16:
        return None
    pre_skip, rate = struct.unpack_from("<HI", audio, head + 10)
    last = audio.rfind(b"OggS")
    seconds = 0.0
    if last + 14 <= len(audio):
        # Opus counts time in 48 kHz samples, whatever rate went in.
        seconds = max(struct.unpack_from("<q", audio, last + 6)[0] - pre_skip, 0) / 48000
    return AudioInfo(rate or 48000, seconds)


def mp3_frame(audio: bytes, pos: int) -> Optional[tuple[int, int, int]]:
    """(sample rate, samples, length in bytes) of the MPEG layer III frame at *pos*."""
    if pos + 4 > len(audio) or audio[pos] != 0xFF or audio[pos + 1] & 0xE0 != 0xE0:
        return None
    version, layer = (audio[pos + 1] >> 3) & 3, (audio[pos + 1] >> 1) & 3
    bitrate, rate, padding = audio[pos + 2] >> 4, (audio[pos + 2] >> 2) & 3, (audio[pos + 2] >> 1) & 1
    if version == 1 or layer != 1 or bitrate in (0, 15) or rate == 3:
        return None
    hz = _MP3_RATES[version][rate]
    samples = 1152 if version == 3 else 576
    kbps = (_MP3_KBPS_V1 if version == 3 else _MP3_KBPS_V2)[bitrate]
    return hz, samples, samples // 8 * kbps * 1000 // hz + padding


def _mp3(audio: bytes) -> Optional[AudioInfo]:
    pos = 0
    if audio[:3] == b"ID3" and len(audio) >= 10:  # a tag first: its length is 4 x 7 bits
        pos = 10 + (audio[6] << 21 | audio[7] << 14 | audio[8] << 7 | audio[9])
    first = mp3_frame(audio, pos)
    if first is None:
        return None
    samples = 0
    frame: Optional[tuple[int, int, int]] = first
    if any(tag in audio[pos : pos + first[2]] for tag in (b"Xing", b"Info")):
        pos += first[2]  # the encoder's own index, not sound
        frame = mp3_frame(audio, pos)
    while frame is not None:
        samples += frame[1]
        pos += frame[2]
        frame = mp3_frame(audio, pos)
    return AudioInfo(first[0], samples / first[0])


def describe_audio(audio: bytes, format: str) -> AudioInfo:
    """The sample rate and length of *audio*, read from the audio itself.

    Never raises: audio that cannot be read gets its format's usual rate and a length of 0.
    """
    try:
        wav = parse_wav(audio)
        if wav is not None:
            frame = wav.channels * wav.bits / 8
            return AudioInfo(wav.sample_rate, len(wav.data) / frame / wav.sample_rate)
        info = _flac(audio) or _opus(audio) or (_mp3(audio) if format == "mp3" else None)
        if info is not None:
            return info
    except (struct.error, IndexError, ValueError, ZeroDivisionError):
        pass
    if format in ("mulaw", "alaw"):
        return AudioInfo(TELEPHONY_SAMPLE_RATE, len(audio) / TELEPHONY_SAMPLE_RATE)
    if format == "pcm":
        return AudioInfo(PCM_SAMPLE_RATE, len(audio) / (PCM_SAMPLE_RATE * 2))
    return AudioInfo(PCM_SAMPLE_RATE, 0.0)
