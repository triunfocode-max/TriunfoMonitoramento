from __future__ import annotations

import math


class MovementTracker:
    def __init__(self, max_distance: float = 0.2, max_age: float = 1.5):
        self.max_distance = max_distance
        self.max_age = max_age
        self._tracks: dict[int, dict] = {}
        self._next_id = 1

    @staticmethod
    def _zone_at(x: float, y: float, zones: list[dict]) -> str | None:
        for zone in zones:
            if (
                zone["x"] <= x <= zone["x"] + zone["w"]
                and zone["y"] <= y <= zone["y"] + zone["h"]
            ):
                return zone["name"]
        return None

    def update(
        self,
        detections: list[tuple[float, float]],
        zones: list[dict],
        now: float,
    ) -> list[dict]:
        self._tracks = {
            track_id: track for track_id, track in self._tracks.items()
            if now - track["seen"] <= self.max_age
        }

        pairs = []
        for detection_index, (x, y) in enumerate(detections):
            for track_id, track in self._tracks.items():
                distance = math.hypot(x - track["x"], y - track["y"])
                if distance <= self.max_distance:
                    pairs.append((distance, detection_index, track_id))
        pairs.sort()

        matched_detections = set()
        matched_tracks = set()
        assignments = {}
        for _, detection_index, track_id in pairs:
            if detection_index not in matched_detections and track_id not in matched_tracks:
                assignments[detection_index] = track_id
                matched_detections.add(detection_index)
                matched_tracks.add(track_id)

        events = []
        for index, (x, y) in enumerate(detections):
            track_id = assignments.get(index)
            if track_id is None:
                track_id = self._next_id
                self._next_id += 1
                self._tracks[track_id] = {
                    "x": x,
                    "y": y,
                    "seen": now,
                    "zone": None,
                }

            track = self._tracks[track_id]
            zone = self._zone_at(x, y, zones)
            if zone is not None and zone != track["zone"]:
                events.append({
                    "item_id": track_id,
                    "source": track["zone"] or "Fora das áreas",
                    "destination": zone,
                })
                track["zone"] = zone
            track.update(x=x, y=y, seen=now)
        return events
