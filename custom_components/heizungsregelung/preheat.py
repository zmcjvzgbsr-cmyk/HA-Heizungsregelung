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
  mit der Vorhersage verglichen. Das Verhältnis fließt gleitend in einen Korrekturfaktor ein.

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
FACTOR_MIN, FACTOR_MAX = 0.5, 3.0
FACTOR_ALPHA = 0.3
EVENT_MIN_MINUTES = 15
EVENT_MAX = timedelta(hours=12)
HISTORY_LEN = 8
RATIO_MIN, RATIO_MAX = 0.5, 2.0  # ein einzelner Vorgang verschiebt den Faktor höchstens so weit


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


@dataclass
class Calibration:
    """Korrekturfaktor je Raum aus echten Aufheizvorgängen (gemessen ÷ vorhergesagt)."""

    factor: float = 1.0
    history: list[dict[str, Any]] = field(default_factory=list)
    event: HeatEvent | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"factor": self.factor, "history": self.history}

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> Calibration:
        d = d or {}
        try:
            f = float(d.get("factor", 1.0))
        except (TypeError, ValueError):
            f = 1.0
        if not RATIO_MIN <= f <= RATIO_MAX:
            f = 1.0  # aus Version 0.7.0 übernommene Ausreißer verwerfen
        return cls(f, list(d.get("history") or [])[-HISTORY_LEN:])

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
                ratio = max(RATIO_MIN, min(RATIO_MAX, actual / ev.predicted))  # Ausreißer begrenzen
                self.factor = max(
                    FACTOR_MIN, min(FACTOR_MAX, (1 - FACTOR_ALPHA) * self.factor + FACTOR_ALPHA * ratio)
                )
                rec = {
                    "zeit": ev.start.isoformat(timespec="minutes"),
                    "von": round(ev.tin, 1),
                    "auf": round(ev.target, 1),
                    "gemessen_min": round(actual),
                    "modell_min": round(ev.predicted),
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
            and target - prev_target >= MIN_STEP_K
            and tin < target - 0.3
        ):
            pred = predict(tin, target)
            if pred is not None:
                self.event = HeatEvent(now, tin, target, pred)
        return None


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
        if not RATIO_MIN <= f <= RATIO_MAX:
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
                ratio = max(RATIO_MIN, min(RATIO_MAX, drop / ev.predicted_drop))  # Ausreißer begrenzen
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
