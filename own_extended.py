"""
Estensione del simulatore: funzioni OpenWebNet oltre a luci, automazioni e
termostati "punto-punto" già gestiti da gateway_simulator.py.

Fonte: PDF ufficiali Legrand (https://developer.legrand.com/Documentation/pdf-documentation/).
I riferimenti "§" nei commenti rimandano ai paragrafi del PDF del relativo WHO.
Ciò che i PDF non descrivono riceve NACK; le poche convenzioni scelte dal
simulatore sono marcate con "CONVENZIONE" ed elencate nel README.

    WHO 0   scenari (moduli F420 / IR 3456)
    WHO 1   comandi generali/area/gruppo, temporizzati, lampeggi, dimmer a 100 livelli
    WHO 2   comandi generali/area/gruppo, fine corsa, attuatori avanzati
    WHO 4   centrale, zone via centrale, offset locale, fan coil, valvole, attuatori
    WHO 5   antifurto (solo stato: i PDF non documentano comandi di inserimento)
    WHO 7   telecamere
    WHO 9   ausiliari dell'antifurto (solo stato)
    WHO 13  dati del gateway
    WHO 14  abilita/disabilita attuatori
    WHO 15  CEN
    WHO 17  scene (MH200N / MH202)
    WHO 18  energia, Stop&Go, attuatori di carico
    WHO 22  diffusione sonora
    WHO 25  CEN PLUS e contatti / IR
"""

import asyncio
import calendar
import datetime as dt
import logging
import math
import random
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

log = logging.getLogger("owsim")

ACK = "*#*1##"
NACK = "*#*0##"


@dataclass
class Result:
    """Risposta a un frame: cosa va al client e cosa alle sessioni monitor."""
    replies: list = field(default_factory=list)
    events: list = field(default_factory=list)


def ok(replies=(), events=()) -> Result:
    return Result([*replies, ACK], list(events))


def nack() -> Result:
    return Result([NACK], [])


def temp4(celsius: float) -> str:
    tenths = round(abs(celsius) * 10)
    return f"{'1' if celsius < 0 else '0'}{tenths:03d}"


# ── Dispositivi ───────────────────────────────────────────────────────────────

@dataclass
class ScenarioModule:          # WHO 0
    where: str
    name: str = ""
    count: int = 16            # 16 = F420, 20 = IR 3456
    programmable: bool = True  # False per IR 3456
    scenarios: dict = field(default_factory=dict)  # numero → lista di frame
    locked: bool = False


@dataclass
class Scene:                   # WHO 17
    where: int
    name: str = ""
    actions: list = field(default_factory=list)
    running: bool = False
    enabled: bool = True


@dataclass
class Meter:                   # WHO 18, WHERE 5N
    where: str
    name: str = ""
    watt: int = 400            # potenza media
    total_wh: int = 0          # totalizzatore di partenza
    power: int = 0             # potenza istantanea corrente


@dataclass
class LoadActuator:            # WHO 18, WHERE 7N#0
    where: str
    name: str = ""
    disabled: int = 0
    forced: int = 0
    below_threshold: int = 1
    protection: int = 0
    phase: int = 0
    advanced: int = 1
    energy_wh: list = field(default_factory=lambda: [0, 0])
    reset_at: list = field(default_factory=lambda: [dt.datetime(2026, 1, 1)] * 2)


@dataclass
class StopGo:                  # WHO 18, WHERE 1N
    where: str
    name: str = ""
    mask: int = 0              # bit 0 = b1 (aperto) … bit 12 = b13


@dataclass
class Source:                  # WHO 22, WHERE 2#id
    id: int
    name: str = ""
    kind: str = "radio"        # radio | aux
    state: int = 0
    modulation: int = 1
    # CONVENZIONE: frequenza in centesimi di MHz (il PDF non ne dà l'unità)
    stations: list = field(default_factory=lambda: [8750, 9470, 10250, 10580])
    station: int = 1
    freq: int = 0
    track: int = 1


@dataclass
class Speaker:                 # WHO 22, WHERE 3#area#punto
    area: int
    point: int
    name: str = ""
    state: int = 0
    volume: int = 10
    high: int = 30
    mid: int = 30
    low: int = 30
    balance: int = 30
    preset: int = 2
    loudness: int = 0
    level3d: int = 0

    @property
    def where(self) -> str:
        return f"3#{self.area}#{self.point}"


@dataclass
class Contact:                 # WHO 25, WHERE 3…
    where: str
    name: str = ""
    closed: bool = False       # True = contatto chiuso o IR in rilevazione (31)


@dataclass
class Camera:                  # WHO 7, WHERE 4000-4099
    where: int
    name: str = ""
    image: str = "assets/camera.jpg"


@dataclass
class AlarmZone:
    n: int
    name: str = ""
    engaged: bool = True
    alarm: int = 0             # 0, 15 intrusione, 16 manomissione, 17 antipanico


@dataclass
class Alarm:                   # WHO 5
    active: bool = True        # False = manutenzione
    engaged: bool = False
    battery: int = 5           # 4 guasto, 5 ok, 10 scarica
    network: bool = True
    zones: dict = field(default_factory=dict)
    aux_alarms: dict = field(default_factory=dict)  # aux → 12 tecnico | 31 silenzioso
    aux: dict = field(default_factory=dict)         # WHO 9: aux → stato K


TIMED = {11: 60, 12: 120, 13: 180, 14: 240, 15: 300, 16: 900, 17: 30, 18: 0.5}

# Consumo relativo per ora del giorno (media ≈ 1)
HOURLY = [.45, .4, .4, .4, .4, .5, .9, 1.4, 1.2, .8, .8, .9,
          1.3, 1.2, .8, .7, .8, 1.1, 1.6, 2.1, 2.2, 1.8, 1.2, .7]


class ExtendedPlant:
    """Stato e logica delle funzioni estese. Nessun I/O di rete diretto."""

    def __init__(self, plant, data: dict):
        self.plant = plant
        self.has_data = any(k in data for k in (
            "scenario_modules", "scenes", "meters", "load_actuators", "stop_go",
            "sources", "speakers", "contacts", "cameras", "alarm", "gateway",
            "cen", "events", "documented_status"))
        # Se attivo, *#4*ZONA## risponde come da WHO 4 §1.5.6 (con offset locale)
        self.documented_status = bool(data.get("documented_status", False))

        def s(d):
            return {**d, "where": str(d["where"])}

        self.modules = {m.where: m for m in (
            ScenarioModule(**s(d)) for d in data.get("scenario_modules", []))}
        self.scenes = {x.where: x for x in (
            Scene(**d) for d in data.get("scenes", []))}
        self.meters = {m.where: m for m in (
            Meter(**s(d)) for d in data.get("meters", []))}
        self.loads = {a.where: a for a in (
            LoadActuator(**s(d)) for d in data.get("load_actuators", []))}
        self.stop_go = {g.where: g for g in (
            StopGo(**s(d)) for d in data.get("stop_go", []))}
        self.sources = {x.id: x for x in (
            Source(**d) for d in data.get("sources", []))}
        for src in self.sources.values():
            src.freq = src.freq or src.stations[src.station - 1]
        self.speakers = {(x.area, x.point): x for x in (
            Speaker(**d) for d in data.get("speakers", []))}
        self.contacts = {c.where: c for c in (
            Contact(**s(d)) for d in data.get("contacts", []))}
        self.cameras = {c.where: c for c in (
            Camera(**d) for d in data.get("cameras", []))}
        self.active_camera: Optional[int] = None

        self.alarm: Optional[Alarm] = None
        if data.get("alarm") is not None:
            a = dict(data["alarm"])
            zones = {z["n"]: AlarmZone(**z) for z in a.pop("zones", [])}
            self.alarm = Alarm(zones=zones, **a)

        # Azioni eseguite alla pressione breve di un pulsante CEN / CEN PLUS
        self.cen = {(str(c["where"]), int(c["button"])): c.get("actions", [])
                    for c in data.get("cen", [])}

        gw = data.get("gateway", {})
        self.gw_model = gw.get("model", 4)  # 4 = MH200 (WHO 13 §1.2.6)
        self.gw_ip = gw.get("ip", "127.0.0.1")
        self.gw_mask = gw.get("netmask", "255.255.255.0")
        self.gw_mac = gw.get("mac", "00:03:50:00:00:01")
        self.gw_firmware = gw.get("firmware", "1.0.0")
        self.gw_kernel = gw.get("kernel", "2.6.0")
        self.gw_distribution = gw.get("distribution", "1.0.0")

        self.central_mode = "1101"
        self.holiday_date = ["01", "01", "2027"]
        self.holiday_time = ["00", "00"]

        self.timed_events = data.get("events", [])
        self.emit: Callable[[list], None] = lambda frames: None

        self._started = time.monotonic()
        self._clock_offset = dt.timedelta(0)
        self._timers: dict = {}
        self._tasks: list = []
        self._power_subs: dict = {}      # WHERE → [minuti, prossimo invio, ultimo valore]
        self._timing: dict = {}          # luce → (h, m, s)
        self._max_hours: dict = {}       # luce → ore
        self._blink: dict = {}
        self._recording = None           # (modulo, numero, frame registrati)
        self._moves: dict = {}           # automazione → (direzione, inizio, livello, arrivo)
        self._depth = 0
        for m in self.meters.values():
            m.power = self._power_now(m)

    # ── Ingresso principale ──────────────────────────────────────────────────

    def handle(self, frame: str) -> Optional[Result]:
        """Gestisce un frame. None = non di competenza, prosegue il gestore base."""
        if not (frame.startswith("*") and frame.endswith("##")):
            return None
        body = frame[1:-2]
        if body.startswith("#"):
            parts = body[1:].split("*")
            if not parts[0].isdigit():
                return None
            who, where = int(parts[0]), parts[1] if len(parts) > 1 else ""
            args = parts[2:]
            # I PDF riportano anche la forma "*#WHO*WHERE#DIM*VAL##"
            if who == 1 and (m := re.fullmatch(r"(\d+)#([129])", where)):
                where, args = m[1], [f"#{m[2]}", *args]
            elif who == 22 and (m := re.fullmatch(r"(3#\d#\d)#(\d+)", where)):
                where, args = m[1], [f"#{m[2]}", *args]
            method = getattr(self, f"_query_{who}", None)
            result = method(where, args) if method else None
        else:
            parts = body.split("*")
            if len(parts) < 2 or not parts[0].isdigit():
                return None
            who = int(parts[0])
            what, *params = parts[1].split("#")
            if not what.isdigit():
                return None
            where = parts[2] if len(parts) > 2 else ""
            method = getattr(self, f"_cmd_{who}", None)
            result = method(int(what), params, where) if method else None
        if result is not None:
            log.info("🏠 %s → %s%s", frame, "NACK" if NACK in result.replies else "OK",
                     f", eventi: {' '.join(result.events)}" if result.events else "")
        return result

    def record(self, frame: str):
        """Registra i comandi tra *0*40#X e *0*41#X (WHO 0 §4.1-4.2)."""
        if m := re.fullmatch(r"\*1\*(?:\d|10)\*(\d+)##", frame):
            # Un comando diretto annulla temporizzazione e lampeggio in corso
            self._cancel(("light", int(m[1])))
            self._blink.pop(int(m[1]), None)
        if self._recording and re.match(r"^\*(1|2|4|22)\*", frame):
            self._recording[2].append(frame)

    def execute(self, frames: list) -> list:
        """Esegue le azioni di uno scenario e restituisce gli eventi prodotti."""
        if self._depth >= 5:
            log.warning("Scenari annidati troppo in profondità, interrompo")
            return []
        self._depth += 1
        try:
            events = []
            for f in frames:
                r = self.handle(f)
                if r is not None:
                    events += r.events
                else:
                    events += self._base_command(f)
            return events
        finally:
            self._depth -= 1

    def _base_command(self, frame: str) -> list:
        """Comandi punto-punto WHO 1/2/4 dentro uno scenario."""
        m = re.fullmatch(r"\*([124])\*(\d+)\*(\d+)##", frame)
        if not m:
            log.warning("Azione di scenario ignorata: %s", frame)
            return []
        who, what, where = int(m[1]), int(m[2]), int(m[3])
        if who == 1 and where in self.plant.lights:
            return self._set_light(self.plant.lights[where], what)
        if who == 2 and where in self.plant.automations:
            return self._move(self.plant.automations[where], what)
        if who == 4 and where in self.plant.thermos:
            self.plant.thermos[where].mode = what
            return [frame]
        log.warning("Azione di scenario su dispositivo sconosciuto: %s", frame)
        return []

    # ── Timer ────────────────────────────────────────────────────────────────

    def _later(self, key, seconds: float, callback: Callable[[], list]):
        self._cancel(key)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        def fire():
            self._timers.pop(key, None)
            self.emit(callback())

        self._timers[key] = loop.call_later(seconds, fire)

    def _cancel(self, key):
        t = self._timers.pop(key, None)
        if t:
            t.cancel()

    def start(self):
        """Avvia i cicli periodici (richiede un event loop attivo)."""
        if not self.has_data:
            return
        self._tasks.append(asyncio.create_task(self._ticker()))
        for ev in self.timed_events:
            self._tasks.append(asyncio.create_task(self._run_event(ev)))

    async def _run_event(self, ev: dict):
        await asyncio.sleep(ev.get("at", ev.get("every", 0)))
        while True:
            self.emit(self.inject(ev["frame"]))
            if not ev.get("every"):
                return
            await asyncio.sleep(ev["every"])

    async def _ticker(self):
        while True:
            await asyncio.sleep(5)
            self.emit(self.tick())

    def tick(self) -> list:
        """Aggiorna potenze e temperature; restituisce gli eventi da inviare."""
        events, now = [], time.monotonic()
        for m in self.meters.values():
            m.power = self._power_now(m)
        for where, sub in self._power_subs.items():
            power = self.meters[where].power
            if now >= sub[1] and power != sub[2]:
                sub[1], sub[2] = now + sub[0] * 60, power
                events.append(f"*#18*{where}*113*{power}##")
        if self.documented_status:
            for t in self.plant.thermos.values():
                diff = self._target(t) - t.measured_temp
                if t.mode % 100 != 3 and abs(diff) >= 0.1:
                    t.measured_temp = round(t.measured_temp + math.copysign(0.1, diff), 1)
                    events.append(f"*#4*{t.where}*0*{temp4(t.measured_temp)}##")
        return events

    def inject(self, frame: str) -> list:
        """Applica un evento "fisico" (sensore, pulsante, antifurto) allo stato."""
        m = re.fullmatch(r"\*5\*(\d+)\*(#?\d*)\*?##", frame)
        if m and self.alarm:
            self._alarm_event(int(m[1]), m[2])
            return [frame]
        return self.execute([frame])

    # ── Indirizzi WHO 1/2 ────────────────────────────────────────────────────

    @staticmethod
    def _targets(devices: dict, where: str) -> Optional[list]:
        """Dispositivi per WHERE generale, area o gruppo; None se punto-punto."""
        if where.isdigit() and int(where) in devices and where not in ("0", "00"):
            return None
        if where == "0":
            return list(devices.values())
        if m := re.fullmatch(r"#(\d+)", where):
            return [d for d in devices.values() if int(m[1]) in d.groups]
        if re.fullmatch(r"00|[1-9]|100", where):
            area = 10 if where == "100" else int(where)
            return [d for d in devices.values()
                    if (d.where // 10 if d.where < 100 else d.where // 100) == area]
        return None

    # ── WHO 1: luci ──────────────────────────────────────────────────────────

    def _set_light(self, light, what: int) -> list:
        self._cancel(("light", light.where))
        self._blink.pop(light.where, None)
        if what > 1 and not light.dimmable:
            what = 1
        light.state = what
        return [f"*1*{what}*{light.where}##"]

    @staticmethod
    def _level100(light) -> int:
        if light.state == 0:
            return 100
        return 200 if light.state == 1 else 100 + light.state * 10

    def _set_level100(self, light, level: int, speed) -> list:
        self._cancel(("light", light.where))
        level = max(100, min(200, level))
        light.state = 0 if level == 100 else max(2, round((level - 100) / 10))
        if light.state and not light.dimmable:
            light.state = 1
        return [f"*#1*{light.where}*1*{level}*{speed}##"]

    def _light_command(self, light, what: int, params: list) -> Optional[list]:
        speed = params[-1] if params else "255"
        if what in (0, 1) and params:                       # §3.2.3-3.2.4
            return self._set_level100(light, 200 if what else 100, speed)
        if what <= 10:
            return self._set_light(light, what)
        if what in TIMED:                                   # §3.1.3-3.1.10
            events = self._set_light(light, light.state or 1)
            self._later(("light", light.where), TIMED[what],
                        lambda: self._set_light(light, 0))
            return ([f"*1*{what}*{light.where}##"] if light.dimmable else []) + events
        if 20 <= what <= 29:                                # §3.1.11-3.1.20
            self._set_light(light, 1)
            self._blink[light.where] = what
            return [f"*1*{what}*{light.where}##"]
        if what in (30, 31):                                # §3.2.22-3.2.25
            sign = 1 if what == 30 else -1
            current = 10 if light.state == 1 else light.state
            if len(params) == 2:
                return self._set_level100(
                    light, 100 + (current + sign * int(params[0])) * 10, speed)
            if not light.dimmable:
                return []
            level = max(2, min(10, current + sign))
            return self._set_light(light, level)
        return None

    def _cmd_1(self, what, params, where):
        if any(not p.isdigit() for p in params):
            return nack()
        targets = self._targets(self.plant.lights, where)
        if targets is None:
            if what <= 10 and not params:
                return None                                 # gestore base
            light = self.plant.lights.get(int(where)) if where.isdigit() else None
            targets = [light] if light else []
        if not targets:
            return nack()
        prefix = []
        if what == 1000:                                    # §3.1.21
            if len(params) != 1:
                return nack()
            prefix, what, params = [f"*1*1000#{params[0]}*{where}##"], int(params[0]), []
        events = []
        for light in targets:
            e = self._light_command(light, what, params)
            if e is None:
                return nack()
            events += e
        return ok(events=prefix + events)

    def _general_state(self) -> list:
        """Monitor dopo `*#1*0##` o `*#2*0##`: luci e automazioni insieme.

        Non è nei PDF: osservato su un gateway reale (modello 12, firmware 3.0.14).
        """
        autos = self.plant.automations.values()
        return ([f"*1*{x.state}*{x.where}##" for x in self.plant.lights.values()]
                + [self._advanced_state(a) for a in autos if a.advanced]
                + [f"*2*{a.state}*{a.where}##" for a in autos])

    def _query_1(self, where, args):
        targets = self._targets(self.plant.lights, where)
        if not args:
            if targets is None:
                light = self.plant.lights.get(int(where)) if where.isdigit() else None
                if light is None or light.where not in self._blink:
                    return None                             # gestore base
                return ok([f"*1*{self._blink[light.where]}*{light.where}##"])
            if not targets:
                return nack()
            return ok([f"*1*{x.state}*{x.where}##" for x in targets],
                      self._general_state() if where == "0" else ())
        if targets is None:
            light = self.plant.lights.get(int(where)) if where.isdigit() else None
            targets = [light] if light else []
        if not targets:
            return nack()
        dim, vals = args[0], args[1:]
        if any(not v.isdigit() for v in vals):
            return nack()
        out = []
        for x in targets:
            if dim == "1" and not vals:                     # §3.5.1
                out.append(f"*#1*{x.where}*1*{self._level100(x)}*255##")
            elif dim == "#1" and len(vals) == 2:            # §3.4.1
                out += self._set_level100(x, int(vals[0]), vals[1])
            elif dim == "2" and not vals:                   # §3.5.2
                h, m, s = self._timing.get(x.where, (0, 0, 0))
                out.append(f"*#1*{x.where}*2*{h}*{m}*{s}##")
            elif dim == "#2" and len(vals) == 3:            # §3.4.2
                h, m, s = map(int, vals)
                self._timing[x.where] = (h, m, s)
                out += self._set_light(x, x.state or 1)
                self._later(("light", x.where), h * 3600 + m * 60 + s,
                            lambda x=x: self._set_light(x, 0))
            elif dim == "3" and not vals:                   # §3.5.3
                if x.state:
                    out.append(f"*1*{x.state}*{x.where}##")
            elif dim == "8" and not vals:                   # §3.5.4
                out.append(f"*#1*{x.where}*8*{100 + x.where}##")
            elif dim == "9" and not vals:                   # §3.5.5
                out.append(f"*#1*{x.where}*9*{self._max_hours.get(x.where, 100000)}##")
            elif dim == "#9" and len(vals) == 1:            # §3.4.3
                self._max_hours[x.where] = int(vals[0])
                out.append(f"*#1*{x.where}*#9*{vals[0]}##")
            else:
                return nack()
        return ok(events=out) if dim.startswith("#") else ok(out, out)

    def _cmd_14(self, what, params, where):
        if what not in (0, 1) or not where.isdigit():
            return nack()
        if (targets := self._targets(self.plant.lights, where)) is None:
            known = int(where) in self.plant.lights or int(where) in self.plant.automations
            return ok() if known else nack()                # nessun evento per APL
        return ok(events=[f"*14*{what}*{where}##"]) if targets else nack()

    # ── WHO 2: automazioni ───────────────────────────────────────────────────

    def _level_now(self, a) -> int:
        """Posizione stimata (0 chiusa, 100 aperta) durante la corsa."""
        if a.where not in self._moves:
            return a.level
        direction, began, start, goal = self._moves[a.where]
        done = 100 * (time.monotonic() - began) / a.travel_s if a.travel_s else 100
        level = start + done if direction == 1 else start - done
        return round(min(level, goal) if direction == 1 else max(level, goal))

    def _advanced_state(self, a) -> str:
        return (f"*#2*{a.where}*10*{10 + a.state}*{self._level_now(a)}*000*0##")

    def _move(self, a, what: int, step: int = 100) -> list:
        a.level = self._level_now(a)
        self._moves.pop(a.where, None)
        self._cancel(("move", a.where))
        a.state = what
        if what in (1, 2) and a.travel_s:
            goal = min(100, a.level + step) if what == 1 else max(0, a.level - step)
            self._moves[a.where] = (what, time.monotonic(), a.level, goal)

            def arrived():
                self._moves.pop(a.where, None)
                a.level, a.state = goal, 0
                return ([self._advanced_state(a)] if a.advanced else []) \
                    + [f"*2*0*{a.where}##"]

            self._later(("move", a.where), abs(goal - a.level) * a.travel_s / 100, arrived)
        events = [f"*2*{what}*{a.where}##"]
        return events + ([self._advanced_state(a)] if a.advanced else [])

    def _cmd_2(self, what, params, where):
        targets = self._targets(self.plant.automations, where)
        if targets is None:
            a = self.plant.automations.get(int(where)) if where.isdigit() else None
            if a is None or (what <= 2 and not a.travel_s and not a.advanced):
                return None if what <= 2 else nack()        # gestore base
            targets = [a]
        if not targets or any(p and not p.isdigit() for p in params):
            return nack()
        if what in (0, 1, 2) and not params:
            return ok(events=[e for a in targets for e in self._move(a, what)])
        if what in (10, 11, 12):                            # attuatori avanzati
            if not all(a.advanced for a in targets):
                return nack()
            # *2*11#STEP#PRIORITA*WHERE##: senza STEP (o 100) corsa completa
            step = int(params[0]) if what > 10 and len(params) > 1 and params[0] else 100
            return ok(events=[e for a in targets for e in self._move(a, what - 10, step)])
        return nack()

    def _query_2(self, where, args):
        targets = self._targets(self.plant.automations, where)
        if targets is None:
            a = self.plant.automations.get(int(where)) if where.isdigit() else None
            if a is None or not (args or a.advanced):
                return None if not args else nack()
            targets = [a]
        if not targets:
            return nack()
        if not args:
            events = [f"*2*{a.state}*{a.where}##" for a in targets]
            if where == "0":
                return ok(events, self._general_state())
            return ok(events, [self._advanced_state(a) for a in targets if a.advanced] + events)
        if args == ["10"] and all(a.advanced for a in targets):
            out = [self._advanced_state(a) for a in targets]
            return ok(out, out)
        return nack()

    # ── WHO 4: termoregolazione ──────────────────────────────────────────────

    OFFSETS = {0: "00", 1: "01", -1: "11", 2: "02", -2: "12", 3: "03", -3: "13"}

    @staticmethod
    def _target(t) -> float:
        return {102: 7.0, 202: 35.0}.get(t.mode, t.setpoint + t.offset)

    @staticmethod
    def _zone_mode(t) -> int:
        """Modalità vista dalla sonda (§1.5.3)."""
        if t.mode in (102, 202):
            return t.mode
        if t.mode % 100 == 3:
            return 303
        return 0 if t.function == 2 else 1

    @staticmethod
    def _central_zone_mode(t) -> int:
        """Modalità vista dalla centrale (§1.7.1)."""
        if t.mode in (102, 202):
            return t.mode
        base = 200 if t.function == 2 else 100
        return base + (t.mode % 100 if t.mode % 100 in (3, 10, 11) else 11)

    def _zone_frames(self, t) -> list:                      # §1.5.6
        w = t.where
        return [f"*#4*{w}*0*{temp4(t.measured_temp)}##",
                f"*#4*{w}*12*{temp4(self._target(t))}*3##",
                f"*4*{self._zone_mode(t)}*{w}##",
                f"*#4*{w}*13*{self.OFFSETS[t.offset]}##",
                f"*#4*{w}*14*{temp4(t.setpoint)}*3##"]

    def _valve(self, t) -> int:
        on = t.mode % 100 != 3 and (
            t.measured_temp > self._target(t) if t.function == 2
            else t.measured_temp < self._target(t))
        return int(on)

    def _cmd_4(self, what, params, where):
        th = self.plant.thermos
        if where == "#0":                                   # §1.6
            return self._central(what, params)
        if m := re.fullmatch(r"#(\d+)", where):             # §1.4.2-1.4.5
            t = th.get(int(m[1]))
            if t is None or what not in (311, 303, 102, 202):
                return nack()
            if (what == 102 and t.function == 2) or (what == 202 and t.function == 1):
                return nack()                               # modalità non compatibile
            t.mode = what
            zone_event = self._zone_mode(t)
            return ok(events=[f"*4*{zone_event}*{t.where}##",
                              f"*4*{self._central_zone_mode(t)}*#{t.where}##"])
        if what == 40 and where.isdigit():                  # §1.4.7
            t = th.get(int(where))
            if t is None:
                return nack()
            t.offset = 0
            return ok(events=[f"*4*{self._zone_mode(t)}*{where}##"])
        return None

    def _central(self, what, params):
        zones = self.plant.thermos.values()
        if not zones:
            return nack()
        if what in (102, 202, 302, 103, 203, 303):
            mode = what if what in (102, 202) else 303
            if what == 302:
                mode = None
            for t in zones:
                t.mode = mode or (202 if t.function == 2 else 102)
        elif (1101 <= what <= 1103 or 2101 <= what <= 2103 or 3101 <= what <= 3103
              or 1201 <= what <= 1216 or 2201 <= what <= 2216 or 3201 <= what <= 3216
              or what in (115, 215, 315, 3000, 3100, 3200)
              or 13001 <= what <= 13255 or 23001 <= what <= 23255
              or 33001 <= what <= 33255):
            for t in zones:
                t.mode = 311
        else:
            return nack()
        # La centrale riporta sempre la variante riscaldamento/raffrescamento
        cooling = next(iter(zones)).function == 2
        text = str(what)
        if text[0] == "3" and what not in (3000, 3100, 3200):
            text = ("2" if cooling else "1") + text[1:]
        elif what in (3000, 3100, 3200):
            text = "2101" if cooling else "1101"
        self.central_mode = "#".join([text, *params])
        return ok(events=self._central_frames()
                  + [f"*4*{self._zone_mode(t)}*{t.where}##" for t in zones])

    def _central_frames(self) -> list:                      # §1.7.2
        modes = [t.mode for t in self.plant.thermos.values()]
        out = ["*4*21*#0##"]
        if any(m % 100 == 3 for m in modes):
            out.append("*4*22*#0##")
        if any(m in (102, 202) for m in modes):
            out.append("*4*23*#0##")
        if any(m % 100 == 10 for m in modes):
            out.append("*4*24*#0##")
        return [*out, f"*4*{self.central_mode}*#0##"]

    def _query_4(self, where, args):
        th = self.plant.thermos
        if where == "#0":
            if not th:
                return nack()
            if not args:
                out = self._central_frames()
                return ok(out, out)
            if args[0] == "#14" and len(args) == 3:         # §1.6.1
                if not self._valid_temp(args[1]) or args[2] not in "123":
                    return nack()
                for t in th.values():
                    t.setpoint, t.mode = int(args[1]) / 10, 310
                kind = "2" if args[2] == "2" else "1"
                self.central_mode = f"{kind}10#{args[1]}"
                return ok(events=self._central_frames())
            stored = {"30": self.holiday_date, "31": self.holiday_time}
            if args[0] in stored and len(args) == 1:        # §1.7.3-1.7.4
                out = [f"*#4*#0*{args[0]}*{'*'.join(stored[args[0]])}##"]
                return ok(out, out)
            if args[0] == "#30" and len(args) == 4:         # §1.6.21
                self.holiday_date = args[1:]
                return ok(events=[f"*#4*#0*30*{'*'.join(args[1:])}##"])
            if args[0] == "#31" and len(args) == 3:         # §1.6.22
                self.holiday_time = args[1:]
                return ok(events=[f"*#4*#0*31*{'*'.join(args[1:])}##"])
            return nack()

        if m := re.fullmatch(r"#(\d+)", where):             # zona via centrale
            t = th.get(int(m[1]))
            if t is None:
                return nack()
            if not args:
                out = [f"*4*{self._central_zone_mode(t)}*#{t.where}##"]
                return ok(out, out)
            if args[0] == "#14" and len(args) == 3:         # §1.4.1
                if not self._valid_temp(args[1]) or args[2] not in "123":
                    return nack()
                t.setpoint, t.mode = int(args[1]) / 10, 310
                if args[2] != "3":
                    t.function = int(args[2])
                return ok(events=[f"*#4*{t.where}*0*{temp4(t.measured_temp)}##",
                                  f"*4*{self._central_zone_mode(t)}*#{t.where}##"])
            return nack()

        if m := re.fullmatch(r"(\d+)#(\d)", where):         # attuatori §1.5.8
            if args != ["20"]:
                return nack()
            z, n = int(m[1]), int(m[2])
            zones = list(th.values()) if z == 0 else [th[z]] if z in th else []
            if not zones or n > 1:                          # un attuatore per zona
                return nack()
            out = [f"*#4*{t.where}#1*20*{self._valve(t)}##" for t in zones]
            return ok(out, out)

        if not where.isdigit():
            return nack()
        if where == "0":
            if not th or args not in ([], ["0"]):
                return nack()
            out = [f"*#4*{t.where}*0*{temp4(t.measured_temp)}##" for t in th.values()]
            return ok(out, out)
        t = th.get(int(where))
        if t is None:
            return None                                     # sonde: gestore base
        if not args:
            if not self.documented_status:
                return None
            out = self._zone_frames(t)
        elif args == ["11"]:                                # §1.5.2
            out = [f"*#4*{where}*11*{t.fan}##"]
        elif args == ["12"]:                                # §1.5.3
            out = self._zone_frames(t)[1:3]
        elif args == ["13"]:                                # §1.5.4
            out = [f"*#4*{where}*13*{self.OFFSETS[t.offset]}##"]
        elif args == ["19"]:                                # §1.5.7
            v = self._valve(t)
            out = [f"*#4*{where}*19*{v if t.function == 2 else 0}*{0 if t.function == 2 else v}##"]
        else:
            return None
        return ok(out, out)

    @staticmethod
    def _valid_temp(s: str) -> bool:
        return bool(re.fullmatch(r"0\d{3}", s)) and 50 <= int(s) <= 400

    # ── WHO 5 / 9: antifurto ─────────────────────────────────────────────────

    def _alarm_event(self, what: int, where: str):
        a, n = self.alarm, int(where.lstrip("#") or 0)
        if what in (0, 1, 2):
            a.active = what == 1
        elif what in (8, 9):
            a.engaged = what == 8
            if what == 9:
                for z in a.zones.values():
                    z.alarm = 0
        elif what in (4, 5, 10):
            a.battery = what
        elif what in (6, 7):
            a.network = what == 7
        elif what in (11, 18) and n in a.zones:
            a.zones[n].engaged = what == 11
        elif what in (15, 16, 17) and n in a.zones:
            a.zones[n].alarm = what
        elif what in (12, 31):
            a.aux_alarms[n] = what
        elif what == 13:
            a.aux_alarms.pop(n, None)

    def _cmd_5(self, what, params, where):
        log.warning("Antifurto: comando WHAT=%d rifiutato, i PDF documentano solo lo stato", what)
        return nack()

    def _query_5(self, where, args):
        a = self.alarm
        if a is None or args:
            return nack()
        if m := re.fullmatch(r"#(\d)", where):              # §1.3.1.1
            z = a.zones.get(int(m[1]))
            return ok([f"*5*{11 if z.engaged else 18}*#{z.n}##"]) if z else nack()
        if where not in ("", "0"):
            return nack()
        out = [f"*5*{1 if a.active else 0}**##",            # §1.3.1.2-1.3.1.3
               f"*5*{8 if a.engaged else 9}**##",
               f"*5*{a.battery}**##",
               f"*5*{7 if a.network else 6}**##"]
        out += [f"*5*{11 if z.engaged else 18}*#{z.n}##" for z in a.zones.values()]
        out += [f"*5*{z.alarm}*#{z.n}##" for z in a.zones.values() if z.alarm]
        out += [f"*5*{k}*#{n}##" for n, k in a.aux_alarms.items()]
        return ok(out)

    def _query_9(self, where, args):                        # WHO 5 §1.3.1.4
        if self.alarm is None or where or args:
            return nack()
        return ok([f"*9*{self.alarm.aux.get(n, 0)}*{n}##" for n in range(1, 10)])

    # ── WHO 0: moduli scenari ────────────────────────────────────────────────

    def _cmd_0(self, what, params, where):
        m = self.modules.get(where) or self.modules.get(where.lstrip("0"))
        if m is None or any(not p.isdigit() for p in params):
            return nack()
        n = int(params[0]) if params else 0
        event = [f"*0*{'#'.join([str(what), *params])}*{where}##"]
        if 1 <= what <= m.count and not params:
            if m.locked:
                return nack()
            return ok(events=event + self.execute(m.scenarios.get(what, [])))
        if not m.programmable or (params and not 1 <= n <= m.count):
            return nack()
        if what == 40 and n:
            if m.locked:
                return nack()
            self._recording = (m, n, [])
        elif what == 41 and n:
            if not self._recording or self._recording[:2] != (m, n):
                return nack()
            m.scenarios[n], self._recording = self._recording[2], None
        elif what == 42:
            if n:
                m.scenarios.pop(n, None)
            else:
                m.scenarios.clear()
        elif what in (43, 44) and not params:
            m.locked = what == 43
        else:
            return nack()
        return ok(events=event)

    # ── WHO 17: scene ────────────────────────────────────────────────────────

    def _cmd_17(self, what, params, where):
        if not where.isdigit() or params or what not in (1, 2, 3, 4):
            return nack()
        targets = list(self.scenes.values()) if where == "0" else \
            [self.scenes[int(where)]] if int(where) in self.scenes else []
        if not targets:
            return nack()
        events = []
        for s in targets:
            events.append(f"*17*{what}*{s.where}##")
            if what == 1:
                if not s.enabled:
                    events.pop()                            # scena disabilitata
                    continue
                s.running = True
                events += self.execute(s.actions)
            elif what == 2:
                s.running = False
            else:
                s.enabled = what == 3
        return ok(events=events)

    def _query_17(self, where, args):
        if not where.isdigit() or args:
            return nack()
        targets = list(self.scenes.values()) if where == "0" else \
            [self.scenes[int(where)]] if int(where) in self.scenes else []
        if not targets:
            return nack()
        out = [f for s in targets for f in (f"*17*{1 if s.running else 2}*{s.where}##",
                                            f"*17*{3 if s.enabled else 4}*{s.where}##")]
        return ok(out, out)

    # ── WHO 7: telecamere ────────────────────────────────────────────────────

    def _cmd_7(self, what, params, where):
        if not self.cameras or params:
            return nack()
        if what == 0:
            if not where.isdigit() or int(where) not in self.cameras:
                return nack()
            self.active_camera = int(where)
            return ok(events=[f"*7*0*{where}*##"])
        if what == 9:
            self.active_camera = None
            return ok(events=["*7*9**##"])
        adjust = {120, 121, 130, 131, 140, 141, 150, 151, 160, 161, 170, 171, 180, 181}
        dial = {300 + x * 10 + y for x in range(1, 5) for y in range(1, 5)}
        if what in adjust | dial and not where:
            return ok(events=[f"*7*{what}##"])
        return nack()

    # ── WHO 13: gateway ──────────────────────────────────────────────────────

    def now(self) -> dt.datetime:
        return dt.datetime.now().astimezone() + self._clock_offset

    def _query_13(self, where, args):
        if where or not args:
            return nack()
        n = self.now()
        hours = round(n.utcoffset().total_seconds() / 3600)
        tz = f"{'1' if hours < 0 else '0'}{abs(hours):02d}"
        clock = f"{n:%H*%M*%S}*{tz}"
        date = f"{(n.weekday() + 1) % 7:02d}*{n:%d*%m*%Y}"
        dim, vals = args[0], args[1:]
        if not vals:
            up = int(time.monotonic() - self._started)
            dots = lambda s: s.replace(".", "*")
            values = {
                "0": clock, "1": date, "22": f"{clock}*{date}",
                "10": dots(self.gw_ip), "11": dots(self.gw_mask),
                "12": "*".join(str(int(b, 16)) for b in self.gw_mac.split(":")),
                "15": self.gw_model, "16": dots(self.gw_firmware),
                "19": f"{up // 86400:02d}*{up // 3600 % 24:02d}*{up // 60 % 60:02d}*{up % 60:02d}",
                "23": dots(self.gw_kernel), "24": dots(self.gw_distribution),
            }
            if dim not in values:
                return nack()
            out = [f"*#13**{dim}*{values[dim]}##"]
            return ok(out, out)
        try:
            naive = n.replace(tzinfo=None)
            if dim == "#0" and len(vals) == 4:
                new = naive.replace(hour=int(vals[0]), minute=int(vals[1]), second=int(vals[2]))
            elif dim == "#1" and len(vals) == 4:
                new = naive.replace(day=int(vals[1]), month=int(vals[2]), year=int(vals[3]))
            elif dim == "#22" and len(vals) == 8:
                new = dt.datetime(int(vals[7]), int(vals[6]), int(vals[5]),
                                  int(vals[0]), int(vals[1]), int(vals[2]))
            else:
                return nack()
        except ValueError:
            return nack()
        self._clock_offset += new - naive
        return ok(events=[f"*#13**{dim}*{'*'.join(vals)}##"])

    # ── WHO 15 / 25: CEN, CEN PLUS, contatti ─────────────────────────────────

    def _cmd_15(self, what, params, where):
        if not (0 <= what <= 31 and re.fullmatch(r"\d{2}|\d{4}|(\d{2}|\d{4})#4#\d{2}|\d+#3", where)
                and (not params or params in (["1"], ["2"], ["3"]))):
            return nack()
        event = f"*15*{'#'.join([f'{what:02d}', *params])}*{where}##"
        # CONVENZIONE: le azioni partono al rilascio dopo pressione breve
        actions = self.cen.get((where, what), []) if params == ["1"] else []
        return ok(events=[event, *self.execute(actions)])

    def _cmd_25(self, what, params, where):
        if not where.isdigit() or len(params) != 1 or not params[0].isdigit():
            return nack()
        event = f"*25*{what}#{params[0]}*{where}##"
        if 21 <= what <= 28 and re.fullmatch(r"2\d{1,4}", where) \
                and int(where[1:]) <= 2047 and int(params[0]) <= 31:
            actions = self.cen.get((where, int(params[0])), []) if what == 21 else []
            return ok(events=[event, *self.execute(actions)])
        if what in (31, 32) and params == ["1"] and where in self.contacts:
            self.contacts[where].closed = what == 31
            return ok(events=[event])
        return nack()

    def _query_25(self, where, args):
        c = self.contacts.get(where)
        if c is None or args:
            return nack()
        out = [f"*25*{31 if c.closed else 32}#0*{where}##"]
        return ok(out, out)

    # ── WHO 18: energia ──────────────────────────────────────────────────────

    def _power_now(self, m: Meter) -> int:
        return max(0, round(m.watt * HOURLY[self.now().hour] * random.uniform(.9, 1.1)))

    def _hour_wh(self, m: Meter, day: dt.date, hour: int) -> int:
        """Consumo orario ripetibile: stessa ora, stesso valore."""
        now = self.now()
        if (day, hour) > (now.date(), now.hour):
            return 0
        jitter = random.Random(f"{m.where}-{day}-{hour}").uniform(.75, 1.25)
        value = m.watt * HOURLY[hour] * jitter
        if (day, hour) == (now.date(), now.hour):
            value *= now.minute / 60
        return min(65535, round(value))

    def _day_wh(self, m: Meter, day: dt.date) -> int:
        return sum(self._hour_wh(m, day, h) for h in range(24))

    def _month_days(self, year: int, month: int) -> list:
        return [dt.date(year, month, d + 1) for d in range(calendar.monthrange(year, month)[1])]

    def _graph(self, m: Meter, dim: int, params: list) -> Optional[list]:
        """Dimensioni 511-514 (§5.1.3-5.1.6, §5.2.17)."""
        today = self.now().date()
        try:
            nums = [int(p) for p in params]
            month = nums[0]
            year = today.year - (1 if month > today.month else 0)
            head = f"*#18*{m.where}*{dim}#{'#'.join(params)}"
            if dim == 511 and len(nums) == 2:
                day = dt.date(year, month, nums[1])
                if day > today:
                    day = day.replace(year=year - 1)
                vals = [self._hour_wh(m, day, h) for h in range(24)]
                return [f"{head}*{i}*{v}##" for i, v in enumerate([*vals, sum(vals)], 1)]
            if len(nums) != 1:
                return None
            if dim == 512:
                days = [d for d in self._month_days(year, month) if d <= today]
                vals = [round(sum(self._hour_wh(m, d, h) for d in days) / len(days))
                        for h in range(24)]
                return [f"{head}*{i}*{v}##" for i, v in enumerate([*vals, sum(vals)], 1)]
            days = self._month_days(today.year if dim == 513 else today.year - 1, month)
            return [f"{head}*{d.day}*{self._day_wh(m, d)}##" for d in days]
        except (ValueError, IndexError):
            return None

    def _month_wh(self, m: Meter, year: int, month: int) -> int:
        return sum(self._day_wh(m, d) for d in self._month_days(year, month))

    def _load_frame(self, a: LoadActuator) -> str:
        return (f"*#18*{a.where}*71*{a.disabled}*{a.forced}*{a.below_threshold}"
                f"*{a.protection}*{a.phase}*{a.advanced}##")

    def _cmd_18(self, what, params, where):
        if any(not p.isdigit() for p in params):
            return nack()
        if where in self.stop_go and what in (26, 27) and not params:
            g = self.stop_go[where]
            g.mask = g.mask & ~(1 << 7) if what == 26 else g.mask | (1 << 7)  # b8
            return ok(events=self._stop_go_frames(g))
        if where in self.meters and what in (57, 58, 59, 510):
            dim = {57: 511, 58: 512, 59: 513, 510: 514}[what]
            events = self._graph(self.meters[where], dim, params)
            return ok(events=events) if events else nack()
        a = self.loads.get(where)
        if a is None:
            return nack()
        key = ("load", where)
        if what == 71 and not params:
            a.disabled = 0
        elif what == 73 and len(params) <= 1:
            tens = int(params[0]) if params else 12         # CONVENZIONE: default 2 ore
            if not 1 <= tens <= 254:
                return nack()
            a.forced = 1

            def expire():
                a.forced = 0
                return [self._load_frame(a)]

            self._later(key, tens * 600, expire)
        elif what == 74 and not params:
            a.forced = 0
            self._cancel(key)
        elif what == 75 and params in (["1"], ["2"]):
            i = int(params[0]) - 1
            a.energy_wh[i] = 0
            a.reset_at = [self.now() if j == i else r for j, r in enumerate(a.reset_at)]
            return ok(events=[self._totalizer(a, i)])
        else:
            return nack()
        return ok(events=[self._load_frame(a)])

    def _totalizer(self, a: LoadActuator, i: int) -> str:
        r = a.reset_at[i]
        return (f"*#18*{a.where}*72#{i + 1}*{a.energy_wh[i]}"
                f"*{r.day}*{r.month}*{r.year}*{r.hour}*{r.minute}##")

    def _stop_go_frames(self, g: StopGo) -> list:
        return [f"*#18*{g.where}*250*{g.mask:013b}##"] + [
            f"*#18*{g.where}*{251 + i}*{g.mask >> i & 1}##" for i in range(13)]

    def _query_18(self, where, args):
        if not args:
            return nack()
        dim, *params = args[0].split("#") if not args[0].startswith("#") \
            else ["#" + args[0].split("#")[1], *args[0].split("#")[2:]]
        vals = args[1:]

        if where in self.stop_go and dim.isdigit() and 250 <= int(dim) <= 263 and not vals:
            frames = self._stop_go_frames(self.stop_go[where])
            return ok([frames[int(dim) - 250]], frames)

        if where in self.loads and not vals:
            a = self.loads[where]
            if dim == "71":
                out = [self._load_frame(a)]
            elif dim == "72" and params in (["1"], ["2"]):
                out = [self._totalizer(a, int(params[0]) - 1)]
            elif dim == "73":
                out = [f"*#18*{where}*73*1##"]
            else:
                return nack()
            return ok(out, out)

        m = self.meters.get(where)
        if m is None:
            return nack()
        if dim == "#1200":                                  # §5.2.15-5.2.16
            if params != ["1"] or len(vals) != 1 or not vals[0].isdigit() or int(vals[0]) > 255:
                return nack()
            events = [f"*#18*{where}*1200#1*{vals[0]}##"]
            if minutes := int(vals[0]):
                self._power_subs[where] = [minutes, time.monotonic() + minutes * 60, m.power]
                events.append(f"*#18*{where}*113*{m.power}##")
            else:
                self._power_subs.pop(where, None)
            return ok(events=events)
        if vals:
            return nack()
        today = self.now().date()
        if dim == "113":
            m.power = self._power_now(m)
            out = [f"*#18*{where}*113*{m.power}##"]
        elif dim == "51":
            year_wh = sum(self._month_wh(m, today.year, k) for k in range(1, today.month + 1))
            out = [f"*#18*{where}*51*{m.total_wh + year_wh}##"]
        elif dim == "52" and len(params) == 2 and all(p.isdigit() for p in params) \
                and 1 <= int(params[1]) <= 12:
            wh = self._month_wh(m, 2000 + int(params[0]) % 100, int(params[1]))
            out = [f"*#18*{where}*52#{'#'.join(params)}*{wh}##"]
        elif dim == "53":
            out = [f"*#18*{where}*53*{self._month_wh(m, today.year, today.month)}##"]
        elif dim == "54":
            out = [f"*#18*{where}*54*{self._day_wh(m, today)}##"]
        elif dim == "511":
            out = self._graph(m, 511, params)
        else:
            out = None                                      # 512-514 solo via comando
        return ok(out, out) if out else nack()

    # ── WHO 22: diffusione sonora ────────────────────────────────────────────

    def _find_sound(self, where: str):
        """→ (sorgenti, amplificatori) indicati da WHERE."""
        p = where.split("#")
        try:
            if p[0] == "2" and len(p) == 2:
                return [self.sources[int(p[1])]], []
            if p[0] == "3":
                area, point = (p[1], p[2]) if len(p) == 3 else (p[1][0], p[1][1:])
                return [], [self.speakers[int(area), int(point)]]
            if p[0] == "4" and len(p) == 2:
                return [], [x for x in self.speakers.values() if x.area == int(p[1])]
            if p[0] == "5" and len(p) > 1:
                return self._find_sound("#".join(p[1:]))
            if where == "6":
                return list(self.sources.values()), []
            if where == "5":
                return [], list(self.speakers.values())
        except (KeyError, IndexError, ValueError):
            pass
        return [], []

    def _tuner(self, s: Source) -> list:
        w = f"5#2#{s.id}"
        return [f"*#22*{w}*5*{s.modulation}*{s.freq}##",
                f"*#22*{w}*11*{s.modulation}*{s.freq}*{s.station}##",
                f"*#22*2#{s.id}*6*{s.station}##"]

    def _speaker_state(self, x: Speaker, mm="4") -> list:
        out = [f"*#22*{x.where}*12*{x.state}*{mm}##"]
        return out + ([f"*#22*{x.where}*1*{x.volume}##"] if x.state else [])

    def _preset_frames(self, x: Speaker) -> list:
        w = x.where
        return [f"*#22*{w}*19*{x.preset}##", f"*#22*{w}*18*{x.level3d}##",
                f"*#22*{w}*20*{x.loudness}##"]

    def _active_source(self) -> int:
        on = [s.id for s in self.sources.values() if s.state]
        return on[0] if on else next(iter(self.sources), 1)

    def _cmd_22(self, what, params, where):
        params = [p for p in params if p]
        if any(not p.isdigit() for p in params):
            return nack()
        # RDS: *22*31#ID## senza WHERE (§3.1.10); testo RDS non simulato
        if what in (31, 32) and not where and params:
            return ok() if int(params[0]) in self.sources else nack()
        sources, speakers = self._find_sound(where)
        mm = params[0] if params else "4"
        area = params[1] if len(params) > 1 else "0"
        step = int(params[0]) if params else 1
        events = []

        for s in sources:
            on_events = [f"*22*21#{mm}#{area}*5#2#{s.id}##", f"*22*2#{mm}#{area}*5#2#{s.id}##"]
            if what in (0, 1):
                s.state = what
                events.append(f"*#22*2#{s.id}*12*{what}*{mm}##")
                events += on_events if what else []
            elif what == 22:
                s.state = 1
                events += self._tuner(s) if s.kind == "radio" else on_events
            elif what in (11, 12) and s.kind == "aux":
                s.track = max(1, min(999, s.track + (step if what == 11 else -step)))
            elif s.kind != "radio":
                return nack()
            elif what in (5, 6):
                delta = 5 * step if params else 100         # passi da 50 kHz
                s.freq = max(8750, min(10800, s.freq + (delta if what == 5 else -delta)))
                events += self._tuner(s)[:1]
            elif what in (9, 10):
                s.station = (s.station - 1 + (1 if what == 9 else -1)) % len(s.stations) + 1
                s.freq = s.stations[s.station - 1]
                events += self._tuner(s)
            elif what == 33 and params and 1 <= step <= 15:
                s.stations += [s.freq] * (step - len(s.stations))
                s.stations[step - 1], s.station = s.freq, step
                events += self._tuner(s)
            else:
                return nack()

        attrs = {36: ("low", 1), 37: ("low", -1), 38: ("mid", 1), 39: ("mid", -1),
                 40: ("high", 1), 41: ("high", -1), 42: ("balance", 1), 43: ("balance", -1)}
        dims = {"high": 2, "mid": 3, "low": 4, "balance": 17}
        for x in speakers:
            w = x.where
            if what in (0, 1):
                x.state = what
                # In accensione il PDF concatena <mmtype><area>
                events += self._speaker_state(x, mm[0])
            elif what in (3, 4):
                x.volume = max(0, min(31, x.volume + (step if what == 3 else -step)))
                events.append(f"*#22*{w}*1*{x.volume}##")
            elif what in (34, 35):
                src = self._active_source()
                if what == 35:
                    if len(params) != 3 or int(params[2]) not in self.sources:
                        return nack()
                    src = int(params[2])
                    events.append(f"*22*21#4#{x.area}*5#2#{src}##")
                if src in self.sources:
                    self.sources[src].state = 1
                x.state = 1
                events += [f"*22*2#4#{x.area}*5#2#{src}##", *self._speaker_state(x)]
            elif what in attrs:
                name, sign = attrs[what]
                value = max(1, min(63, getattr(x, name) + sign * step))
                setattr(x, name, value)
                events.append(f"*#22*{w}*{dims[name]}*{value}##")
            elif what in (55, 56):
                x.preset = (x.preset - 2 + (1 if what == 55 else -1)) % 10 + 2
                events += self._preset_frames(x)
            else:
                return nack()
        return ok(events=events) if sources or speakers else nack()

    def _query_22(self, where, args):
        sources, speakers = self._find_sound(where)
        if not sources and not speakers:
            return nack()
        if not args:                                        # §3.3: ACK + eventi
            if re.fullmatch(r"5#2#\d+", where):             # §3.3.1: tutto l'impianto audio
                sources, speakers = self.sources.values(), self.speakers.values()
            return ok(events=[f"*#22*2#{s.id}*12*{s.state}*4##" for s in sources]
                      + [f"*#22*{x.where}*12*{x.state}*4##" for x in speakers])
        dim, vals = args[0], args[1:]
        if any(not v.isdigit() for v in vals):
            return nack()
        out = []
        for s in sources:
            number = s.station if s.kind == "radio" else s.track
            if not vals and dim == "12":
                out.append(f"*#22*2#{s.id}*12*{s.state}*4##")
            elif not vals and dim == "6":
                out.append(f"*#22*5#2#{s.id}*6*{number}##")
            elif not vals and dim in ("5", "11") and s.kind == "radio":
                out.append(self._tuner(s)[0 if dim == "5" else 1])
            elif dim == "#12" and len(vals) == 2 and vals[0] in "01":
                s.state = int(vals[0])
            elif dim == "#11" and len(vals) == 3 and s.kind == "radio" and 1 <= int(vals[2]) <= 15:
                s.modulation, s.freq, s.station = map(int, vals)
                s.stations += [s.freq] * (s.station - len(s.stations))
                s.stations[s.station - 1] = s.freq
                out += self._tuner(s)[:2]
            else:
                return nack()
        table = {"1": ("volume", 0, 31), "2": ("high", 1, 63), "3": ("mid", 1, 63),
                 "4": ("low", 1, 63), "17": ("balance", 1, 63), "19": ("preset", 2, 25),
                 "20": ("loudness", 0, 1)}
        for x in speakers:
            key = dim.lstrip("#")
            if key == "12":
                if not dim.startswith("#"):
                    out.append(f"*#22*{x.where}*12*{x.state}*4##")
                elif len(vals) == 2 and vals[0] in "01":
                    x.state = int(vals[0])
                else:
                    return nack()
                continue
            if key not in table:
                return nack()
            name, low, high = table[key]
            if dim.startswith("#"):
                if len(vals) != 1 or not low <= int(vals[0]) <= high:
                    return nack()
                setattr(x, name, int(vals[0]))
            elif vals:
                return nack()
            if key == "1" and dim.startswith("#"):          # §3.4.2.1
                out.append(f"*#16*{x.area}{x.point}*1*{x.volume}##")
            out.append(f"*#22*{x.where}*{key}*{getattr(x, name)}##")
        return ok(events=out) if dim.startswith("#") else ok(out, out)
