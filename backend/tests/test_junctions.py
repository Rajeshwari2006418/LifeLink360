import os, sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from junctions import JunctionManager, NORMAL, ADVANCE, PREEMPT, GREEN, RETURNING

M = 111195.0                                        # metres per degree of latitude
JUNCTION = [{"id": "J1", "name": "Junction 1", "lat": 0.0, "lng": 0.0}]


def build(**cfg):
    log = []
    return JunctionManager(JUNCTION, cfg, lambda text, amb=None: log.append(text)), log


def move(jm, amb, x, t, speed=40):
    """Ambulance x metres north of the junction (negative = south) at time t seconds."""
    return jm.update(amb, x / M, 0.0, int(t * 1000), speed)


def snap(jm):
    return jm.snapshot()[0]


def test_far_ambulance_leaves_junction_normal():
    jm, _ = build()
    move(jm, "A", 800, 0)
    assert snap(jm)["state"] == NORMAL and snap(jm)["queue"] == []


def test_advance_notice_does_not_touch_the_signal():
    jm, _ = build()
    move(jm, "A", 450, 0)
    assert snap(jm)["state"] == ADVANCE and snap(jm)["signal"] == "normal"


def test_preemption_goes_amber_then_all_red_then_green():
    jm, _ = build()
    move(jm, "A", 190, 0)
    assert (snap(jm)["state"], snap(jm)["signal"]) == (PREEMPT, "amber")
    jm.tick(2900);  assert snap(jm)["signal"] == "amber"
    jm.tick(3100);  assert snap(jm)["signal"] == "all_red"
    jm.tick(4900);  assert snap(jm)["signal"] == "all_red"
    jm.tick(5100);  assert (snap(jm)["state"], snap(jm)["signal"]) == (GREEN, "ambulance_green")


def test_green_is_held_until_passed_then_returns_gradually_to_normal():
    jm, log = build()
    move(jm, "A", 190, 0)
    move(jm, "A", 100, 6); assert snap(jm)["state"] == GREEN
    move(jm, "A", 20, 7)
    move(jm, "A", -30, 8); assert snap(jm)["state"] == GREEN        # only 30 m beyond: not confirmed yet
    move(jm, "A", -70, 9)                                           # 50 m beyond its closest point
    s = snap(jm)
    assert s["state"] == RETURNING and s["signal"] == "recovering"
    assert s["offset_s"] == 9.0 and s["cycles_left"] == 3           # 9 s out of sync, 3 s fixed per cycle
    move(jm, "A", -600, 10)                                         # far away: forgotten
    jm.tick(19000); assert (snap(jm)["state"], snap(jm)["offset_s"]) == (RETURNING, 6.0)
    jm.tick(29000); assert (snap(jm)["state"], snap(jm)["offset_s"]) == (RETURNING, 3.0)
    jm.tick(39000); assert (snap(jm)["state"], snap(jm)["signal"]) == (NORMAL, "normal")
    assert any("back to normal timing" in t for t in log)


def test_ambulance_that_turns_away_cancels_without_preempting():
    jm, log = build()
    move(jm, "A", 450, 0); assert snap(jm)["state"] == ADVANCE
    move(jm, "A", 300, 1)
    move(jm, "A", 350, 2)
    move(jm, "A", 400, 3)                                           # 100 m further than its closest point
    assert snap(jm)["state"] == NORMAL
    assert not any("preemption call" in t for t in log)


def test_two_ambulances_junction_waits_for_the_last_one():
    jm, _ = build()
    move(jm, "A", 150, 0); move(jm, "B", 190, 0)
    assert snap(jm)["state"] == PREEMPT and snap(jm)["serving"] == "A"      # A arrives first
    move(jm, "A", 60, 6); move(jm, "B", 130, 6); assert snap(jm)["state"] == GREEN
    move(jm, "A", 0, 7);  move(jm, "B", 80, 7)
    move(jm, "A", -50, 8); move(jm, "B", 40, 8)
    assert snap(jm)["state"] == GREEN and snap(jm)["serving"] == "B"        # A passed, B has not
    move(jm, "B", 0, 9)
    move(jm, "B", -50, 10)
    assert snap(jm)["state"] == RETURNING                                    # only now does it recover


def test_lost_gps_releases_the_junction():
    jm, log = build()
    move(jm, "A", 150, 0)
    jm.tick(6000); assert snap(jm)["state"] == GREEN
    jm.tick(11000)                                                  # 11 s of silence, limit is 10 s
    assert snap(jm)["state"] == RETURNING and snap(jm)["queue"] == []
    assert any("lost GPS" in t for t in log)


def test_priority_is_never_held_longer_than_the_maximum():
    jm, log = build(max_hold_s=20)
    for t in (0, 5, 10, 15):
        move(jm, "A", 100, t)                                       # parked right at the junction
    assert snap(jm)["state"] in (PREEMPT, GREEN)
    move(jm, "A", 100, 20)
    assert snap(jm)["state"] == RETURNING and any("maximum hold" in t for t in log)
    move(jm, "A", 100, 25)
    assert snap(jm)["state"] == RETURNING                           # does not re-trigger for the same ambulance


def test_forget_releases_an_ambulance_whose_trip_ended():
    jm, _ = build()
    move(jm, "A", 150, 0)
    jm.tick(6000); assert snap(jm)["state"] == GREEN
    jm.forget("A", 7000)
    assert snap(jm)["state"] == RETURNING
