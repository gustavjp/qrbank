from __future__ import annotations

import io
import math
import struct
import wave
from functools import lru_cache


CUES = {
    "student": "Student selected",
    "add": "Points added",
    "deduct": "Points deducted",
    "error": "Error",
}
MAX_SOUND_BYTES = 256 * 1024
MAX_SOUND_SECONDS = 2
DEFAULT_NOTES = {
    "student": (740,),
    "add": (660, 880),
    "deduct": (660, 440),
    "error": (320, 240),
    "neutral": (520, 520),
}

PRESETS = {"classic": "Classic", "soft": "Soft", "bright": "Bright"}
PRESET_NOTES = {
    "classic": DEFAULT_NOTES,
    "soft": {
        "student": (490, 550),
        "add": (392, 494, 587),
        "deduct": (587, 494, 392),
        "error": (260, 260),
    },
    "bright": {
        "student": (988,),
        "add": (784, 1047, 1319),
        "deduct": (988, 740),
        "error": (392, 277, 277),
    },
}
PRESET_GAIN = {"classic": 0.18, "soft": 0.12, "bright": 0.16}


def _write_pcm(frames: bytes, *, channels: int, width: int, sample_rate: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as sound:
        sound.setparams((channels, width, sample_rate, 0, "NONE", "not compressed"))
        sound.writeframes(frames)
    return buffer.getvalue()


def validate_sound(source: bytes) -> bytes:
    """Accept only short uncompressed WAV files and discard all metadata."""
    if len(source) > MAX_SOUND_BYTES:
        raise ValueError("Choose a WAV file no larger than 256 KB.")
    try:
        with wave.open(io.BytesIO(source), "rb") as sound:
            count = sound.getnframes()
            channels = sound.getnchannels()
            width = sound.getsampwidth()
            rate = sound.getframerate()
            if channels not in (1, 2) or width not in (1, 2) or not 8000 <= rate <= 48000:
                raise ValueError("Use a mono or stereo PCM WAV file (8- or 16-bit, 8–48 kHz).")
            if not 0 < count <= rate * MAX_SOUND_SECONDS:
                raise ValueError("Choose a nonempty clip no longer than two seconds.")
            frames = sound.readframes(count)
            if len(frames) != count * channels * width:
                raise ValueError("This WAV file is incomplete.")
    except (wave.Error, EOFError, struct.error) as exc:
        raise ValueError("Choose an uncompressed PCM WAV audio file.") from exc
    return _write_pcm(frames, channels=channels, width=width, sample_rate=rate)


@lru_cache(maxsize=24)
def default_sound(cue: str, preset: str = "classic") -> bytes:
    rate = 16000
    step = int(rate * 0.12)
    length = int(rate * 0.11)
    frames = bytearray()
    for frequency in PRESET_NOTES[preset][cue]:
        for index in range(step):
            envelope = min(1, index / (0.012 * rate), max(0, (length - index) / (0.045 * rate)))
            value = round(32767 * PRESET_GAIN[preset] * envelope * math.sin(math.tau * frequency * index / rate))
            frames.extend(struct.pack("<h", value))
    return _write_pcm(frames, channels=1, width=2, sample_rate=rate)
