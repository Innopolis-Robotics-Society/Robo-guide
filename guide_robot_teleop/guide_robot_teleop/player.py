"""Воспроизведение реплик через audio owner XVF3800 (/audio/*).

Динамиком владеет xvf3800_audio_node, поэтому реплика идёт тем же
протоколом, что и голос tts_node: BeginPlayback -> PlayPcm -> FencePlayback.
Клиент протокола -- RemoteSink из guide_robot_voice, свой не пишем.

Audio owner держит один поток. Если в момент нажатия робот сам говорит,
BeginPlayback отвечает previous_stream_still_playing: тогда публикуем
/speech/cancel_all (reason=operator) и повторяем, пока tts_node не
освободит выход. Новая реплика поверх играющей сначала останавливает её.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
from guide_robot_voice.lib.remote_sink import RemoteSink
from guide_robot_voice.lib.sink import SinkFailureError
from rclpy.node import Node

__all__ = ["ClipPlayer", "PlayerState"]

_BEGIN_RETRY_S = 2.0
_BUSY_REASON = "previous_stream_still_playing"


@dataclass(frozen=True)
class PlayerState:
    """Что сейчас играет -- для страницы пульта."""

    clip_id: str = ""
    duration_s: float = 0.0
    position_s: float = 0.0
    error: str = ""


class ClipPlayer:
    """Одна реплика за раз; play() поверх играющей сначала гасит её."""

    def __init__(
        self,
        node: Node,
        sample_rate: int,
        cancel_speech: Callable[[], None],
        fade_out_ms: int = 60,
        service_timeout: float = 3.0,
    ) -> None:
        """Создать клиента audio owner; подключение -- при первом play()."""
        self._node = node
        self._rate = sample_rate
        self._cancel_speech = cancel_speech
        self._fade_out_ms = fade_out_ms
        self._service_timeout = service_timeout
        self._lock = threading.Lock()
        self._sink: RemoteSink | None = None
        self._generation = 0
        self._clip_id = ""
        self._duration = 0.0
        self._error = ""

    def play(self, clip_id: str, pcm: np.ndarray) -> None:
        """Остановить текущую реплику и запустить clip_id в фоне."""
        self.stop()
        with self._lock:
            self._generation += 1
            generation = self._generation
            self._clip_id = clip_id
            self._duration = pcm.size / self._rate
            self._error = ""
        threading.Thread(
            target=self._run, args=(generation, clip_id, pcm), daemon=True,
            name=f"clip-{generation}",
        ).start()

    def stop(self) -> None:
        """Погасить играющую реплику (с коротким fade)."""
        with self._lock:
            self._generation += 1
            playing = bool(self._clip_id)
            self._clip_id = ""
            sink = self._sink
        if playing and sink is not None:
            sink.bump("operator_stop", fade_ms=self._fade_out_ms)

    def state(self) -> PlayerState:
        """Снимок состояния; позиция -- подтверждённая audio owner."""
        with self._lock:
            sink = self._sink
            clip_id, duration, error = self._clip_id, self._duration, self._error
        position = 0.0
        if clip_id and sink is not None:
            position = min(duration, sink.played_seconds())
        return PlayerState(clip_id, duration, position, error)

    def _current(self, generation: int) -> bool:
        with self._lock:
            return generation == self._generation

    def _ensure_sink(self) -> RemoteSink:
        with self._lock:
            sink = self._sink
        if sink is not None and sink.failure is None:
            return sink
        # Ошибка транспорта в RemoteSink липкая: после неё -- новый клиент.
        sink = RemoteSink(
            self._node, self._rate, fade_out_ms=self._fade_out_ms,
            service_timeout=self._service_timeout,
        )
        sink.start()
        with self._lock:
            self._sink = sink
        return sink

    def _begin(self, sink: RemoteSink, generation: int) -> int | None:
        goal_id = f"teleop-clip-{uuid.uuid4().hex[:12]}"
        deadline = time.monotonic() + _BEGIN_RETRY_S
        cancelled_speech = False
        while True:
            if not self._current(generation):
                return None
            try:
                return sink.begin(goal_id)
            except SinkFailureError as error:
                if _BUSY_REASON not in str(error) or time.monotonic() > deadline:
                    raise
                if not cancelled_speech:
                    self._cancel_speech()
                    cancelled_speech = True
                time.sleep(0.05)

    def _run(self, generation: int, clip_id: str, pcm: np.ndarray) -> None:
        log = self._node.get_logger()
        try:
            sink = self._ensure_sink()
            epoch = self._begin(sink, generation)
            if epoch is None:
                return
            if not self._current(generation):
                sink.bump("operator_stop", fade_ms=self._fade_out_ms)
                return
            log.info(f"реплика «{clip_id}» {pcm.size / self._rate:.1f} с")
            duration = pcm.size / self._rate
            if not sink.submit(epoch, pcm, timeout=duration + 10.0):
                if self._current(generation):
                    raise SinkFailureError("audio owner не принял PCM")
                return
            sink.wait_idle(epoch, timeout=5.0)
        except Exception as error:  # noqa: BLE001 -- ошибка уходит на страницу
            log.error(f"реплика «{clip_id}»: {error}")
            with self._lock:
                if generation == self._generation:
                    self._error = str(error)
        finally:
            with self._lock:
                if generation == self._generation:
                    self._clip_id = ""
