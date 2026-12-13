import importlib, os, sys, tempfile
import pytest  

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

ROUTE_START = (11.2740, 77.5790)


@pytest.fixture()
def mod(monkeypatch, tmp_path):
    monkeypatch.setenv("LIFELINK_DB", str(tmp_path / "t.db"))
    monkeypatch.delenv("LIFELINK_API_KEY", raising=False)
    import app as appmod
    appmod = importlib.reload(appmod)
    appmod.CFG["selection"]["min_hold_ms"] = 0       # make switching testable
    return appmod


def reading(seq=1, hr=80, spo2=97, sys_=120, dia=78, temp=36.8, lat=ROUTE_START[0], lng=ROUTE_START[1],
            trip="T1", ts=None, **extra):
    d = {"ambulance_id": "AMB001", "trip_id": trip, "seq": seq, "heart_rate": hr, "spo2": spo2,
         "systolic_bp": sys_, "diastolic_bp": dia, "temperature": temp, "lat": lat, "lng": lng}
    if ts is not None:
        d["ts"] = ts
    d.update(extra)
    return d


def post(c, body, **kw):
    return c.post("/api/patient-data", json=body, **kw)


def test_rules_normal_cardiac_respiratory(mod):
    from rules import severity, condition
    n = {"hr": 80, "spo2": 97, "sys": 120, "dia": 78, "temp": 36.8}
    assert severity(n)["label"] == "Stable" and condition(n) == "General"
    card = {**n, "hr": 135, "sys": 172}
    assert severity(card)["score"] == 4 and severity(card)["label"] == "Elevated" and condition(card) == "Cardiac"
    resp = {**n, "spo2": 87, "hr": 112}
    assert condition(resp) == "Respiratory" and severity(resp)["score"] == 3
    crit = {**n, "hr": 140, "spo2": 85, "sys": 175, "temp": 39}
    assert severity(crit)["label"] == "Critical"


def test_valid_post_and_response(mod):
    c = mod.app.test_client()
    r = post(c, reading())
    assert r.status_code == 200
    j = r.get_json()
    assert j["stored"] and j["severity"] == "Stable" and j["condition"] == "General"
    assert j["recommended_hospital"]


def test_old_firmware_format_still_works(mod):
    c = mod.app.test_client()
    old = {"ambulance_id": "AMB001", "heart_rate": 95.5, "spo2": 96.5, "systolic_bp": 126.3,
           "diastolic_bp": 78.3, "temperature": 35.8, "status": "NORMAL"}
    r = post(c, old)
    assert r.status_code == 200          # no trip_id / GPS needed
    assert r.get_json()["recommended_hospital"]


@pytest.mark.parametrize("bad", [
    {}, {"heart_rate": 80}, reading(spo2=140), reading(hr=-5), reading(temp="hot"),
    reading(lat=500, lng=10)])
def test_invalid_rejected(mod, bad):
    assert post(mod.app.test_client(), bad).status_code == 400


def test_non_json_rejected(mod):
    r = mod.app.test_client().post("/api/patient-data", data="hello", content_type="text/plain")
    assert r.status_code == 400


def test_duplicate_seq_ignored(mod):
    c = mod.app.test_client()
    assert post(c, reading(seq=5)).get_json()["stored"] is True
    assert post(c, reading(seq=5)).get_json()["duplicate"] is True


def test_cardiac_picks_cardiac_hospital_and_respiratory_picks_respiratory(mod):
    c = mod.app.test_client()
    post(c, reading(seq=1, trip="TC", hr=140, sys_=175))
    s = c.get("/api/state").get_json()["ambulances"]["AMB001"]
    assert s["condition"] == "Cardiac"
    assert s["selection"]["recommended_name"] == "Sample Cardiac Centre"
    post(c, reading(seq=1, trip="TR", spo2=86, hr=110))
    s = c.get("/api/state").get_json()["ambulances"]["AMB001"]
    assert s["condition"] == "Respiratory"
    assert s["selection"]["recommended_name"] == "Sample Chest & Respiratory Care"


def test_selection_changes_when_condition_worsens_by_margin(mod):
    c = mod.app.test_client()
    post(c, reading(seq=1, trip="TW"))
    first = c.get("/api/state").get_json()["ambulances"]["AMB001"]["selection"]["recommended_name"]
    post(c, reading(seq=2, trip="TW", hr=140, sys_=175))
    second = c.get("/api/state").get_json()["ambulances"]["AMB001"]["selection"]["recommended_name"]
    assert first != second and second == "Sample Cardiac Centre"


def test_hold_time_prevents_flip_flop(mod):
    mod.CFG["selection"]["min_hold_ms"] = 60000
    c = mod.app.test_client()
    post(c, reading(seq=1, trip="TH"))
    a = c.get("/api/state").get_json()["ambulances"]["AMB001"]["selection"]["recommended_name"]
    post(c, reading(seq=2, trip="TH", hr=140, sys_=175))
    b = c.get("/api/state").get_json()["ambulances"]["AMB001"]["selection"]["recommended_name"]
    assert a == b        # held, not switched yet


def test_confirm_then_better_option_becomes_suggestion_not_switch(mod):
    c = mod.app.test_client()
    post(c, reading(seq=1, trip="TS"))
    assert c.post("/api/confirm", json={"hospital_id": "H1"}).status_code == 200
    post(c, reading(seq=2, trip="TS", hr=140, sys_=175))
    sel = c.get("/api/state").get_json()["ambulances"]["AMB001"]["selection"]
    assert sel["confirmed"] == "H1" and sel["suggestion_name"] == "Sample Cardiac Centre"


def test_ack_requires_confirm_then_works(mod):
    c = mod.app.test_client()
    post(c, reading(seq=1, trip="TA"))
    assert c.post("/api/ack", json={}).status_code == 409
    c.post("/api/confirm", json={"hospital_id": "H4"})
    assert c.post("/api/ack", json={}).status_code == 200
    assert c.get("/api/state").get_json()["ambulances"]["AMB001"]["selection"]["acked"] is True


def test_unknown_hospital_rejected(mod):
    assert mod.app.test_client().post("/api/confirm", json={"hospital_id": "NOPE"}).status_code == 400


def test_hospital_not_accepting_is_skipped_and_confirmation_cleared(mod):
    c = mod.app.test_client()
    post(c, reading(seq=1, trip="TN", hr=140, sys_=175))
    c.post("/api/confirm", json={"hospital_id": "H2"})
    c.post("/api/hospitals/H2", json={"accepting": False})
    post(c, reading(seq=2, trip="TN", hr=140, sys_=175))
    sel = c.get("/api/state").get_json()["ambulances"]["AMB001"]["selection"]
    assert sel["confirmed"] is None and sel["recommended_name"] != "Sample Cardiac Centre"


def test_buffered_readings_stored_but_do_not_overwrite_latest_then_sync_event(mod):
    c = mod.app.test_client()
    post(c, reading(seq=10, trip="TB", ts=2000, hr=90))
    post(c, reading(seq=7, trip="TB", ts=1000, hr=70, buffered=True))     # older, replayed late
    post(c, reading(seq=8, trip="TB", ts=1500, hr=75, buffered=True))
    st = c.get("/api/state").get_json()["ambulances"]["AMB001"]
    assert st["latest"]["hr"] == 90                                      # newest reading kept
    post(c, reading(seq=11, trip="TB", ts=3000, hr=92))
    events = [e["text"] for e in c.get("/api/state").get_json()["events"]]
    assert any("Synced 2 buffered readings" in t for t in events)
    rows = c.get("/api/trips/TB/readings").get_json()
    assert len(rows) == 4                                                # nothing lost


def test_api_key_enforced_when_set(mod, monkeypatch):
    monkeypatch.setattr(mod, "API_KEY", "secret")
    c = mod.app.test_client()
    assert post(c, reading()).status_code == 401
    assert post(c, reading(), headers={"X-API-Key": "secret"}).status_code == 200


def test_new_trip_resets_selection(mod):
    c = mod.app.test_client()
    post(c, reading(seq=1, trip="T-A"))
    c.post("/api/confirm", json={"hospital_id": "H1"})
    post(c, reading(seq=1, trip="T-B"))
    sel = c.get("/api/state").get_json()["ambulances"]["AMB001"]["selection"]
    assert sel["confirmed"] is None


def test_health_and_home(mod):
    c = mod.app.test_client()
    assert c.get("/api/health").get_json()["status"] == "ok"
    assert c.get("/").status_code == 200


# ---------------------------------------------------------------- added: severity levels
def test_any_single_abnormal_vital_is_at_least_elevated():
    from rules import severity
    n = {"hr": 80, "spo2": 97, "sys": 120, "dia": 78, "temp": 36.8}
    for change in ({"hr": 130}, {"sys": 170}, {"dia": 115}, {"temp": 39.0}, {"spo2": 91}):
        assert severity({**n, **change})["label"] == "Elevated", change


def test_one_severe_vital_is_critical_even_with_a_low_total():
    from rules import severity
    n = {"hr": 80, "spo2": 97, "sys": 120, "dia": 78, "temp": 36.8}
    for change in ({"hr": 155}, {"sys": 190}, {"spo2": 85}, {"sys": 80}):
        s = severity({**n, **change})
        assert s["label"] == "Critical" and s["override"] is True, change
    assert severity(n)["label"] == "Stable"


def test_diastolic_now_counts_and_is_cardiac():
    from rules import severity, condition
    v = {"hr": 80, "spo2": 97, "sys": 120, "dia": 118, "temp": 36.8}
    assert severity(v)["score"] == 2 and condition(v) == "Cardiac"


# ---------------------------------------------------------------- added: acknowledgement and live vitals
def test_vitals_keep_updating_after_hospital_acknowledges(mod):
    c = mod.app.test_client()
    post(c, reading(seq=1, trip="TK"))
    c.post("/api/confirm", json={"hospital_id": "H1"})
    assert c.post("/api/ack", json={}).status_code == 200
    post(c, reading(seq=2, trip="TK", hr=155, sys_=190))          # patient worsens after the ack
    s = c.get("/api/state").get_json()["ambulances"]["AMB001"]
    assert s["selection"]["acked"] is True                         # still acknowledged
    assert s["latest"]["hr"] == 155 and s["severity"]["label"] == "Critical"
    events = [e["text"] for e in c.get("/api/state").get_json()["events"]]
    assert any("Severity changed: Stable -> Critical" in t for t in events)


def test_changing_hospital_logs_a_diversion_and_needs_a_new_ack(mod):
    c = mod.app.test_client()
    post(c, reading(seq=1, trip="TD"))
    c.post("/api/confirm", json={"hospital_id": "H1"})
    c.post("/api/ack", json={})
    c.post("/api/confirm", json={"hospital_id": "H2"})
    s = c.get("/api/state").get_json()
    assert s["ambulances"]["AMB001"]["selection"]["acked"] is False
    assert any("Patient diverted" in e["text"] for e in s["events"])


# ---------------------------------------------------------------- added: two ambulances
def test_two_ambulances_are_kept_separate(mod):
    c = mod.app.test_client()
    post(c, reading(seq=1, trip="TA1"))                                           # AMB001 normal
    post(c, reading(seq=1, trip="TB1", ambulance_id="AMB002", hr=155, sys_=190))   # AMB002 critical
    amb = c.get("/api/state").get_json()["ambulances"]
    assert set(amb) == {"AMB001", "AMB002"}
    assert amb["AMB001"]["severity"]["label"] == "Stable"
    assert amb["AMB002"]["severity"]["label"] == "Critical"
    assert amb["AMB001"]["selection"]["recommended_name"] != amb["AMB002"]["selection"]["recommended_name"]


def test_confirm_and_ack_apply_to_the_right_ambulance(mod):
    c = mod.app.test_client()
    post(c, reading(seq=1, trip="TA2"))
    post(c, reading(seq=1, trip="TB2", ambulance_id="AMB002"))
    c.post("/api/confirm", json={"ambulance_id": "AMB002", "hospital_id": "H3"})
    c.post("/api/ack", json={"ambulance_id": "AMB002"})
    amb = c.get("/api/state").get_json()["ambulances"]
    assert amb["AMB002"]["selection"]["confirmed"] == "H3" and amb["AMB002"]["selection"]["acked"] is True
    assert amb["AMB001"]["selection"]["confirmed"] is None and amb["AMB001"]["selection"]["acked"] is False


# ---------------------------------------------------------------- added: traffic junctions through the API
def test_junction_follows_the_ambulance_through_the_stages(mod):
    c = mod.app.test_client()
    j = mod.CFG["junctions"][0]

    def at(x):                                       # x metres north of the junction
        return {"lat": j["lat"] + x / 111195.0, "lng": j["lng"]}

    def jstate():
        return next(x for x in c.get("/api/state").get_json()["junctions"] if x["id"] == j["id"])

    post(c, reading(seq=1, trip="TJ", **at(450)));  assert jstate()["state"] == "ADVANCE"
    post(c, reading(seq=2, trip="TJ", **at(150)));  assert (jstate()["state"], jstate()["signal"]) == ("PREEMPT", "amber")
    post(c, reading(seq=3, trip="TJ", **at(10)))
    post(c, reading(seq=4, trip="TJ", **at(-60)));  assert jstate()["state"] == "RETURNING"
    texts = [e["text"] for e in c.get("/api/state").get_json()["events"]]
    assert any("preemption call" in t for t in texts) and any("has passed" in t for t in texts)
    assert c.get("/api/junctions").status_code == 200


def test_new_trip_releases_the_junction(mod):
    c = mod.app.test_client()
    j = mod.CFG["junctions"][0]
    post(c, reading(seq=1, trip="TN1", lat=j["lat"] + 150 / 111195.0, lng=j["lng"]))
    assert mod.JM.snapshot()[0]["state"] == "PREEMPT"
    post(c, reading(seq=1, trip="TN2"))               # same ambulance starts a new trip far away
    assert mod.JM.snapshot()[0]["state"] == "RETURNING"
