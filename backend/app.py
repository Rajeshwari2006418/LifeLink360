"""LifeLink 360 backend (Flask).

Receives patient readings from the ESP32 (POST /api/patient-data), runs the rule engine,
stores everything in SQLite, selects a hospital, and serves live state to the website.

Run:  python app.py        (listens on http://0.0.0.0:5000)
"""
import json
import os
import queue
import sqlite3
import threading
import time

from flask import Flask, Response, jsonify, request, send_from_directory

from junctions import JunctionManager
from rules import condition, rank_hospitals, severity, validate_reading

BASE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(BASE, "config.json")))
DB_PATH = os.environ.get("LIFELINK_DB", os.path.join(BASE, "lifelink.db"))
API_KEY = os.environ.get("LIFELINK_API_KEY", "")   # optional: if set, the ESP32 must send X-API-Key

app = Flask(__name__, static_folder=os.path.join(BASE, "static"))
lock = threading.RLock()
CLIENTS = []                 # live SSE subscribers
STATE = {}                   # ambulance_id -> live state
EVENTS = []                  # recent events (newest last)
HOSPITALS = [dict(h) for h in CFG["hospitals"]]


# ---------------------------------------------------------------- database
def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS readings(
            id INTEGER PRIMARY KEY AUTOINCREMENT, trip_id TEXT, ambulance_id TEXT, seq INTEGER,
            ts INTEGER, received_ts INTEGER, hr REAL, spo2 REAL, sys REAL, dia REAL, temp REAL,
            lat REAL, lng REAL, severity TEXT, score INTEGER, cond TEXT, buffered INTEGER,
            UNIQUE(trip_id, seq));
        CREATE TABLE IF NOT EXISTS events(
            id INTEGER PRIMARY KEY AUTOINCREMENT, trip_id TEXT, ambulance_id TEXT, ts INTEGER, text TEXT);
        """)


def store_reading(c, sev, cond, now_ms):
    """Insert one reading. Returns False if it was a duplicate (same trip_id + seq)."""
    v = c["vitals"]
    with db() as con:
        cur = con.execute(
            """INSERT OR IGNORE INTO readings(trip_id, ambulance_id, seq, ts, received_ts, hr, spo2, sys, dia,
               temp, lat, lng, severity, score, cond, buffered) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (c["trip_id"], c["ambulance_id"], c["seq"], c["ts_ms"], now_ms, v["hr"], v["spo2"], v["sys"],
             v["dia"], v["temp"], c["lat"], c["lng"], sev["label"], sev["score"], cond, int(c["buffered"])))
        return cur.rowcount == 1


def now_ms():
    return int(time.time() * 1000)


# ---------------------------------------------------------------- state
def amb_state(amb_id):
    if amb_id not in STATE:
        STATE[amb_id] = {
            "ambulance_id": amb_id, "trip_id": None, "latest": None, "latest_ts": 0,
            "severity": None, "condition": None, "ranking": [], "buffered_count": 0,
            "selection": {"recommended": None, "confirmed": None, "acked": False,
                          "suggestion": None, "since": 0},
        }
    return STATE[amb_id]


def add_event(amb_id, trip_id, text):
    ev = {"ts": now_ms(), "ambulance_id": amb_id, "trip_id": trip_id, "text": text}
    EVENTS.append(ev)
    del EVENTS[:-200]
    with db() as con:
        con.execute("INSERT INTO events(trip_id, ambulance_id, ts, text) VALUES(?,?,?,?)",
                    (trip_id, amb_id, ev["ts"], text))


def hname(hid):
    return next((h["name"] for h in HOSPITALS if h["id"] == hid), None)


def _junction_event(text, amb_id=None):
    trip = STATE.get(amb_id, {}).get("trip_id") if amb_id else None
    add_event(amb_id or "-", trip, text)


JM = JunctionManager(CFG.get("junctions", []), CFG.get("traffic", {}), _junction_event)


def update_selection(a, ranking, t_ms):
    """Pick a hospital. Switch only when another one wins by a clear margin and the
    current choice has been held for a minimum time, so the choice does not flip back and forth."""
    sel, sc = a["selection"], CFG["selection"]
    ids = {r["id"] for r in ranking}
    if not ranking:
        return
    if sel["confirmed"] and sel["confirmed"] not in ids:
        add_event(a["ambulance_id"], a["trip_id"], f"Confirmed hospital {hname(sel['confirmed'])} is no longer available")
        sel["confirmed"], sel["acked"] = None, False
    best = ranking[0]
    cur = next((r for r in ranking if r["id"] == sel["recommended"]), None)
    if cur is None:
        sel.update(recommended=best["id"], since=t_ms, suggestion=None)
        add_event(a["ambulance_id"], a["trip_id"], f"Recommended hospital: {best['name']}")
    elif best["id"] != cur["id"] and best["score"] - cur["score"] >= sc["switch_margin"]:
        if sel["confirmed"]:
            if sel["suggestion"] != best["id"]:
                sel["suggestion"] = best["id"]
                add_event(a["ambulance_id"], a["trip_id"], f"Better option available: {best['name']} (driver has confirmed another hospital)")
        elif t_ms - sel["since"] >= sc["min_hold_ms"]:
            sel.update(recommended=best["id"], since=t_ms, suggestion=None)
            add_event(a["ambulance_id"], a["trip_id"], f"Recommendation changed to {best['name']}")
    elif not sel["confirmed"]:
        sel["suggestion"] = None


def public(a):
    sel = dict(a["selection"])
    sel["recommended_name"] = hname(sel["recommended"])
    sel["confirmed_name"] = hname(sel["confirmed"])
    sel["suggestion_name"] = hname(sel["suggestion"])
    return {"ambulance_id": a["ambulance_id"], "trip_id": a["trip_id"], "latest": a["latest"],
            "severity": a["severity"], "condition": a["condition"], "ranking": a["ranking"], "selection": sel}


def full_state():
    with lock:
        return {"ambulances": {k: public(v) for k, v in STATE.items()}, "hospitals": HOSPITALS,
                "route": CFG["route"], "junctions": JM.snapshot(), "events": EVENTS[-40:],
                "server_ts": now_ms()}


def broadcast():
    msg = json.dumps(full_state())
    for q in list(CLIENTS):
        try:
            q.put_nowait(msg)
        except queue.Full:
            pass


# ---------------------------------------------------------------- API
@app.after_request
def cors(resp):  # demo setting; restrict the origin before any real deployment
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, X-API-Key"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp


@app.get("/")
def home():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/health")
def health():
    return jsonify(status="ok", time=now_ms())


@app.post("/api/patient-data")
def patient_data():
    if API_KEY and request.headers.get("X-API-Key") != API_KEY:
        return jsonify(error="unauthorized"), 401
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="body must be a JSON object"), 400
    t = now_ms()
    c, errors = validate_reading(payload, t)
    if errors:
        return jsonify(error="invalid reading", details=errors), 400

    v = c["vitals"]
    sev, cond = severity(v), condition(v)
    with lock:
        a = amb_state(c["ambulance_id"])
        if a["trip_id"] != c["trip_id"]:
            a.update(trip_id=c["trip_id"], latest=None, latest_ts=0, severity=None, condition=None,
                     ranking=[], buffered_count=0,
                     selection={"recommended": None, "confirmed": None, "acked": False, "suggestion": None, "since": 0})
            add_event(a["ambulance_id"], c["trip_id"], f"Trip started: {c['trip_id']}")
            JM.forget(a["ambulance_id"], t)

        if not store_reading(c, sev, cond, t):
            return jsonify(stored=False, duplicate=True), 200

        if c["buffered"]:
            a["buffered_count"] += 1
        elif c["ts_ms"] >= a["latest_ts"]:
            if a["buffered_count"]:
                add_event(a["ambulance_id"], a["trip_id"], f"Synced {a['buffered_count']} buffered readings after reconnection")
                a["buffered_count"] = 0
            if a["severity"] and a["severity"]["label"] != sev["label"]:
                add_event(a["ambulance_id"], a["trip_id"], f"Severity changed: {a['severity']['label']} -> {sev['label']} ({'; '.join(sev['reasons']) or 'all normal'})")
            pos = (c["lat"], c["lng"]) if c["lat"] is not None else None
            a["latest"] = {**v, "lat": c["lat"], "lng": c["lng"], "ts": c["ts_ms"], "speed_kmh": c["speed_kmh"]}
            a["latest_ts"] = c["ts_ms"]
            a["severity"], a["condition"] = sev, cond
            if pos:
                spd = c["speed_kmh"] if isinstance(c["speed_kmh"], (int, float)) else None
                JM.update(c["ambulance_id"], pos[0], pos[1], t, spd)
            a["ranking"] = rank_hospitals(cond, pos, HOSPITALS, CFG)
            update_selection(a, a["ranking"], t)

        result = {"stored": True, "severity": sev["label"], "score": sev["score"], "condition": cond,
                  "recommended_hospital": hname(a["selection"]["recommended"])}
    broadcast()
    return jsonify(result), 200


@app.get("/api/state")
def state():
    return jsonify(full_state())


@app.get("/api/junctions")
def junctions():
    with lock:
        return jsonify(JM.snapshot())


@app.get("/api/stream")
def stream():
    q = queue.Queue(maxsize=100)
    CLIENTS.append(q)

    def gen():
        try:
            yield "retry: 2000\n\n"
            yield f"data: {json.dumps(full_state())}\n\n"
            while True:
                try:
                    yield f"data: {q.get(timeout=15)}\n\n"
                except queue.Empty:
                    yield ": keepalive\n\n"
        finally:
            if q in CLIENTS:
                CLIENTS.remove(q)

    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/confirm")
def confirm():
    """Driver confirms (or overrides to) a hospital."""
    d = request.get_json(silent=True) or {}
    amb_id, hid = d.get("ambulance_id", "AMB001"), d.get("hospital_id")
    if not hname(hid):
        return jsonify(error="unknown hospital_id"), 400
    with lock:
        a = amb_state(amb_id)
        prev = a["selection"]["confirmed"]
        a["selection"].update(confirmed=hid, recommended=hid, acked=False, suggestion=None, since=now_ms())
        if prev and prev != hid:
            add_event(amb_id, a["trip_id"], f"Patient diverted: {hname(prev)} is released, {hname(hid)} must acknowledge")
        add_event(amb_id, a["trip_id"], f"Driver confirmed {hname(hid)}; patient data routed to that hospital")
    broadcast()
    return jsonify(ok=True)


@app.post("/api/ack")
def ack():
    """Hospital staff acknowledge the incoming patient."""
    d = request.get_json(silent=True) or {}
    amb_id = d.get("ambulance_id", "AMB001")
    with lock:
        a = amb_state(amb_id)
        if not a["selection"]["confirmed"]:
            return jsonify(error="no hospital has been confirmed yet"), 409
        a["selection"]["acked"] = True
        add_event(amb_id, a["trip_id"], f"{hname(a['selection']['confirmed'])} acknowledged the incoming patient")
    broadcast()
    return jsonify(ok=True)


@app.post("/api/hospitals/<hid>")
def set_hospital(hid):
    """Mark a hospital as accepting / not accepting (for demos and tests)."""
    d = request.get_json(silent=True) or {}
    with lock:
        h = next((x for x in HOSPITALS if x["id"] == hid), None)
        if not h or not isinstance(d.get("accepting"), bool):
            return jsonify(error="need a known hospital id and boolean 'accepting'"), 400
        h["accepting"] = d["accepting"]
        add_event("-", None, f"{h['name']} is now {'accepting' if h['accepting'] else 'NOT accepting'} patients")
    broadcast()
    return jsonify(ok=True)


@app.get("/api/trips/<trip_id>/readings")
def trip_readings(trip_id):
    limit = min(int(request.args.get("limit", 500)), 5000)
    with db() as con:
        rows = con.execute("SELECT * FROM readings WHERE trip_id=? ORDER BY ts DESC, id DESC LIMIT ?",
                           (trip_id, limit)).fetchall()
    return jsonify([dict(r) for r in rows])


init_db()

def _ticker():
    """Once a second: advance junction timers (amber -> all-red -> green, recovery, GPS timeouts)."""
    while True:
        time.sleep(1)
        with lock:
            changed = JM.tick(now_ms())
        if changed:
            broadcast()


if __name__ == "__main__":
    threading.Thread(target=_ticker, daemon=True).start()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), threaded=True)
