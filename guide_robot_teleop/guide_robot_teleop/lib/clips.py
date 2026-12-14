"""Каталог заранее записанных реплик: чтение, выравнивание громкости, загрузка.

Реплика -- аудиофайл в каталоге. Кнопка на телефоне называется по имени
файла без расширения; ведущий номер с пробелом или «_» («01 Привет.wav»)
задаёт порядок и в название не попадает.

WAV 16 бит читается стандартной библиотекой. Остальные форматы (ogg, mp3,
m4a, ...) -- через ffmpeg, если он есть в PATH. Страница пульта сама
перекодирует загружаемый с телефона файл в WAV, поэтому ffmpeg на роботе
нужен только для файлов, положенных в каталог руками.

Громкость приводится к общему уровню той же процедурой, что и
предзаписанный облачный голос (guide_robot_voice.lib.prerecorded): запись
с телефона в зале не должна звучать тише или громче экскурсии.
"""

from __future__ import annotations

import pathlib
import re
import shutil
import subprocess
import threading
import unicodedata
import wave
from dataclasses import dataclass

import numpy as np
from guide_robot_voice.lib.prerecorded import level_to, measure_loudness
from guide_robot_voice.lib.resampler import resample_int16

__all__ = [
    "AUDIO_SUFFIXES",
    "Clip",
    "ClipError",
    "ClipLibrary",
    "decode_file",
    "decode_wav_bytes",
    "prepare_pcm",
    "safe_filename",
    "title_of",
]

AUDIO_SUFFIXES = frozenset({".wav", ".ogg", ".oga", ".opus", ".mp3", ".m4a", ".aac", ".flac"})
_ORDER_PREFIX = re.compile(r"^\d{1,3}[ _.-]+")
_FADE_S = 0.01
_MAX_NAME = 80


class ClipError(ValueError):
    """Файл не читается как реплика."""


@dataclass(frozen=True)
class Clip:
    """Реплика, готовая к воспроизведению."""

    clip_id: str
    """Имя файла в каталоге: ключ для play/delete."""
    title: str
    pcm: np.ndarray | None
    """Моно int16 на частоте устройства; None -- файл не прочитался."""
    sample_rate: int
    error: str = ""

    @property
    def duration_s(self) -> float:
        """Длительность в секундах (0 для нечитаемого файла)."""
        return 0.0 if self.pcm is None else self.pcm.size / self.sample_rate

    def describe(self) -> dict:
        """Описание для страницы пульта."""
        return {
            "id": self.clip_id,
            "title": self.title,
            "duration": round(self.duration_s, 2),
            "error": self.error,
        }


def title_of(name: str) -> str:
    """«01 Привет зал.wav» -> «Привет зал»."""
    stem = pathlib.PurePath(name).stem
    return _ORDER_PREFIX.sub("", stem).strip() or stem


def safe_filename(title: str, suffix: str = ".wav") -> str:
    """Название с телефона -> безопасное имя файла в каталоге."""
    text = unicodedata.normalize("NFC", title)
    text = "".join(ch for ch in text if unicodedata.category(ch)[0] != "C")
    text = re.sub(r"[\\/:*?\"<>|]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text:
        text = "Реплика"
    return text[:_MAX_NAME] + suffix


def _to_mono_int16(raw: bytes, channels: int, width: int) -> np.ndarray:
    if width == 2:  # noqa: PLR2004
        data = np.frombuffer(raw, dtype="<i2").astype(np.float64)
    elif width == 3:  # noqa: PLR2004
        bytes_ = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
        ints = (
            bytes_[:, 0].astype(np.int32)
            | (bytes_[:, 1].astype(np.int32) << 8)
            | (bytes_[:, 2].astype(np.int32) << 16)
        )
        ints = np.where(ints >= 1 << 23, ints - (1 << 24), ints)
        data = ints.astype(np.float64) / 256.0
    elif width == 4:  # noqa: PLR2004
        data = np.frombuffer(raw, dtype="<i4").astype(np.float64) / 65536.0
    else:
        raise ClipError(f"WAV {width * 8} бит не поддерживается")
    if channels > 1:
        usable = data.size - data.size % channels
        data = data[:usable].reshape(-1, channels).mean(axis=1)
    return np.clip(np.round(data), -32768, 32767).astype(np.int16)


def _read_wav(source: object) -> tuple[np.ndarray, int]:
    try:
        with wave.open(source, "rb") as wav:  # type: ignore[arg-type]
            channels = wav.getnchannels()
            width = wav.getsampwidth()
            rate = wav.getframerate()
            raw = wav.readframes(wav.getnframes())
    except (wave.Error, EOFError) as error:
        raise ClipError(f"не WAV PCM: {error}") from error
    return _to_mono_int16(raw, channels, width), rate


def decode_wav_bytes(data: bytes) -> tuple[np.ndarray, int]:
    """WAV из памяти (загрузка с телефона) -> (моно int16, частота)."""
    import io

    return _read_wav(io.BytesIO(data))


def decode_file(path: pathlib.Path, sample_rate: int) -> np.ndarray:
    """Любой поддерживаемый файл -> моно int16 на sample_rate."""
    if path.suffix.lower() == ".wav":
        pcm, rate = _read_wav(str(path))
        return resample_int16(pcm, rate, sample_rate)
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise ClipError("не WAV, а ffmpeg не установлен: загрузите файл через пульт")
    try:
        result = subprocess.run(  # noqa: S603 -- путь из своего каталога, без shell
            [ffmpeg, "-nostdin", "-v", "error", "-i", str(path),
             "-f", "s16le", "-ac", "1", "-ar", str(sample_rate), "-"],
            capture_output=True,
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise ClipError("ffmpeg не уложился в 60 с") from error
    if result.returncode != 0:
        message = result.stderr.decode(errors="replace").strip().splitlines()
        raise ClipError(f"ffmpeg: {message[-1] if message else result.returncode}")
    return np.frombuffer(result.stdout, dtype="<i2").astype(np.int16)


def prepare_pcm(
    pcm: np.ndarray, sample_rate: int, level_db: float | None, max_limit_db: float = 4.0
) -> np.ndarray:
    """Выровнять громкость (level_db=None -- как есть) и сгладить края."""
    pcm = np.asarray(pcm, dtype=np.int16)
    if pcm.size == 0:
        raise ClipError("пустая запись")
    if level_db is not None:
        loudness = measure_loudness(pcm, sample_rate)
        pcm, _ = level_to(
            pcm, loudness, level_db, max_limit_db=max_limit_db, sample_rate=sample_rate
        )
    fade = min(pcm.size // 2, int(_FADE_S * sample_rate))
    if fade > 0:
        ramp = np.linspace(0.0, 1.0, fade)
        out = pcm.astype(np.float64)
        out[:fade] *= ramp
        out[-fade:] *= ramp[::-1]
        pcm = np.round(out).astype(np.int16)
    return pcm


class ClipLibrary:
    """Каталог реплик с кэшем подготовленного PCM. Потокобезопасен."""

    def __init__(
        self,
        directory: pathlib.Path,
        sample_rate: int,
        level_db: float | None = -20.0,
        max_limit_db: float = 4.0,
    ) -> None:
        """Запомнить каталог; файлы читаются в refresh()."""
        self.directory = directory
        self.sample_rate = sample_rate
        self._level_db = level_db
        self._max_limit_db = max_limit_db
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, int, Clip]] = {}
        self._clips: list[Clip] = []
        self.revision = 0
        """Растёт на каждом refresh(): страница перерисовывает список."""

    def refresh(self) -> list[Clip]:
        """Перечитать каталог; неизменившиеся файлы берутся из кэша."""
        paths = []
        if self.directory.is_dir():
            paths = sorted(
                (p for p in self.directory.iterdir()
                 if p.is_file() and p.suffix.lower() in AUDIO_SUFFIXES
                 and not p.name.startswith(".")),
                key=lambda p: (p.stem.casefold(), p.name),
            )
        clips = []
        cache = {}
        for path in paths:
            stat = path.stat()
            key = (stat.st_mtime, stat.st_size)
            with self._lock:
                cached = self._cache.get(path.name)
            if cached is not None and cached[:2] == key:
                clip = cached[2]
            else:
                clip = self._load(path)
            cache[path.name] = (*key, clip)
            clips.append(clip)
        with self._lock:
            self._cache = cache
            self._clips = clips
            self.revision += 1
        return clips

    def _load(self, path: pathlib.Path) -> Clip:
        title = title_of(path.name)
        try:
            pcm = decode_file(path, self.sample_rate)
            pcm = prepare_pcm(pcm, self.sample_rate, self._level_db, self._max_limit_db)
        except (ClipError, OSError) as error:
            return Clip(path.name, title, None, self.sample_rate, error=str(error))
        return Clip(path.name, title, pcm, self.sample_rate)

    @property
    def clips(self) -> list[Clip]:
        """Последний прочитанный список."""
        with self._lock:
            return list(self._clips)

    def get(self, clip_id: str) -> Clip | None:
        """Реплика по имени файла."""
        with self._lock:
            return next((c for c in self._clips if c.clip_id == clip_id), None)

    def add_wav(self, title: str, data: bytes) -> Clip:
        """Сохранить WAV с телефона под названием title (уникальное имя)."""
        decode_wav_bytes(data)  # проверить до записи на диск
        self.directory.mkdir(parents=True, exist_ok=True)
        name = safe_filename(title)
        stem = pathlib.PurePath(name).stem
        target = self.directory / name
        index = 2
        while target.exists():
            target = self.directory / f"{stem} ({index}).wav"
            index += 1
        tmp = target.with_name(f".{target.name}.part")
        tmp.write_bytes(data)
        tmp.replace(target)
        self.refresh()
        clip = self.get(target.name)
        if clip is None:
            raise ClipError("файл сохранён, но не найден в каталоге")
        return clip

    def delete(self, clip_id: str) -> None:
        """Удалить файл реплики."""
        if pathlib.PurePath(clip_id).name != clip_id or clip_id.startswith("."):
            raise ClipError("недопустимое имя")
        path = self.directory / clip_id
        if path.suffix.lower() not in AUDIO_SUFFIXES or not path.is_file():
            raise ClipError("нет такой реплики")
        path.unlink()
        self.refresh()
