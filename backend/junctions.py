"""Traffic-junction preemption for LifeLink 360 (virtual junctions).

Each junction runs this state machine:

  NORMAL -> ADVANCE         ambulance within advance_m (notice only, signal unchanged)
         -> PREEMPT         ambulance within preempt_m: amber, then all-red clearance
         -> PRIORITY_GREEN  green for the ambulance, held until EVERY ambulance has passed
         -> RETURNING       gradual return: the cycle is "out of sync" by offset_s seconds and
                            is pulled back by at most max_adjust_pct of a cycle per cycle
         -> NORMAL

Safety rules: an ambulance that stops sending GPS is released after gps_timeout_s, and a junction
never holds priority longer than max_hold_s. Plain rules, no machine learning.
"""
import math

from rules import haversine_m

NORMAL, ADVANCE, PREEMPT, GREEN, RETURNING = "NORMAL", "ADVANCE", "PREEMPT", "PRIORITY_GREEN", "RETURNING"

DEFAULTS = {"advance_m": 500, "preempt_m": 200, "exit_m": 40, "amber_s": 3, "all_red_s": 2,
            "gps_timeout_s": 10, "max_hold_s": 60, "cycle_s": 10, "max_adjust_pct": 0.3,
            "default_speed_kmh": 40}


class Junction:
    def __init__(self, cfg):
        self.id, self.name, self.lat, self.lng = cfg["id"], cfg["name"], cfg["lat"], cfg["lng"]
        self.state, self.signal = NORMAL, "normal"
        self.amb = {}            # ambulance_id -> {d, min_d, ts, speed, passed}
        self.t0 = 0              # when the preemption call started (ms)
        self.offset_s = 0.0      # how far the signal cycle is out of sync after preemption
        self.next_cycle = 0      # when the next recovery step happens (ms)


class JunctionManager:
    def __init__(self, junctions, cfg=None, emit=None):
        self.cfg = {**DEFAULTS, **(cfg or {})}
        self.js = [Junction(j) for j in junctions]
        self.emit = emit or (lambda text, amb=None: None)

    # ------------------------------------------------------------ inputs
    def update(self, amb_id, lat, lng, now_ms, speed_kmh=None):
        """A new GPS position for one ambulance. Returns True if any junction changed."""
        c = self.cfg
        for j in self.js:
            d = haversine_m(lat, lng, j.lat, j.lng)
            e = j.amb.get(amb_id)
            if e is None:
                if d > c["advance_m"]:
                    continue
                e = j.amb[amb_id] = {"min_d": d, "passed": False}
            e["d"], e["ts"] = d, now_ms
            e["speed"] = speed_kmh if speed_kmh and speed_kmh >= 5 else c["default_speed_kmh"]
            e["min_d"] = min(e["min_d"], d)
            if not e["passed"] and d >= e["min_d"] + c["exit_m"]:
                e["passed"] = True        # kept (not deleted) until it is out of range, so it is not counted again
                if e["min_d"] <= c["preempt_m"]:
                    self.emit(f"{j.name}: {amb_id} has passed (exit confirmed {d:.0f} m beyond)", amb_id)
                else:                     # came close, but turned away without reaching the junction
                    self.emit(f"{j.name}: {amb_id} is moving away, advance notice cancelled", amb_id)
            if e["passed"] and d > c["advance_m"]:
                del j.amb[amb_id]
        return self.tick(now_ms)

    def forget(self, amb_id, now_ms):
        """The ambulance's trip ended or restarted: stop serving it."""
        for j in self.js:
            j.amb.pop(amb_id, None)
        return self.tick(now_ms)

    # ------------------------------------------------------------ state machine
    def tick(self, now_ms):
        """Advance timers. Call about once a second. Returns True if anything changed."""
        changed = False
        for j in self.js:
            before = (j.state, j.signal, len(j.amb), round(j.offset_s, 1))
            self._step(j, now_ms)
            changed |= before != (j.state, j.signal, len(j.amb), round(j.offset_s, 1))
        return changed

    def _step(self, j, now):
        c = self.cfg
        for k, e in list(j.amb.items()):                # ambulances that stopped sending GPS
            if now - e["ts"] > c["gps_timeout_s"] * 1000:
                del j.amb[k]
                if not e["passed"]:
                    self.emit(f"{j.name}: lost GPS from {k}, releasing it", k)
        need = {k: e for k, e in j.amb.items() if not e["passed"]}
        nearest = min(need, key=lambda k: need[k]["d"]) if need else None
        near = need[nearest]["d"] if nearest else None

        if j.state in (NORMAL, ADVANCE, RETURNING) and near is not None and near <= c["preempt_m"]:
            j.state, j.signal, j.t0 = PREEMPT, "amber", now
            self.emit(f"{j.name}: preemption call for {nearest} at {near:.0f} m (amber, then all-red clearance)", nearest)
        elif j.state == NORMAL and near is not None and near <= c["advance_m"]:
            j.state = ADVANCE
            self.emit(f"{j.name}: advance notice, {nearest} at {near:.0f} m", nearest)
        elif j.state == ADVANCE and (near is None or near > c["advance_m"]):
            j.state = NORMAL
        elif j.state in (PREEMPT, GREEN):
            held = (now - j.t0) / 1000.0
            if not need:
                self._release(j, now, held, "ambulance cleared")
            elif held >= c["max_hold_s"]:
                for e in need.values():
                    e["passed"] = True                  # do not re-trigger for the same ambulance
                self._release(j, now, held, f"maximum hold of {c['max_hold_s']} s reached")
            elif j.state == PREEMPT:
                if held >= c["amber_s"] + c["all_red_s"]:
                    j.state, j.signal = GREEN, "ambulance_green"
                    self.emit(f"{j.name}: priority green for {nearest}")
                elif held >= c["amber_s"]:
                    j.signal = "all_red"
        elif j.state == RETURNING and now >= j.next_cycle:
            j.offset_s = max(0.0, j.offset_s - c["cycle_s"] * c["max_adjust_pct"])
            if j.offset_s <= 0:
                j.state, j.signal = NORMAL, "normal"
                self.emit(f"{j.name}: back to normal timing")
            else:
                j.next_cycle = now + c["cycle_s"] * 1000

    def _release(self, j, now, held, why):
        c = self.cfg
        step = c["cycle_s"] * c["max_adjust_pct"]
        j.offset_s = max(step, min(c["cycle_s"], j.offset_s + held))    # at least one recovery cycle
        j.state, j.signal, j.next_cycle = RETURNING, "recovering", now + c["cycle_s"] * 1000
        self.emit(f"{j.name}: {why}; returning to normal timing ({j.offset_s:.0f} s out of sync, "
                  f"at most {step:.0f} s corrected per cycle)")

    # ------------------------------------------------------------ output
    def snapshot(self):
        c = self.cfg
        step = c["cycle_s"] * c["max_adjust_pct"]
        out = []
        for j in self.js:
            queue = sorted(({"ambulance_id": k, "distance_m": round(e["d"]), "passed": e["passed"],
                             "eta_s": round(e["d"] / (e["speed"] / 3.6))} for k, e in j.amb.items()),
                           key=lambda r: (r["passed"], r["eta_s"]))
            serving = next((q["ambulance_id"] for q in queue if not q["passed"]), None)
            out.append({"id": j.id, "name": j.name, "lat": j.lat, "lng": j.lng, "state": j.state,
                        "signal": j.signal, "serving": serving, "queue": queue,
                        "offset_s": round(j.offset_s, 1),
                        "cycles_left": math.ceil(j.offset_s / step) if j.state == RETURNING else 0})
        return out
