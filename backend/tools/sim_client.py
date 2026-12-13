"""Pretends to be the ESP32: posts readings along the route, with optional network drop.

Examples:
  python tools/sim_client.py --scenario normal
  python tools/sim_client.py --scenario cardiac --seconds 60
  python tools/sim_client.py --scenario respiratory --drop-after 15 --drop-for 10
  python tools/sim_client.py --scenario critical --ambulance AMB002     (second ambulance)
"""
import argparse, json, math, os, random, sys, time, urllib.request, urllib.error

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from rules import haversine_m

CFG = json.load(open(os.path.join(os.path.dirname(__file__), "..", "config.json")))
TARGETS = {
    "normal":      dict(hr=80,  spo2=97, sys=120, dia=78,  temp=36.8),
    "cardiac":     dict(hr=138, spo2=95, sys=172, dia=104, temp=36.9),
    "respiratory": dict(hr=112, spo2=87, sys=126, dia=80,  temp=37.4),
    "critical":    dict(hr=158, spo2=84, sys=190, dia=118, temp=38.8),
}


def pos_at(route, dist):
    acc = 0
    for a, b in zip(route, route[1:]):
        seg = haversine_m(*a, *b)
        if dist <= acc + seg:
            f = (dist - acc) / seg
            return a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f
        acc += seg
    return route[-1]


def post(url, body, key):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    if key:
        req.add_header("X-API-Key", key)
    try:
        with urllib.request.urlopen(req, timeout=4) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")
    except Exception as e:
        return -1, {"error": str(e)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:5000/api/patient-data")
    ap.add_argument("--scenario", choices=TARGETS, default="normal")
    ap.add_argument("--ambulance", default="AMB001", help="ambulance id, e.g. AMB002 to run a second ambulance")
    ap.add_argument("--seconds", type=int, default=40)
    ap.add_argument("--speed-mps", type=float, default=11.1)
    ap.add_argument("--drop-after", type=int, default=-1, help="second at which the network drops")
    ap.add_argument("--drop-for", type=int, default=10)
    ap.add_argument("--api-key", default=os.environ.get("LIFELINK_API_KEY", ""))
    a = ap.parse_args()

    route, trip = CFG["route"], f"TRIP-{a.ambulance}-{int(time.time())}"
    v = dict(TARGETS["normal"])
    buf, dist = [], 0.0
    for seq in range(1, a.seconds + 1):
        for k, t in TARGETS[a.scenario].items():
            v[k] += (t - v[k]) * 0.15 + random.gauss(0, 0.8 if k != "temp" else 0.02)
        dist += a.speed_mps
        lat, lng = pos_at(route, dist)
        body = {"ambulance_id": a.ambulance, "trip_id": trip, "seq": seq, "ts": int(time.time()),
                "heart_rate": round(v["hr"], 1), "spo2": round(min(v["spo2"], 100), 1),
                "systolic_bp": round(v["sys"], 1), "diastolic_bp": round(v["dia"], 1),
                "temperature": round(v["temp"], 1), "lat": round(lat, 6), "lng": round(lng, 6),
                "speed_kmh": round(a.speed_mps * 3.6, 1), "buffered": False}
        down = a.drop_after >= 0 and a.drop_after <= seq < a.drop_after + a.drop_for
        if down:
            body["buffered"] = True
            buf.append(body)
            print(f"[{seq:3d}] NETWORK DOWN - buffered ({len(buf)})")
        else:
            code, res = post(a.url, body, a.api_key)
            print(f"[{seq:3d}] {code} {res.get('severity','')} {res.get('condition','')} -> {res.get('recommended_hospital', res.get('error',''))}")
            while buf and code == 200:
                c2, _ = post(a.url, buf[0], a.api_key)
                if c2 == 200:
                    buf.pop(0)
                else:
                    break
        time.sleep(1)


if __name__ == "__main__":
    main()
