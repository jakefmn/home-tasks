import hmac
import os
import re
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path

from flask import (
    Flask, abort, flash, redirect, render_template, request, session, url_for,
)
from cachelib.file import FileSystemCache
from flask_session import Session
from werkzeug.security import check_password_hash, generate_password_hash


TRACK_QUERY = """
    SELECT tracks.id, tracks.name, tracks.duration, artists.name AS artist
    FROM tracks
    JOIN artists ON artists.id = tracks.artist_id
                AND artists.owner_id = tracks.owner_id
    WHERE tracks.owner_id = ?
"""


app = Flask(__name__, instance_relative_config=True)
DATABASE = Path(app.instance_path) / "playlist.sqlite3"
DATABASE.parent.mkdir(parents=True, exist_ok=True)
app.config.update(
    SESSION_TYPE="cachelib",
    SESSION_CACHELIB=FileSystemCache(cache_dir=str(DATABASE.parent / "sessions")),
    SESSION_PERMANENT=False,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE") == "1",
    MAX_CONTENT_LENGTH=16 * 1024,
)
Session(app)


def connect_db():
    db = sqlite3.connect(DATABASE)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def init_db():
    with closing(connect_db()) as db, app.open_resource("schema.sql") as schema:
        db.executescript(schema.read().decode("utf-8"))


init_db()


@app.context_processor
def template_helpers():
    return {"csrf_token": csrf_token}


def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


@app.before_request
def check_form():
    if request.method == "POST":
        expected = session.get("csrf_token", "")
        submitted = request.form.get("csrf_token", "")
        if not expected or not hmac.compare_digest(expected.encode(), submitted.encode()):
            abort(400, "Форма устарела. Откройте страницу заново.")


def get_user():
    user_id = session.get("user_id")
    if user_id is None:
        return None
    with closing(connect_db()) as db:
        return db.execute(
            "SELECT id, username FROM users WHERE id = ?", (user_id,)
        ).fetchone()


@app.route("/register", methods=("GET", "POST"))
def register():
    if request.method == "GET":
        return render_template("auth.html", registering=True)
    username = request.form.get("username", "").strip().lower()
    password = request.form.get("password", "")
    if not re.fullmatch(r"[a-z0-9_]{3,30}", username) or not 8 <= len(password) <= 128:
        return render_template(
            "auth.html", registering=True, username=username,
            error="Логин: 3–30 латинских букв, цифр или _. Пароль: 8–128 символов.",
        ), 400
    with closing(connect_db()) as db:
        cursor = db.execute(
            "INSERT INTO users (username, password_hash) VALUES (?, ?) "
            "ON CONFLICT(username) DO NOTHING",
            (username, generate_password_hash(password, method="pbkdf2:sha256:1000000")),
        )
        db.commit()
    if cursor.rowcount == 0:
        return render_template("auth.html", registering=True, username=username,
                               error="Этот логин уже занят."), 409
    return redirect(url_for("login"), code=303)


@app.route("/login", methods=("GET", "POST"))
def login():
    if request.method == "GET":
        return render_template("auth.html", registering=False)
    username = request.form.get("username", "").strip().lower()
    password = request.form.get("password", "")
    with closing(connect_db()) as db:
        user = db.execute(
            "SELECT * FROM users WHERE username = ?", (username,)
        ).fetchone()
    if user is None or len(password) > 128 or not check_password_hash(user["password_hash"], password):
        return render_template("auth.html", registering=False, username=username,
                               error="Неверный логин или пароль."), 400
    app.session_interface.regenerate(session)
    session.clear()
    session["user_id"] = user["id"]
    session["username"] = user["username"]
    return redirect(url_for("index"), code=303)


@app.post("/logout")
def logout():
    user = get_user()
    if user is None:
        return redirect(url_for("login"))
    session.clear()
    return redirect(url_for("login"), code=303)


@app.get("/")
def index():
    user = get_user()
    if user is None:
        return redirect(url_for("login"))
    with closing(connect_db()) as db:
        tracks = db.execute(TRACK_QUERY + " ORDER BY tracks.id", (user["id"],)).fetchall()
    return render_template("index.html", tracks=tracks,
                           total=sum(track["duration"] for track in tracks))


def find_track(track_id, user_id):
    if not 1 <= track_id <= 2**63 - 1:
        abort(404, "Песня недоступна.")
    with closing(connect_db()) as db:
        track = db.execute(
            TRACK_QUERY + " AND tracks.id = ?", (user_id, track_id)
        ).fetchone()
    if track is None:
        abort(404, "Песня недоступна.")
    return track


@app.get("/tracks/<int:track_id>")
def detail(track_id):
    user = get_user()
    if user is None:
        return redirect(url_for("login"))
    return render_template("detail.html", track=find_track(track_id, user["id"]))


@app.route("/tracks/new", methods=("GET", "POST"))
@app.route("/tracks/<int:track_id>/edit", methods=("GET", "POST"))
def track_form(track_id=None):
    user = get_user()
    if user is None:
        return redirect(url_for("login"))
    track = find_track(track_id, user["id"]) if track_id is not None else {}
    if request.method == "GET":
        return render_template("track_form.html", track=track, track_id=track_id)

    name = request.form.get("name", "").strip()
    artist_name = request.form.get("artist", "").strip()
    duration_text = request.form.get("duration", "").strip()
    values = {"name": name, "artist": artist_name, "duration": duration_text}
    if (
        not 1 <= len(name) <= 120
        or not 1 <= len(artist_name) <= 120
        or "\x00" in name
        or "\x00" in artist_name
        or not re.fullmatch(r"[0-9]{1,5}", duration_text)
        or not 1 <= int(duration_text) <= 86400
    ):
        return render_template(
            "track_form.html", track=values, track_id=track_id,
            error="Укажите название, исполнителя и длительность от 1 до 86400 секунд.",
        ), 400

    owner_id = user["id"]
    with closing(connect_db()) as db:
        db.execute(
            "INSERT INTO artists (owner_id, name) VALUES (?, ?) "
            "ON CONFLICT(owner_id, name) DO NOTHING", (owner_id, artist_name),
        )
        artist = db.execute(
            "SELECT id FROM artists WHERE owner_id = ? AND name = ?",
            (owner_id, artist_name),
        ).fetchone()
        fields = (name, int(duration_text), artist["id"], owner_id)
        if track_id is None:
            cursor = db.execute(
                "INSERT INTO tracks (name, duration, artist_id, owner_id) VALUES (?, ?, ?, ?)",
                fields,
            )
            track_id = cursor.lastrowid
        else:
            cursor = db.execute(
                "UPDATE tracks SET name = ?, duration = ?, artist_id = ? "
                "WHERE owner_id = ? AND id = ?", (*fields, track_id),
            )
            if cursor.rowcount == 0:
                abort(404, "Песня недоступна.")
        db.commit()
    flash("Песня сохранена.")
    return redirect(url_for("detail", track_id=track_id), code=303)


@app.post("/tracks/<int:track_id>/delete")
def delete(track_id):
    user = get_user()
    if user is None:
        return redirect(url_for("login"))
    find_track(track_id, user["id"])
    with closing(connect_db()) as db:
        cursor = db.execute(
            "DELETE FROM tracks WHERE owner_id = ? AND id = ?", (user["id"], track_id)
        )
        if cursor.rowcount == 0:
            abort(404, "Песня недоступна.")
        db.commit()
    flash("Песня удалена.")
    return redirect(url_for("index"), code=303)


@app.errorhandler(400)
@app.errorhandler(404)
@app.errorhandler(405)
@app.errorhandler(413)
def request_error(error):
    messages = {405: "Этот способ обращения к странице недоступен.",
                413: "Данные формы слишком большие."}
    return render_template("error.html", code=error.code,
                           message=messages.get(error.code, error.description)), error.code


@app.errorhandler(sqlite3.OperationalError)
def database_error(error):
    app.logger.error("SQLite: %s", error)
    return render_template("error.html", code=503,
                           message="База временно недоступна. Повторите попытку."), 503
