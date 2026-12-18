"""Direct RoboCrew connector for a real ArduPilot drone.

RoboCrew never changes the flight mode; it only uploads missions and acts while the pilot keeps AUTO.
"""

from __future__ import annotations

import asyncio
import base64
import glob
import importlib.util
import io
import math
import platform
import threading
from pathlib import Path
from queue import Queue

import requests
from mavsdk import System
from mavsdk.mission_raw import MissionItem
from mavsdk.telemetry import FlightMode
from PIL import Image, ImageDraw
from staticmap3 import StaticMap

from robocrew.robots.WaypointDrone.drone_bridge_common import DroneBridge, DroneObservation
from robocrew.robots.WaypointDrone.flight_recorder import camera_record_branch


if platform.machine() == "aarch64" and (cv2_path := next(glob.iglob("/usr/lib/python3/dist-packages/cv2*.so"), None)):
    cv2_spec = importlib.util.spec_from_file_location("cv2", cv2_path)
    cv2 = importlib.util.module_from_spec(cv2_spec)
    cv2_spec.loader.exec_module(cv2)
else:
    import cv2

MISSION_SPEED_M_S = 6.0
# The in-flight monitor checks each route observation, so this also sets how often it runs.
ROUTE_OBSERVATION_INTERVAL_S = 5.0
MAP_SIZE_PX = 768
MAP_ZOOM = 16
MAP_SPAN_AT_EQUATOR_M = 156543.03392 / 2**MAP_ZOOM * MAP_SIZE_PX
MAP_TILE_URL = "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"
MAP_TILE_DIR = Path.home() / "esri_tiles"
# Wider camera frames reach the agents scaled down to this width.
LLM_IMAGE_WIDTH = 1280
NAV_WAYPOINT = 16
NAV_LOITER_UNLIM = 17
DO_CHANGE_SPEED = 178


def camera_pipeline(camera_name: str, size=(1280, 720), fps=30, flip: str | None = None, record_socket=None) -> str:
    """Raspberry Pi CSI camera as a BGR GStreamer stream; flip is a videoflip method such as rotate-180.
    The bridge reads one frame per observation, so only two frames a second are colour-converted.
    With record_socket, the camera also feeds the flight recorder."""
    return (
        f"libcamerasrc camera-name={camera_name} ! "
        f"video/x-raw,format=NV12,width={size[0]},height={size[1]},framerate={fps}/1 ! "
        + (f"videoflip method={flip} ! " if flip else "")
        + "tee name=t ! queue ! videorate drop-only=true max-rate=2 ! videoconvert ! video/x-raw,format=BGR ! "
        "appsink drop=1 max-buffers=1 sync=false"
        + (f" t. ! {camera_record_branch(record_socket)}" if record_socket else "")
    )


def _frame_jpeg(frame) -> str:
    if frame is None:
        return ""
    if frame.shape[1] > LLM_IMAGE_WIDTH:
        height = frame.shape[0] * LLM_IMAGE_WIDTH // frame.shape[1]
        frame = cv2.resize(frame, (LLM_IMAGE_WIDTH, height), interpolation=cv2.INTER_AREA)
    jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])[1]
    return base64.b64encode(jpeg).decode()


class TileFolderMap(StaticMap):
    """StaticMap that keeps every downloaded tile in MAP_TILE_DIR, so known areas render without a network."""

    def get(self, url, **kwargs):
        tile = MAP_TILE_DIR / (url.removeprefix(MAP_TILE_URL.split("{")[0]) + ".jpg")
        if not tile.exists():
            try:
                response = requests.get(url, **kwargs)
                response.raise_for_status()
            except requests.RequestException:
                # Out of network range, a tile missing from the folder is drawn blank instead of stalling the observation.
                blank = io.BytesIO()
                Image.new("RGB", (256, 256), "lightgray").save(blank, format="PNG")
                return 200, blank.getvalue()
            tile.parent.mkdir(parents=True, exist_ok=True)
            tile.write_bytes(response.content)
        return 200, tile.read_bytes()


def _map_image(static_map, latitude: float, longitude: float) -> str:
    image = static_map.render(zoom=MAP_ZOOM, center=(longitude, latitude))
    ImageDraw.Draw(image).text((8, image.height - 18), "Esri, Maxar, Earthstar Geographics", fill="white")
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=85)
    return base64.b64encode(buffer.getvalue()).decode()


def _mission_item(seq, command, latitude=0.0, longitude=0.0, altitude_m=0.0, param1=0.0, param2=0.0, param3=0.0):
    # Frame 6 is GLOBAL_RELATIVE_ALT_INT; zero position and height mean the current ones.
    # MAVSDK rejects an upload unless exactly one item is marked current, so item 0 carries it.
    return MissionItem(
        seq, 6, command, int(seq == 0), 1, param1, param2, param3, 0.0,
        round(latitude * 1e7), round(longitude * 1e7), float(altitude_m), 0,
    )


# Item 0 is the home slot ArduPilot overwrites; item 1 holds position. ArduPilot refuses AUTO without a mission,
# so this one is always loaded. In AUTO, ArduPilot restarts the running item as each uploaded item arrives, so every
# route keeps both items and starts after them, and the drone goes back to item 1 before the next upload.
HOVER_MISSION = [_mission_item(0, NAV_WAYPOINT), _mission_item(1, NAV_LOITER_UNLIM)]


class MavsdkDroneBridge(DroneBridge):
    """Connect RoboCrew directly to a real drone through MAVSDK."""

    def __init__(self, serial_address: str, front_camera_pipeline: str | None, down_camera_pipeline: str | None):
        super().__init__()
        self.autonomy_allowed = False
        # A skill may plug in a callable that takes the full front frame of each route observation
        # and returns crops for the agents, as {"image_b64", "label"} dicts.
        self.frame_analyzer = None
        self._mission_current = 0
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop.run_forever, daemon=True).start()
        self._schedule(self._connect(serial_address, front_camera_pipeline, down_camera_pipeline)).result()

    def _schedule(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop)

    async def _connect(self, serial_address, front_camera_pipeline, down_camera_pipeline) -> None:
        self.drone = System()
        await self.drone.connect(system_address=serial_address)
        async for state in self.drone.core.connection_state():
            if state.is_connected:
                break
        await self.drone.telemetry.set_rate_position(1.0)
        await self.drone.telemetry.set_rate_attitude_euler(1.0)
        # A None pipeline means the drone has no such camera.
        self.front_camera = front_camera_pipeline and cv2.VideoCapture(front_camera_pipeline, cv2.CAP_GSTREAMER)
        self.down_camera = down_camera_pipeline and cv2.VideoCapture(down_camera_pipeline, cv2.CAP_GSTREAMER)
        self.static_map = TileFolderMap(MAP_SIZE_PX, MAP_SIZE_PX, url_template=MAP_TILE_URL, tile_request_timeout=3)
        await self.drone.mission_raw.upload_mission(HOVER_MISSION)
        await self._set_current_item(1)
        await self._capture_observation()
        self._telemetry_tasks = (
            asyncio.ensure_future(self._track_flight_mode()),
            asyncio.ensure_future(self._track_mission_progress()),
        )

    def set_waypoints(self, waypoints, altitude_m=None, strategy=None):
        return self._submit(self._fly_route, waypoints, altitude_m)

    def stop_route(self, route_state="stopped") -> None:
        self._schedule(self._stop_route(route_state))

    def _submit(self, operation, *arguments):
        self._start_command()
        self._schedule(operation(*arguments))

    async def _capture_observation(self, route_state="idle") -> None:
        position, attitude = await asyncio.gather(
            anext(self.drone.telemetry.position()), anext(self.drone.telemetry.attitude_euler()),
        )
        latitude = position.latitude_deg
        front_frame = None if self.front_camera is None else self.front_camera.read()[1]
        down_frame = None if self.down_camera is None else self.down_camera.read()[1]
        detections = []
        if self.frame_analyzer and route_state == "executing":
            # Off the event loop, so telemetry keeps flowing during the seconds the analysis takes.
            detections = await asyncio.to_thread(self.frame_analyzer, front_frame)
        self._store_observation(DroneObservation(
            front_image_b64=_frame_jpeg(front_frame),
            down_image_b64=_frame_jpeg(down_frame),
            detections=detections,
            map_image_b64=_map_image(self.static_map, latitude, position.longitude_deg),
            map_span_m=MAP_SPAN_AT_EQUATOR_M * math.cos(math.radians(latitude)),
            gps={"lat": latitude, "lon": position.longitude_deg, "alt": position.absolute_altitude_m},
            height_m=position.relative_altitude_m,
            yaw_rad=math.radians(90.0 - attitude.yaw_deg),
            route_state=route_state,
        ))

    async def _track_flight_mode(self) -> None:
        async for flight_mode in self.drone.telemetry.flight_mode():
            in_auto = flight_mode == FlightMode.MISSION
            if in_auto and not self.autonomy_allowed:
                await self._capture_observation()
            self._set_autonomy_allowed(in_auto)

    async def _track_mission_progress(self) -> None:
        async for progress in self.drone.mission_raw.mission_progress():
            self._mission_current = progress.current

    async def _set_current_item(self, seq) -> None:
        # Neither this nor a mission upload changes the flight mode.
        await self.drone.mission_raw.set_current_mission_item(seq)
        self._mission_current = seq

    async def _fly_route(self, waypoints, altitude_m) -> None:
        if not self.autonomy_allowed:
            await self._capture_observation("interrupted_by_pilot")
            return
        if altitude_m is None:
            altitude_m = self.latest_observation.height_m
        items = [*HOVER_MISSION, _mission_item(2, DO_CHANGE_SPEED, param1=1.0, param2=MISSION_SPEED_M_S, param3=-1.0)]
        for point in waypoints:
            items.append(_mission_item(len(items), NAV_WAYPOINT, point["lat"], point["lon"], altitude_m))
        # Hovering at the last point keeps the mission running until the drone goes back to item 1.
        items.append(_mission_item(len(items), NAV_LOITER_UNLIM, point["lat"], point["lon"], altitude_m))
        await self.drone.mission_raw.upload_mission(items)
        await self._set_current_item(2)
        await self._capture_observation("executing")
        while self._mission_current < len(items) - 1:
            await asyncio.sleep(ROUTE_OBSERVATION_INTERVAL_S)
            if not self.route_active:
                return
            if not self.autonomy_allowed:
                await self._set_current_item(1)
                await self._capture_observation("interrupted_by_pilot")
                return
            await self._capture_observation("executing")
        await self._set_current_item(1)
        await self._capture_observation("completed")

    async def _stop_route(self, route_state) -> None:
        await self._set_current_item(1)
        await self._capture_observation(route_state)


class RouteStoppingQueue(Queue):
    """Telegram task queue: a new task ends the active route, so the agent plans the new task at once."""

    def __init__(self, drone_bridge):
        super().__init__()
        self.drone_bridge = drone_bridge

    def put(self, item, *args, **kwargs):
        self.drone_bridge.stop_route("interrupted_by_new_task")
        super().put(item, *args, **kwargs)
