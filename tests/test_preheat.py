"""Tests für das vorausschauende Aufheizen."""

from datetime import datetime, timedelta, timezone

import pytest

from custom_components.heizungsregelung.learn import RoomLearner
from custom_components.heizungsregelung.preheat import (
    Calibration,
    lead_time,
    next_plan_step,
    plan_step_from_scheduler,
)

TZ = timezone(timedelta(hours=1))
NOW = datetime(2026, 11, 30, 2, 0, tzinfo=TZ)


def model(a=0.015, b=0.04, c=0.0):
    lr = RoomLearner()
    lr.fit.theta = [a, b, c]
    lr.vl_heat = 45.0
    return lr


def plan(at, temps=(18, 21, 18), nxt=1, entities=("climate.wz",), state="on"):
    return (
        "switch.schedule_wz",
        state,
        {
            "entities": list(entities),
            "next_trigger": at.isoformat(),
            "next_slot": nxt,
            "actions": [
                {"service": "climate.set_temperature", "data": {"hvac_mode": "heat", "temperature": t}} for t in temps
            ],
        },
    )


def test_plan_step_parsing():
    at = NOW + timedelta(hours=4, minutes=30)
    step = plan_step_from_scheduler(*plan(at), "climate.wz")
    assert step.temp == 21 and step.at == at
    assert plan_step_from_scheduler(*plan(at, state="off"), "climate.wz") is None
    assert plan_step_from_scheduler(*plan(at), "climate.kueche") is None
    # mehrere Pläne: der früheste innerhalb von 12 h zählt
    late = plan(NOW + timedelta(hours=20))
    early = plan(NOW + timedelta(hours=2), temps=(18, 20, 18))
    s = next_plan_step([late, early], "climate.wz", NOW)
    assert s.temp == 20
    assert next_plan_step([late], "climate.wz", NOW) is None


def test_lead_time_matches_model():
    lr = model()
    # Raum 18 °C, Ziel 21 °C in 6 h, 0 °C außen, 45 °C Vorlauf
    res = lead_time(lr, 18.0, 18.0, 21.0, 0.0, 360, 600)
    assert res.reachable
    direct = lr.minutes_to_target(18.0, 21.0 - 0.15, 0.0)  # Ziel gilt ab 0,2 K darunter als erreicht
    assert res.lead_min == pytest.approx(direct, abs=6)
    # Mit Korrekturfaktor 1,5 (Raum heizt langsamer als gedacht) braucht es länger
    slow = lead_time(lr, 18.0, 18.0, 21.0, 0.0, 600, 600, factor=1.5)
    assert slow.lead_min > res.lead_min * 1.3


def test_lead_time_cap_and_already_warm():
    lr = model()
    capped = lead_time(lr, 18.0, 18.0, 21.0, 0.0, 600, 60)
    assert capped.lead_min == 60 and not capped.reachable and capped.expected < 21
    warm = lead_time(lr, 21.0, 18.0, 20.5, 0.0, 30, 180)
    assert warm.lead_min == 0 and warm.reachable


def test_room_cools_before_start():
    """Kühlt der Raum bis zum Start weiter ab, muss früher begonnen werden als ab dem jetzigen Wert."""
    lr = model(a=0.02, b=0.05)
    res = lead_time(lr, 20.0, 17.0, 21.0, 0.0, 600, 600)
    from_now = lr.minutes_to_target(20.0, 21.0, 0.0)
    assert res.reachable and res.lead_min > from_now


def test_calibration_learns_factor():
    cal = Calibration()
    t0 = NOW
    pred = lambda a, b: 60.0  # Modell sagt 60 min  # noqa: E731
    assert cal.observe(t0, 18.0, 18.0, None, False, pred) is None
    assert cal.observe(t0 + timedelta(minutes=1), 18.0, 21.0, 18.0, False, pred) is None  # Sprung -> Start
    assert cal.event is not None
    rec = None
    for m in range(2, 200):
        tin = 18.0 + 3.0 * m / 90  # tatsächlich 90 min
        rec = cal.observe(t0 + timedelta(minutes=m), tin, 21.0, 21.0, False, pred) or rec
        if rec:
            break
    assert rec["gemessen_min"] == pytest.approx(83, abs=2)  # 20,8 °C nach 84 min, Start in Minute 1
    assert cal.factor == pytest.approx(0.7 + 0.3 * rec["gemessen_min"] / 60, abs=0.02)
    # Persistenz
    cal2 = Calibration.from_dict(cal.as_dict())
    assert cal2.factor == cal.factor and cal2.history == cal.history


def test_calibration_aborts_on_window_and_plan_change():
    cal = Calibration()
    pred = lambda a, b: 60.0  # noqa: E731
    cal.observe(NOW, 18.0, 21.0, 18.0, False, pred)
    assert cal.event is not None
    cal.observe(NOW + timedelta(minutes=5), 18.5, 21.0, 21.0, True, pred)  # Fenster auf
    assert cal.event is None and cal.factor == 1.0
    cal.observe(NOW + timedelta(minutes=10), 18.5, 21.0, 18.0, False, pred)
    cal.observe(NOW + timedelta(minutes=15), 18.6, 19.0, 21.0, False, pred)  # Plan geändert
    assert cal.event is None and cal.history == []
