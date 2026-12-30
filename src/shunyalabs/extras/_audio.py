"""Audio playback and saving helpers.

Requires the 'extras' optional dependency: pip install shunyalabsai[extras]
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Iterator, Optional, Union

from shunyalabs.tts._audio_info import (
    PCM_SAMPLE_RATE,
    TELEPHONY_SAMPLE_RATE,
    WAVE_ALAW,
    WAVE_MULAW,
    WAVE_PCM,
    mp3_frame,
    parse_wav,
)

if TYPE_CHECKING:
    from shunyalabs.tts._models import TTSResult


def play(
    audio: Union["TTSResult", Iterator[bytes], bytes],
    *,
    sample_rate: Optional[int] = None,
    channels: int = 1,
    dtype: str = "int16",
) -> None:
    """Play audio using sounddevice.

    Plays ``wav``, ``pcm``, ``mulaw`` and ``alaw`` audio, and the raw PCM of
    ``client.tts.stream()``.  Compressed audio (``mp3``, ``ogg_opus``,
    ``flac``) has to be decoded first, which this helper does not do.

    Args:
        audio: TTSResult, bytes, or Iterator[bytes] to play.
        sample_rate: Audio sample rate in Hz.  By default the audio's own
            rate, and 24000 for raw PCM, which is what the service sends.
        channels: Number of audio channels (raw PCM only).
        dtype: Audio data type, numpy dtype string (raw PCM only).

    Raises:
        ValueError: If the audio is in a compressed format.

    Examples:
        >>> from shunyalabs.extras import play
        >>> result = client.tts.synthesize("Hello", config=config)
        >>> play(result)
    """
    try:
        import numpy as np
        import sounddevice as sd
    except ImportError:
        raise ImportError(
            "sounddevice and numpy are required for audio playback. "
            "Install with: pip install 'shunyalabsai[extras]'"
        )

    audio_bytes = _resolve_audio(audio)
    if not audio_bytes:
        return

    fmt = getattr(audio, "format", None)
    wav = parse_wav(audio_bytes)
    if wav is not None:
        rate, channels = wav.sample_rate, wav.channels
        if wav.encoding == WAVE_PCM and wav.bits == 16:
            audio_array = np.frombuffer(wav.data[: len(wav.data) // 2 * 2], dtype="<i2")
        elif wav.encoding in (WAVE_MULAW, WAVE_ALAW) and wav.bits == 8:
            audio_array = _decode_g711(np, wav.data, wav.encoding)
        else:
            raise ValueError(f"play() cannot play this WAV (encoding {wav.encoding}, {wav.bits}-bit)")
    elif fmt in ("mulaw", "alaw"):
        rate = TELEPHONY_SAMPLE_RATE
        audio_array = _decode_g711(np, audio_bytes, WAVE_MULAW if fmt == "mulaw" else WAVE_ALAW)
    else:
        packed = fmt if fmt in ("mp3", "ogg_opus", "flac") else _compressed(audio_bytes)
        if packed:
            raise ValueError(
                f"play() cannot decode {packed} audio. Ask for response_format \"wav\" or \"pcm\" to play it, "
                "or save it to a file and open that."
            )
        rate = getattr(audio, "sample_rate", None) or PCM_SAMPLE_RATE
        audio_array = np.frombuffer(audio_bytes, dtype=dtype)

    if channels > 1:
        audio_array = audio_array[: len(audio_array) // channels * channels].reshape(-1, channels)
    sd.play(audio_array, samplerate=sample_rate or rate)
    sd.wait()


def _compressed(audio_bytes: bytes) -> Optional[str]:
    """The compressed format *audio_bytes* starts with, by its marker; ``None`` for raw PCM."""
    if audio_bytes[:4] == b"OggS":
        return "ogg_opus"
    if audio_bytes[:4] == b"fLaC":
        return "flac"
    first = mp3_frame(audio_bytes, 0)  # two frames in a row: a loud PCM sample can look like one
    if audio_bytes[:3] == b"ID3" or (first and mp3_frame(audio_bytes, first[2])):
        return "mp3"
    return None


def _decode_g711(np, data: bytes, encoding: int):
    """mu-law or A-law bytes as 16-bit samples (ITU-T G.711)."""
    code = np.frombuffer(data, dtype=np.uint8).astype(np.int32)
    if encoding == WAVE_MULAW:
        code = ~code & 0xFF
        value = ((((code & 0x0F) << 3) + 0x84) << ((code >> 4) & 7)) - 0x84
        negative = (code & 0x80) != 0
    else:
        code = code ^ 0x55
        exponent = (code >> 4) & 7
        value = ((code & 0x0F) << 4) + 8
        value = np.where(exponent == 0, value, (value + 0x100) << np.maximum(exponent - 1, 0))
        negative = (code & 0x80) == 0
    return np.where(negative, -value, value).astype(np.int16)


def save(
    audio: Union["TTSResult", Iterator[bytes], bytes],
    path: str,
) -> None:
    """Save audio data to a file.

    Args:
        audio: TTSResult, bytes, or Iterator[bytes] to save.
        path: Output file path.

    Examples:
        >>> from shunyalabs.extras import save
        >>> save(client.tts.stream("Hello"), "output.pcm")
    """
    audio_bytes = _resolve_audio(audio)
    resolved = Path(path).resolve()
    if not resolved.parent.is_dir():
        raise ValueError(f"Parent directory does not exist: {resolved.parent}")
    with open(resolved, "wb") as f:
        f.write(audio_bytes)


def stream_to_file(
    chunks: Iterator[bytes],
    path: str,
) -> None:
    """Stream audio chunks directly to a file.

    Args:
        chunks: Iterator of audio byte chunks.
        path: Output file path.
    """
    resolved = Path(path).resolve()
    if not resolved.parent.is_dir():
        raise ValueError(f"Parent directory does not exist: {resolved.parent}")
    with open(resolved, "wb") as f:
        for chunk in chunks:
            f.write(chunk)


def _resolve_audio(audio: Union["TTSResult", Iterator[bytes], bytes]) -> bytes:
    """Resolve audio from various input types to bytes."""
    if isinstance(audio, bytes):
        return audio

    # Check if it's a TTSResult (has audio_data attribute)
    if hasattr(audio, "audio_data"):
        return audio.audio_data

    # Must be an iterator
    chunks = []
    for chunk in audio:
        chunks.append(chunk)
    return b"".join(chunks)


__all__ = ["play", "save", "stream_to_file"]
