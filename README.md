# Heizungsregelung für Home Assistant

Eigene Integration, die einen modulierenden Gaskessel nach dem tatsächlichen Wärmebedarf der Räume führt und dazu Anwesenheit, Urlaub und wiederkehrende Abwesenheiten (z. B. Kinder jedes 2. Wochenende) steuert. Entstanden aus einer Sammlung von Automationen für eine Remeha Tzerra Ace mit Better Thermostat und dem [Scheduler](https://github.com/nielsfaber/scheduler-component).

## Was sie macht

**Kesselregelung**
- Heizbedarf = größte Unterdeckung (Ziel − Ist) aller Räume, begrenzt auf ±2 K. Räume mit offenem Fenster zählen nicht; nach dem Lüften wird der Bedarf eines Raums für die Nachlaufzeit auf die Lüften-Grenze begrenzt.
- Kessel-Sollwert = Raumfühler des Kessels + Schub-Faktor × Bedarf (höchstens Schub maximal), auf 0,5 °C gerundet. Ohne Bedarf: Ruhe-Sollwert.
- Hysterese: Start ab der Start-Schwelle und nach der Mindestpause (ab 1 K Bedarf sofort), Stopp bei der Stopp-Schwelle.
- Geschrieben wird beim Wechsel Heizen ↔ Ruhe sofort, sonst ab 2 K sofort und ab 1 K frühestens nach 15 Minuten.

**Betriebsarten** (Auswahl-Entität *Betriebsart*)
- *Alltag*: Scheduler-Pläne mit dem Alltags-Label laufen.
- *Urlaub zuhause*: Pläne mit dem Urlaubs-Label laufen.
- *Urlaub weg*: alle Pläne aus; der „Urlaub weg“-Plan läuft, oder alle Räume gehen auf die Urlaub-weg-Temperatur.

**Anwesenheit**
- Sind alle gewählten Personen länger als *Abwesend nach* weg: Pläne aus, Räume auf die Abwesenheitstemperatur.
- Ausnahme je Raum, z. B. Kinderzimmer nachmittags warm (eigenes Ende am Freitag möglich).
- Heimkehr: Pläne wieder an, der aktuelle Zeitslot wird sofort angewendet, und Räume werden mindestens auf die Heimkehrtemperatur gestellt (nachts 22–5 Uhr nicht).

**Wiederkehrende Abwesenheit je Raum**
- Schalter *Jedes 2. Wochenende weg* plus *Abwesend von/bis*. Der Raum hält dann die eingestellte Temperatur; ein Wächter stellt sie zurück, falls ein Plan dazwischenfunkt, und merkt sich den Planwert. Am Ende wird der Planwert wiederhergestellt und der Termin um das Intervall weitergeschoben.

**Lernendes Raummodell**
- Für jeden Raum mit smartem Thermostat lernt die Integration laufend, wie schnell er auskühlt (Wärmeverlust, abhängig von der Außentemperatur) und wie schnell er bei offenem Ventil warm wird (abhängig von der Vorlauftemperatur). Grundlage sind Raumtemperatur, Außentemperatur, Ventilstellung und Vorlauf; offene Fenster werden ausgeblendet.
- Beim ersten Start lernt das Modell aus den letzten 10 Tagen im Verlauf (Recorder), danach alle 15 Minuten weiter – aus 60-Minuten-Fenstern, bei groben Sensoren (0,5-K-Schritte) aus 120-Minuten-Fenstern. Ältere Daten verblassen langsam (Gedächtnis ≈ 10 Tage). Die Trägheit des Heizkörpers (≈ 20 min) ist berücksichtigt, Ausreißer wie offene Türen werden heruntergewichtet.
- Duschen und Kochen: Steigt die Luftfeuchte (Sensor aus der Fenster-Erinnerung) in 10 Minuten um mindestens 3 %-Punkte, werden die folgenden 45 Minuten nicht gelernt.
- Ventil-Kennlinie: Thermostatventile geben schon bei kleiner Öffnung viel Leistung ab. Das Modell rechnet parallel mit einer linearen, einer leicht und einer stark gekrümmten Kennlinie und nimmt je Raum die passendste (Attribut `ventil_kennlinie`).
- Sensoren je Raum: *Auskühlrate* (K/h), *Aufheizrate* (K/h, bei voll offenem Ventil) und *Zeit bis Zieltemperatur* (min). Sie bleiben leer, bis Auskühl- und Aufheizrate genau genug vorhergesagt werden (Unsicherheit ≤ 0,10 bzw. 0,20 K/h). Das Attribut `lernstand` zeigt den Fortschritt, `lernt_noch` den Grund, die Aufheizrate zusätzlich Zeitkonstante, Wärmeverlust, Modellfehler und Unsicherheiten.
- Bekannte Grenze: Bei starken, unerkannten Störungen (Personen, Türen, Sonne) werden die Raten eher etwas zu klein geschätzt, weil das Thermostat auf dieselben Störungen reagiert.
- Das Modell selbst schaltet nichts; genutzt wird es vom vorausschauenden Aufheizen.
- Voraussetzung: Außentemperatur in den Grundeinstellungen; Vorlauffühler, Ventilsensoren und Luftfeuchte je Raum verbessern das Ergebnis.

**Vorausschauendes Aufheizen**
- Die Integration liest aus den Scheduler-Plänen, wann ein Raum als Nächstes eine höhere Temperatur bekommt (z. B. 21 °C um 6:30), und rechnet mit dem Lernmodell aus, wie lange das Aufheizen dauert. Dabei kühlt der Raum bis zum Start mit der gelernten Rate weiter ab.
- Zur berechneten Zeit wird der Raum früher auf die neue Temperatur gestellt, höchstens *Vorheizen: höchstens* Minuten vorher (Standard 180) plus *Vorheizen: Puffer* (Standard 10). Nicht bei Urlaub weg, wenn alle weg sind, während einer Rhythmus-Abwesenheit oder bei offenem Fenster.
- Jedes echte Aufheizen (Sollwert steigt um mindestens 0,5 K) wird mitgestoppt und mit der Vorhersage verglichen. Daraus lernt jeder Raum einen Korrekturfaktor (Attribut `korrektur`, letzte Messungen in `letzte_messungen`).
- Der Korrekturfaktor ist der Median der letzten fünf Messungen, so verzieht ein einzelner gestörter Vorgang ihn nicht. Messungen mit offenem Fenster, Duschen/Kochen oder offener Innentür zählen nicht.
- Nachsteuern: Ab 45 Minuten nach dem Start wird gemessen, wie schnell der Raum tatsächlich warm wird. Dieser Wert wird mit dem gelernten Korrekturfaktor gemittelt (geometrisch), weil die Luft am Anfang oft schneller warm wird als der ganze Raum. Wäre der Raum damit mindestens 30 Minuten zu früh am Ziel, geht er zurück auf den alten Sollwert (Attribut `pausiert_bis`).
- Während der Pause wird der Neustart jede Minute mit der aktuellen Raumtemperatur nachgerechnet: Heizt der Heizkörper nach, geht es später weiter, kühlt der Raum schneller aus, früher. Verschiebt sich der Neustart um 15 Minuten oder mehr, steht das im Protokoll.
- In den Korrekturfaktor fließen nur vollständige Aufheizvorgänge ein. Die Prüfung beim Vorheizen und das Restaufheizen nach einer Pause werden protokolliert (`art`: „beim Vorheizen“ bzw. „nach Pause“, `gewertet: false`), zählen aber nicht – sie sehen schneller aus, als der Raum ist.
- Je Raum lässt sich ein eigener Höchstvorlauf einstellen (Raumoptionen → „Vorheizen höchstens“), z. B. für ein langsames Bad. Leer gilt der allgemeine Wert „Vorheizen: höchstens“.
- Schalter *Vorausschauend aufheizen*: aus = nur Vorschläge im Protokoll, an = die Räume werden wirklich früher hochgestellt (zusammen mit *Eingriffe aktiv*).
- Sensor je Raum *Vorheizen ab* (Zeitpunkt) mit Zieltemperatur, Planzeit, Vorlauf, erwarteter Temperatur und ob das Ziel in der erlaubten Zeit erreichbar ist. Die Karte zeigt „VORHEIZEN AB …“ im Raum.

**Vorausschauendes Absenken**
- Endet laut Zeitplan ein Komfort-Zeitraum (z. B. 21 °C bis 20:30, danach 18 °C), stellt die Integration den Raum schon vorher auf die Absenktemperatur. Das Ventil schließt, der Raum zehrt von der gespeicherten Wärme und liegt am Planende höchstens um *Absenken: Toleranz* (Standard 0,5 K) unter der Komforttemperatur. Höchstens *Absenken: höchstens früher* Minuten (Standard 120).
- Nicht, wenn der Raum noch mehr als 0,3 K unter dem Ziel liegt, bei offenem Fenster, bei Abwesenheit und wenn die Absenkung laut Plan kürzer als 90 Minuten dauert.
- Jedes echte Absenken wird gemessen (Abkühlung in der ersten Stunde) und daraus je Raum ein Korrekturfaktor gelernt.
- Schalter *Vorausschauend absenken* (aus = nur Vorschläge im Protokoll) und Sensor je Raum *Absenken ab*. Die Karte zeigt „ABSENKEN AB …“.

**Handthermostate**
- Thermostat-Typ je Raum: *Smartes Thermostat* (wird geregelt) oder *Handthermostat*. Für Handthermostate legt die Integration die Auswahl *Thermostat-Stufe* an (Standard: 0, ❄, 2, 3, 4, 5, je Raum anpassbar) und merkt sich die Einstellung; der Raum zählt nicht zum Heizbedarf. Heizkörper (Typ, Größe) lassen sich je Raum hinterlegen. In der Karte erscheinen die Stufen zum Antippen.

**Je Raum außerdem**
- Höchsttemperatur: höhere Sollwerte (aus Plänen oder von Hand) werden zurückgestellt.
- Fenster und Türen (Abschnitt *Fenster und Türen*), jeweils beliebig viele Kontakte:
  - *Fenster* und *Türen nach draußen* (z. B. Terrassentür): Ist einer offen, zählt der Raum nicht zum Heizbedarf, Vorheizen und Absenken pausieren, das Raummodell lernt nicht, die Erinnerung greift.
  - *Innentüren* (z. B. Tür zum Flur): keine Abschaltung. Solange eine offen ist und 15 Minuten danach lernt das Raummodell nicht, weil sich die Luft mit dem Nachbarraum mischt.
  - Der Sensor *Fenster oder Tür offen* je Raum fasst Fenster und Außentüren zusammen. Er lässt sich in Better Thermostat als Fenstersensor eintragen, damit das Thermostat bei jedem dieser Kontakte zumacht.
  - Bis 0.7 eingetragene Einzel-Fenstersensoren werden automatisch übernommen.
- Fenster- und Tür-Erinnerung aufs Handy: nach X Minuten offen, optional erst wenn die Luftfeuchte unter dem Grenzwert liegt; höchstens alle 30 Minuten. Sind mehrere Kontakte hinterlegt, nennt die Nachricht den, der am längsten offen ist.

**Beobachtungsmodus**
Nach der Einrichtung ist der Schalter *Eingriffe aktiv* aus. Die Integration rechnet dann alles mit und schreibt nur ins Protokoll (Attribut `letzte_aktionen` des Sensors *Status*), was sie tun würde. So lässt sie sich gefahrlos neben einer bestehenden Lösung vergleichen.

## Installation über HACS

1. HACS → ⋮ → *Benutzerdefinierte Repositories* → `https://github.com/zmcjvzgbsr-cmyk/HA-Heizungsregelung`, Typ *Integration*.
2. *Heizungsregelung* installieren, Home Assistant neu starten.
3. *Einstellungen → Geräte & Dienste → Integration hinzufügen → Heizungsregelung*.
4. Grundeinstellungen ausfüllen, danach über *Konfigurieren → Raum hinzufügen* die Räume anlegen.

Voraussetzung: Home Assistant 2025.2 oder neuer. Für die Betriebsarten wird die Scheduler-Integration empfohlen (Pläne werden über Labels gefunden).

## Entitäten

| Entität | Zweck |
|---|---|
| `switch.…_eingriffe_aktiv` | Aus = Beobachtungsmodus |
| `switch.…_vorausschauend_aufheizen` | Aus = nur Vorschläge, an = Räume rechtzeitig hochstellen |
| `switch.…_vorausschauend_absenken` | Aus = nur Vorschläge, an = Räume vor Planende absenken |
| `select.…_betriebsart` | Alltag / Urlaub zuhause / Urlaub weg |
| `sensor.…_heizbedarf` | größte Unterdeckung, Attribut je Raum |
| `sensor.…_kessel_sollwert_berechnet` | Ergebnis der Regelung mit Grund |
| `sensor.…_status` | Betriebsart, Anwesenheit, Rhythmus-Termine, letzte Aktionen |
| `binary_sensor.…_kessel_heizt`, `…_alle_weg` | Zustände |
| `number.…` | alle Parameter (Schub, Schwellen, Temperaturen, Verzögerungen) |
| je Raum `sensor.heizung_<raum>_unterdeckung` | Ziel − Ist |
| je Raum `sensor.heizung_<raum>_vorheizen_ab` | Startzeit fürs Vorheizen |
| je Raum `sensor.heizung_<raum>_absenken_ab` | Zeitpunkt fürs frühere Absenken |
| je Raum mit Fenster/Außentür `binary_sensor.heizung_<raum>_fenster_oder_tur_offen` | irgendein Fenster oder eine Außentür offen, Attribut `offen` |
| je Rhythmus-Raum `switch`, `datetime` von/bis, `binary_sensor` *Gerade abwesend* | wiederkehrende Abwesenheit |

## Dashboard: Hausschnitt-Karte

Die Integration bringt die Karte `custom:heizung-haus-card` mit und lädt sie automatisch, eine Ressource muss nicht eingetragen werden (nach dem ersten Update einmal die App bzw. den Browser-Cache neu laden). Die Karte zeigt einen Hausschnitt mit allen Geschossen, den Kessel im Keller, Betriebsart, Anwesenheit, die Rhythmus-Abwesenheiten, den Schalter „Eingriffe aktiv“ und das Protokoll. Räume der Integration werden über ihre `room`-ID verknüpft; Räume ohne Thermostat lassen sich mit Name, optionalem Temperatursensor und Notiz ergänzen.

Empfohlen als eigenes Dashboard mit einer Ansicht vom Typ **Panel**:

```yaml
type: custom:heizung-haus-card
title: HAUS HEIZUNG
outdoor: sensor.aussentemperatur
roof_note: Dach · 12–16 cm gedämmt
tolerance: 0.5            # ± K, in denen ein Raum als „passt“ gilt
floors:
  - short: DG
    name: Dachgeschoss
    rooms:
      - room: fabienne                     # room_id aus der Integration
        valve: [sensor.ventil_bett, sensor.ventil_schreibtisch]
        grow: 1.3                          # relative Breite
      - name: Arbeitszimmer
        note: kein Thermostat
  - short: EG
    name: Erdgeschoss
    rooms:
      - room: wohnzimmer
        valve: sensor.wohnzimmer_ventilstellung
      - name: Flur EG
        temperature: sensor.flur_temperatur
basement:
  name: Keller · unbeheizt
  boiler_name: Remeha Tzerra Ace
  flow: sensor.vorlauf
  return: sensor.ruecklauf
  pressure: sensor.anlagendruck
  dhw: sensor.warmwasser_temperatur
  dhw_volume: 160
  mix_temperature: 38      # Anzeige: so viel Wasser mit 38 °C ergibt der Speicherinhalt
  cold_water: 10           # Kaltwassertemperatur für diese Rechnung
  gas_today_kwh: sensor.gas_energie_heute
  gas_today_m3: sensor.gas_volumen_heute
  gas_yesterday_kwh: sensor.gas_energie_gestern
  gas_yesterday_m3: sensor.gas_volumen_gestern
  gas_heating_m3: sensor.gas_heute_heizung     # Aufteilung, wird in kWh umgerechnet
  gas_dhw_m3: sensor.gas_heute_warmwasser
```

Farben: Cyan ⬇️ = zu kalt, Häkchen = passt, Orange ⬆️ = zu warm bzw. heizt, Magenta = Rhythmus-Abwesenheit. Antippen öffnet das Detailfenster der jeweiligen Entität.

## Umstieg von bestehenden Automationen

Beim allerersten Start übernimmt die Integration – falls vorhanden – die Werte dieser Helfer: `input_number.heizung_schub_faktor`, `…_schub_maximum`, `…_kessel_ruhe_sollwert`, `…_kessel_start_schwelle`, `…_kessel_stopp_schwelle`, `…_kessel_mindestpause`, `…_luften_schub_grenze`, `…_abwesenheit_temperatur`, `…_heimkehr_temperatur` sowie `input_boolean.heizung_kessel_heizt`, `…_heizung_abwesenheit`, `…_urlaub_zuhause`, `…_urlaub_abwesend`.

Empfohlener Ablauf:
1. Integration einrichten, Eingriffe aus lassen, ein paar Tage *Kessel-Sollwert berechnet* mit dem echten Sollwert vergleichen.
2. Alte Automationen **deaktivieren** (nicht löschen), dann *Eingriffe aktiv* einschalten.
3. Läuft alles, können die alten Automationen und Helfer entfernt werden.

## Entwicklung

Die Regel-Logik liegt ohne Home-Assistant-Abhängigkeit in `logic.py` und ist mit `pytest tests/test_logic.py` testbar.

## Lizenz

MIT
