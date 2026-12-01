from __future__ import annotations

import os
import secrets
import string
import threading
import time
from copy import deepcopy
from datetime import datetime, timezone

from flask import Flask, jsonify, request, send_from_directory

app = Flask(__name__, static_folder=".", static_url_path="")
app.config["JSON_SORT_KEYS"] = False

# In-memory rooms are suitable for local testing. Use Redis/database storage
# before deploying multiple server workers or expecting rooms to survive restarts.
rooms: dict[str, dict] = {}
rooms_lock = threading.RLock()
ROOM_TTL_SECONDS = 60 * 60 * 6


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def make_room_code() -> str:
    alphabet = string.ascii_uppercase + string.digits
    while True:
        code = "".join(secrets.choice(alphabet) for _ in range(6))
        if code not in rooms:
            return code


def public_room(room: dict, player_id: str | None = None) -> dict:
    return {
        "room_code": room["code"],
        "status": room["status"],
        "players": [
            {"name": p["name"], "role": p["role"], "connected": p["connected"]}
            for p in room["players"].values()
        ],
        "your_player_id": player_id,
        "state": deepcopy(room["state"]),
        "updated_at": room["updated_at"],
    }


def cleanup_rooms() -> None:
    cutoff = time.time() - ROOM_TTL_SECONDS
    expired = [
        code for code, room in rooms.items()
        if room["updated_epoch"] < cutoff
    ]
    for code in expired:
        rooms.pop(code, None)


@app.get("/")
def home():
    return send_from_directory(".", "index.html")


@app.get("/api/health")
def health():
    return jsonify({"ok": True, "service": "Aadu Puli Aattam API", "time": now_iso()})


@app.post("/api/rooms")
def create_room():
    body = request.get_json(silent=True) or {}
    name = str(body.get("name", "Player 1")).strip()[:24] or "Player 1"
    player_id = secrets.token_urlsafe(18)

    with rooms_lock:
        cleanup_rooms()
        code = make_room_code()
        room = {
            "code": code,
            "status": "waiting",
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "updated_epoch": time.time(),
            "players": {
                player_id: {
                    "name": name,
                    "role": "tiger",
                    "connected": True,
                    "last_seen": time.time(),
                }
            },
            "state": {
                "turn": "tiger",
                "phase": "setup",
                "board": {},
                "moves": [],
                "winner": None,
                "message": "Waiting for the second player",
                "revision": 0,
            },
        }
        rooms[code] = room
        return jsonify({"ok": True, **public_room(room, player_id)}), 201


@app.post("/api/rooms/<code>/join")
def join_room(code: str):
    body = request.get_json(silent=True) or {}
    name = str(body.get("name", "Player 2")).strip()[:24] or "Player 2"
    code = code.upper()
    player_id = secrets.token_urlsafe(18)

    with rooms_lock:
        cleanup_rooms()
        room = rooms.get(code)
        if not room:
            return jsonify({"ok": False, "error": "Room not found or expired"}), 404
        if len(room["players"]) >= 2:
            return jsonify({"ok": False, "error": "Room is full"}), 409
        if room["status"] == "finished":
            return jsonify({"ok": False, "error": "This game has already finished"}), 409

        room["players"][player_id] = {
            "name": name,
            "role": "goat",
            "connected": True,
            "last_seen": time.time(),
        }
        room["status"] = "playing"
        room["updated_at"] = now_iso()
        room["updated_epoch"] = time.time()
        room["state"]["message"] = "Both players joined. Game ready."
        room["state"]["revision"] += 1
        return jsonify({"ok": True, **public_room(room, player_id)})


@app.get("/api/rooms/<code>")
def get_room(code: str):
    player_id = request.args.get("player_id", "")
    with rooms_lock:
        room = rooms.get(code.upper())
        if not room:
            return jsonify({"ok": False, "error": "Room not found or expired"}), 404
        player = room["players"].get(player_id)
        if player:
            player["last_seen"] = time.time()
            player["connected"] = True
        return jsonify({"ok": True, **public_room(room, player_id if player else None)})


@app.post("/api/rooms/<code>/move")
def submit_move(code: str):
    body = request.get_json(silent=True) or {}
    player_id = str(body.get("player_id", ""))
    move = body.get("move")

    if not isinstance(move, dict):
        return jsonify({"ok": False, "error": "Move must be a JSON object"}), 400

    with rooms_lock:
        room = rooms.get(code.upper())
        if not room:
            return jsonify({"ok": False, "error": "Room not found or expired"}), 404
        player = room["players"].get(player_id)
        if not player:
            return jsonify({"ok": False, "error": "You are not a member of this room"}), 403
        if room["status"] != "playing":
            return jsonify({"ok": False, "error": "Waiting for another player or game is finished"}), 409
        if room["state"]["winner"]:
            return jsonify({"ok": False, "error": "Game is already finished"}), 409

        role = player["role"]
        if role != room["state"]["turn"]:
            return jsonify({"ok": False, "error": "It is not your turn"}), 409

        # The server records the move and advances the turn. The game client
        # must send a complete, already rule-checked move object. A later
        # rules-engine integration should validate board geometry and captures
        # here before accepting the move.
        required = ("from", "to", "piece")
        if any(key not in move for key in required):
            return jsonify({"ok": False, "error": "Move needs from, to and piece"}), 400
        if move["piece"] != role:
            return jsonify({"ok": False, "error": "Your player cannot move that piece"}), 403

        safe_move = {
            "from": move["from"],
            "to": move["to"],
            "piece": role,
            "capture": move.get("capture"),
            "at": now_iso(),
            "by": player["name"],
        }
        room["state"]["moves"].append(safe_move)
        room["state"]["board"] = body.get("board", room["state"]["board"])
        room["state"]["turn"] = "goat" if role == "tiger" else "tiger"
        room["state"]["revision"] += 1
        room["state"]["message"] = f"{player['name']} moved"
        if body.get("winner") in ("tiger", "goat"):
            room["state"]["winner"] = body["winner"]
            room["state"]["message"] = f"{body['winner'].title()} wins"
            room["status"] = "finished"

        room["updated_at"] = now_iso()
        room["updated_epoch"] = time.time()
        return jsonify({"ok": True, **public_room(room, player_id)})


@app.post("/api/rooms/<code>/leave")
def leave_room(code: str):
    body = request.get_json(silent=True) or {}
    player_id = str(body.get("player_id", ""))
    with rooms_lock:
        room = rooms.get(code.upper())
        if not room:
            return jsonify({"ok": False, "error": "Room not found"}), 404
        player = room["players"].get(player_id)
        if not player:
            return jsonify({"ok": False, "error": "Player not found"}), 404
        player["connected"] = False
        room["updated_at"] = now_iso()
        room["updated_epoch"] = time.time()
        room["state"]["revision"] += 1
        return jsonify({"ok": True, "message": "Player marked as disconnected"})


@app.errorhandler(404)
def not_found(_error):
    return jsonify({"ok": False, "error": "Not found"}), 404


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
