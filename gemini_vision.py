from __future__ import annotations

import base64
import json
import os
import queue
import threading
import time
from datetime import datetime

import cv2


MODEL_DEFAULT = "gemini-3.6-flash"
ANALYSIS_INTERVAL_SECONDS = 15
MAX_IMAGE_DIMENSION = 1280

RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "location": {"type": "string"},
                    "quantity": {"type": "integer"},
                    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                },
                "required": ["name", "location", "quantity", "confidence"],
            },
        },
    },
    "required": ["items"],
}


def parse_items(output_text: str, zones: list[dict]) -> list[dict]:
    result = json.loads(output_text)
    if not isinstance(result, dict) or not isinstance(result.get("items"), list):
        raise ValueError("A resposta do Gemini não contém uma lista de itens.")

    zone_names = {zone["name"] for zone in zones}
    items = []
    for item in result["items"][:50]:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        location = item.get("location")
        quantity = item.get("quantity")
        confidence = item.get("confidence")
        if (
            not isinstance(name, str) or not name.strip()
            or not isinstance(location, str)
            or not isinstance(quantity, int) or isinstance(quantity, bool)
            or quantity < 1 or quantity > 999
            or confidence not in {"high", "medium", "low"}
        ):
            continue
        location = location.strip()
        if location not in zone_names and location != "Não identificado":
            location = "Não identificado"
        items.append({
            "name": name.strip()[:100],
            "location": location,
            "quantity": quantity,
            "confidence": confidence,
        })
    return items


class GeminiVisionClient:
    def __init__(self, api_key: str, model: str = MODEL_DEFAULT):
        from google import genai

        self._client = genai.Client(api_key=api_key)
        self._model = model

    @staticmethod
    def _resize(frame):
        height, width = frame.shape[:2]
        longest_side = max(width, height)
        if longest_side <= MAX_IMAGE_DIMENSION:
            return frame
        scale = MAX_IMAGE_DIMENSION / longest_side
        return cv2.resize(
            frame,
            (round(width * scale), round(height * scale)),
            interpolation=cv2.INTER_AREA,
        )

    def identify(self, frame, zones: list[dict]) -> list[dict]:
        frame = self._resize(frame)
        ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 78])
        if not ok:
            raise RuntimeError("Não foi possível preparar a imagem para análise.")

        zone_description = [
            {
                "name": zone["name"],
                "x": round(zone["x"], 3),
                "y": round(zone["y"], 3),
                "width": round(zone["w"], 3),
                "height": round(zone["h"], 3),
            }
            for zone in zones
        ]
        prompt = (
            "Analise esta imagem fixa de uma distribuidora de alimentos. Liste os "
            "produtos ou volumes de mercadoria que estejam claramente visíveis. "
            "Não identifique pessoas. Se o rótulo não estiver legível, use uma "
            "descrição visual genérica e reduza a confiança; não invente marca, "
            "SKU ou produto. Agrupe itens semelhantes na mesma área e estime a "
            "quantidade visível. Atribua cada item à área que contém seu centro "
            "visual, usando somente um dos nomes fornecidos. Se não estiver em "
            "uma área cadastrada, use exatamente 'Não identificado'. Se não "
            "houver mercadoria identificável, retorne items vazio. Confiança "
            "deve ser high, medium ou low.\n"
            f"Áreas nomeadas (coordenadas normalizadas x/y/largura/altura): "
            f"{json.dumps(zone_description, ensure_ascii=False)}"
        )
        interaction = self._client.interactions.create(
            model=self._model,
            store=False,
            input=[
                {"type": "text", "text": prompt},
                {
                    "type": "image",
                    "data": base64.b64encode(encoded.tobytes()).decode("ascii"),
                    "mime_type": "image/jpeg",
                },
            ],
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": RESPONSE_SCHEMA,
            },
        )
        if not interaction.output_text:
            raise ValueError("O Gemini retornou uma resposta vazia.")
        return parse_items(interaction.output_text, zones)


class GeminiAnalyzer:
    def __init__(
        self,
        on_change,
        api_key: str | None = None,
        model: str | None = None,
        client_factory=GeminiVisionClient,
    ):
        self._on_change = on_change
        self._api_key = (api_key if api_key is not None else os.getenv("GEMINI_API_KEY", "")).strip()
        self._model = (model or os.getenv("GEMINI_MODEL", MODEL_DEFAULT)).strip()
        self._client_factory = client_factory
        self._lock = threading.Lock()
        self._queue: queue.Queue = queue.Queue(maxsize=1)
        self._stop_event = threading.Event()
        self._items = []
        self._last_analysis = None
        self._last_signature = None
        self._status = (
            {"state": "ready", "message": "Aguardando a câmera."}
            if self._api_key
            else {
                "state": "not_configured",
                "message": "Configure GEMINI_API_KEY para ativar a identificação.",
            }
        )
        self._thread = None
        if self._api_key:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def status(self) -> dict:
        with self._lock:
            return {
                **self._status,
                "model": self._model if self._api_key else None,
                "last_analysis": self._last_analysis,
                "items": list(self._items),
            }

    def submit(self, frame, zones: list[dict]) -> None:
        if not self._api_key or self._stop_event.is_set():
            return
        now = time.monotonic()
        if now - getattr(self, "_last_submitted", 0) < ANALYSIS_INTERVAL_SECONDS:
            return
        self._last_submitted = now
        task = (frame.copy(), list(zones))
        try:
            self._queue.put_nowait(task)
        except queue.Full:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            self._queue.put_nowait(task)
        with self._lock:
            self._status = {"state": "analyzing", "message": "Analisando imagem com Gemini."}

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass

    def _run(self) -> None:
        try:
            client = self._client_factory(self._api_key, self._model)
        except Exception as error:
            with self._lock:
                self._status = {
                    "state": "error",
                    "message": f"Não foi possível iniciar o cliente Gemini ({type(error).__name__}).",
                }
            return

        while not self._stop_event.is_set():
            try:
                task = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if task is None:
                break
            frame, zones = task
            try:
                items = client.identify(frame, zones)
            except Exception as error:
                with self._lock:
                    self._status = {
                        "state": "error",
                        "message": f"Falha na análise Gemini ({type(error).__name__}); verifique chave, modelo e conexão.",
                    }
                continue

            occurred_at = datetime.now().astimezone().isoformat(timespec="seconds")
            signature = tuple(sorted(
                (item["name"], item["location"], item["quantity"], item["confidence"])
                for item in items
            ))
            if signature != self._last_signature:
                try:
                    self._on_change(items, occurred_at)
                except Exception as error:
                    with self._lock:
                        self._status = {
                            "state": "error",
                            "message": f"Falha ao salvar a análise Gemini ({type(error).__name__}).",
                        }
                    continue
                self._last_signature = signature
            with self._lock:
                self._items = items
                self._last_analysis = occurred_at
                self._status = {"state": "online", "message": "Identificação Gemini atualizada."}
