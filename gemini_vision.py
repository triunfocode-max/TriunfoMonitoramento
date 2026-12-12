from __future__ import annotations

import base64
import json
import os
import queue
import re
import threading
import time
from datetime import datetime
from pathlib import Path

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
VIDEO_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "events": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "timestamp": {"type": "string"},
                    "description": {"type": "string"},
                    "items": RESPONSE_SCHEMA["properties"]["items"],
                },
                "required": ["timestamp", "description", "items"],
            },
        },
    },
    "required": ["summary", "events"],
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


def parse_video_analysis(output_text: str, zones: list[dict]) -> dict:
    result = json.loads(output_text)
    if not isinstance(result, dict):
        raise ValueError("A resposta do Gemini para o vídeo é inválida.")
    summary = result.get("summary")
    raw_events = result.get("events")
    if not isinstance(summary, str) or not isinstance(raw_events, list):
        raise ValueError("A resposta do Gemini não contém resumo e eventos.")

    events = []
    for event in raw_events[:30]:
        if not isinstance(event, dict):
            continue
        timestamp = event.get("timestamp")
        description = event.get("description")
        raw_items = event.get("items")
        if (
            not isinstance(timestamp, str)
            or not re.fullmatch(r"\d{2,}:\d{2}:\d{2}(?:\.\d{1,3})?", timestamp)
            or not isinstance(description, str)
            or not isinstance(raw_items, list)
        ):
            continue
        items = parse_items(json.dumps({"items": raw_items}), zones)
        events.append({
            "timestamp": timestamp,
            "description": description.strip()[:300],
            "items": items,
        })
    return {"summary": summary.strip()[:2000], "events": events}


class GeminiVisionClient:
    def __init__(self, api_key: str, model: str = MODEL_DEFAULT):
        from google import genai

        self._client = genai.Client(api_key=api_key)
        self._model = model or MODEL_DEFAULT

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

    def analyze_video(self, path: str | Path, mime_type: str, zones: list[dict]) -> dict:
        uploaded_file = None
        try:
            uploaded_file = self._client.files.upload(
                file=str(path),
                config={"mime_type": mime_type},
            )
            if not uploaded_file.name or not uploaded_file.uri:
                raise ValueError("O Gemini não retornou os dados do arquivo enviado.")

            deadline = time.monotonic() + 180
            while True:
                state = getattr(uploaded_file.state, "name", str(uploaded_file.state))
                if state == "ACTIVE":
                    break
                if state == "FAILED":
                    raise ValueError("O Gemini não conseguiu processar este vídeo.")
                if time.monotonic() >= deadline:
                    raise TimeoutError("O Gemini demorou demais para processar o vídeo.")
                time.sleep(2)
                uploaded_file = self._client.files.get(name=uploaded_file.name)

            zone_names = [zone["name"] for zone in zones]
            prompt = (
                "Analise o vídeo de monitoramento de uma distribuidora de alimentos. "
                "Resuma o que ocorre e liste até 30 momentos relevantes em que itens "
                "aparecem, são movimentados ou mudam de local. Para cada momento, "
                "informe timestamp no formato HH:MM:SS, descrição curta, itens visíveis, "
                "quantidade estimada e confiança (high, medium ou low). Não identifique "
                "pessoas nem invente marcas ou códigos; se o produto não estiver legível, "
                "use descrição genérica. Para o local, use um destes nomes de área apenas "
                "quando for possível reconhecer o contexto; caso contrário use exatamente "
                "'Não identificado'. Se não houver movimentações relevantes, retorne events "
                "vazio. Áreas cadastradas: "
                f"{json.dumps(zone_names, ensure_ascii=False)}"
            )
            interaction = self._client.interactions.create(
                model=self._model,
                store=False,
                input=[
                    {
                        "type": "video",
                        "uri": uploaded_file.uri,
                        "mime_type": mime_type,
                    },
                    {"type": "text", "text": prompt},
                ],
                response_format={
                    "type": "text",
                    "mime_type": "application/json",
                    "schema": VIDEO_RESPONSE_SCHEMA,
                },
            )
            if not interaction.output_text:
                raise ValueError("O Gemini retornou uma resposta vazia para o vídeo.")
            analysis = parse_video_analysis(interaction.output_text, zones)
        except Exception:
            if uploaded_file is not None and uploaded_file.name:
                try:
                    self._client.files.delete(name=uploaded_file.name)
                except Exception as cleanup_error:
                    raise RuntimeError(
                        "A análise do vídeo falhou e não foi possível remover o arquivo enviado ao Gemini."
                    ) from cleanup_error
            raise
        else:
            if uploaded_file is not None and uploaded_file.name:
                self._client.files.delete(name=uploaded_file.name)
        return analysis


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
