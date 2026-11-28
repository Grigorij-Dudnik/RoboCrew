"""Waypoint-drone mission and in-flight monitor agents on a real drone."""

import json
import os
from pathlib import Path
from queue import Queue

from robocrew.core.telegram_gateway import TelegramGateway
from robocrew.core.tools import finish_task
from robocrew.robots.WaypointDrone.in_flight_monitor_agent import (
    InFlightMonitorAgent,
    InFlightMonitorState,
)
from robocrew.robots.WaypointDrone.map_utils import FlightMapState
from robocrew.robots.WaypointDrone.drone_bridge_real import MavsdkDroneBridge
from robocrew.robots.WaypointDrone.tools import (
    create_continue_route,
    create_set_waypoints,
    create_stop_route,
)
from robocrew.robots.WaypointDrone.waypoint_drone_agent import WaypointDroneAgent


def camera_pipeline(camera_name: str, flip: str | None = None) -> str:
    """Raspberry Pi CSI camera as a 1280x720 BGR GStreamer stream; flip is a videoflip method such as rotate-180."""
    return (
        f"libcamerasrc camera-name={camera_name} ! "
        "video/x-raw,width=1280,height=720,format=BGRx ! "
        + (f"videoflip method={flip} ! " if flip else "")
        + "videoconvert ! video/x-raw,format=BGR ! appsink drop=1 max-buffers=1 sync=false"
    )


drone = MavsdkDroneBridge(
    serial_address="serial:///dev/serial0:921600",
    # Front camera is detached for now; restore with
    # camera_pipeline("/base/axi/pcie@1000120000/rp1/i2c@88000/ov5647@36", flip="rotate-180").
    front_camera_pipeline=None,
    down_camera_pipeline=camera_pipeline("/base/axi/pcie@1000120000/rp1/i2c@80000/imx219@10"),
)
flight_map_state = FlightMapState()
monitor_state = InFlightMonitorState()
prompt_dir = Path(__file__).parent.parent / "src/robocrew/robots/WaypointDrone"
telegram = TelegramGateway(
    token=os.environ["TELEGRAM_BOT_TOKEN"],
    allowed_users=json.loads(os.environ["TELEGRAM_ALLOWED_USERS"]),
    event_queue=Queue(),
)

in_flight_monitor_agent = InFlightMonitorAgent(
    model="openai:gpt-6.2-sol",
    name="In-Flight Monitor",
    tools=[
        create_continue_route(monitor_state),
        create_stop_route(monitor_state),
    ],
    drone_bridge=drone,
    flight_map_state=flight_map_state,
    monitor_state=monitor_state,
    system_prompt=(prompt_dir / "in_flight_monitor.prompt").read_text(encoding="utf-8"),
)

mission_agent = WaypointDroneAgent(
    model="openai:gpt-6.2-sol",
    name="Mission Agent",
    tools=[
        create_set_waypoints(drone, in_flight_monitor_agent, flight_map_state),
        finish_task,
    ],
    drone_bridge=drone,
    flight_map_state=flight_map_state,
    in_flight_monitor_agent=in_flight_monitor_agent,
    telegram_gateway=telegram,
    system_prompt=(prompt_dir / "waypoint_drone.prompt").read_text(encoding="utf-8"),
    history_len=20,
)

telegram.start()
mission_agent.go()
