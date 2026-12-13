"""Rule engine for LifeLink 360. Plain, explainable rules (no machine learning)."""
import math

LIMITS = {"hr": (20, 250), "spo2": (50, 100), "sys": (50, 260), "dia": (30, 160), "temp": (30, 45)}
FIELD_NAMES = {
    "hr": ("heart_rate", "hr"),
    "spo2": ("spo2",),
    "sys": ("systolic_bp", "bp_sys"),
    "dia": ("diastolic_bp", "bp_dia"),
    "temp": ("temperature", "temp"),
}


def haversine_m(lat1, lng1, lat2, lng2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def validate_reading(p, now_ms):
    """Return (clean, errors). Accepts the ESP32's field names and short aliases."""
    errors, vit = [], {}
    for key, names in FIELD_NAMES.items():
        raw = next((p[n] for n in names if n in p), None)
        if not isinstance(raw, (int, float)) or isinstance(raw, bool):
            errors.append(f"{names[0]} is required and must be a number")
            continue
        lo, hi = LIMITS[key]
        if not (lo <= raw <= hi):
            errors.append(f"{names[0]}={raw} is outside the plausible range {lo} to {hi}")
        vit[key] = float(raw)

    amb = str(p.get("ambulance_id") or "AMB001")[:32]
    trip = str(p.get("trip_id") or f"TRIP-{amb}-{time_day(now_ms)}")[:64]

    seq = p.get("seq")
    seq = int(seq) if isinstance(seq, int) and not isinstance(seq, bool) else None

    ts = p.get("ts")
    if isinstance(ts, (int, float)) and ts > 0:
        ts_ms = int(ts if ts > 1e11 else ts * 1000)   # accept seconds or milliseconds
    else:
        ts_ms = int(now_ms)

    lat, lng = p.get("lat"), p.get("lng")
    if isinstance(lat, (int, float)) and isinstance(lng, (int, float)):
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            errors.append("lat/lng out of range")
            lat = lng = None
    else:
        lat = lng = None

    clean = {
        "ambulance_id": amb, "trip_id": trip, "seq": seq, "ts_ms": ts_ms, "vitals": vit,
        "lat": lat, "lng": lng, "speed_kmh": p.get("speed_kmh"),
        "buffered": bool(p.get("buffered", False)),
    }
    return clean, errors


def time_day(now_ms):
    import time
    return time.strftime("%Y%m%d", time.gmtime(now_ms / 1000))


def severity(v):
    """Score the vitals, then apply single-vital overrides.

    Points: HR outside 50-120 (+2), SpO2 below 92 (+3), systolic outside 90-160 (+2),
            diastolic outside 50-110 (+2), temperature above 38.6 (+2).
    Levels: 0-1 Stable, 2-4 Elevated, 5+ Critical (so any one abnormal vital is at least Elevated).
    Override: any ONE severe vital makes the level Critical, whatever the total
    (SpO2 below 90, HR above 150 or below 40, systolic above 180 or below 85).
    These cut-offs are demo values; a clinician should review them before any real use.
    """
    score, reasons, severe = 0, {}, {}
    if v["hr"] > 120 or v["hr"] < 50:
        score += 2; reasons["hr"] = f"Heart rate {v['hr']:.0f} bpm outside 50-120"
    if v["spo2"] < 92:
        score += 3; reasons["spo2"] = f"SpO2 {v['spo2']:.0f}% below 92"
    if v["sys"] > 160 or v["sys"] < 90:
        score += 2; reasons["sys"] = f"Systolic BP {v['sys']:.0f} outside 90-160"
    if v["dia"] > 110 or v["dia"] < 50:
        score += 2; reasons["dia"] = f"Diastolic BP {v['dia']:.0f} outside 50-110"
    if v["temp"] > 38.6:
        score += 2; reasons["temp"] = f"Temperature {v['temp']:.1f} C above 38.6"

    if v["spo2"] < 90:
        severe["spo2"] = f"SpO2 {v['spo2']:.0f}% is severely low (below 90)"
    if v["hr"] > 150 or v["hr"] < 40:
        severe["hr"] = f"Heart rate {v['hr']:.0f} bpm is severe (outside 40-150)"
    if v["sys"] > 180 or v["sys"] < 85:
        severe["sys"] = f"Systolic BP {v['sys']:.0f} is severe (outside 85-180)"

    if severe or score >= 5:
        label = "Critical"
    elif score >= 2:
        label = "Elevated"
    else:
        label = "Stable"
    # a severe reading replaces the normal reason for the same vital, and is listed first
    texts = list(severe.values()) + [t for k, t in reasons.items() if k not in severe]
    return {"score": score, "label": label, "reasons": texts, "override": bool(severe)}


def condition(v):
    """Likely condition category, checked in this order."""
    if v["spo2"] < 92:
        return "Respiratory"
    if v["hr"] > 120 or v["hr"] < 50 or v["sys"] > 160 or v["sys"] < 90 or v["dia"] > 110:
        return "Cardiac"
    return "General"


def rank_hospitals(cond, pos, hospitals, cfg):
    """score = (specialty match ? bonus : 0) - ETA minutes. Highest first."""
    bonus = cfg["selection"]["specialty_bonus"]
    out = []
    for h in hospitals:
        if not h.get("accepting", True):
            continue
        match = cond in h["specialties"]
        eta = dist = None
        if pos:
            dist = haversine_m(pos[0], pos[1], h["lat"], h["lng"]) * cfg["eta"]["road_factor"]
            eta = dist / 1000.0 / cfg["eta"]["avg_speed_kmh"] * 60.0
        score = (bonus if match else 0) - (eta or 0)
        out.append({
            "id": h["id"], "name": h["name"], "specialties": h["specialties"],
            "lat": h["lat"], "lng": h["lng"], "match": match,
            "eta_min": None if eta is None else round(eta, 1),
            "distance_km": None if dist is None else round(dist / 1000.0, 2),
            "score": round(score, 1),
        })
    out.sort(key=lambda r: r["score"], reverse=True)
    return out
