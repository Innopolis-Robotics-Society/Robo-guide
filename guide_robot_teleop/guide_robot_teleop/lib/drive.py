"""Джойстик телефона -> скорость базы, плюс мёртвая рука.

Без ROS: чистая математика, тестируется в CI.

Стик -- точка (x, y) в единичном круге, x вправо, y вперёд. Линейная
скорость берётся из y, угловая из x (вправо -- поворот по часовой, то есть
отрицательный angular.z). Около центра мёртвая зона, дальше экспонента:
мелкие движения пальца дают точную медленную подстройку на сцене.

Мёртвая рука: телефон шлёт стик ~20 раз в секунду, пока палец на
джойстике. Если команды перестали приходить (экран погас, Wi-Fi пропал,
вкладка свёрнута), через `timeout_s` выход обнуляется. После остановки
нули ещё `zero_hold_s` публикуются, а затем публикация прекращается вовсе,
чтобы twist_mux отдал управление следующему по приоритету источнику.
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass

__all__ = ["Deadman", "DriveLimits", "stick_to_velocity"]


@dataclass(frozen=True)
class DriveLimits:
    """Потолки скорости при speed=1."""

    max_linear: float = 0.35
    max_angular: float = 0.8
    reverse_scale: float = 0.5
    """Назад медленнее: сзади у робота обзор хуже."""
    deadzone: float = 0.08
    expo: float = 0.5
    """0 -- линейно, 1 -- кубически."""


def _shape(value: float, deadzone: float, expo: float) -> float:
    magnitude = abs(value)
    if magnitude <= deadzone:
        return 0.0
    scaled = (magnitude - deadzone) / (1.0 - deadzone)
    shaped = (1.0 - expo) * scaled + expo * scaled**3
    return math.copysign(min(1.0, shaped), value)


def stick_to_velocity(
    x: float, y: float, speed: float, limits: DriveLimits
) -> tuple[float, float]:
    """Стик (x, y) и множитель speed 0..1 -> (linear.x м/с, angular.z рад/с)."""
    if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(speed)):
        return 0.0, 0.0
    radius = math.hypot(x, y)
    if radius > 1.0:
        x, y = x / radius, y / radius
    speed = min(1.0, max(0.0, speed))
    forward = _shape(y, limits.deadzone, limits.expo)
    turn = _shape(x, limits.deadzone, limits.expo)
    linear = forward * limits.max_linear * speed
    if linear < 0.0:
        linear *= limits.reverse_scale
    angular = -turn * limits.max_angular * speed
    return linear, angular


class Deadman:
    """Последняя команда стика с истечением по времени. Потокобезопасен."""

    def __init__(self, timeout_s: float = 0.35, zero_hold_s: float = 0.5) -> None:
        """Задать таймаут команды и сколько держать нули после остановки."""
        self._timeout = timeout_s
        self._zero_hold = zero_hold_s
        self._lock = threading.Lock()
        self._command = (0.0, 0.0)
        self._stamp = -math.inf
        self._stopped_at = -math.inf

    def update(self, linear: float, angular: float, now: float) -> None:
        """Принять свежую команду стика."""
        with self._lock:
            if linear == 0.0 and angular == 0.0 and self._command != (0.0, 0.0):
                self._stopped_at = now
            self._command = (linear, angular)
            self._stamp = now

    def stop(self, now: float) -> None:
        """Немедленный стоп (кнопка STOP, отключение клиента)."""
        with self._lock:
            if self._command != (0.0, 0.0) or now - self._stamp <= self._timeout:
                self._stopped_at = now
            self._command = (0.0, 0.0)
            self._stamp = -math.inf

    def output(self, now: float) -> tuple[float, float] | None:
        """Что публиковать сейчас; None -- не публиковать ничего."""
        with self._lock:
            fresh = now - self._stamp <= self._timeout
            if fresh and self._command != (0.0, 0.0):
                return self._command
            if not fresh and self._command != (0.0, 0.0):
                # Команда протухла посреди движения: стоп отсчитывается от неё.
                self._stopped_at = self._stamp + self._timeout
                self._command = (0.0, 0.0)
            if now - self._stopped_at <= self._zero_hold or fresh:
                return (0.0, 0.0)
            return None

    def moving(self, now: float) -> bool:
        """Есть ли сейчас ненулевая команда."""
        out = self.output(now)
        return out is not None and out != (0.0, 0.0)
