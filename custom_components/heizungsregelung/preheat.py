"""Vorausschauendes Aufheizen (ohne Home-Assistant-Abhängigkeiten, testbar).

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
    return PlanStep(at, temp, entity_id)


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
        return cls(max(FACTOR_MIN, min(FACTOR_MAX, f)), list(d.get("history") or [])[-HISTORY_LEN:])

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
                ratio = actual / ev.predicted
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
