import json
import os
import re
import subprocess
import tempfile
import threading

from flask import Blueprint, jsonify, request

from backend.paths import APP_SUPPORT_DIR

# Every finished meeting is kept as one small JSON file (title, summary,
# notes, transcript, where it was filed). No audio is stored here: the raw
# recording is deleted once the transcript exists.
MEETINGS_DIR = os.path.join(APP_SUPPORT_DIR, "meetings")
ID_RE = re.compile(r"^\d{10,16}$")
# What the page is allowed to write; anything else in the request is dropped.
FIELDS = ("started_at", "title", "summary", "notes", "text", "segments", "duration_seconds", "speakers", "notion", "markdown_path")

bp = Blueprint("meetings", __name__)
# Saves arrive in quick succession (transcript, then summary, then a speaker
# merge) and the server handles requests on several threads. One lock around
# each read-modify-write keeps two saves from interleaving.
_save_lock = threading.Lock()


def _path(meeting_id):
    if not ID_RE.match(str(meeting_id or "")):
        return None
    return os.path.join(MEETINGS_DIR, f"{meeting_id}.json")


def _read(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _write(path, data):
    os.makedirs(MEETINGS_DIR, exist_ok=True)
    # A unique temp file, then an atomic rename: a reader never sees a
    # half-written meeting, and two writers never share a temp file.
    fd, tmp = tempfile.mkstemp(dir=MEETINGS_DIR, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


@bp.route("/api/meetings", methods=["POST"])
def api_meetings_save():
    body = request.get_json(silent=True) or {}
    path = _path(body.get("id"))
    if not path:
        return jsonify({"error": "bad id"}), 400
    with _save_lock:
        try:
            data = _read(path)
        except Exception:
            data = {"id": str(body["id"])}
        data.update({k: body[k] for k in FIELDS if k in body})
        _write(path, data)
    return jsonify({"ok": True})


@bp.route("/api/meetings", methods=["GET"])
def api_meetings_list():
    rows = []
    if os.path.isdir(MEETINGS_DIR):
        for name in os.listdir(MEETINGS_DIR):
            if not name.endswith(".json"):
                continue
            try:
                m = _read(os.path.join(MEETINGS_DIR, name))
            except Exception:
                continue
            rows.append(
                {
                    "id": m.get("id"),
                    "started_at": m.get("started_at") or int(m.get("id", 0)),
                    "title": m.get("title") or "",
                    "duration_seconds": m.get("duration_seconds"),
                    "speakers": m.get("speakers"),
                    "has_summary": bool(m.get("summary")),
                    "notion": m.get("notion"),
                    "markdown_path": m.get("markdown_path"),
                }
            )
    rows.sort(key=lambda r: r["started_at"] or 0, reverse=True)
    return jsonify({"meetings": rows})


@bp.route("/api/meetings/<meeting_id>", methods=["GET"])
def api_meetings_get(meeting_id):
    path = _path(meeting_id)
    if not path or not os.path.exists(path):
        return jsonify({"error": "not found"}), 404
    return jsonify(_read(path))


@bp.route("/api/meetings/<meeting_id>", methods=["DELETE"])
def api_meetings_delete(meeting_id):
    path = _path(meeting_id)
    if path and os.path.exists(path):
        os.remove(path)
    return jsonify({"ok": True})


@bp.route("/api/meetings/<meeting_id>/reveal", methods=["POST"])
def api_meetings_reveal(meeting_id):
    """Show the meeting's saved Markdown file in Finder. The path comes from
    the stored record, never from the request."""
    path = _path(meeting_id)
    if not path or not os.path.exists(path):
        return jsonify({"error": "not found"}), 404
    md = _read(path).get("markdown_path")
    if not md or not os.path.exists(md):
        return jsonify({"error": "The saved file is no longer there"}), 404
    subprocess.run(["open", "-R", md], check=False)
    return jsonify({"ok": True})
