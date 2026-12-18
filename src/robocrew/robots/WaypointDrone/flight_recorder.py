"""Records the drone cameras and GPS track while the pilot keeps AUTO.

Each AUTO session writes <timestamp>_<camera>.mkv per camera and <timestamp>_gps.csv to the output folder;
leaving AUTO closes them. Camera pipelines share their frames through camera_record_branch, and the recorder
reads flight mode and position from the mavsdk_server that MavsdkDroneBridge starts on the default port.
"""

import asyncio
import csv
import shlex
import signal
import subprocess
import threading
from datetime import datetime
from pathlib import Path

from mavsdk import System
from mavsdk.telemetry import FlightMode

RECORD_CAPS = "video/x-raw,format=NV12,width=1280,height=720,framerate=30/1"
ENCODER = "openh264enc bitrate=8000000 complexity=low"


def camera_record_branch(socket_path: str) -> str:
    """Tee branch that shares raw camera frames with the recorder; frames are dropped while nothing records."""
    return f"queue leaky=downstream max-size-buffers=2 ! shmsink socket-path={socket_path} wait-for-connection=false sync=false"


class FlightRecorder:
    def __init__(self, camera_sockets: dict[str, str], output_dir, size=(1280, 720), fps=30):
        """size and fps describe the camera frames. Recordings are at most 1280 px wide,
        so the software video encoder stays cheap."""
        self.camera_sockets = camera_sockets
        self.caps = f"video/x-raw,format=NV12,width={size[0]},height={size[1]},framerate={fps}/1"
        width = min(size[0], 1280)
        self.record_caps = f"video/x-raw,width={width},height={size[1] * width // size[0]}"
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self._videos = []
        self._gps_file = None
        self._gps_writer = None
        threading.Thread(target=asyncio.run, args=(self._run(),), daemon=True).start()

    async def _run(self) -> None:
        drone = System(mavsdk_server_address="localhost", port=50051)
        await drone.connect()
        asyncio.ensure_future(self._record_gps(drone))
        async for flight_mode in drone.telemetry.flight_mode():
            in_auto = flight_mode == FlightMode.MISSION
            if in_auto and not self._videos:
                self._start()
            elif not in_auto and self._videos:
                self._stop()

    async def _record_gps(self, drone) -> None:
        async for position in drone.telemetry.position():
            if self._gps_writer:
                self._gps_writer.writerow([
                    datetime.now().isoformat(timespec="milliseconds"), position.latitude_deg,
                    position.longitude_deg, position.absolute_altitude_m, position.relative_altitude_m,
                ])

    def _start(self) -> None:
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        for name, socket_path in self.camera_sockets.items():
            pipeline = (
                f"shmsrc socket-path={socket_path} is-live=true do-timestamp=true ! {self.caps} ! queue ! "
                f"videoscale ! {self.record_caps} ! videoconvert ! video/x-raw,format=I420 ! {ENCODER} ! "
                "h264parse ! matroskamux ! "
                f"filesink location={self.output_dir / f'{stamp}_{name}.mkv'}"
            )
            self._videos.append(subprocess.Popen(
                ["gst-launch-1.0", "-e", *shlex.split(pipeline)], stdout=subprocess.DEVNULL,
            ))
        # Line buffering keeps every row on disk even if the process dies mid-flight.
        self._gps_file = open(self.output_dir / f"{stamp}_gps.csv", "w", newline="", buffering=1)
        self._gps_writer = csv.writer(self._gps_file)
        self._gps_writer.writerow(["time", "lat", "lon", "abs_alt_m", "rel_alt_m"])
        print(f"Recording started: {self.output_dir}/{stamp}_*")

    def _stop(self) -> None:
        # SIGINT makes gst-launch send EOS, so each file is closed cleanly.
        for video in self._videos:
            video.send_signal(signal.SIGINT)
        for video in self._videos:
            video.wait()
        self._videos = []
        self._gps_writer = None
        self._gps_file.close()
        print("Recording saved.")
