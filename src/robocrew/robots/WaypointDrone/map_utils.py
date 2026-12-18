"""Geographic path projection for drone map images."""

from __future__ import annotations

import base64
import json
import math
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np

from robocrew.core.map_rendering import (
    draw_heading_marker,
    draw_normalized_grid,
    draw_path,
    draw_places,
    draw_waypoints,
    encode_map,
)
from robocrew.robots.WaypointDrone.drone_bridge_common import DroneObservation


METERS_PER_DEGREE_LAT = 111_320.0
# Place colors stand out from the routes, the yellow drone marker and fields on satellite imagery.
PLACE_COLORS = ((214, 43, 255), (255, 229, 0), (255, 255, 255), (255, 123, 157))


def _decode_map(map_image_b64):
    return cv2.imdecode(
        np.frombuffer(base64.b64decode(map_image_b64), np.uint8),
        cv2.IMREAD_COLOR,
    )


def draw_normalized_grid_on_map(map_image_b64, grid_color=(255, 255, 255)):
    map_image = _decode_map(map_image_b64)
    draw_normalized_grid(map_image, grid_color)
    return encode_map(map_image)


def normalized_waypoints_to_gps(normalized_waypoints, center_gps, map_span_m):
    meters_per_degree_lon = METERS_PER_DEGREE_LAT * math.cos(
        math.radians(center_gps["lat"])
    )
    return [
        {
            "lat": center_gps["lat"]
            + (0.5 - normalized_waypoint["y"]) * map_span_m / METERS_PER_DEGREE_LAT,
            "lon": center_gps["lon"]
            + (normalized_waypoint["x"] - 0.5) * map_span_m / meters_per_degree_lon,
        }
        for normalized_waypoint in normalized_waypoints
    ]


def draw_flight_paths_on_map(
    map_image_b64,
    current_gps,
    map_span_m,
    flown_path_gps,
    planned_route_gps,
    yaw_rad=0.0,
    places=(),
):
    map_image = _decode_map(map_image_b64)
    meters_per_degree_lon = METERS_PER_DEGREE_LAT * math.cos(
        math.radians(current_gps["lat"])
    )

    def gps_path_to_pixels(gps_path):
        return np.array([
            (
                int(
                    map_image.shape[1] / 2
                    + (gps_point["lon"] - current_gps["lon"])
                    * meters_per_degree_lon
                    / map_span_m
                    * map_image.shape[1]
                ),
                int(
                    map_image.shape[0] / 2
                    - (gps_point["lat"] - current_gps["lat"])
                    * METERS_PER_DEGREE_LAT
                    / map_span_m
                    * map_image.shape[0]
                ),
            )
            for gps_point in gps_path
        ])

    draw_places(
        map_image, places,
        lambda points: gps_path_to_pixels([{"lat": lat, "lon": lon} for lat, lon in points]),
        PLACE_COLORS,
    )
    draw_path(
        map_image,
        gps_path_to_pixels(flown_path_gps),
        (40, 80, 255),
        5,
    )
    if planned_route_gps:
        planned_pixels = gps_path_to_pixels(planned_route_gps)
        draw_path(
            map_image,
            gps_path_to_pixels([current_gps, *planned_route_gps]),
            (255, 120, 40),
            5,
        )
        draw_waypoints(
            map_image,
            [(tuple(point), None) for point in planned_pixels],
            color=(255, 120, 40),
        )
    marker_length = max(3, min(map_image.shape[:2]) // 70) * 4
    draw_heading_marker(map_image, -yaw_rad, length=marker_length)
    return encode_map(map_image)


@dataclass
class FlightMapState:
    flown_path_gps: list[dict[str, float]] = field(default_factory=list)
    planned_route_gps: list[dict[str, float]] = field(default_factory=list)
    latest_observation: DroneObservation | None = None
    # Places saved by robocrew-map-places; read at every drawing, so changes show up in flight.
    places_file: Path | None = None

    def places(self) -> list[dict]:
        if self.places_file is None or not self.places_file.exists():
            return []
        return json.loads(self.places_file.read_text(encoding="utf-8"))["places"]

    def record_observation(self, flight_observation: DroneObservation) -> None:
        self.latest_observation = flight_observation
        current_gps = {
            "lat": flight_observation.gps["lat"],
            "lon": flight_observation.gps["lon"],
        }
        if not self.flown_path_gps or current_gps != self.flown_path_gps[-1]:
            self.flown_path_gps.append(current_gps)
        while (
            self.planned_route_gps
            and self._distance_m(current_gps, self.planned_route_gps[0])
            < 5.0
        ):
            self.planned_route_gps.pop(0)
        if flight_observation.route_state in {"completed", "stopped"}:
            self.planned_route_gps.clear()

    def set_planned_route_from_normalized_waypoints(
        self, normalized_waypoints
    ) -> list[dict[str, float]]:
        reference_observation = self.latest_observation
        self.planned_route_gps = normalized_waypoints_to_gps(
            normalized_waypoints,
            reference_observation.gps,
            reference_observation.map_span_m,
        )
        return list(self.planned_route_gps)

    def draw_flight_paths_on_map(self, flight_observation: DroneObservation) -> str:
        return draw_flight_paths_on_map(
            flight_observation.map_image_b64,
            flight_observation.gps,
            flight_observation.map_span_m,
            self.flown_path_gps,
            self.planned_route_gps,
            flight_observation.yaw_rad,
            self.places(),
        )

    @staticmethod
    def _distance_m(first_gps, second_gps):
        north = (second_gps["lat"] - first_gps["lat"]) * METERS_PER_DEGREE_LAT
        east = (
            (second_gps["lon"] - first_gps["lon"])
            * METERS_PER_DEGREE_LAT
            * math.cos(math.radians(first_gps["lat"]))
        )
        return math.hypot(north, east)
