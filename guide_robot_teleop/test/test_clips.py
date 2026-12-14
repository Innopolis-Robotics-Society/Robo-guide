import io
import wave

import numpy as np
import pytest
from guide_robot_teleop.lib.clips import (
    ClipError,
    ClipLibrary,
    decode_wav_bytes,
    prepare_pcm,
    safe_filename,
    title_of,
)


def make_wav(pcm: np.ndarray, rate: int, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(np.asarray(pcm, dtype="<i2").tobytes())
    return buf.getvalue()


def tone(seconds: float, rate: int, amplitude: float) -> np.ndarray:
    t = np.arange(int(seconds * rate)) / rate
    return (amplitude * np.sin(2 * np.pi * 220 * t)).astype(np.int16)


def test_title_and_filename():
    assert title_of("01 Привет зал.wav") == "Привет зал"
    assert title_of("2026 год.wav") == "2026 год"
    assert title_of("03_.wav") == "03_"
    assert safe_filename("../../etc/passwd") == "etc passwd.wav"
    assert safe_filename("  ") == "Реплика.wav"
    assert safe_filename("a\x00b") == "ab.wav"


def test_stereo_wav_is_downmixed():
    stereo = np.array([[1000, 3000], [-2000, 0]], dtype=np.int16).reshape(-1)
    pcm, rate = decode_wav_bytes(make_wav(stereo, 8000, channels=2))
    assert rate == 8000
    assert pcm.tolist() == [2000, -1000]


def test_garbage_is_rejected():
    with pytest.raises(ClipError):
        decode_wav_bytes(b"not a wav at all")


def test_prepare_levels_quiet_recording_and_fades_edges():
    rate = 16000
    quiet = tone(2.0, rate, 300)
    out = prepare_pcm(quiet, rate, level_db=-20.0)
    rms_db = 20 * np.log10(np.sqrt(np.mean(out[rate // 2: -rate // 2].astype(float) ** 2)) / 32768)
    assert rms_db == pytest.approx(-20.0, abs=1.0)
    assert out[0] == 0 and out[-1] == 0
    assert np.abs(out).max() < 32768


def test_library_upload_resample_and_delete(tmp_path):
    lib = ClipLibrary(tmp_path, 16000, level_db=None)
    assert lib.refresh() == []
    clip = lib.add_wav("Добро пожаловать", make_wav(tone(1.0, 48000, 8000), 48000))
    assert clip.clip_id == "Добро пожаловать.wav"
    assert clip.duration_s == pytest.approx(1.0, abs=0.01)
    assert clip.pcm is not None and clip.sample_rate == 16000
    second = lib.add_wav("Добро пожаловать", make_wav(tone(0.5, 16000, 8000), 16000))
    assert second.clip_id == "Добро пожаловать (2).wav"
    assert [c.title for c in lib.clips] == ["Добро пожаловать", "Добро пожаловать (2)"]
    revision = lib.revision
    lib.delete(second.clip_id)
    assert lib.revision > revision
    assert [c.clip_id for c in lib.clips] == ["Добро пожаловать.wav"]
    with pytest.raises(ClipError):
        lib.delete("../secret.wav")


def test_unreadable_file_is_listed_with_error(tmp_path):
    (tmp_path / "bad.wav").write_bytes(b"junk")
    (tmp_path / "notes.txt").write_text("skip me")
    clips = ClipLibrary(tmp_path, 16000).refresh()
    assert len(clips) == 1
    assert clips[0].pcm is None and clips[0].error
