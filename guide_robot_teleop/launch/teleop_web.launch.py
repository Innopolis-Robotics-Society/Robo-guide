r"""Пульт с телефона (джойстик + реплики).

  ros2 launch guide_robot_teleop teleop_web.launch.py pin:=4321
  # телефон в той же Wi-Fi сети: http://<ip робота>:8092/

Реплики играют через xvf3800_audio_node, поэтому он должен быть запущен
(входит в основной стек robot.launch.py).
"""

from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.substitutions import LaunchConfiguration, PathJoinSubstitution
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterFile, ParameterValue
from launch_ros.substitutions import FindPackageShare


def generate_launch_description() -> LaunchDescription:
    """Собрать описание запуска."""
    params = LaunchConfiguration("teleop_params_file")
    return LaunchDescription([
        DeclareLaunchArgument(
            "teleop_params_file",
            default_value=PathJoinSubstitution(
                [FindPackageShare("guide_robot_teleop"), "config", "teleop_web.yaml"]
            ),
        ),
        DeclareLaunchArgument("pin", default_value="", description="PIN пульта; пусто -- без PIN"),
        Node(
            package="guide_robot_teleop",
            executable="teleop_web",
            name="teleop_web",
            output="screen",
            parameters=[
                ParameterFile(params, allow_substs=True),
                {"pin": ParameterValue(LaunchConfiguration("pin"), value_type=str)},
            ],
        ),
    ])
