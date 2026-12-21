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
    assert cal.factor == pytest.approx(rec["gemessen_min"] / 60, abs=0.02)  # Median eines Vorgangs
    # Persistenz
    cal2 = Calibration.from_dict(cal.as_dict())
    assert cal2.factor == cal.factor and cal2.history == cal.history


def test_calibration_aborts_on_window_and_plan_change():
    cal = Calibration()
    def pred(a, b):
        return 60.0

    cal.observe(NOW, 18.0, 21.0, 18.0, False, pred)
    assert cal.event is not None
    cal.observe(NOW + timedelta(minutes=5), 18.5, 21.0, 21.0, True, pred)  # Fenster auf
    assert cal.event is None and cal.factor == 1.0
    cal.observe(NOW + timedelta(minutes=10), 18.5, 21.0, 18.0, False, pred)
    cal.observe(NOW + timedelta(minutes=15), 18.6, 19.0, 21.0, False, pred)  # Plan geändert
    assert cal.event is None and cal.history == []


# ---------------------------------------------------------------------- Absenken
from custom_components.heizungsregelung.preheat import (  # noqa: E402
    CoolCalibration,
    predicted_drop,
    setback_early,
)


def test_slot_minutes_from_plan():
    at = NOW + timedelta(hours=1)
    p = plan(at, temps=(18, 21, 18), nxt=2)
    p[2]["timeslots"] = ["00:00 - 06:30", "06:30 - 20:30:00", "20:30:00 - 00:00:00"]
    step = plan_step_from_scheduler(*p, "climate.wz")
    assert step.temp == 18 and step.slot_minutes == 210
    p[2]["timeslots"][2] = "06:30 - 07:00"
    assert plan_step_from_scheduler(*p, "climate.wz").slot_minutes == 30


def test_setback_early_tolerance_and_cap():
    lr = model(a=0.015)  # 21 °C bei 0 °C außen: ≈ 0,32 K/h Auskühlung
    res = setback_early(lr, 21.0, 21.0, 0.0, 300, 120, 0.5)
    assert 80 <= res.early_min <= 100 and res.end_temp >= 20.5
    capped = setback_early(lr, 21.0, 21.0, 0.0, 300, 60, 0.5)
    assert capped.early_min == 60
    # Plan endet gleich: nicht früher als die verbleibende Zeit
    assert setback_early(lr, 21.0, 21.0, 0.0, 20, 120, 0.5).early_min == 20
    # Kühlt der Raum laut Korrektur doppelt so schnell, halbiert sich der Vorlauf
    fast = setback_early(lr, 21.0, 21.0, 0.0, 300, 240, 0.5, factor=2.0)
    assert fast.early_min == pytest.approx(res.early_min / 2, abs=6)


def test_cool_calibration():
    lr = model(a=0.015)
    cal = CoolCalibration()
    drop = lambda t: predicted_drop(lr, t, 0.0)  # noqa: E731
    cal.observe(NOW, 21.0, 21.0, None, False, drop)
    cal.observe(NOW + timedelta(minutes=1), 21.0, 18.0, 21.0, False, drop)  # Absenkung beginnt
    assert cal.event is not None
    rec = None
    for m in range(2, 70):
        rec = cal.observe(NOW + timedelta(minutes=m), 21.0 - 0.6 * (m - 1) / 60, 18.0, 18.0, False, drop) or rec
        if rec:
            break
    assert rec["gemessen_k"] == pytest.approx(0.6, abs=0.02)
    assert cal.factor > 1.0  # kühlt schneller als das Modell (≈ 0,32 K)
    assert CoolCalibration.from_dict(cal.as_dict()).factor == cal.factor


def test_start_does_not_run_away():
    """Regression 0.7.0: Der Vorlauf wächst, während der Raum abkühlt, und wird durch die
    verbleibende Zeit begrenzt. Der Start muss trotzdem einmal fällig werden."""
    from custom_components.heizungsregelung.preheat import schedule_start

    at = NOW + timedelta(hours=3)
    fired = None
    for m in range(0, 180):
        now = NOW + timedelta(minutes=m, seconds=28)
        until = (at - now).total_seconds() / 60
        needed = 150 + m * 0.5  # Raum kühlt weiter ab, es braucht immer länger
        lead = min(int(until), needed)  # wie im Controller: nie mehr als die verbleibende Zeit
        start, due = schedule_start(now, at, lead)
        if due:
            fired = m
            break
    assert fired is not None and fired <= 61


def test_outlier_factors_are_reset_on_load():
    assert CoolCalibration.from_dict({"factor": 2.85}).factor == 1.0
    assert CoolCalibration.from_dict({"factor": 0.3}).factor == 1.0
    assert CoolCalibration.from_dict({"factor": 1.4}).factor == 1.4
    assert Calibration.from_dict({"factor": 0.85}).factor == 0.85


# ---------------------------------------------------------------------- 0.8.1: Median und Nachsteuern
from custom_components.heizungsregelung.preheat import (  # noqa: E402
    ActivePreheat,
    check_pause,
    live_factor,
)


def test_median_ignores_single_outlier():
    cal = Calibration()
    t = NOW
    for actual in (60, 62, 300, 58, 61):  # ein gestörter Vorgang (Tür offen) mit 5-facher Dauer
        cal.add(t, 18.0, 20.0, actual, 60, "aufgeheizt")
    assert cal.factor == pytest.approx(61 / 60, abs=0.02)
    assert cal.history[-1]["verhaeltnis"] == pytest.approx(61 / 60, abs=0.01)


def test_old_history_is_recalculated_on_load():
    """Einträge aus 0.8.0 haben kein Verhältnis – es wird aus gemessen/Modell berechnet."""
    old = {
        "factor": 1.01,
        "history": [
            {"zeit": "x", "von": 18.1, "auf": 19.0, "gemessen_min": 96, "modell_min": 109, "faktor": 0.9},
            {"zeit": "x", "von": 18.9, "auf": 20.0, "gemessen_min": 317, "modell_min": 143, "faktor": 1.23},
            {"zeit": "x", "von": 18.2, "auf": 19.0, "gemessen_min": 63, "modell_min": 128, "faktor": 1.01},
        ],
    }
    cal = Calibration.from_dict(old)
    assert cal.factor == pytest.approx(96 / 109, abs=0.01)  # Median statt gleitendem Mittel
    assert Calibration.from_dict({"factor": 1.4}).factor == 1.4  # ohne Messungen: gespeicherter Faktor


def test_live_factor():
    lr = model()
    assert live_factor(lr, 18.0, 18.1, 0.0, 60) is None  # kaum wärmer
    assert live_factor(lr, 18.0, 19.0, 0.0, 10) is None  # zu früh
    m = lr.minutes_to_target(18.0, 19.0, 0.0)
    assert live_factor(lr, 18.0, 19.0, 0.0, 40) is None  # seit 0.8.2 erst ab 45 min
    f = live_factor(lr, 18.0, 19.0, 0.0, 50)
    assert f == pytest.approx(50 / m, abs=0.01)


def test_pause_when_room_heats_much_faster():
    """Wannenbad-Fall vom 11.12.: Modell erwartet über 2 h, der Raum ist nach 40 min fast warm."""
    lr = model()
    at = NOW + timedelta(minutes=190)
    act = ActivePreheat(at, 21.0, 18.0, NOW, 18.0)
    now = NOW + timedelta(minutes=50)
    pr = check_pause(lr, act, now, 20.6, 0.0, 180, 10)
    assert pr is not None
    assert pr.ahead_min >= 30 and pr.live < 0.6
    assert pr.factor == pytest.approx((pr.live * 1.0) ** 0.5, abs=0.01)  # mit dem Gelernten gemittelt
    assert now < pr.resume_at < at
    # Heizt der Raum wie erwartet oder langsamer, wird nicht pausiert
    m = lr.minutes_to_target(18.0, 19.0, 0.0)
    slow = check_pause(lr, act, NOW + timedelta(minutes=m * 1.2), 19.0, 0.0, 180, 10)
    assert slow is None
    # Kurz vor dem Planzeitpunkt nicht mehr pausieren
    assert check_pause(lr, act, at - timedelta(minutes=25), 20.9, 0.0, 180, 10) is None


# ---------------------------------------------------------------------- 0.8.2: Pause nachrechnen, nur echte Vorgänge lernen
from custom_components.heizungsregelung.preheat import (  # noqa: E402
    ART_AFTER_PAUSE,
    ART_LIVE,
    PausedPreheat,
    blend,
    resume_time,
)


def test_blend_is_geometric_mean():
    assert blend(0.4, 1.0) == pytest.approx(0.632, abs=0.01)
    assert blend(0.5, 2.0) == pytest.approx(1.0)
    assert blend(0.1, 0.1) == pytest.approx(0.33)  # begrenzt


def test_live_and_after_pause_measurements_do_not_count():
    """Küchen-Fall KW 51: kurze Messungen drückten den Faktor von 1,30 auf 0,45."""
    cal = Calibration()
    for actual in (78, 78, 78):
        cal.add(NOW, 18.0, 20.0, actual, 60, "aufgeheizt")
    assert cal.factor == pytest.approx(1.3)
    rec = cal.add(NOW, 18.0, 18.8, 30, 107, ART_LIVE)
    assert rec["gewertet"] is False
    cal.add(NOW, 18.8, 19.5, 19, 41, ART_AFTER_PAUSE)
    cal.add(NOW, 18.6, 19.0, 29, 68, ART_AFTER_PAUSE)
    assert cal.factor == pytest.approx(1.3)
    # auch beim Laden aus dem Speicher (Einträge aus 0.8.1)
    assert Calibration.from_dict(cal.as_dict()).factor == pytest.approx(1.3)


def test_heat_after_resume_is_marked():
    cal = Calibration(factor=1.0)
    def pred(a, b):
        return 60.0

    cal.observe(NOW, 18.0, 18.0, 18.0, False, pred)
    cal.mark_resume(NOW)
    t = NOW + timedelta(minutes=1)
    cal.observe(t, 18.5, 20.0, 18.0, False, pred)  # Sollwert springt nach der Pause
    assert cal.event is not None and cal.event.art == ART_AFTER_PAUSE
    rec = cal.observe(t + timedelta(minutes=20), 19.9, 20.0, 20.0, False, pred)
    assert rec is not None and rec["art"] == ART_AFTER_PAUSE and rec["gewertet"] is False
    assert cal.factor == 1.0
    # Ohne Pause ist der nächste Vorgang wieder ein voller
    cal.observe(t + timedelta(minutes=30), 18.0, 18.0, 20.0, False, pred)
    cal.observe(t + timedelta(minutes=31), 18.0, 20.0, 18.0, False, pred)
    assert cal.event.art == "aufgeheizt"


def test_resume_mark_expires():
    cal = Calibration()
    def pred(a, b):
        return 60.0

    cal.mark_resume(NOW)
    cal.observe(NOW + timedelta(minutes=10), 18.0, 18.0, 18.0, False, pred)
    assert cal.resumed_at is None


def test_resume_time_follows_room_temperature():
    """Wannenbad-Fall: Heizkörper heizt in der Pause nach → später weiter; kühlt aus → früher."""
    lr = model()
    at = NOW + timedelta(minutes=180)
    paused = PausedPreheat(NOW + timedelta(minutes=60), at, 1.0, 18.0, 21.0)
    warm = resume_time(lr, paused, NOW, 20.0, 0.0, 180, 10)
    cold = resume_time(lr, paused, NOW, 18.0, 0.0, 180, 10)
    assert NOW <= cold < warm < at
    # nie vor jetzt, auch wenn das Ziel nicht mehr erreichbar ist
    late = NOW + timedelta(minutes=170)
    assert resume_time(lr, paused, late, 18.0, 0.0, 180, 10) == late
    # kurz vor der Planzeit schon warm: erst zur Planzeit weiter
    assert resume_time(lr, paused, at - timedelta(minutes=10), 21.0, 0.0, 180, 10) == at
    # warm, aber noch 3 h bis zum Plan: Raum kühlt bis dahin ab, Neustart davor
    assert NOW < resume_time(lr, paused, NOW, 21.0, 0.0, 180, 10) < at


def test_paused_preheat_storage():
    p = PausedPreheat(NOW, NOW + timedelta(hours=1), 0.7, 17.0, 20.0)
    back = PausedPreheat.from_stored(p.as_dict())
    assert back.resume_at == p.resume_at and back.factor == 0.7 and back.goal == 20.0
    old = PausedPreheat.from_stored([NOW.isoformat(), (NOW + timedelta(hours=1)).isoformat()])
    assert old is not None and old.goal is None
    lr = model()
    assert resume_time(lr, old, NOW, 18.0, 0.0, 180, 10) == old.resume_at  # 0.8.1-Pausen unverändert
    assert PausedPreheat.from_stored({"weiter_ab": "kaputt"}) is None
