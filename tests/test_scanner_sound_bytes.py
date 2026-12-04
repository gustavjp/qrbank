from __future__ import annotations

import io
import wave

import pytest

from app.services.scan_sounds import CUES, DEFAULT_NOTES, MAX_SOUND_BYTES, PRESETS, default_sound, validate_sound


def _wav(sample_rate: int, samples: int) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as sound:
        sound.setparams((1, 2, sample_rate, 0, "NONE", "not compressed"))
        sound.writeframes(b"\0\0" * samples)
    return output.getvalue()


def test_default_scanner_sounds_are_distinct_valid_small_wav_files():
    clips = {default_sound(kind) for kind in DEFAULT_NOTES}
    assert len(clips) == 5
    for clip in clips:
        assert len(clip) < 16000
        assert validate_sound(clip) == clip


@pytest.mark.parametrize("data", [
    b"not wav", b"x" * (MAX_SOUND_BYTES + 1), _wav(8000, 0),
    _wav(8000, 16001), _wav(1000, 10), _wav(8000, 100)[:-2],
])
def test_sound_validation_rejects_invalid_clips(data):
    with pytest.raises(ValueError):
        validate_sound(data)


def test_each_customizable_cue_has_three_distinct_valid_presets():
    assert list(PRESETS) == ["classic", "soft", "bright"]
    for cue in CUES:
        clips = {default_sound(cue, preset) for preset in PRESETS}
        assert len(clips) == 3
        assert all(validate_sound(clip) == clip for clip in clips)
        assert default_sound(cue) == default_sound(cue, "classic")
