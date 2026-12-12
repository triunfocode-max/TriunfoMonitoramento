from __future__ import annotations

import threading
import time

import cv2

from gemini_vision import GeminiAnalyzer
from tracker import MovementTracker


class CameraMonitor:
    def __init__(self):
        self._lock = threading.Lock()
        self._capture_lock = threading.Lock()
        self._browser_processing_lock = threading.Lock()
        self._capture = None
        self._thread = None
        self._frame = None
        self._zones = []
        self._status = {"state": "disconnected", "message": "Câmera não conectada."}
        self._stop_event = threading.Event()
        self._generation = 0
        self._gemini = None
        self._browser_mode = False
        self._browser_last_frame_at = None
        self._browser_frame_count = 0
        self._browser_subtractor = None
        self._browser_tracker = None
        self._browser_on_movement = None

    def status(self) -> dict:
        with self._lock:
            status = dict(self._status)
            browser_mode = self._browser_mode
            last_frame_at = self._browser_last_frame_at
        if browser_mode and last_frame_at is not None and time.monotonic() - last_frame_at > 10:
            return {
                "state": "disconnected",
                "message": "O celular parou de enviar imagens. Toque em iniciar câmera para reconectar.",
            }
        return status

    def set_gemini_analyzer(self, analyzer: GeminiAnalyzer) -> None:
        self._gemini = analyzer

    def set_zones(self, zones: list[dict]) -> None:
        with self._lock:
            self._zones = list(zones)

    def start(self, source: str, on_movement) -> None:
        self.stop()
        self._stop_event = threading.Event()
        with self._lock:
            self._generation += 1
            generation = self._generation
            self._frame = None
            self._status = {"state": "connecting", "message": "Conectando à câmera..."}
        self._thread = threading.Thread(
            target=self._run,
            args=(source, on_movement, self._stop_event, generation),
            daemon=True,
        )
        self._thread.start()

    def start_browser(self, on_movement) -> None:
        self.stop()
        with self._lock:
            self._browser_mode = True
            self._browser_last_frame_at = None
            self._browser_frame_count = 0
            self._browser_subtractor = cv2.createBackgroundSubtractorMOG2(
                history=300, varThreshold=28, detectShadows=True
            )
            self._browser_tracker = MovementTracker()
            self._browser_on_movement = on_movement
            self._status = {
                "state": "connecting",
                "message": "Aguardando imagens da câmera do celular...",
            }

    def submit_browser_frame(self, frame) -> str:
        with self._browser_processing_lock:
            with self._lock:
                if not self._browser_mode:
                    return "inactive"
                now = time.monotonic()
                if (
                    self._browser_last_frame_at is not None
                    and now - self._browser_last_frame_at < 0.5
                ):
                    return "rate_limited"
                self._browser_last_frame_at = now
                self._browser_frame_count += 1
                frame_count = self._browser_frame_count
                zones = list(self._zones)
                subtractor = self._browser_subtractor
                tracker = self._browser_tracker
                callback = self._browser_on_movement
                self._status = {"state": "online", "message": "Câmera do celular conectada."}

            height, width = frame.shape[:2]
            if self._gemini is not None:
                self._gemini.submit(frame, zones)
            detections = self._detect(frame, subtractor)
            if frame_count > 4:
                events = tracker.update(
                    [(x / width, y / height) for x, y in detections],
                    zones,
                    time.monotonic(),
                )
                for event in events:
                    callback(event)

            ok, encoded = cv2.imencode(".jpg", frame)
            if ok:
                with self._lock:
                    if self._browser_mode:
                        self._frame = encoded.tobytes()
            return "accepted"

    def stop(self) -> None:
        self._stop_event.set()
        with self._browser_processing_lock:
            with self._capture_lock:
                if self._capture is not None:
                    self._capture.release()
                    self._capture = None
            with self._lock:
                self._generation += 1
                self._frame = None
                self._browser_mode = False
                self._browser_last_frame_at = None
                self._browser_subtractor = None
                self._browser_tracker = None
                self._browser_on_movement = None
                self._status = {"state": "disconnected", "message": "Câmera desconectada."}

    def frames(self):
        while True:
            with self._lock:
                frame = self._frame
                state = self._status["state"]
            if frame is None:
                if state == "disconnected":
                    time.sleep(0.2)
                    continue
                time.sleep(0.1)
                continue
            yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + frame + b"\r\n"
            time.sleep(0.04)

    @staticmethod
    def _detect(frame, subtractor) -> list[tuple[float, float]]:
        mask = subtractor.apply(frame)
        _, mask = cv2.threshold(mask, 220, 255, cv2.THRESH_BINARY)
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel, iterations=1)
        mask = cv2.dilate(mask, kernel, iterations=2)
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        detections = []
        for contour in contours:
            if cv2.contourArea(contour) < 700:
                continue
            x, y, width, height = cv2.boundingRect(contour)
            detections.append((x + width / 2, y + height / 2))
        return detections

    def _run(
        self, source: str, on_movement, stop_event: threading.Event, generation: int
    ) -> None:
        capture = cv2.VideoCapture(source)
        with self._capture_lock:
            if not stop_event.is_set():
                self._capture = capture
        if not capture.isOpened():
            capture.release()
            with self._lock:
                if self._generation == generation:
                    self._status = {
                        "state": "error",
                        "message": "Não foi possível abrir o stream. Confira URL, rede e permissões.",
                    }
            return

        with self._lock:
            if self._generation == generation:
                self._status = {"state": "online", "message": "Câmera conectada."}

        subtractor = cv2.createBackgroundSubtractorMOG2(
            history=300, varThreshold=28, detectShadows=True
        )
        tracker = MovementTracker()
        frame_count = 0
        try:
            while not stop_event.is_set():
                ok, frame = capture.read()
                if stop_event.is_set():
                    break
                if not ok or frame is None:
                    with self._lock:
                        if self._generation == generation:
                            self._status = {
                                "state": "error",
                                "message": "O stream parou de enviar imagens. Verifique a câmera e a rede.",
                            }
                    break

                frame_count += 1
                height, width = frame.shape[:2]
                with self._lock:
                    zones = list(self._zones)

                if frame_count > 40:
                    if self._gemini is not None:
                        self._gemini.submit(frame, zones)
                    detections = self._detect(frame, subtractor)
                    for event in tracker.update(
                        [(x / width, y / height) for x, y in detections],
                        zones,
                        time.monotonic(),
                    ):
                        if not stop_event.is_set():
                            on_movement(event)

                ok, encoded = cv2.imencode(".jpg", frame)
                if ok and not stop_event.is_set():
                    with self._lock:
                        if self._generation == generation:
                            self._frame = encoded.tobytes()
        finally:
            capture.release()
            with self._capture_lock:
                if self._capture is capture:
                    self._capture = None
            if stop_event.is_set():
                with self._lock:
                    if self._generation == generation:
                        self._frame = None
                        self._status = {
                            "state": "disconnected",
                            "message": "Câmera desconectada.",
                        }
