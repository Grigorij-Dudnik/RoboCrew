"""Drawing primitives shared by robot map renderers."""

import base64
import math

import cv2
import numpy as np


def encode_map(image: np.ndarray) -> str:
    return base64.b64encode(cv2.imencode(".jpg", image)[1]).decode()


def draw_path(
    image: np.ndarray,
    points,
    color: tuple[int, int, int],
    thickness: int = 3,
) -> None:
    points = np.asarray(points, dtype=np.int32)
    if len(points) > 1:
        cv2.polylines(image, [points], False, color, thickness, cv2.LINE_AA)


def draw_heading_marker(
    image: np.ndarray,
    yaw: float,
    center: tuple[int, int] | None = None,
    color: tuple[int, int, int] = (0, 255, 255),
    length: int | None = None,
) -> None:
    center = center or (image.shape[1] // 2, image.shape[0] // 2)
    length = length or max(20, min(image.shape[:2]) // 25)
    tip = (
        int(round(center[0] + length * math.cos(yaw))),
        int(round(center[1] + length * math.sin(yaw))),
    )
    for radius, circle_color in ((9, (0, 0, 0)), (7, color)):
        cv2.circle(image, center, radius, circle_color, -1, cv2.LINE_AA)
    for line_color, width in (((0, 0, 0), 7), (color, 4)):
        cv2.arrowedLine(
            image, center, tip, line_color, width, cv2.LINE_AA, tipLength=0.35
        )


def draw_waypoints(
    image: np.ndarray,
    waypoints,
    *,
    start_index: int = 1,
    color: tuple[int, int, int] = (255, 0, 0),
) -> None:
    for index, (point, yaw) in enumerate(waypoints, start=start_index):
        cv2.circle(image, point, 6, color, 2, cv2.LINE_AA)
        if yaw is not None:
            tip = (
                int(round(point[0] + 20 * math.cos(yaw))),
                int(round(point[1] + 20 * math.sin(yaw))),
            )
            cv2.arrowedLine(
                image, point, tip, color, 3, cv2.LINE_AA, tipLength=0.35
            )
        cv2.putText(
            image, str(index), (point[0] + 7, point[1] - 7),
            cv2.FONT_HERSHEY_SIMPLEX, 0.45, color, 2, cv2.LINE_AA,
        )


def draw_normalized_grid(
    image: np.ndarray,
    color: tuple[int, int, int] = (255, 255, 255),
) -> None:
    height, width = image.shape[:2]
    overlay = image.copy()
    for index in range(1, 10):
        x = round(index * (width - 1) / 10)
        y = round(index * (height - 1) / 10)
        cv2.line(overlay, (x, 0), (x, height - 1), color, 1, cv2.LINE_AA)
        cv2.line(overlay, (0, y), (width - 1, y), color, 1, cv2.LINE_AA)
    image[:] = cv2.addWeighted(overlay, 0.45, image, 0.55, 0)
    for index in range(1, 10):
        x = round(index * (width - 1) / 10)
        y = round(index * (height - 1) / 10)
        for origin in ((x + 2, 15), (2, y - 2)):
            for text_color, thickness in (((0, 0, 0), 3), ((255, 255, 255), 1)):
                cv2.putText(
                    image, f".{index}", origin, cv2.FONT_HERSHEY_SIMPLEX,
                    0.4, text_color, thickness, cv2.LINE_AA,
                )


def draw_places(image: np.ndarray, places, to_pixels, colors) -> None:
    """Draw named points, lines and areas, each in its own color with its name beside it.
    to_pixels turns a place's points into image pixels."""
    occupied = []
    for index, place in enumerate(places):
        points = np.asarray(to_pixels(place["points"]), dtype=np.int32)
        if not len(points):
            continue
        # A place wholly off the map would leave its name floating at the edge.
        left, top = points.min(axis=0)
        right, bottom = points.max(axis=0)
        if right < 0 or bottom < 0 or left >= image.shape[1] or top >= image.shape[0]:
            continue
        color = colors[index % len(colors)]
        kind = place["type"]
        if kind == "point":
            cv2.circle(image, tuple(points[0]), 8, color, -1, cv2.LINE_AA)
        elif kind == "line":
            cv2.polylines(image, [points], False, color, 5, cv2.LINE_AA)
        elif kind == "area":
            fill = image.copy()
            cv2.fillPoly(fill, [points], color, cv2.LINE_AA)
            cv2.addWeighted(fill, 0.22, image, 0.78, 0, image)
            cv2.polylines(image, [points], True, color, 4, cv2.LINE_AA)
        else:
            continue
        anchor = tuple(
            points[0] if kind == "point" else points.mean(axis=0).astype(int)
        )
        _draw_label(
            image, str(place["name"]).upper(), anchor, occupied, color
        )


def _draw_label(image, text, anchor, occupied, color) -> None:
    """Place a readable label without covering labels already on the map."""
    font = cv2.FONT_HERSHEY_DUPLEX
    (text_width, text_height), baseline = cv2.getTextSize(text, font, 0.55, 1)
    width, height = text_width + 8, text_height + baseline + 8
    x, y = anchor
    left = min(max(x + 12, 5), max(5, image.shape[1] - width - 5))
    right = left + width
    tops = sorted(
        range(5, max(6, image.shape[0] - height - 4)),
        key=lambda top: abs(top - (y - height // 2)),
    )
    for top in tops:
        bottom = top + height
        if all(
            right <= other[0]
            or left >= other[2]
            or bottom <= other[1]
            or top >= other[3]
            for other in occupied
        ):
            break
    occupied.append((left - 3, top - 3, right + 3, bottom + 3))
    origin = (left + 4, top + 4 + text_height)
    for text_color, thickness in (
        ((0, 0, 0), 2),
        (color, 1),
    ):
        cv2.putText(
            image, text, origin, font, 0.55,
            text_color, thickness, cv2.LINE_AA,
        )
