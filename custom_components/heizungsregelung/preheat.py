"""Vorausschauendes Aufheizen und Absenken (ohne Home-Assistant-Abhängigkeiten, testbar).

Idee: Ein Zeitplan hebt die Solltemperatur eines Raums zu einer festen Uhrzeit an (z. B. 21 °C
um 6:30). Ohne Vorlauf beginnt der Raum erst dann warm zu werden. Mit dem gelernten
Raummodell lässt sich ausrechnen, wie lange das Aufheizen dauert, und der Raum entsprechend
früher auf die neue Temperatur stellen.

- Vorhersage: Bis zum Start kühlt der Raum mit der gelernten Auskühlrate ab (höchstens bis
  auf den aktuellen Sollwert, den das Thermostat hält), danach heizt er mit der gelernten
  Aufheizrate. Gesucht ist der späteste Start, mit dem das Ziel pünktlich erreicht wird.
- Korrektur: Das Modell schätzt die Heizleistung bei Störungen eher zu klein oder zu groß.
  Jedes echte Aufheizen (Sollwert steigt um mindestens 0,5 K) wird deshalb mitgestoppt und
  mit der Vorhersage verglichen. Der Korrekturfaktor ist der Median der letzten Verhältnisse,
  damit einzelne gestörte Vorgänge (Tür offen, Besuch) ihn nicht verziehen.
- Nachsteuern: Während des Vorheizens wird nachgerechnet, wie schnell der Raum tatsächlich
  warm wird (frühestens nach 45 min; der gemessene Wert wird mit dem gelernten Faktor gemittelt,
  weil die Luft am Anfang oft schneller warm wird als der ganze Raum). Ist er deutlich zu früh
  dran, geht er zurück auf den alten Sollwert. Während der Pause wird der neue Start laufend
  mit der aktuellen Raumtemperatur nachgerechnet – heizt der Heizkörper nach, geht es später
  weiter, kühlt der Raum schneller aus, früher.
- Gelernt wird nur aus vollständigen Aufheizvorgängen. Die Prüfungen beim Vorheizen und das
  kurze Restaufheizen nach einer Pause werden zwar protokolliert, zählen aber nicht zum Median –
  sie sehen schneller aus, als der Raum wirklich ist.

Absenken: Endet ein Komfort-Zeitraum (z. B. 21 °C bis 20:30), wird der Raum schon vorher auf
die Absenktemperatur gestellt. Das Ventil schließt, der Raum zehrt von der gespeicherten Wärme
und liegt am Planende höchstens um die Toleranz unter der Komforttemperatur. Auch hier wird
jedes echte Absenken gemessen (Abkühlung in der ersten Stunde) und ein Korrekturfaktor gelernt.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

STEP_MIN = 5
MIN_STEP_K = 0.5  # erst ab diesem Sollwertsprung lohnt Vorheizen
HORIZON = timedelta(hours=12)
REACHED_K = 0.2  # Better Thermostat regelt mit Toleranz, ganz genau wird das Ziel selten erreicht
FACTOR_MIN, FACTOR_MAX = 0.33, 3.0
FACTOR_ALPHA = 0.3  # nur noch fürs Auskühlen
EVENT_MIN_MINUTES = 15
EVENT_MAX = timedelta(hours=12)
HISTORY_LEN = 12
MEDIAN_N = 5  # Korrekturfaktor = Median der letzten so vielen Aufheizvorgänge
RATIO_MIN, RATIO_MAX = 0.33, 3.0  # ein einzelner Vorgang wird auf diesen Bereich begrenzt
COOL_RATIO_MIN, COOL_RATIO_MAX = 0.5, 2.0
# Nachsteuern während des Vorheizens
LIVE_MIN_MINUTES = 45  # frühestens so lange nach dem Start beurteilen
LIVE_MIN_RISE = 0.3  # … und erst, wenn der Raum so viel wärmer geworden ist
PAUSE_MIN = 30  # erst ab so viel Vorsprung pausieren
ART_FULL = "aufgeheizt"
ART_LIVE = "beim Vorheizen"
ART_AFTER_PAUSE = "nach Pause"
NOT_COUNTED = {ART_LIVE, ART_AFTER_PAUSE}  # protokolliert, aber nicht im Median
RESUME_MARK = timedelta(minutes=5)  # so lange gilt die Markierung „nach Pause“ für den nächsten Vorgang


class Model(Protocol):
    def cool_rate(self, tin: float, tout: float) -> float: ...
    def heat_rate(self, tin: float, tout: float, vl: float | None = None, has_vl: bool = True) -> float: ...
    def minutes_to_target(
        self, tin: float, target: float, tout: float, vl: float | None = None, has_vl: bool = True
    ) -> float | None: ...


@dataclass
class PlanStep:
    """Nächster Sollwertwechsel aus einem Zeitplan."""

    at: datetime
    temp: float
    source: str
    slot_minutes: float | None = None  # wie lange der neue Wert laut Plan gilt


def _parse(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def plan_step_from_scheduler(entity_id: str, state: str, attrs: dict[str, Any], climate: str) -> PlanStep | None:
    """Nächsten Schritt eines Scheduler-Plans für ein Thermostat lesen (None = keiner)."""
    if state in ("off", "unavailable", "unknown") or climate not in (attrs.get("entities") or []):
        return None
    at = _parse(attrs.get("next_trigger"))
    idx = attrs.get("next_slot")
    actions = attrs.get("actions") or []
    if at is None or not isinstance(idx, int) or not 0 <= idx < len(actions):
        return None
    action = actions[idx] or {}
    if action.get("service") not in ("climate.set_temperature", "climate/set_temperature"):
        return None
    temp = (action.get("data") or {}).get("temperature")
    try:
        temp = float(temp)
    except (TypeError, ValueError):
        return None
    slots = attrs.get("timeslots") or []
    return PlanStep(at, temp, entity_id, _slot_minutes(slots[idx]) if idx < len(slots) else None)


def _slot_minutes(slot: Any) -> float | None:
    """Dauer eines Scheduler-Zeitslots wie "06:30 - 14:30" oder "20:30:00 - 00:00:00" in Minuten."""
    if not isinstance(slot, str) or " - " not in slot:
        return None
    try:
        a, b = (x.strip() for x in slot.split(" - ", 1))
        ma = int(a.split(":")[0]) * 60 + int(a.split(":")[1])
        mb = int(b.split(":")[0]) * 60 + int(b.split(":")[1])
    except (ValueError, IndexError):
        return None
    d = mb - ma
    return float(d if d > 0 else d + 24 * 60)


def next_plan_step(plans: list[tuple[str, str, dict[str, Any]]], climate: str, now: datetime) -> PlanStep | None:
    """Frühester künftiger Sollwertwechsel über alle Pläne innerhalb des Horizonts."""
    steps = [
        s
        for eid, st, attrs in plans
        if (s := plan_step_from_scheduler(eid, st, attrs, climate)) is not None and now < s.at <= now + HORIZON
    ]
    return min(steps, key=lambda s: s.at) if steps else None


@dataclass
class LeadResult:
    lead_min: int  # so viele Minuten vor dem Planzeitpunkt starten
    model_min: float | None  # reine Aufheizdauer laut Modell ab jetzt (ohne Korrektur)
    reachable: bool  # Ziel wird mit der erlaubten Vorlaufzeit erreicht
    expected: float  # erwartete Temperatur zum Planzeitpunkt


def lead_time(
    model: Model,
    tin: float,
    floor: float | None,
    target: float,
    tout: float,
    minutes_until: float,
    max_lead: float,
    factor: float = 1.0,
    vl: float | None = None,
    has_vl: bool = True,
) -> LeadResult:
    """Spätester Start vor dem Planzeitpunkt, damit der Raum dann das Ziel erreicht."""
    until = max(0, int(minutes_until))
    cap = int(min(until, max_lead))
    factor = max(FACTOR_MIN, min(FACTOR_MAX, factor))
    # Verlauf ohne Heizen bis zum Planzeitpunkt; das Thermostat hält dabei den aktuellen Sollwert
    lower = min(floor, tin) if floor is not None else None
    cooled = [tin]
    t = tin
    for _ in range(until):
        t -= max(0.0, model.cool_rate(t, tout)) / 60.0
        if lower is not None:
            t = max(t, lower)
        cooled.append(t)

    def heat_for(start_temp: float, minutes: int) -> float:
        x = start_temp
        for _ in range(minutes):
            x += model.heat_rate(x, tout, vl, has_vl) / factor / 60.0
            if x >= target:
                break
        return x

    model_min = model.minutes_to_target(tin, target, tout, vl, has_vl)
    reached = cooled[until]
    for lead in [*range(0, cap, STEP_MIN), cap]:
        reached = heat_for(cooled[until - lead], lead) if lead else cooled[until]
        if reached >= target - REACHED_K:
            return LeadResult(lead, model_min, True, reached)
    return LeadResult(cap, model_min, False, reached)


@dataclass
class HeatEvent:
    """Ein laufendes Aufheizen, das mit der Vorhersage verglichen wird."""

    start: datetime
    tin: float
    target: float
    predicted: float
    art: str = ART_FULL


def counts(rec: dict[str, Any]) -> bool:
    """Zählt dieser gespeicherte Vorgang zum Korrekturfaktor?"""
    return rec.get("art") not in NOT_COUNTED


def _ratio_of(rec: dict[str, Any]) -> float | None:
    """Verhältnis gemessen ÷ Modell eines gespeicherten Vorgangs (auch für Einträge aus 0.7/0.8)."""
    r = rec.get("verhaeltnis")
    if r is None:
        try:
            r = float(rec["gemessen_min"]) / float(rec["modell_min"])
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            return None
    try:
        return max(RATIO_MIN, min(RATIO_MAX, float(r)))
    except (TypeError, ValueError):
        return None


def _median(values: list[float]) -> float:
    v = sorted(values)
    n = len(v)
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


@dataclass
class Calibration:
    """Korrekturfaktor je Raum aus echten Aufheizvorgängen (Median von gemessen ÷ vorhergesagt)."""

    factor: float = 1.0
    history: list[dict[str, Any]] = field(default_factory=list)
    event: HeatEvent | None = None
    resumed_at: datetime | None = None  # Vorheizen wurde gerade nach einer Pause fortgesetzt

    def as_dict(self) -> dict[str, Any]:
        return {"factor": self.factor, "history": self.history}

    def mark_resume(self, now: datetime) -> None:
        """Der nächste Aufheizvorgang ist ein Restaufheizen nach einer Pause."""
        self.resumed_at = now

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> Calibration:
        d = d or {}
        cal = cls(1.0, list(d.get("history") or [])[-HISTORY_LEN:])
        if not cal._refresh():
            try:
                f = float(d.get("factor", 1.0))
            except (TypeError, ValueError):
                f = 1.0
            cal.factor = f if 0.5 <= f <= 2.0 else 1.0  # Ausreißer aus 0.7.0 verwerfen
        return cal

    def _refresh(self) -> bool:
        """Faktor aus den letzten Vorgängen neu berechnen; False, wenn es keine gibt."""
        ratios = [r for rec in self.history if counts(rec) and (r := _ratio_of(rec)) is not None][-MEDIAN_N:]
        if not ratios:
            return False
        self.factor = max(FACTOR_MIN, min(FACTOR_MAX, _median(ratios)))
        return True

    def add(self, start: datetime, tin: float, target: float, actual: float, predicted: float, how: str) -> dict:
        """Einen gemessenen Vorgang aufnehmen und den Faktor neu berechnen."""
        ratio = max(RATIO_MIN, min(RATIO_MAX, actual / predicted))
        rec = {
            "zeit": start.isoformat(timespec="minutes"),
            "von": round(tin, 1),
            "auf": round(target, 1),
            "gemessen_min": round(actual),
            "modell_min": round(predicted),
            "verhaeltnis": round(ratio, 2),
            "art": how,
        }
        self.history = (self.history + [rec])[-HISTORY_LEN:]
        self._refresh()
        rec["faktor"] = round(self.factor, 2)
        rec["gewertet"] = how not in NOT_COUNTED
        return rec

    def observe(
        self,
        now: datetime,
        tin: float | None,
        target: float | None,
        prev_target: float | None,
        blocked: bool,
        predict,
    ) -> dict[str, Any] | None:
        """Einen Minutenwert verarbeiten; gibt ein abgeschlossenes Ergebnis zurück."""
        ev = self.event
        if ev is not None:
            if blocked or target is None or abs(target - ev.target) > 0.05 or now - ev.start > EVENT_MAX:
                self.event = None  # Fenster offen, Plan geändert oder zu lange: nicht werten
                ev = None
            elif tin is not None and tin >= ev.target - REACHED_K:
                self.event = None
                actual = (now - ev.start).total_seconds() / 60
                if actual < EVENT_MIN_MINUTES or ev.predicted < EVENT_MIN_MINUTES:
                    return None
                return self.add(ev.start, ev.tin, ev.target, actual, ev.predicted, ev.art)
        if (
            ev is None
            and not blocked
            and tin is not None
            and target is not None
            and prev_target is not None
            and target - prev_target >= MIN_STEP_K
            and tin < target - 0.3
        ):
            pred = predict(tin, target)
            if pred is not None:
                after_pause = self.resumed_at is not None and now - self.resumed_at <= RESUME_MARK
                self.event = HeatEvent(now, tin, target, pred, ART_AFTER_PAUSE if after_pause else ART_FULL)
                self.resumed_at = None
        if self.resumed_at is not None and now - self.resumed_at > RESUME_MARK:
            self.resumed_at = None
        return None


def blend(live: float, learned: float) -> float:
    """Live-Messung und gelernten Faktor mitteln (geometrisch, damit 0,5× und 2× gleich wiegen)."""
    learned = max(FACTOR_MIN, min(FACTOR_MAX, learned))
    return max(FACTOR_MIN, min(FACTOR_MAX, (live * learned) ** 0.5))


def live_factor(
    model: Model, tin_start: float, tin_now: float, tout: float, elapsed_min: float
) -> float | None:
    """Wie schnell heizt der Raum gerade im Vergleich zum Modell? (>1 = langsamer)

    None, solange zu wenig Zeit vergangen oder der Raum zu wenig wärmer geworden ist.
    """
    if elapsed_min < LIVE_MIN_MINUTES or tin_now - tin_start < LIVE_MIN_RISE:
        return None
    m = model.minutes_to_target(tin_start, tin_now, tout)
    if not m or m < EVENT_MIN_MINUTES:
        return None
    return max(RATIO_MIN, min(RATIO_MAX, elapsed_min / m))


@dataclass
class ActivePreheat:
    """Ein laufendes Vorheizen, das nachgesteuert wird."""

    at: datetime  # Planzeitpunkt
    goal: float
    night: float  # Sollwert vor dem Vorheizen
    start: datetime
    tin_start: float


@dataclass
class PauseResult:
    resume_at: datetime
    ahead_min: int  # so viele Minuten wäre der Raum zu früh warm
    lead_min: int  # neuer Vorlauf ab dem Planzeitpunkt
    factor: float  # gemittelter Faktor, mit dem gerechnet wurde
    live: float  # reine Live-Messung


@dataclass
class PausedPreheat:
    """Ein pausiertes Vorheizen; der Neustart wird laufend nachgerechnet."""

    resume_at: datetime
    at: datetime  # Planzeitpunkt
    factor: float = 1.0
    night: float | None = None
    goal: float | None = None
    announced: datetime | None = None  # zuletzt im Protokoll genannter Neustart

    def as_dict(self) -> dict[str, Any]:
        return {
            "weiter_ab": self.resume_at.isoformat(),
            "plan": self.at.isoformat(),
            "faktor": self.factor,
            "nacht": self.night,
            "ziel": self.goal,
            "angekuendigt": None if self.announced is None else self.announced.isoformat(),
        }

    @classmethod
    def from_stored(cls, v: Any) -> PausedPreheat | None:
        """Gespeicherte Pause laden (0.8.1 speicherte nur [weiter ab, Planzeit])."""
        try:
            if isinstance(v, (list, tuple)):
                a, b = _parse(v[0]), _parse(v[1])
                return cls(a, b, announced=a) if a and b else None
            a, b = _parse(v.get("weiter_ab")), _parse(v.get("plan"))
            if not a or not b:
                return None
            night, goal = v.get("nacht"), v.get("ziel")
            return cls(
                a,
                b,
                float(v.get("faktor") or 1.0),
                None if night is None else float(night),
                None if goal is None else float(goal),
                _parse(v.get("angekuendigt")) or a,
            )
        except (TypeError, ValueError, IndexError, AttributeError):
            return None


def check_pause(
    model: Model,
    act: ActivePreheat,
    now: datetime,
    tin: float,
    tout: float,
    max_lead: float,
    puffer: float,
    learned: float = 1.0,
) -> PauseResult | None:
    """Ist der Raum so viel schneller als gedacht, dass Vorheizen pausieren sollte?"""
    elapsed = (now - act.start).total_seconds() / 60
    live = live_factor(model, act.tin_start, tin, tout, elapsed)
    if live is None:
        return None
    minutes_until = (act.at - now).total_seconds() / 60
    if minutes_until <= PAUSE_MIN:
        return None
    factor = blend(live, learned)
    res = lead_time(model, tin, act.night, act.goal, tout, minutes_until, max_lead, factor)
    if not res.reachable:
        return None
    lead = res.lead_min + (int(puffer) if res.lead_min > 0 else 0)
    ahead = int(minutes_until - lead)
    if ahead < PAUSE_MIN:
        return None
    return PauseResult(act.at - timedelta(minutes=lead), ahead, lead, factor, live)


def resume_time(
    model: Model,
    paused: PausedPreheat,
    now: datetime,
    tin: float,
    tout: float,
    max_lead: float,
    puffer: float,
) -> datetime:
    """Neustart einer Pause mit der aktuellen Raumtemperatur neu berechnen.

    Steigt der Raum in der Pause weiter (Heizkörper gibt Restwärme ab), verschiebt sich der
    Neustart nach hinten; kühlt er schneller aus als gedacht, nach vorn – nie vor jetzt.
    """
    if paused.goal is None:
        return paused.resume_at
    minutes_until = (paused.at - now).total_seconds() / 60
    if minutes_until <= 0:
        return now
    res = lead_time(model, tin, paused.night, paused.goal, tout, minutes_until, max_lead, paused.factor)
    if not res.reachable:
        return now
    lead = min(int(minutes_until), res.lead_min + (int(puffer) if res.lead_min > 0 else 0))
    return max(now, paused.at - timedelta(minutes=lead))


def schedule_start(now: datetime, at: datetime, lead_min: float) -> tuple[datetime, bool]:
    """Startzeitpunkt vor dem Planzeitpunkt und ob er jetzt fällig ist.

    Der Vorlauf wird auf ganze Minuten gerundet und kann nie länger sein als die verbleibende
    Zeit. Liegt der Start deshalb weniger als eine Minute in der Zukunft, ist er trotzdem fällig –
    sonst läuft er der Uhr Minute für Minute hinterher und wird nie erreicht.
    """
    start = at - timedelta(minutes=lead_min)
    return start, now >= start - timedelta(minutes=1)


# ---------------------------------------------------------------------- Absenken
SETBACK_MIN_SLOT = 90  # kürzere Absenkungen lohnen das frühe Umstellen nicht
UNDER_TARGET_K = 0.3  # liegt der Raum weiter unter dem Ziel, wird nicht früher abgesenkt
COOL_EVENT_MIN = 60
COOL_MIN_DROP = 0.1


@dataclass
class SetbackResult:
    early_min: int  # so viele Minuten vor dem Planende absenken
    end_temp: float  # erwartete Temperatur am Planende


def setback_early(
    model: Model,
    tin: float,
    comfort: float,
    tout: float,
    minutes_until: float,
    max_early: float,
    tolerance: float,
    factor: float = 1.0,
) -> SetbackResult:
    """Frühester Zeitpunkt zum Absenken, mit dem der Raum am Planende noch komfortabel ist."""
    start = max(comfort - UNDER_TARGET_K, min(tin, comfort + 0.5))
    cap = int(max(0, min(minutes_until, max_early)))
    factor = max(0.3, min(FACTOR_MAX, factor))
    t, best, best_t = start, 0, start
    for m in range(1, cap + 1):
        t -= model.cool_rate(t, tout) * factor / 60.0
        if t < comfort - tolerance:
            break
        if m % STEP_MIN == 0 or m == cap:
            best, best_t = m, t
    return SetbackResult(best, best_t)


@dataclass
class CoolEvent:
    start: datetime
    tin: float
    target: float
    predicted_drop: float


@dataclass
class CoolCalibration:
    """Korrekturfaktor fürs Auskühlen: gemessene ÷ vorhergesagte Abkühlung in der ersten Stunde."""

    factor: float = 1.0
    history: list[dict[str, Any]] = field(default_factory=list)
    event: CoolEvent | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"factor": self.factor, "history": self.history}

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> CoolCalibration:
        d = d or {}
        try:
            f = float(d.get("factor", 1.0))
        except (TypeError, ValueError):
            f = 1.0
        if not COOL_RATIO_MIN <= f <= COOL_RATIO_MAX:
            f = 1.0  # aus Version 0.7.0 übernommene Ausreißer verwerfen
        return cls(f, list(d.get("history") or [])[-HISTORY_LEN:])

    def observe(
        self,
        now: datetime,
        tin: float | None,
        target: float | None,
        prev_target: float | None,
        blocked: bool,
        predict_drop,
    ) -> dict[str, Any] | None:
        """Einen Minutenwert verarbeiten; gibt ein abgeschlossenes Ergebnis zurück."""
        ev = self.event
        if ev is not None:
            elapsed = (now - ev.start).total_seconds() / 60
            if blocked or target is None or abs(target - ev.target) > 0.05 or tin is None:
                self.event = None
                ev = None
            elif elapsed >= COOL_EVENT_MIN:
                self.event = None
                drop = ev.tin - tin
                if ev.predicted_drop < COOL_MIN_DROP:
                    return None
                ratio = max(COOL_RATIO_MIN, min(COOL_RATIO_MAX, drop / ev.predicted_drop))  # Ausreißer begrenzen
                self.factor = max(0.3, min(FACTOR_MAX, (1 - FACTOR_ALPHA) * self.factor + FACTOR_ALPHA * ratio))
                rec = {
                    "zeit": ev.start.isoformat(timespec="minutes"),
                    "von": round(ev.tin, 1),
                    "soll": round(ev.target, 1),
                    "gemessen_k": round(drop, 2),
                    "modell_k": round(ev.predicted_drop, 2),
                    "faktor": round(self.factor, 2),
                }
                self.history = (self.history + [rec])[-HISTORY_LEN:]
                return rec
        if (
            ev is None
            and not blocked
            and tin is not None
            and target is not None
            and prev_target is not None
            and prev_target - target >= MIN_STEP_K
            and tin > target + 0.3
        ):
            pred = predict_drop(tin)
            if pred is not None:
                self.event = CoolEvent(now, tin, target, pred)
        return None


def predicted_drop(model: Model, tin: float, tout: float, minutes: int = COOL_EVENT_MIN) -> float:
    """Vorhergesagte Abkühlung ohne Heizen über die angegebene Zeit (K)."""
    t = tin
    for _ in range(minutes):
        t -= model.cool_rate(t, tout) / 60.0
    return tin - t
