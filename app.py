from __future__ import annotations

import atexit
import ipaddress
import json
import os
import sqlite3
import socket
import threading
import tempfile
from contextlib import contextmanager
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from flask import Flask, Response, jsonify, render_template, request, send_from_directory
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import secure_filename

from gemini_vision import GeminiAnalyzer, GeminiVisionClient
from vision import CameraMonitor


ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
DATA_DIR = Path(os.getenv("DATA_DIR", str(ROOT / "data")))
DATABASE = DATA_DIR / "monitor.db"
ZONES_FILE = DATA_DIR / "zones.json"
MAX_VIDEO_UPLOAD_BYTES = 100 * 1024 * 1024
VIDEO_MIME_TYPES = {
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".avi": "video/x-msvideo",
}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_VIDEO_UPLOAD_BYTES
monitor = CameraMonitor()
zones_lock = threading.Lock()
gemini = GeminiAnalyzer(lambda items, occurred_at: record_observations(items, occurred_at))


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
            CREATE TABLE IF NOT EXISTS video_analyses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL,
                analyzed_at TEXT NOT NULL,
                summary TEXT NOT NULL,
                events_json TEXT NOT NULL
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


def save_video_analysis(filename: str, analysis: dict) -> dict:
    analyzed_at = datetime.now().astimezone().isoformat(timespec="seconds")
    events_json = json.dumps(analysis["events"], ensure_ascii=False)
    with connect_database() as connection:
        cursor = connection.execute(
            "INSERT INTO video_analyses (filename, analyzed_at, summary, events_json) "
            "VALUES (?, ?, ?, ?)",
            (filename, analyzed_at, analysis["summary"], events_json),
        )
        analysis_id = cursor.lastrowid
    return {
        "id": analysis_id,
        "filename": filename,
        "analyzed_at": analyzed_at,
        **analysis,
    }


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


@app.get("/api/mobile-link")
def mobile_link():
    base_url = f"http://{local_network_ip()}:{os.getenv('PORT', '5000')}"
    return jsonify({
        "url": f"{base_url}/mobile",
    })


@app.get("/")
def home():
    return render_template("index.html")


@app.get("/mobile")
def mobile():
    return render_template("mobile.html")


@app.get("/service-worker.js")
def service_worker():
    response = send_from_directory(
        ROOT / "static",
        "service-worker.js",
        mimetype="application/javascript",
    )
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.errorhandler(RequestEntityTooLarge)
def request_too_large(_error):
    return jsonify({"error": "O vídeo excede o limite de 100 MB."}), 413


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
        video_analyses = connection.execute(
            "SELECT id, filename, analyzed_at, summary, events_json "
            "FROM video_analyses ORDER BY id DESC LIMIT 10"
        ).fetchall()
    return jsonify({
        "camera": monitor.status(),
        "gemini": gemini.status(),
        "zones": zones,
        "events": [dict(row) for row in rows],
        "observations": [dict(row) for row in observations],
        "video_analyses": [
            {
                "id": row["id"],
                "filename": row["filename"],
                "analyzed_at": row["analyzed_at"],
                "summary": row["summary"],
                "events": json.loads(row["events_json"]),
            }
            for row in video_analyses
        ],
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


@app.post("/api/camera/mobile")
def set_mobile_camera():
    try:
        address = ipaddress.ip_address(request.remote_addr or "")
    except ValueError:
        address = None
    if (
        isinstance(address, ipaddress.IPv6Address)
        and address.ipv4_mapped is not None
    ):
        address = address.ipv4_mapped
    if (
        not isinstance(address, ipaddress.IPv4Address)
        or not address.is_private
        or address.is_loopback
        or address.is_link_local
    ):
        return jsonify({
            "error": "Não foi possível detectar o IP privado do celular. "
            "Abra o painel pela mesma rede Wi-Fi."
        }), 400

    source = f"http://{address.compressed}:8080/video"
    monitor.start(source, record_movement)
    return jsonify({"message": "Conectando à câmera deste celular."}), 202


@app.post("/api/camera/stop")
def stop_camera():
    monitor.stop()
    return jsonify({"message": "Câmera desconectada."})


@app.post("/api/videos/analyze")
def analyze_video():
    if not os.getenv("GEMINI_API_KEY"):
        return jsonify({"error": "Configure GEMINI_API_KEY no arquivo .env para analisar vídeos."}), 503

    video = request.files.get("video")
    if video is None or not video.filename:
        return jsonify({"error": "Selecione um vídeo para analisar."}), 400
    extension = Path(video.filename).suffix.lower()
    mime_type = VIDEO_MIME_TYPES.get(extension)
    if mime_type is None:
        return jsonify({"error": "Formato não suportado. Use MP4, MOV, WEBM ou AVI."}), 415

    filename = secure_filename(Path(video.filename).name) or f"video{extension}"
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=extension, delete=False) as temporary_file:
            temporary_path = Path(temporary_file.name)
            video.save(temporary_file)

        with zones_lock:
            zones = list(load_zones())
        analysis = GeminiVisionClient(
            os.environ["GEMINI_API_KEY"],
            os.getenv("GEMINI_MODEL"),
        ).analyze_video(temporary_path, mime_type, zones)
        return jsonify(save_video_analysis(filename, analysis)), 200
    except (OSError, RuntimeError, TimeoutError, ValueError) as error:
        return jsonify({"error": str(error)}), 502
    except Exception as error:
        app.logger.exception("Falha ao analisar vídeo com Gemini")
        return jsonify({
            "error": f"A análise do vídeo falhou ({type(error).__name__}). Confira a chave, o modelo e a conexão.",
        }), 502
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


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
    address = local_network_ip()
    print(f"Painel local: http://{address}:{port}/")
    print(f"Acesso para celular (mesma rede Wi-Fi): http://{address}:{port}/mobile")
    app.run(host=address, port=port, threaded=True)
