from __future__ import annotations

import atexit
import hmac
import ipaddress
import json
import os
import secrets
import sqlite3
import socket
import threading
from contextlib import contextmanager
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import cv2
import numpy as np
from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, request, session
from werkzeug.exceptions import RequestEntityTooLarge

from gemini_vision import GeminiAnalyzer
from vision import CameraMonitor


ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
DATA_DIR = Path(os.getenv("DATA_DIR", str(ROOT / "data")))
DATABASE = DATA_DIR / "monitor.db"
ZONES_FILE = DATA_DIR / "zones.json"

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY") or secrets.token_bytes(32)
ACCESS_TOKEN = os.getenv("CAMERA_ACCESS_TOKEN") or secrets.token_urlsafe(24)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=bool(os.getenv("RENDER_EXTERNAL_URL")),
    MAX_CONTENT_LENGTH=1_000_000,
)
monitor = CameraMonitor()
zones_lock = threading.Lock()
gemini = GeminiAnalyzer(lambda items, occurred_at: record_observations(items, occurred_at))


@app.before_request
def require_session():
    if request.path.startswith("/api/") and request.endpoint != "authorize":
        if not session.get("authenticated"):
            return jsonify({"error": "Acesso restrito. Abra o link de acesso do painel."}), 401
    return None


@contextmanager
def connect_database() -> Iterator[sqlite3.Connection]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DATABASE)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize_database() -> None:
    with connect_database() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS movements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                occurred_at TEXT NOT NULL,
                item_id INTEGER NOT NULL,
                source TEXT NOT NULL,
                destination TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS gemini_observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                occurred_at TEXT NOT NULL,
                item_name TEXT NOT NULL,
                location TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                confidence TEXT NOT NULL
            )
            """
        )


def load_zones() -> list[dict]:
    try:
        with ZONES_FILE.open(encoding="utf-8") as file:
            zones = json.load(file)
        return validate_zones(zones)
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError, ValueError) as error:
        raise RuntimeError(f"Não foi possível carregar as áreas salvas: {error}") from error


def validate_zones(value: object) -> list[dict]:
    if not isinstance(value, list) or len(value) > 20:
        raise ValueError("Informe uma lista com no máximo 20 áreas.")

    zones = []
    names = set()
    for zone in value:
        if not isinstance(zone, dict):
            raise ValueError("Cada área precisa ter nome e retângulo.")
        name = zone.get("name")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 40:
            raise ValueError("O nome de cada área deve ter de 1 a 40 caracteres.")
        name = name.strip()
        if name.casefold() in names:
            raise ValueError("Os nomes das áreas precisam ser únicos.")
        names.add(name.casefold())

        try:
            x, y, width, height = (float(zone[key]) for key in ("x", "y", "w", "h"))
        except (KeyError, TypeError, ValueError):
            raise ValueError("Retângulo de área inválido.") from None
        if (
            x < 0 or y < 0 or width <= 0 or height <= 0
            or x + width > 1 or y + height > 1
        ):
            raise ValueError("As áreas devem ficar dentro da imagem.")
        zones.append({
            "id": str(zone.get("id", ""))[:64],
            "name": name,
            "x": x,
            "y": y,
            "w": width,
            "h": height,
        })
    return zones


def record_movement(event: dict) -> None:
    occurred_at = datetime.now().astimezone().isoformat(timespec="seconds")
    with connect_database() as connection:
        connection.execute(
            "INSERT INTO movements (occurred_at, item_id, source, destination) VALUES (?, ?, ?, ?)",
            (occurred_at, event["item_id"], event["source"], event["destination"]),
        )


def record_observations(items: list[dict], occurred_at: str) -> None:
    if not items:
        return
    with connect_database() as connection:
        connection.executemany(
            "INSERT INTO gemini_observations "
            "(occurred_at, item_name, location, quantity, confidence) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (
                    occurred_at,
                    item["name"],
                    item["location"],
                    item["quantity"],
                    item["confidence"],
                )
                for item in items
            ],
        )


def valid_camera_url(value: object) -> bool:
    if not isinstance(value, str) or len(value) > 2048:
        return False
    try:
        parsed = urlsplit(value.strip())
        address = ipaddress.ip_address(parsed.hostname or "")
    except ValueError:
        return False
    return (
        parsed.scheme in {"http", "https", "rtsp"}
        and address.is_private
        and parsed.username is None
        and parsed.password is None
    )


def local_network_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
            connection.connect(("192.0.2.1", 80))
            address = ipaddress.ip_address(connection.getsockname()[0])
        if address.is_private:
            return str(address)
    except OSError:
        pass
    return "127.0.0.1"


@app.post("/api/auth")
def authorize():
    payload = request.get_json(silent=True) or {}
    supplied_token = payload.get("token", "")
    if not isinstance(supplied_token, str) or not hmac.compare_digest(
        supplied_token, ACCESS_TOKEN
    ):
        return jsonify({"error": "Chave de acesso inválida."}), 401
    session.clear()
    session["authenticated"] = True
    return jsonify({"message": "Acesso autorizado."})


@app.get("/api/mobile-link")
def mobile_link():
    public_url = os.getenv("PUBLIC_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL")
    base_url = public_url.rstrip("/") if public_url else f"http://{local_network_ip()}:5000"
    return jsonify({
        "url": f"{base_url}/mobile#token={ACCESS_TOKEN}",
    })


@app.get("/")
def home():
    return render_template("index.html")


@app.get("/mobile")
def mobile():
    return render_template("mobile.html")


@app.errorhandler(RequestEntityTooLarge)
def request_too_large(_error):
    return jsonify({"error": "A imagem excede o limite de 1 MB."}), 413


@app.get("/api/state")
def state():
    with zones_lock:
        zones = list(load_zones())
    with connect_database() as connection:
        rows = connection.execute(
            "SELECT id, occurred_at, item_id, source, destination "
            "FROM movements ORDER BY id DESC LIMIT 50"
        ).fetchall()
        observations = connection.execute(
            "SELECT id, occurred_at, item_name, location, quantity, confidence "
            "FROM gemini_observations ORDER BY id DESC LIMIT 50"
        ).fetchall()
    return jsonify({
        "camera": monitor.status(),
        "gemini": gemini.status(),
        "zones": zones,
        "events": [dict(row) for row in rows],
        "observations": [dict(row) for row in observations],
    })


@app.post("/api/camera")
def set_camera():
    payload = request.get_json(silent=True) or {}
    source = payload.get("url", "").strip()
    if not valid_camera_url(source):
        return jsonify({
            "error": "Use o endereço HTTP/RTSP privado da câmera, por exemplo "
            "http://192.168.1.20:8080/video."
        }), 400
    monitor.start(source, record_movement)
    return jsonify({"message": "Conexão com a câmera iniciada."}), 202


@app.post("/api/camera/browser/start")
def start_browser_camera():
    monitor.start_browser(record_movement)
    return jsonify({"message": "Aguardando imagens da câmera do celular."}), 202


@app.post("/api/camera/browser/frame")
def submit_browser_camera_frame():
    if request.mimetype != "image/jpeg":
        return jsonify({"error": "Envie a imagem como image/jpeg."}), 415
    image_bytes = request.get_data(cache=False)
    if not image_bytes:
        return jsonify({"error": "A imagem enviada está vazia."}), 400
    frame = cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        return jsonify({"error": "Não foi possível decodificar a imagem."}), 400
    height, width = frame.shape[:2]
    if width > 1280 or height > 960:
        return jsonify({"error": "Reduza a resolução da câmera para no máximo 1280 × 960."}), 400

    result = monitor.submit_browser_frame(frame)
    if result == "inactive":
        return jsonify({"error": "Inicie a câmera do celular antes de enviar imagens."}), 409
    if result == "rate_limited":
        return jsonify({"error": "Aguarde antes de enviar outro quadro."}), 429
    return jsonify({"message": "Imagem recebida."}), 202


@app.post("/api/camera/browser/stop")
def stop_browser_camera():
    monitor.stop()
    return jsonify({"message": "Câmera desconectada."})


@app.post("/api/zones")
def set_zones():
    payload = request.get_json(silent=True) or {}
    try:
        zones = validate_zones(payload.get("zones"))
    except ValueError as error:
        return jsonify({"error": str(error)}), 400
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temporary_file = ZONES_FILE.with_suffix(".tmp")
    with zones_lock:
        temporary_file.write_text(json.dumps(zones, ensure_ascii=False), encoding="utf-8")
        temporary_file.replace(ZONES_FILE)
    monitor.set_zones(zones)
    return jsonify({"zones": zones})


@app.delete("/api/events")
def clear_events():
    with connect_database() as connection:
        connection.execute("DELETE FROM movements")
    return jsonify({"message": "Histórico apagado."})


@app.get("/api/video_feed")
def video_feed():
    return Response(
        monitor.frames(),
        mimetype="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-store"},
    )


initialize_database()
monitor.set_zones(load_zones())
monitor.set_gemini_analyzer(gemini)
atexit.register(monitor.stop)
atexit.register(gemini.stop)


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    if os.getenv("RENDER_EXTERNAL_URL"):
        address = os.getenv("PUBLIC_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL")
        print(f"Painel hospedado: {address}")
        app.run(host="0.0.0.0", port=port, threaded=True)
    else:
        address = local_network_ip()
        print(f"Painel local: http://{address}:{port}/#token={ACCESS_TOKEN}")
        print(f"Acesso para celular (mesma rede Wi-Fi): http://{address}:{port}/mobile#token={ACCESS_TOKEN}")
        app.run(host=address, port=port, threaded=True)
