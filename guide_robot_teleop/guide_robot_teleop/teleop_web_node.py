"""Пульт с телефона: джойстик + кнопки заранее записанных реплик.

Нода поднимает aiohttp-сервер (по умолчанию 0.0.0.0:8092) со страницей
web/index.html. Телефон в той же Wi-Fi сети открывает http://<робот>:8092.

Движение: WebSocket /ws -> Deadman -> Twist в cmd_vel_topic с частотой
publish_hz. По умолчанию /safety_cmd_vel: mux_safety -> collision_monitor
-> mux_final с замком e-stop, то есть телеоп остаётся под защитой от
столкновений и кнопки аварийной остановки. Пропала связь -- робот
останавливается через deadman_timeout_s.

Реплики: каталог replicas_dir, см. lib/clips.py и player.py.

Доступ: если pin не пуст, страница спрашивает его один раз и хранит в
браузере; без верного PIN ни движение, ни звук не принимаются.

Потоки: rclpy крутится MultiThreadedExecutor в главном потоке (RemoteSink
ждёт ответов сервисов из потока плеера), aiohttp -- в своём потоке со своим
event loop. Из web-потока в ROS идут только publish() и вызовы плеера,
оба потокобезопасны.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import pathlib
import threading
import time
import weakref
from urllib.parse import unquote

import rclpy
from aiohttp import WSMsgType, web
from ament_index_python.packages import get_package_share_directory
from geometry_msgs.msg import Twist
from guide_robot_voice.lib.qos import QOS_CANCEL_ALL
from rcl_interfaces.msg import ParameterDescriptor
from rclpy.clock import Clock, ClockType
from rclpy.executors import ExternalShutdownException, MultiThreadedExecutor
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
from std_msgs.msg import Bool

from guide_robot_msgs.msg import CancelAll
from guide_robot_teleop.lib.clips import ClipError, ClipLibrary
from guide_robot_teleop.lib.drive import Deadman, DriveLimits, stick_to_velocity
from guide_robot_teleop.player import ClipPlayer

_MAX_UPLOAD_BYTES = 40 * 1024 * 1024
_STATE_PERIOD_S = 0.25

QOS_ESTOP = QoSProfile(
    depth=1,
    reliability=ReliabilityPolicy.RELIABLE,
    durability=DurabilityPolicy.TRANSIENT_LOCAL,
)


class TeleopWebNode(Node):
    """ROS-сторона пульта: Twist, e-stop, реплики."""

    def __init__(self) -> None:
        """Прочитать параметры, создать издателей, каталог и плеер."""
        super().__init__("teleop_web")
        share = pathlib.Path(get_package_share_directory("guide_robot_teleop"))

        self.declare_parameter("bind_host", "0.0.0.0")  # noqa: S104 -- пульт с телефона по Wi-Fi
        self.declare_parameter("http_port", 8092)
        # dynamic_typing: «pin:=4321» из командной строки приходит как INTEGER.
        self.declare_parameter("pin", "", ParameterDescriptor(dynamic_typing=True))
        self.declare_parameter("cmd_vel_topic", "/safety_cmd_vel")
        self.declare_parameter("estop_topic", "/supervisor/estop")
        self.declare_parameter("publish_hz", 20.0)
        self.declare_parameter("deadman_timeout_s", 0.35)
        self.declare_parameter("zero_hold_s", 0.5)
        self.declare_parameter("max_linear", 0.35)
        self.declare_parameter("max_angular", 0.8)
        self.declare_parameter("reverse_scale", 0.5)
        self.declare_parameter("default_speed", 0.6)
        self.declare_parameter("replicas_dir", str(share / "replicas"))
        self.declare_parameter("device_rate", 16000)
        # Уровень речи реплики, дБ FS; та же цель, что у scripts/prerecord_tts.py.
        # Пусто/NaN не поддерживается ROS-параметром -- выключение: normalize=false.
        self.declare_parameter("normalize", True)
        self.declare_parameter("level_db", -20.0)
        self.declare_parameter("fade_out_ms", 60)

        p = self.get_parameter
        self.bind_host = str(p("bind_host").value)
        self.http_port = int(p("http_port").value)
        pin = p("pin").value
        self.pin = "" if pin is None else str(pin).strip()
        self.web_root = share / "web"
        self.limits = DriveLimits(
            max_linear=float(p("max_linear").value),
            max_angular=float(p("max_angular").value),
            reverse_scale=float(p("reverse_scale").value),
        )
        self.default_speed = float(p("default_speed").value)
        self.deadman = Deadman(
            timeout_s=float(p("deadman_timeout_s").value),
            zero_hold_s=float(p("zero_hold_s").value),
        )
        self._steady = Clock(clock_type=ClockType.STEADY_TIME)

        self._cmd_pub = self.create_publisher(Twist, str(p("cmd_vel_topic").value), 10)
        self._cancel_pub = self.create_publisher(CancelAll, "/speech/cancel_all", QOS_CANCEL_ALL)
        self.estop: bool | None = None
        self.create_subscription(Bool, str(p("estop_topic").value), self._on_estop, QOS_ESTOP)

        rate = int(p("device_rate").value)
        self.library = ClipLibrary(
            pathlib.Path(str(p("replicas_dir").value)).expanduser(),
            rate,
            level_db=float(p("level_db").value) if bool(p("normalize").value) else None,
        )
        self.player = ClipPlayer(
            self, rate, self._cancel_speech, fade_out_ms=int(p("fade_out_ms").value)
        )
        self.create_timer(
            1.0 / max(1.0, float(p("publish_hz").value)), self._publish_cmd, clock=self._steady
        )
        threading.Thread(target=self._load_library, daemon=True, name="clips-load").start()

    def now(self) -> float:
        """Монотонное время в секундах."""
        return time.monotonic()

    def _load_library(self) -> None:
        clips = self.library.refresh()
        bad = [c for c in clips if c.error]
        self.get_logger().info(
            f"реплик: {len(clips)} в {self.library.directory}"
            + (f", не читаются: {', '.join(c.clip_id for c in bad)}" if bad else "")
        )
        for clip in bad:
            self.get_logger().warning(f"{clip.clip_id}: {clip.error}")

    def _on_estop(self, msg: Bool) -> None:
        self.estop = bool(msg.data)

    def _cancel_speech(self) -> None:
        msg = CancelAll()
        msg.stamp = self.get_clock().now().to_msg()
        msg.scope = CancelAll.SCOPE_ALL
        msg.reason = CancelAll.REASON_OPERATOR
        self._cancel_pub.publish(msg)

    def _publish_cmd(self) -> None:
        out = self.deadman.output(self.now())
        if out is None:
            return
        msg = Twist()
        msg.linear.x, msg.angular.z = out
        self._cmd_pub.publish(msg)

    def drive(self, x: float, y: float, speed: float) -> None:
        """Команда стика от телефона."""
        linear, angular = stick_to_velocity(x, y, speed, self.limits)
        self.deadman.update(linear, angular, self.now())

    def stop_motion(self) -> None:
        """Немедленный стоп."""
        self.deadman.stop(self.now())
        self._publish_cmd()


class TeleopServer:
    """HTTP + WebSocket сторона пульта."""

    def __init__(self, node: TeleopWebNode) -> None:
        """Собрать aiohttp-приложение."""
        self.node = node
        self.app = web.Application(client_max_size=_MAX_UPLOAD_BYTES)
        self.app.add_routes([
            web.get("/", self._index),
            web.get("/ws", self._ws),
            web.get("/healthz", self._health),
            web.post("/api/clips", self._upload),
        ])
        self._sockets: weakref.WeakSet[web.WebSocketResponse] = weakref.WeakSet()
        self._driver: web.WebSocketResponse | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self._runner: web.AppRunner | None = None

    # --- HTTP -------------------------------------------------------------

    async def _index(self, _request: web.Request) -> web.StreamResponse:
        return web.FileResponse(
            self.node.web_root / "index.html", headers={"Cache-Control": "no-store"}
        )

    async def _health(self, _request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    def _pin_ok(self, pin: object) -> bool:
        expected = self.node.pin
        return not expected or hmac.compare_digest(str(pin or "").encode(), expected.encode())

    async def _upload(self, request: web.Request) -> web.Response:
        if not self._pin_ok(request.headers.get("X-Pin")):
            return web.json_response({"error": "неверный PIN"}, status=403)
        title = unquote(request.headers.get("X-Title", ""))
        try:
            data = await request.read()
            clip = await asyncio.to_thread(self.node.library.add_wav, title, data)
        except ClipError as error:
            return web.json_response({"error": str(error)}, status=400)
        self.node.get_logger().info(f"загружена реплика «{clip.clip_id}»")
        return web.json_response({"clip": clip.describe()})

    # --- WebSocket --------------------------------------------------------

    def _state(self, with_clips: bool) -> dict:
        node = self.node
        player = node.player.state()
        state = {
            "t": "state",
            "estop": node.estop,
            "moving": node.deadman.moving(node.now()),
            "playing": {
                "id": player.clip_id,
                "duration": round(player.duration_s, 2),
                "position": round(player.position_s, 2),
            } if player.clip_id else None,
            "audio_error": player.error,
        }
        if with_clips:
            state["clips"] = [c.describe() for c in node.library.clips]
            state["limits"] = {
                "max_linear": node.limits.max_linear,
                "max_angular": node.limits.max_angular,
                "reverse_scale": node.limits.reverse_scale,
                "default_speed": node.default_speed,
            }
        return state

    async def _ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=5.0)
        await ws.prepare(request)
        authed = not self.node.pin
        if authed:
            self._sockets.add(ws)
            await ws.send_json({"t": "auth", "ok": True})
            await ws.send_json(self._state(with_clips=True))
        try:
            async for message in ws:
                if message.type != WSMsgType.TEXT:
                    continue
                try:
                    data = json.loads(message.data)
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                kind = data.get("t")
                if kind == "hello":
                    authed = self._pin_ok(data.get("pin"))
                    await ws.send_json({"t": "auth", "ok": authed})
                    if authed:
                        self._sockets.add(ws)
                        await ws.send_json(self._state(with_clips=True))
                    continue
                if not authed:
                    continue
                await self._handle(ws, kind, data)
        finally:
            self._sockets.discard(ws)
            if self._driver is ws:
                # Телефон отвалился посреди езды -- стоп, не ждать deadman.
                self._driver = None
                self.node.stop_motion()
        return ws

    async def _handle(self, ws: web.WebSocketResponse, kind: object, data: dict) -> None:
        node = self.node
        if kind == "drive":
            try:
                x, y = float(data.get("x", 0.0)), float(data.get("y", 0.0))
                speed = float(data.get("speed", node.default_speed))
            except (TypeError, ValueError):
                return
            self._driver = ws
            node.drive(x, y, speed)
        elif kind == "stop":
            node.stop_motion()
            node.player.stop()
        elif kind == "play":
            clip = node.library.get(str(data.get("id", "")))
            if clip is None or clip.pcm is None:
                await ws.send_json({"t": "toast", "text": "реплика не найдена или не читается"})
                return
            node.player.play(clip.clip_id, clip.pcm)
        elif kind == "stop_audio":
            node.player.stop()
        elif kind == "delete":
            try:
                await asyncio.to_thread(node.library.delete, str(data.get("id", "")))
            except ClipError as error:
                await ws.send_json({"t": "toast", "text": str(error)})
                return
        elif kind == "reload":
            await asyncio.to_thread(node.library.refresh)

    async def _broadcast_loop(self) -> None:
        sent_version = -1
        while True:
            await asyncio.sleep(_STATE_PERIOD_S)
            sockets = list(self._sockets)
            if not sockets:
                continue
            revision = self.node.library.revision
            with_clips = sent_version != revision
            sent_version = revision
            payload = self._state(with_clips)
            for ws in sockets:
                if not ws.closed:
                    try:
                        await ws.send_json(payload)
                    except (ConnectionError, RuntimeError):
                        pass

    # --- запуск -----------------------------------------------------------

    def run_in_thread(self) -> threading.Thread:
        """Поднять сервер в отдельном потоке и дождаться bind."""
        ready = threading.Event()
        failure: list[BaseException] = []

        def target() -> None:
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            try:
                self._runner = web.AppRunner(self.app, access_log=None)
                self.loop.run_until_complete(self._runner.setup())
                site = web.TCPSite(self._runner, self.node.bind_host, self.node.http_port)
                self.loop.run_until_complete(site.start())
                self.loop.create_task(self._broadcast_loop())
            except BaseException as error:  # noqa: BLE001 -- отдать в главный поток
                failure.append(error)
                ready.set()
                return
            ready.set()
            self.loop.run_forever()

        thread = threading.Thread(target=target, daemon=True, name="teleop-http")
        thread.start()
        ready.wait(10.0)
        if failure:
            raise failure[0]
        return thread

    def shutdown(self) -> None:
        """Остановить сервер."""
        loop = self.loop
        if loop is None:
            return
        if self._runner is not None:
            future = asyncio.run_coroutine_threadsafe(self._runner.cleanup(), loop)
            try:
                future.result(timeout=3.0)
            except Exception:  # noqa: BLE001, S110 -- shutdown best effort
                pass
        loop.call_soon_threadsafe(loop.stop)


def main(args: list[str] | None = None) -> None:
    """Точка входа ros2 run guide_robot_teleop teleop_web."""
    rclpy.init(args=args)
    node = TeleopWebNode()
    server = TeleopServer(node)
    try:
        server.run_in_thread()
    except OSError as error:
        node.get_logger().fatal(f"не удалось открыть порт {node.http_port}: {error}")
        node.destroy_node()
        rclpy.try_shutdown()
        raise SystemExit(1) from error
    node.get_logger().info(
        f"пульт: http://<ip робота>:{node.http_port}/"
        + (" (PIN включён)" if node.pin else " (без PIN)")
    )
    executor = MultiThreadedExecutor(num_threads=4)
    executor.add_node(node)
    try:
        executor.spin()
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        node.stop_motion()
        node.player.stop()
        server.shutdown()
        node.destroy_node()
        rclpy.try_shutdown()
