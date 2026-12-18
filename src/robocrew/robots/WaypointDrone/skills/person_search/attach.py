"""Person search skill: a local person detector plugged into the drone bridge's route observations.

YOLOX-tiny (Apache-2.0, COCO person class) runs on OpenVINO over native-scale tiles of the full front frame,
so distant people keep their size in pixels. Download the model once:
  wget -P ~/models https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_tiny.onnx
"""

import base64
from pathlib import Path

import cv2
import numpy as np
import openvino as ov

MODEL_PATH = Path.home() / "models/yolox_tiny.onnx"
TILE_PX = 416
# A distant person is about 25-40 px tall at full resolution; this overlap keeps one whole in a single tile.
MIN_TILE_OVERLAP_PX = 32
SCORE_THRESHOLD = 0.3
MAX_CROPS = 4
CROP_PX = 256


def _tile_starts(length):
    count = int(np.ceil((length - TILE_PX) / (TILE_PX - MIN_TILE_OVERLAP_PX))) + 1
    return np.linspace(0, length - TILE_PX, count).astype(int)


class PersonDetector:
    def __init__(self, model_path):
        self.model = ov.Core().compile_model(str(model_path), "CPU")
        # YOLOX outputs grid-relative boxes for strides 8, 16 and 32.
        grids, strides = [], []
        for stride in (8, 16, 32):
            n = TILE_PX // stride
            xv, yv = np.meshgrid(np.arange(n), np.arange(n))
            grids.append(np.stack((xv, yv), 2).reshape(-1, 2))
            strides.append(np.full((n * n, 1), stride))
        self.grids, self.strides = np.concatenate(grids), np.concatenate(strides)

    def __call__(self, frame):
        """Crops around the most likely people in a BGR frame, as {"image_b64", "label"} dicts."""
        boxes = np.concatenate([
            self._detect_tile(frame, x, y) for y in _tile_starts(frame.shape[0]) for x in _tile_starts(frame.shape[1])
        ])
        if not len(boxes):
            return []
        # Tiles overlap, so one person can be found twice.
        keep = cv2.dnn.NMSBoxes(
            np.column_stack([boxes[:, :2], boxes[:, 2:4] - boxes[:, :2]]).tolist(), boxes[:, 4].tolist(),
            SCORE_THRESHOLD, 0.45,
        )
        best = boxes[np.array(keep).reshape(-1)]
        best = best[np.argsort(-best[:, 4])][:MAX_CROPS]
        return [_crop(frame, box, number) for number, box in enumerate(best, 1)]

    def _detect_tile(self, frame, x, y):
        tile = frame[y : y + TILE_PX, x : x + TILE_PX]
        out = self.model(tile.transpose(2, 0, 1)[None].astype(np.float32))[0][0]
        centre = (out[:, :2] + self.grids) * self.strides + (x, y)
        size = np.exp(out[:, 2:4]) * self.strides
        score = out[:, 4] * out[:, 5]  # objectness x person class
        keep = score > SCORE_THRESHOLD
        return np.concatenate([centre - size / 2, centre + size / 2, score[:, None]], 1)[keep]


def _crop(frame, box, number):
    """The candidate with some surroundings, so a person can be told from a bush or a post."""
    x1, y1, x2, y2, score = box
    half = max(x2 - x1, y2 - y1, 32) * 2
    cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
    left, top = int(max(cx - half, 0)), int(max(cy - half, 0))
    right, bottom = int(min(cx + half, frame.shape[1])), int(min(cy + half, frame.shape[0]))
    crop = frame[top:bottom, left:right].copy()
    cv2.rectangle(crop, (int(x1) - left, int(y1) - top), (int(x2) - left, int(y2) - top), (0, 0, 255), 1)
    scale = CROP_PX / max(crop.shape[:2])
    crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    jpeg = cv2.imencode(".jpg", crop, [cv2.IMWRITE_JPEG_QUALITY, 90])[1]
    return {"image_b64": base64.b64encode(jpeg).decode(), "label": f"Candidate {number}, detector score {score:.2f}:"}


def attach(drone_bridge):
    """Plugs the detector into the drone bridge once, however many agents load the skill."""
    if drone_bridge.frame_analyzer is None:
        drone_bridge.frame_analyzer = PersonDetector(MODEL_PATH)
