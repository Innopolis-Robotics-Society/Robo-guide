# guide_robot_teleop — пульт с телефона

Веб-страница на `http://<ip робота>:8092/`: джойстик для езды + кнопки заранее
записанных реплик. Без внешних зависимостей на странице, работает в любом
мобильном браузере в той же сети, что и робот.

## Запуск

Внутри контейнера, рядом с основным стеком:

```bash
ros2 launch guide_robot_teleop teleop_web.launch.py pin:=4321
# или вместе со стеком
ros2 launch guide_robot_bringup robot.launch.py launch_teleop_web:=true pin:=4321
```

`pin` пустой — пульт открыт всем в сети. На мероприятии ставьте PIN.

## Куда идут команды

* Езда: `Twist` в `/safety_cmd_vel` (mux_safety, приоритет 20 над nav2) →
  collision_monitor → mux_final (e-stop супервизора) → контроллер.
  Отпускание стика, закрытие вкладки, обрыв связи или тишина дольше
  `deadman_timeout_s` (0.35 с) — робот останавливается; через `zero_hold_s`
  пульт перестаёт публиковать и отдаёт управление nav2.
* Звук: через `xvf3800_audio_node` (`/audio/begin_playback`, `/audio/play_pcm`,
  `/audio/fence_playback`) — как TTS, без захвата ALSA. Перед репликой пульт
  шлёт `/speech/cancel_all`, если динамик занят речью.

### Localization guard

С `nav:=true slam:=false` (прод) скорость проходит через
`localization_velocity_gate`, который блокирует любое движение без уверенной
локализации и стартовой проверки парковки в Иннопарке. На чужой площадке
пульт ехать не будет. Варианты:

* `slam:=true` — guard выключен, mux и collision_monitor работают;
* `nav:=false` — mux не запущен, нужно
  `teleop_params_file` с `cmd_vel_topic: /diff_drive_controller/cmd_vel_unstamped`
  (без collision_monitor!).

## Реплики

Папка `replicas_dir` (см. `config/teleop_web.yaml`). Порядок — по имени файла,
числовой префикс `01 ` в заголовок не попадает. WAV читается напрямую, другие
форматы — через `ffmpeg`, если он есть в контейнере. Громкость выравнивается до
`level_db` (−20 dBFS, как prerecorded TTS).

С телефона: «Правка» → «+ Загрузить» (браузер сам перекодирует в WAV) или ✕ для
удаления.

## Тесты

```bash
PYTHONPATH=guide_robot_teleop:guide_robot_voice \
  uv run --no-project --with numpy --with pytest python -m pytest guide_robot_teleop/test
```
