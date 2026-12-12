"""Shunyalabs STT and TTS services for Pipecat pipelines."""

# Set before the submodules are imported: they read it to tag their init frames.
__version__ = "1.1.13"
# Sent as "client" in each init frame (and as the TTS socket's User-Agent) so the
# services can log which plugin version a customer runs, and on which pipecat: some
# behaviour depends on the pipecat version (the short-sentence join needs 0.0.100+).
try:
    from importlib.metadata import version as _dist_version

    _PIPECAT_VERSION = _dist_version("pipecat-ai")
except Exception:  # noqa: BLE001 -- a tag must never stop the plugin importing
    _PIPECAT_VERSION = "unknown"
_CLIENT_ID = f"pipecat-shunyalabsai/{__version__} pipecat-ai/{_PIPECAT_VERSION}"

from .stt import ShunyalabsSTTService  # noqa: E402
from .tts import ShunyalabsTTSService  # noqa: E402

try:
    from .turns import ShunyaUserTurnStrategies  # noqa: E402
except ImportError:  # pipecat before user turn strategies (no `pipecat.turns`, e.g. 0.0.98)
    # The STT and TTS services work there; only this helper needs `pipecat.turns`.
    # Importing the package must not fail because of it (1.1.12 did, on 0.0.98).
    def ShunyaUserTurnStrategies(*_args, **_kwargs):  # type: ignore[no-redef]
        raise ImportError(
            "ShunyaUserTurnStrategies needs pipecat's user turn strategies "
            "(pipecat.turns), which this pipecat version does not have. "
            "Upgrade pipecat-ai, or leave user_turn_strategies unset."
        )

__all__ = [
    "ShunyalabsSTTService",
    "ShunyalabsTTSService",
    # Drop-in for pipecat's `ExternalUserTurnStrategies()`, whose hidden 0.5 s
    # turn-stop timeout costs 250-500 ms on every turn -- see turns.py.
    "ShunyaUserTurnStrategies",
]
