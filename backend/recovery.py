import json
import os
import re
import shutil
import time

from flask import Blueprint, jsonify, request, send_file

from backend.paths import RECORDINGS_DIR

# A recording only exists in the browser's memory until Stop is pressed, so
# a quit, crash or force quit used to lose the whole meeting. The page now
# streams each few seconds of audio here as it records; a normal finish
# deletes the copy once the transcript is in, and anything still here at the
# next launch is an unfinished recording that can be recovered.
IN_PROGRESS_DIR = os.path.join(RECORDINGS_DIR, "in-progress")
TRACKS = ("main", "mic", "system")
SESSION_RE = re.compile(r"^\d{10,16}$")
# Anything smaller than this holds no usable speech (a click of Record and
# an immediate Stop), so it's cleaned up silently instead of offered.
MIN_USEFUL_BYTES = 30_000

bp = Blueprint("recovery", __name__)


def _session_dir(session):
    if not SESSION_RE.match(session or ""):
        return None
    return os.path.join(IN_PROGRESS_DIR, session)


def _track_path(session_dir, track):
    return os.path.join(session_dir, f"{track}.webm") if track in TRACKS else None


@bp.route("/api/recording/chunk", methods=["POST"])
def api_recording_chunk():
    session_dir = _session_dir(request.args.get("session", ""))
    path = _track_path(session_dir, request.args.get("track", "")) if session_dir else None
    if not path:
        return jsonify({"error": "bad session or track"}), 400
    os.makedirs(session_dir, exist_ok=True)
    with open(path, "ab") as f:
        f.write(request.get_data())
    return jsonify({"ok": True})


@bp.route("/api/recording/failed", methods=["POST"])
def api_recording_failed():
    """Remember why a transcription failed, so the list can show a failed
    recording differently from one that was cut off. The audio stays on disk
    either way until a transcript exists."""
    data = request.get_json(silent=True) or {}
    session_dir = _session_dir(str(data.get("session", "")))
    if not session_dir or not os.path.isdir(session_dir):
        return jsonify({"ok": False})
    with open(os.path.join(session_dir, "failed.json"), "w") as f:
        json.dump({"reason": str(data.get("reason", ""))[:300]}, f)
    return jsonify({"ok": True})


@bp.route("/api/recording/unfinished", methods=["GET"])
def api_recording_unfinished():
    found = []
    if os.path.isdir(IN_PROGRESS_DIR):
        for session in sorted(os.listdir(IN_PROGRESS_DIR)):
            session_dir = _session_dir(session)
            if not session_dir or not os.path.isdir(session_dir):
                continue
            main = os.path.join(session_dir, "main.webm")
            size = os.path.getsize(main) if os.path.exists(main) else 0
            if size < MIN_USEFUL_BYTES:
                shutil.rmtree(session_dir, ignore_errors=True)
                continue
            started_ms = int(session)
            # The last chunk's write time marks when the recording stopped
            # arriving, so it doubles as the recorded length.
            seconds = max(0, int(os.path.getmtime(main) - started_ms / 1000))
            failure = None
            try:
                with open(os.path.join(session_dir, "failed.json")) as f:
                    failure = json.load(f).get("reason") or "Transcription failed"
            except Exception:
                pass
            found.append(
                {
                    "session": session,
                    "failure": failure,
                    "started_at": started_ms,
                    "seconds": seconds,
                    "tracks": [t for t in TRACKS if os.path.exists(_track_path(session_dir, t))],
                }
            )
    return jsonify({"recordings": found})


@bp.route("/api/recording/file", methods=["GET"])
def api_recording_file():
    session_dir = _session_dir(request.args.get("session", ""))
    path = _track_path(session_dir, request.args.get("track", "")) if session_dir else None
    if not path or not os.path.exists(path):
        return jsonify({"error": "not found"}), 404
    return send_file(path, mimetype="audio/webm")


@bp.route("/api/recording/discard", methods=["POST"])
def api_recording_discard():
    data = request.get_json(silent=True) or {}
    session_dir = _session_dir(str(data.get("session", "")))
    if not session_dir:
        return jsonify({"error": "bad session"}), 400
    shutil.rmtree(session_dir, ignore_errors=True)
    return jsonify({"ok": True})
