"""
voice_handler.py — Transcribe Telegram OGG/Opus voice messages using OpenAI Whisper.

Requirements:
    pip install openai-whisper
    ffmpeg must be installed and in PATH  (winget install ffmpeg  or  https://ffmpeg.org)

Public API:
    WHISPER_AVAILABLE : bool   — checked once at import time
    transcribe_voice(file_path: Path) -> str
"""

import logging
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

# ── Availability check (fast, no model load) ──────────────────────────────────
WHISPER_AVAILABLE: bool = False


def _find_ffmpeg() -> str | None:
    """Return the ffmpeg executable path, searching PATH and common Windows install dirs."""
    import shutil
    found = shutil.which("ffmpeg")
    if found:
        return found
    # Winget installs to a user-specific path — check it explicitly
    import os
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        import glob as _glob
        pattern = os.path.join(
            local_app,
            "Microsoft", "WinGet", "Packages",
            "Gyan.FFmpeg_*", "ffmpeg-*", "bin", "ffmpeg.exe",
        )
        matches = _glob.glob(pattern)
        if matches:
            return matches[0]
    return None


try:
    import whisper  # noqa: F401 — availability check only

    _ffmpeg_path = _find_ffmpeg()
    if _ffmpeg_path:
        _probe = subprocess.run(
            [_ffmpeg_path, "-version"],
            capture_output=True,
            timeout=5,
        )
        if _probe.returncode == 0:
            # Add ffmpeg's directory to PATH so Whisper can find it at transcription time
            import os as _os
            _ffmpeg_dir = str(Path(_ffmpeg_path).parent)
            if _ffmpeg_dir not in _os.environ.get("PATH", ""):
                _os.environ["PATH"] = _ffmpeg_dir + _os.pathsep + _os.environ.get("PATH", "")
                logger.info(f"Added ffmpeg directory to PATH: {_ffmpeg_dir}")
            WHISPER_AVAILABLE = True
            logger.info(f"ffmpeg found: {_ffmpeg_path}")
    else:
        logger.warning("ffmpeg not found — voice transcription disabled.")
except ImportError:
    logger.warning("openai-whisper not installed — voice transcription disabled.")
except (FileNotFoundError, subprocess.TimeoutExpired):
    logger.warning("ffmpeg not found — voice transcription disabled.")

# ── Lazy singleton model ──────────────────────────────────────────────────────
_model = None


def _get_model():
    global _model
    if _model is None:
        import whisper
        logger.info("Loading Whisper 'medium' model (first voice message — one-time delay)...")
        _model = whisper.load_model("medium")
        logger.info("Whisper model ready.")
    return _model


# ── Public API ────────────────────────────────────────────────────────────────

def transcribe_voice(file_path: Path, language: str | None = None) -> tuple[str, str]:
    """
    Transcribe an audio file (OGG/Opus from Telegram) to text.

    Args:
        file_path: Path to the downloaded audio file.
        language:  ISO language code hint (e.g. "ar"). Pass None for auto-detect.

    Returns:
        (text, lang) where text is the stripped transcript (may be empty)
        and lang is "ar" if Arabic was used, "en" otherwise.

    Raises:
        RuntimeError: if openai-whisper or ffmpeg is not available.
        Exception:    propagated from Whisper on unexpected failure.
    """
    if not WHISPER_AVAILABLE:
        raise RuntimeError(
            "openai-whisper or ffmpeg is not installed. "
            "Run: pip install openai-whisper   and   winget install ffmpeg"
        )

    model = _get_model()
    kwargs = {"fp16": False}
    if language:
        kwargs["language"] = language
    result = model.transcribe(str(file_path), **kwargs)
    text = result.get("text", "").strip()
    detected = result.get("language", language or "en")
    lang = "ar" if detected == "ar" else "en"
    logger.info(
        f"Whisper transcribed (hint={language!r}, detected={detected}): {repr(text[:100])}"
    )
    return text, lang
