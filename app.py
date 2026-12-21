#!/usr/bin/env python3
"""홈스윗잉글리쉬 — 가족 학습 상태 저장소 (SQLite).

Routes
  GET  /api/load   전체 프로필·진도 상태 (앱이 window.initialData 로 넘겨 줌)
  GET  /api/state  최신 상태 재조회 (visibilitychange 복귀 시)
  POST /api/state  전체 상태 저장 또는 프로필/진도 부분 업데이트

The database lives at DATA_DIR/home_sweet_english.db. Every request opens
its own connection; writes use BEGIN IMMEDIATE + busy_timeout so overlapping
requests queue instead of corrupting the row. The same code runs when the
mini-app is used together with other people (--shared): it reads and writes
only its own SQLite file.
"""
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timezone

from flask import Flask, jsonify, request

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 192 * 1024  # bytes, same ceiling as the runtime

DB_NAME = "home_sweet_english.db"
STATE_VERSION = 2
MAX_STATE_BYTES = 150_000

ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
AVATARS = {"chick", "owl", "fox", "bear", "rabbit", "dog"}
COLORS = {"amber", "blue", "green", "purple", "orange", "pink"}
AGES = {"a67", "a12", "a34", "a56"}
BAD_KEYS = {"__proto__", "constructor", "prototype"}


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def data_dir():
    d = os.environ.get("DATA_DIR") or os.path.dirname(os.path.abspath(__file__))
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        pass
    return d


def db_path():
    return os.path.join(data_dir(), DB_NAME)


def connect():
    conn = sqlite3.connect(db_path(), timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 15000")
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    except sqlite3.DatabaseError:
        pass
    conn.execute(
        "CREATE TABLE IF NOT EXISTS family_state ("
        " id INTEGER PRIMARY KEY CHECK (id = 1),"
        " state TEXT NOT NULL,"
        " revision INTEGER NOT NULL,"
        " updated_at TEXT NOT NULL,"
        " updated_by TEXT"
        ")"
    )
    return conn


# ------------------------------------------------------------------
#  Sanitising — the page renders with textContent/esc(), and the
#  server keeps only the fields the app knows, with hard limits.
# ------------------------------------------------------------------
def _clean_text(v, max_len):
    if isinstance(v, bool) or v is None:
        return ""
    if isinstance(v, (int, float)):
        v = str(v)
    if not isinstance(v, str):
        return ""
    s = "".join(ch for ch in v if ord(ch) >= 32 and ord(ch) != 127).strip()
    return s[:max_len]


def _clean_id(v):
    s = "" if v is None else str(v)
    return s if ID_RE.match(s) else ""


def _int(v, lo, hi, dflt):
    if isinstance(v, bool):
        return dflt
    try:
        n = int(v)
    except (TypeError, ValueError):
        return dflt
    return max(lo, min(hi, n))


def _clean_map(raw, max_entries, fn):
    out = {}
    if not isinstance(raw, dict):
        return out
    for k, v in raw.items():
        if len(out) >= max_entries:
            break
        if not isinstance(k, str):
            continue
        key = "".join(_clean_text(k, 40).split())
        if not key or key in BAD_KEYS:
            continue
        val = fn(v)
        if val is None:
            continue
        out[key] = val
    return out


def empty_progress():
    return {"scores": {}, "stamps": {}, "wrong": {}, "daily": {}, "levelTest": None}


def empty_state():
    return {
        "version": STATE_VERSION,
        "profiles": [],
        "activeId": None,
        "settings": {"soundOff": False, "profileLock": False},
        "coop": {"bestStars": 0, "stamp": "", "lastPair": []},
        "migratedLegacy": False,
        "updatedAt": "",
    }


def sanitize_progress(raw):
    out = empty_progress()
    if not isinstance(raw, dict):
        return out
    out["scores"] = _clean_map(raw.get("scores"), 80, lambda v: None if isinstance(v, bool) else (_int(v, 0, 60, None)))
    out["stamps"] = _clean_map(raw.get("stamps"), 80, lambda v: (_clean_text(v, 16) or None))
    out["wrong"] = _clean_map(raw.get("wrong"), 400, lambda v: (_clean_text(v, 6) or "1"))
    out["daily"] = _clean_map(raw.get("daily"), 30, lambda v: None if isinstance(v, bool) else (_int(v, 0, 60, None)))
    lt = raw.get("levelTest")
    if isinstance(lt, dict):
        out["levelTest"] = {
            "level": _int(lt.get("level"), 1, 4, 1),
            "score": _int(lt.get("score"), 0, 20, 0),
            "total": _int(lt.get("total"), 0, 20, 8),
            "date": _clean_text(lt.get("date"), 16),
        }
    return out


def sanitize_profile(raw):
    if not isinstance(raw, dict):
        return None
    pid = _clean_id(raw.get("id"))
    if not pid:
        pid = "p_%s" % format(int(time.time() * 1000) % 0xFFFFFF, "x")
    avatar = raw.get("avatar") if raw.get("avatar") in AVATARS else "chick"
    color = raw.get("color") if raw.get("color") in COLORS else "amber"
    age = raw.get("age") if raw.get("age") in AGES else "a12"
    return {
        "id": pid,
        "name": _clean_text(raw.get("name"), 20) or "아이",
        "avatar": avatar,
        "color": color,
        "age": age,
        "level": _int(raw.get("level"), 1, 4, 1),
        "createdAt": _clean_text(raw.get("createdAt"), 16),
        "progress": sanitize_progress(raw.get("progress")),
    }


def sanitize_state(raw):
    out = empty_state()
    if not isinstance(raw, dict):
        return out
    profiles = raw.get("profiles") if isinstance(raw.get("profiles"), list) else []
    seen = set()
    for item in profiles:
        if len(out["profiles"]) >= 8:
            break
        p = sanitize_profile(item)
        if not p or p["id"] in seen:
            continue
        seen.add(p["id"])
        out["profiles"].append(p)
    aid = _clean_id(raw.get("activeId"))
    out["activeId"] = aid if aid in seen else (out["profiles"][0]["id"] if out["profiles"] else None)
    settings = raw.get("settings") if isinstance(raw.get("settings"), dict) else {}
    out["settings"]["soundOff"] = settings.get("soundOff") is True or settings.get("soundOff") == "1"
    out["settings"]["profileLock"] = settings.get("profileLock") is True
    coop = raw.get("coop") if isinstance(raw.get("coop"), dict) else {}
    out["coop"]["bestStars"] = _int(coop.get("bestStars"), 0, 12, 0)
    out["coop"]["stamp"] = _clean_text(coop.get("stamp"), 16)
    if isinstance(coop.get("lastPair"), list):
        pair = []
        for v in coop["lastPair"]:
            pid = _clean_id(v)
            if pid in seen and pid not in pair and len(pair) < 2:
                pair.append(pid)
        out["coop"]["lastPair"] = pair
    out["migratedLegacy"] = raw.get("migratedLegacy") is True
    out["updatedAt"] = raw.get("updatedAt")[:32] if isinstance(raw.get("updatedAt"), str) else ""
    return out


# ------------------------------------------------------------------
#  Storage helpers
# ------------------------------------------------------------------
def _row_to_payload(row, status=200):
    payload = {"ok": True, "revision": 0, "updatedAt": "", "state": None}
    if row is not None:
        payload["revision"] = int(row["revision"])
        payload["updatedAt"] = row["updated_at"]
        try:
            payload["state"] = json.loads(row["state"])
        except Exception:
            payload["state"] = None
    return jsonify(payload), status


def _read_row():
    conn = connect()
    try:
        return conn.execute("SELECT state, revision, updated_at FROM family_state WHERE id = 1").fetchone()
    finally:
        conn.close()


def _write_state(mutate):
    """Run mutate(current_state_dict) -> new state dict under BEGIN IMMEDIATE."""
    last_err = None
    for attempt in range(6):
        conn = connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT state, revision FROM family_state WHERE id = 1").fetchone()
            if row is not None:
                rev = int(row["revision"])
                try:
                    cur = json.loads(row["state"])
                except Exception:
                    cur = {}
            else:
                rev = 0
                cur = {}
            new_state = mutate(cur)
            if new_state is None:
                conn.execute("ROLLBACK")
                return None
            text = json.dumps(new_state, ensure_ascii=False, separators=(",", ":"))
            if len(text.encode("utf-8")) > MAX_STATE_BYTES:
                conn.execute("ROLLBACK")
                return "too_large"
            new_rev = rev + 1
            now = _now_iso()
            conn.execute(
                "INSERT INTO family_state (id, state, revision, updated_at, updated_by) VALUES (1, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET state = excluded.state, revision = excluded.revision, "
                "updated_at = excluded.updated_at, updated_by = excluded.updated_by",
                (text, new_rev, now, _current_user()),
            )
            conn.execute("COMMIT")
            return {
                "ok": True,
                "revision": new_rev,
                "previousRevision": rev,
                "updatedAt": now,
                "state": new_state,
            }
        except sqlite3.OperationalError as e:
            last_err = e
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            msg = str(e).lower()
            if "locked" not in msg and "busy" not in msg:
                raise
            time.sleep(0.05 * (attempt + 1))
        finally:
            conn.close()
    raise last_err


def _current_user():
    try:
        return (request.headers.get("X-User") or "")[:64]
    except Exception:
        return ""


# ------------------------------------------------------------------
#  Routes
# ------------------------------------------------------------------
@app.after_request
def _no_store(resp):
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.get("/api/load")
def load():
    # Stable answer: only changes when someone saves (no "now" or run-specific value).
    return _row_to_payload(_read_row())


@app.get("/api/state")
def get_state():
    return _row_to_payload(_read_row())


@app.post("/api/state")
def post_state():
    body = request.get_json(silent=True, force=True)
    if not isinstance(body, dict):
        return jsonify(ok=False, error="invalid_json"), 400

    base_rev = body.get("baseRevision")
    base_rev = base_rev if isinstance(base_rev, int) and not isinstance(base_rev, bool) else None

    if "state" in body:
        def mutate(cur):
            st = sanitize_state(body.get("state"))
            st["version"] = STATE_VERSION
            if not st.get("updatedAt"):
                st["updatedAt"] = _now_iso()
            return st
    else:
        def mutate(cur):
            st = apply_partial(cur, body)
            if st is None:
                return None
            st["updatedAt"] = _now_iso()
            return sanitize_state(st)

    result = _write_state(mutate)
    if result is None:
        return jsonify(ok=False, error="nothing_to_update"), 400
    if result == "too_large":
        return jsonify(ok=False, error="too_large"), 413
    if base_rev is not None:
        result["stale"] = base_rev != result["previousRevision"]
    result.pop("previousRevision", None)
    return jsonify(result)


def apply_partial(current, body):
    st = sanitize_state(current) if isinstance(current, dict) and current else empty_state()
    touched = False

    if isinstance(body.get("settings"), dict):
        s = body["settings"]
        if "soundOff" in s:
            st["settings"]["soundOff"] = s.get("soundOff") is True or s.get("soundOff") == "1"
        if "profileLock" in s:
            st["settings"]["profileLock"] = s.get("profileLock") is True
        touched = True

    if "activeId" in body:
        aid = _clean_id(body.get("activeId"))
        if aid and any(p["id"] == aid for p in st["profiles"]):
            st["activeId"] = aid
            touched = True

    if "deleteProfile" in body:
        did = _clean_id(body.get("deleteProfile"))
        if did:
            st["profiles"] = [p for p in st["profiles"] if p["id"] != did]
            if st["activeId"] == did:
                st["activeId"] = st["profiles"][0]["id"] if st["profiles"] else None
            st["coop"]["lastPair"] = [x for x in st["coop"]["lastPair"] if x != did]
            touched = True

    prof = body.get("profile")
    if isinstance(prof, dict):
        p = sanitize_profile(prof)
        if p:
            existing = next((x for x in st["profiles"] if x["id"] == p["id"]), None)
            if existing is not None:
                if "progress" not in prof:
                    p["progress"] = existing.get("progress", empty_progress())
                st["profiles"] = [p if x["id"] == p["id"] else x for x in st["profiles"]]
            elif len(st["profiles"]) < 8:
                st["profiles"].append(p)
            touched = True

    prog = body.get("progress")
    if isinstance(prog, dict):
        pid = _clean_id(prog.get("profileId") or prog.get("id"))
        target = next((x for x in st["profiles"] if x["id"] == pid), None)
        if target is not None:
            patch = prog.get("patch") if isinstance(prog.get("patch"), dict) else prog
            merged = sanitize_progress(target.get("progress"))
            for field in ("scores", "stamps", "wrong", "daily"):
                if isinstance(patch.get(field), dict):
                    src = sanitize_progress({field: patch[field]})
                    m = dict(merged.get(field) or {})
                    m.update(src.get(field) or {})
                    merged[field] = m
            if "levelTest" in patch:
                merged["levelTest"] = None if patch.get("levelTest") is None else sanitize_progress({"levelTest": patch["levelTest"]})["levelTest"]
            target["progress"] = sanitize_progress(merged)
            touched = True

    if isinstance(body.get("coop"), dict):
        c = body["coop"]
        if "bestStars" in c:
            st["coop"]["bestStars"] = _int(c.get("bestStars"), 0, 12, 0)
        if "stamp" in c:
            st["coop"]["stamp"] = _clean_text(c.get("stamp"), 16)
        if isinstance(c.get("lastPair"), list):
            pair = []
            for v in c["lastPair"][:2]:
                pid = _clean_id(v)
                if pid and any(p["id"] == pid for p in st["profiles"]) and pid not in pair and len(pair) < 2:
                    pair.append(pid)
            st["coop"]["lastPair"] = pair
        touched = True

    if "migratedLegacy" in body:
        st["migratedLegacy"] = body.get("migratedLegacy") is True
        touched = True

    if not touched:
        return None
    st["version"] = STATE_VERSION
    return st


@app.errorhandler(413)
def too_large(_e):
    return jsonify(ok=False, error="too_large"), 413


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
