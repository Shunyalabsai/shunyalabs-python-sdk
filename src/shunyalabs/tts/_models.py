"""Pydantic models for the Shunyalabs TTS module.

Mirrors the TTS Gateway API schemas (TTSRequestSchema, TTSResponseSchema,
TTSChunkSchema, TTSCompletionSchema) with SDK-friendly naming and
convenience methods.
"""

from __future__ import annotations

import base64
from enum import Enum
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator

from ._audio_info import PCM_SAMPLE_RATE, describe_audio


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class OutputFormat(str, Enum):
    """Supported audio output formats.

    Values correspond to the ``response_format`` field accepted by the TTS
    gateway's ``TTSRequestSchema``.
    """

    PCM = "pcm"
    WAV = "wav"
    MP3 = "mp3"
    OGG_OPUS = "ogg_opus"
    FLAC = "flac"
    MULAW = "mulaw"
    ALAW = "alaw"


# ---------------------------------------------------------------------------
# Request configuration
# ---------------------------------------------------------------------------

class TTSConfig(BaseModel):
    """Configuration for a TTS synthesis request.

    Required: ``model``, ``language``, and either ``voice`` or ``reference_wav``.
    Authentication is handled via the ``Authorization: Bearer`` header.

    Attributes:
        model: Model name. Must be ``"zero-indic"``.
        language: ISO 639-1/639-2 language code (2--3 chars), or ``hinglish``. Required.
        voice: Speaker voice name (e.g. ``"Varun"``, ``"Nisha"``). Required
            unless ``reference_wav`` is provided.
        response_format: Output audio format (default ``"wav"``).
        speed: Speaking speed multiplier (0.25--4.0).
        trim_silence: Strip leading/trailing silence from audio.
        word_timestamps: Return word-level timing data (batch mode only).
        background_audio: Preset name or base64-encoded background audio.
        background_volume: Background volume relative to speech (0.0--1.0).
        reference_wav: Base64-encoded reference audio for voice cloning.
        reference_text: Transcript of the reference audio. Requires
            ``reference_wav``.
    """

    model: str = Field(
        default="zero-indic",
        description="Model name (default 'zero-indic').",
    )
    language: str = Field(
        ...,
        min_length=2,
        # 3 rejected "hinglish", which the gateway serves (code-mixed Hindi-English),
        # so neither the batch path nor the LiveKit plugin could request it at all.
        max_length=16,
        description="ISO 639-1/639-2 language code (e.g. 'en', 'hi', 'ta'), or 'hinglish'.",
    )
    voice: Optional[str] = Field(
        default=None,
        description="Speaker voice name (e.g. 'Varun', 'Nisha', 'Rajesh'). "
                    "Required unless reference_wav is provided.",
    )
    response_format: Optional[OutputFormat] = Field(
        OutputFormat.WAV,
        description="Output audio format.",
    )
    speed: Optional[float] = Field(
        1.0,
        ge=0.25,
        le=4.0,
        description="Speaking speed multiplier.",
    )
    trim_silence: Optional[bool] = Field(
        False,
        description="Trim leading/trailing silence.",
    )
    word_timestamps: Optional[bool] = Field(
        False,
        description="Include word-level timing data in the response.",
    )
    background_audio: Optional[str] = Field(
        None,
        description="Preset name or base64-encoded background audio.",
    )
    background_volume: Optional[float] = Field(
        0.1,
        ge=0.0,
        le=1.0,
        description="Background audio volume relative to speech.",
    )
    reference_wav: Optional[str] = Field(
        None,
        description="Base64-encoded reference audio for voice cloning.",
    )
    reference_text: Optional[str] = Field(
        "",
        description="Transcript of the reference audio. Requires reference_wav.",
    )

    @model_validator(mode="after")
    def _validate_voice_or_reference(self):
        if not self.voice and not self.reference_wav:
            raise ValueError(
                "Either 'voice' or 'reference_wav' must be provided."
            )
        if self.reference_text and not self.reference_wav:
            raise ValueError(
                "'reference_text' requires 'reference_wav' to be provided."
            )
        return self

    def to_request_payload(
        self,
        text: str,
        request_type: Literal["batch", "streaming"] = "batch",
    ) -> dict:
        """Build a dict matching the gateway ``TTSRequestSchema``.

        Uses OpenAI-compatible field names (``input``, ``model``,
        ``voice``, ``response_format``).  Authentication is handled
        via the ``Authorization`` header, not in the payload.

        Args:
            text: The text to synthesise.
            request_type: ``"batch"`` or ``"streaming"``.

        Returns:
            A dict ready to be serialised as the JSON body for
            ``POST /v1/audio/speech`` or sent over the ``/v1/realtime`` WebSocket.
        """
        payload: dict = {
            "input": text,
            "request_type": request_type,
        }

        # Merge every non-None config value.
        # Access model_fields on the class (instance access is deprecated in Pydantic V2.11+).
        for field_name, field_info in type(self).model_fields.items():
            value = getattr(self, field_name)
            if value is not None:
                # Serialize enums to their string value.
                if isinstance(value, Enum):
                    value = value.value
                payload[field_name] = value

        return payload


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------

class TTSResult(BaseModel):
    """Result of a batch TTS synthesis (``POST /tts``).

    The ``audio_data`` field contains **decoded** audio bytes (the gateway
    returns base64-encoded data which is decoded automatically).

    Attributes:
        request_id: Unique request identifier.
        audio_data: Raw audio bytes (decoded from base64).
        sample_rate: Sample rate of ``audio_data`` in Hz: 24000, or 8000 for
            ``mulaw`` and ``alaw``.
        duration_seconds: Total audio duration in seconds.
        format: Audio format string (e.g. ``"pcm"``).
    """

    request_id: str
    audio_data: bytes
    sample_rate: int = PCM_SAMPLE_RATE
    duration_seconds: float
    format: str = "pcm"
    word_timestamps: Optional[list] = Field(default=None)

    model_config = {"arbitrary_types_allowed": True}

    # ------------------------------------------------------------------
    # Convenience helpers
    # ------------------------------------------------------------------

    def save(self, path: str) -> None:
        """Write the audio bytes to a file.

        Args:
            path: Filesystem path to write to.  Parent directories are
                created automatically.
        """
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(self.audio_data)

    @classmethod
    def from_raw_audio(
        cls,
        audio_bytes: bytes,
        *,
        format: str = "mp3",
        sample_rate: Optional[int] = None,
    ) -> "TTSResult":
        """Construct a ``TTSResult`` from raw binary audio data.

        Used with the OpenAI-compatible ``/v1/audio/speech`` endpoint
        which returns raw audio bytes directly.

        Args:
            audio_bytes: Raw audio bytes from the gateway response.
            format: Audio format string (e.g. ``"mp3"``, ``"pcm"``).
            sample_rate: Audio sample rate in Hz. Read from the audio when
                not given.

        Returns:
            A populated ``TTSResult`` instance.
        """
        info = describe_audio(audio_bytes, format)
        return cls(
            request_id="",
            audio_data=audio_bytes,
            sample_rate=sample_rate or info.sample_rate,
            duration_seconds=round(info.duration_seconds, 3),
            format=format,
        )

    @classmethod
    def from_api_response(cls, data: dict) -> "TTSResult":
        """Construct a ``TTSResult`` from the raw gateway JSON response.

        The gateway's ``audio_data`` field is base64-encoded; this factory
        decodes it into raw ``bytes``.

        Args:
            data: Parsed JSON dict from the ``POST /tts`` response.

        Returns:
            A populated ``TTSResult`` instance.
        """
        audio_b64: str = data.get("audio_data", "")
        audio_bytes = base64.b64decode(audio_b64) if audio_b64 else b""
        fmt = data.get("format", "pcm")

        return cls(
            request_id=data["request_id"],
            audio_data=audio_bytes,
            sample_rate=data.get("sample_rate") or describe_audio(audio_bytes, fmt).sample_rate,
            duration_seconds=data.get("duration_seconds", 0.0),
            format=fmt,
            word_timestamps=data.get("word_timestamps"),
        )


# ---------------------------------------------------------------------------
# Streaming models
# ---------------------------------------------------------------------------

class TTSChunk(BaseModel):
    """Metadata for a single streaming audio chunk.

    Sent by the gateway as a JSON frame **before** the corresponding
    binary audio frame on the ``/v1/realtime`` WebSocket.

    Attributes:
        type: Always ``"chunk"``.
        request_id: Unique request identifier.
        chunk_index: Zero-based index of this chunk.
        is_final: Whether this is the last audio chunk.
        format: Audio format string (present on gateway responses).
        sample_rate: Audio sample rate in Hz (present on gateway responses).
    """

    type: Literal["chunk"] = "chunk"
    # Optional: the /v1/realtime streaming protocol does not carry a per-chunk request_id or
    # chunk_index, so these default to None rather than being required.
    request_id: Optional[str] = None
    chunk_index: Optional[int] = None
    is_final: bool = False
    format: Optional[str] = None
    sample_rate: Optional[int] = None


class TTSCompletion(BaseModel):
    """Completion message received at the end of a streaming session.

    Attributes:
        type: Always ``"completion"``.
        request_id: Unique request identifier.
        status: ``"complete"`` or ``"error"``.
        total_chunks: Total number of audio chunks delivered.
        total_duration_seconds: Total audio duration in seconds.
        error_message: Error detail when ``status`` is ``"error"``.
        format: Audio format string.
        sample_rate: Audio sample rate in Hz.
    """

    type: Literal["completion"] = "completion"
    # Defaulted: the /v1/realtime `done` event does not carry a request_id/status/counts, so a
    # completion built from it fills what it knows (counts, duration, rate) and leaves the rest.
    request_id: Optional[str] = None
    status: str = "complete"
    total_chunks: int = 0
    total_duration_seconds: float = 0.0
    error_message: Optional[str] = None
    format: Optional[str] = None
    sample_rate: Optional[int] = None


__all__ = [
    "OutputFormat",
    "TTSConfig",
    "TTSResult",
    "TTSChunk",
    "TTSCompletion",
]
