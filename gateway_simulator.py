#!/usr/bin/env python3
"""
Simulatore gateway BTicino MyHome (protocollo OpenWebNet).

Uso rapido:
    python gateway_simulator.py --preset small
    python gateway_simulator.py --plant plants/medium.yaml --port 20000
    python gateway_simulator.py --preset small --password 54321
    python gateway_simulator.py --preset small --nack-rate 0.1 --latency-ms 200
"""

import argparse
import asyncio
import hashlib
import json
import logging
import math
import os
import random
import secrets
import sys
import time
import yaml
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from own_extended import ExtendedPlant

# ── Logging ───────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
# Il livello viene aggiornato dopo il parsing degli argomenti CLI
log = logging.getLogger("owsim")

# ── Costanti protocollo ───────────────────────────────────────────────────────

ACK  = "*#*1##"
NACK = "*#*0##"
SESSION_CMD = "*99*0##"
SESSION_MON = "*99*1##"
SESSION_SCENARIO = "*99*9##"  # programmazione scenari (WHO 0 §4)

# WHO=4 modalità
THERMO_MANUAL   = 310
THERMO_AUTO     = 311
THERMO_OFF      = 303
THERMO_ANTIFROST = 102

# ── Modello impianto virtuale ─────────────────────────────────────────────────

@dataclass
class Light:
    where: int
    name: str
    dimmable: bool
    state: int  # 0=off, 1=on, 2-10=dimmer
    groups: list = field(default_factory=list)  # gruppi SCS (#1-#255)

@dataclass
class Automation:
    where: int
    name: str
    type: str
    state: int  # 0=stop, 1=su, 2=giù
    groups: list = field(default_factory=list)
    travel_s: float = 0      # durata corsa; 0 = nessuno stop automatico
    advanced: bool = False   # attuatore con posizione in percentuale
    level: int = 100         # 0=chiusa, 100=aperta

@dataclass
class Thermo:
    where: int
    name: str
    setpoint: float
    mode: int        # 310/311/303/102
    function: int    # 1=riscaldamento, 2=raffrescamento, 3=generico
    measured_temp: float
    offset: int = 0          # manopola locale, da -3 a +3
    fan: int = 15            # fan coil: 0=auto, 1-3=velocità, 15=spento

@dataclass
class Probe:
    where: int
    name: str
    temp: float
    drift_rate: float   # °C per ciclo (ogni ~5s)
    drift_min: float
    drift_max: float
    _direction: int = field(default=1, repr=False)  # +1 / -1

    def tick(self) -> Optional[float]:
        """Aggiorna temperatura. Ritorna nuovo valore se cambiato di ≥0.1°C."""
        old = round(self.temp * 10) / 10
        self.temp += self._direction * self.drift_rate * random.uniform(0.5, 1.5)
        if self.temp >= self.drift_max:
            self.temp = self.drift_max
            self._direction = -1
        elif self.temp <= self.drift_min:
            self.temp = self.drift_min
            self._direction = 1
        new = round(self.temp * 10) / 10
        return new if new != old else None


class VirtualPlant:
    def __init__(self, path: Path):
        with open(path) as f:
            data = yaml.safe_load(f)
        self.base_dir = Path(path).resolve().parent.parent
        self.name = data.get("name", "unknown")
        self.lights: dict[int, Light] = {}
        self.automations: dict[int, Automation] = {}
        self.thermos: dict[int, Thermo] = {}
        self.probes: dict[int, Probe] = {}

        for d in data.get("lights", []):
            l = Light(**d)
            self.lights[l.where] = l

        for d in data.get("automations", []):
            a = Automation(**d)
            self.automations[a.where] = a

        for d in data.get("thermos", []):
            t = Thermo(**d)
            self.thermos[t.where] = t

        for d in data.get("probes", []):
            p = Probe(**d)
            self.probes[p.where] = p

        log.info(
            "Impianto '%s': %d luci, %d automazioni, %d zone, %d sonde",
            self.name, len(self.lights), len(self.automations),
            len(self.thermos), len(self.probes),
        )
        self.ext = ExtendedPlant(self, data)

# ── Codifica temperatura BTicino ──────────────────────────────────────────────

def encode_temp(celsius: float) -> str:
    """21.5 → '0215', -2.3 → '1023'"""
    sign = "1" if celsius < 0 else "0"
    abs_c = abs(celsius)
    int_part = int(abs_c)
    dec_part = round((abs_c - int_part) * 10)
    if dec_part == 10:
        int_part += 1
        dec_part = 0
    return f"{sign}{int_part:02d}{dec_part}"


def decode_temp(s: str) -> Optional[float]:
    if len(s) != 4:
        return None
    try:
        sign = -1.0 if s[0] == "1" else 1.0
        return sign * (int(s[1:3]) + int(s[3]) / 10.0)
    except ValueError:
        return None

# ── Auth HMAC (Hmac.pdf Legrand) ─────────────────────────────────────────────
#
# Nonostante il nome non è un HMAC RFC 2104: è l'hash semplice delle stringhe
# concatenate. Nei frame ogni cifra esadecimale viaggia come due cifre decimali
# (0xff → 1515), nel calcolo si usa invece il testo esadecimale minuscolo.

HMAC_CLIENT_ID = "736F70653E"  # A
HMAC_SERVER_ID = "636F70653E"  # B


def hex_to_digits(text: str) -> str:
    return "".join(f"{int(c, 16):02d}" for c in text)


def digits_to_hex(digits: str) -> str:
    """Inverso di hex_to_digits; ValueError se il testo non è valido."""
    if len(digits) % 2:
        raise ValueError("numero dispari di cifre")
    values = [int(digits[i:i + 2]) for i in range(0, len(digits), 2)]
    if any(v > 15 for v in values):
        raise ValueError("cifra esadecimale fuori intervallo")
    return "".join(f"{v:x}" for v in values)


def _own_hash(text: str, algo: str) -> str:
    return hashlib.new(algo, text.encode()).hexdigest()


def own_hmac_client(password: str, ra: str, rb: str, algo: str) -> str:
    """Risposta del client: HMAC(Ra, Rb, A, B, Kab), in esadecimale."""
    kab = _own_hash(password, algo)
    return _own_hash(ra + rb + HMAC_CLIENT_ID + HMAC_SERVER_ID + kab, algo)


def own_hmac_server(password: str, ra: str, rb: str, algo: str) -> str:
    """Conferma del server: HMAC(Ra, Rb, Kab), in esadecimale."""
    return _own_hash(ra + rb + _own_hash(password, algo), algo)


def hmac_nonce(algo: str) -> str:
    """Numero casuale lungo quanto l'hash: 160 bit per sha1, 256 per sha256."""
    return secrets.token_hex(hashlib.new(algo).digest_size)


# ── Auth OPEN (algoritmo proprietario BTicino) ────────────────────────────────

def own_calc_passwd(password: int, nonce: str) -> int:
    start = True
    num1 = num2 = 0
    for c in nonce:
        if c != "0" and start:
            num2 = password
            start = False
        n1, n2 = num1, num2
        if   c == "1": n1 = (n2 & 0xFFFFFF80) >> 7;  n2 = (n2 << 25) & 0xFFFFFFFF
        elif c == "2": n1 = (n2 & 0xFFFFFFF0) >> 4;  n2 = (n2 << 28) & 0xFFFFFFFF
        elif c == "3": n1 = (n2 & 0xFFFFFFF8) >> 3;  n2 = (n2 << 29) & 0xFFFFFFFF
        elif c == "4": n1 = (n2 << 1) & 0xFFFFFFFF;  n2 = n2 >> 31
        elif c == "5": n1 = (n2 << 5) & 0xFFFFFFFF;  n2 = n2 >> 27
        elif c == "6": n1 = (n2 << 12) & 0xFFFFFFFF; n2 = n2 >> 20
        elif c == "7":
            n1 = (n2 & 0xFF00) | ((n2 & 0xFF) << 24) | ((n2 & 0xFF0000) >> 16)
            n2 = (n2 & 0xFF000000) >> 8
        elif c == "8":
            n1 = ((n2 & 0xFFFF) << 16) | (n2 >> 24)
            n2 = (n2 & 0xFF0000) >> 8
        elif c == "9": n1 = (~n2) & 0xFFFFFFFF
        elif c == "0": n1 = n2
        n1 &= 0xFFFFFFFF
        n2 &= 0xFFFFFFFF
        if c not in ("0", "9"):
            n1 |= n2
        num1 = num2 = n1
    return num1

# ── Configurazione scenari di errore ─────────────────────────────────────────

@dataclass
class ErrorConfig:
    latency_ms: float = 0.0          # latenza fissa per ogni risposta
    latency_jitter_ms: float = 0.0   # latenza casuale aggiuntiva
    nack_rate: float = 0.0           # probabilità NACK casuale (0.0–1.0)
    disconnect_after_s: float = 0.0  # disconnetti dopo N secondi (0=mai)
    malformed_rate: float = 0.0      # probabilità frame malformato (0.0–1.0)
    no_response_where: list = field(default_factory=list)  # WHERE che non rispondono
    silent_gateway: bool = False      # non risponde a nulla (simulazione freeze)

    async def apply_latency(self):
        total = self.latency_ms
        if self.latency_jitter_ms > 0:
            total += random.uniform(0, self.latency_jitter_ms)
        if total > 0:
            await asyncio.sleep(total / 1000.0)

    def should_nack(self) -> bool:
        return self.nack_rate > 0 and random.random() < self.nack_rate

    def should_malform(self) -> bool:
        return self.malformed_rate > 0 and random.random() < self.malformed_rate

    def is_silent_where(self, where: int) -> bool:
        return where in self.no_response_where

# ── Sessione TCP ──────────────────────────────────────────────────────────────

class Session:
    def __init__(self, reader, writer, plant: VirtualPlant,
                 error_cfg: ErrorConfig, password: Optional[str],
                 monitor_sessions: set, auth_method: str = "open"):
        self.reader = reader
        self.writer = writer
        self.plant = plant
        self.error_cfg = error_cfg
        self.password = password
        self.monitor_sessions = monitor_sessions
        self.auth_method = auth_method  # "open" | "hmac-sha1" | "hmac-sha256"
        self.is_monitor = False
        self._buf = ""
        peer = writer.get_extra_info("peername")
        self._peer = f"{peer[0]}:{peer[1]}" if peer else "?"
        self._start_time = time.monotonic()
        self._replies = []      # frame inviati per la richiesta in corso
        self._events = []       # frame già inviati ai monitor per la stessa richiesta

    # ── I/O ──────────────────────────────────────────────────────────────────

    def _send(self, frame: str):
        log.debug("→ [%s] %s", self._peer, frame)
        if not self.is_monitor:
            self._replies.append(frame)
        self.writer.write(frame.encode())

    async def _recv_frame(self) -> Optional[str]:
        while "##" not in self._buf:
            try:
                chunk = await asyncio.wait_for(self.reader.read(1024), timeout=30)
            except asyncio.TimeoutError:
                return None
            if not chunk:
                return None
            self._buf += chunk.decode(errors="replace")
        idx = self._buf.index("##") + 2
        frame = self._buf[:idx].strip()
        self._buf = self._buf[idx:]
        log.debug("← [%s] %s", self._peer, frame)
        return frame

    # ── Handshake ─────────────────────────────────────────────────────────────

    async def run(self):
        try:
            await self._handshake()
            if self.is_monitor:
                self.monitor_sessions.add(self)
                log.info("[%s] Sessione MONITOR attiva", self._peer)
                await self._monitor_loop()
            else:
                log.info("[%s] Sessione COMANDI attiva", self._peer)
                await self._command_loop()
        except (ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError):
            pass
        except Exception as exc:
            log.debug("[%s] Sessione chiusa: %s", self._peer, exc)
        finally:
            self.monitor_sessions.discard(self)
            try:
                self.writer.close()
                await self.writer.wait_closed()
            except Exception:
                pass
            log.info("[%s] Disconnesso", self._peer)

    async def _handshake(self):
        import re

        # 1. Hello
        self._send(ACK)

        # 2. Tipo sessione
        frame = await self._recv_frame()
        if frame is None:
            raise ConnectionResetError("client disconnesso in handshake")

        if frame in (SESSION_CMD, SESSION_SCENARIO):
            self.is_monitor = False
        elif frame == SESSION_MON:
            self.is_monitor = True
        else:
            self._send(NACK)
            raise ValueError(f"Tipo sessione sconosciuto: {frame}")

        # 3. Autenticazione — salta se nessuna password
        if not self.password:
            self._send(ACK)
            return

        if self.auth_method == "hmac-sha1":
            await self._handshake_hmac(hash_type=1)
        elif self.auth_method == "hmac-sha256":
            await self._handshake_hmac(hash_type=2)
        else:
            await self._handshake_open()

    async def _handshake_open(self):
        import re
        nonce = str(random.randint(100000000, 999999999))
        self._send(f"*#{nonce}##")
        resp = await self._recv_frame()
        if resp is None:
            raise ConnectionResetError("timeout auth OPEN")
        m = re.match(r"^\*#(\d+)##$", resp.strip())
        if not m:
            self._send(NACK)
            raise ValueError(f"Risposta auth OPEN malformata: {resp}")
        expected = own_calc_passwd(int(self.password), nonce)
        if int(m.group(1)) != expected:
            self._send(NACK)
            raise ValueError("Password errata (OPEN)")
        log.debug("[%s] Auth OPEN OK", self._peer)
        self._send(ACK)

    async def _handshake_hmac(self, hash_type: int):
        import re
        algo = "sha1" if hash_type == 1 else "sha256"
        # 1. Annuncia il metodo; il client accetta con ACK o rifiuta con NACK
        self._send(f"*98*{hash_type}##")
        resp = await self._recv_frame()
        if resp != ACK:
            raise ValueError(f"Metodo {algo} non accettato dal client: {resp}")
        # 2. Invia Ra
        ra = hmac_nonce(algo)
        self._send(f"*#{hex_to_digits(ra)}##")
        # 3. Il client risponde con il proprio Rb e l'hash
        resp = await self._recv_frame()
        if resp is None:
            raise ConnectionResetError(f"timeout auth HMAC {algo}")
        m = re.match(r"^\*#(\d+)\*(\d+)##$", resp)
        try:
            rb, received = (digits_to_hex(g) for g in m.groups()) if m else ("", "")
        except ValueError:
            rb = received = ""
        if len(rb) != len(ra) or received != own_hmac_client(self.password, ra, rb, algo):
            self._send(NACK)
            raise ValueError(f"Password errata o risposta malformata (HMAC {algo})")
        # 4. Conferma la propria identità; il client chiude lo scambio con ACK
        confirm = own_hmac_server(self.password, ra, rb, algo)
        self._send(f"*#{hex_to_digits(confirm)}##")
        resp = await self._recv_frame()
        if resp != ACK:
            raise ValueError(f"Conferma HMAC rifiutata dal client: {resp}")
        log.debug("[%s] Auth HMAC %s OK", self._peer, algo)

    # ── Loop monitor ──────────────────────────────────────────────────────────

    async def _monitor_loop(self):
        # Mantieni la connessione aperta; gli eventi arrivano via send_event()
        if self.error_cfg.disconnect_after_s > 0:
            await asyncio.sleep(self.error_cfg.disconnect_after_s)
            log.info("[%s] Disconnessione forzata (disconnect_after_s)", self._peer)
            return
        # Resta aperta finché non chiude il client: nessuna fonte indica un limite
        while await self.reader.read(64):
            pass

    # ── Loop comandi ──────────────────────────────────────────────────────────

    async def _command_loop(self):
        disconnect_at = (
            time.monotonic() + self.error_cfg.disconnect_after_s
            if self.error_cfg.disconnect_after_s > 0 else None
        )
        while True:
            if disconnect_at and time.monotonic() >= disconnect_at:
                log.info("[%s] Disconnessione forzata", self._peer)
                return

            timeout = max(0.5, disconnect_at - time.monotonic()) if disconnect_at else 300
            try:
                frame = await asyncio.wait_for(self._recv_frame(), timeout=timeout)
            except asyncio.TimeoutError:
                continue
            if frame is None:
                return

            if self.error_cfg.silent_gateway:
                log.debug("[%s] Gateway silenzioso, ignoro: %s", self._peer, frame)
                continue

            await self.error_cfg.apply_latency()

            if self.error_cfg.should_malform():
                malformed = frame[: len(frame) // 2] + "##"
                log.debug("[%s] Frame malformato inviato: %s", self._peer, malformed)
                self._send(malformed)
                continue

            self._replies, self._events = [], []
            await self._handle_command(frame)
            self._mirror_replies()

    def _mirror_replies(self):
        """Ripete sui monitor le risposte di stato, come fa un gateway reale."""
        self._broadcast_frames([f for f in self._replies
                                if f not in (ACK, NACK) and f not in self._events])

    async def _handle_command(self, frame: str):
        import re

        # NACK casuale (prima di tutto)
        if self.error_cfg.should_nack():
            log.debug("[%s] NACK casuale per: %s", self._peer, frame)
            self._send(NACK)
            return

        # ── Funzioni estese (own_extended.py) ────────────────────────────────
        m = re.match(r"^\*(?:#\d+|\d+\*[\d#]*)\*#?(\d+)", frame)
        silent = m and self.error_cfg.is_silent_where(int(m.group(1)))
        result = None if silent else self.plant.ext.handle(frame)
        if not silent:
            self.plant.ext.record(frame)
        if result is not None:
            for reply in result.replies:
                self._send(reply)
            self._broadcast_frames(result.events)
            return

        # ── WHO=1: luce ──────────────────────────────────────────────────────
        # Comando: *1*WHAT*WHERE##
        m = re.match(r"^\*1\*(\d+)\*(\d+)##$", frame)
        if m:
            what, where = int(m.group(1)), int(m.group(2))
            if self.error_cfg.is_silent_where(where):
                return
            if where not in self.plant.lights:
                log.info("💡 Luce WHERE=%d sconosciuta → NACK", where)
                self._send(NACK)
                return
            light = self.plant.lights[where]
            old_state = light.state
            light.state = what
            if what == 0:
                log.info("💡 %s (WHERE=%d) spenta", light.name, where)
            elif what == 1:
                log.info("💡 %s (WHERE=%d) accesa", light.name, where)
            else:
                log.info("💡 %s (WHERE=%d) dimmer → livello %d/10", light.name, where, what)
            self._send(ACK)
            await self._broadcast_event(1, what, where)
            return

        # Stato: *#1*WHERE##
        m = re.match(r"^\*#1\*(\d+)##$", frame)
        if m:
            where = int(m.group(1))
            if self.error_cfg.is_silent_where(where):
                return
            if where not in self.plant.lights:
                log.info("💡 Stato luce WHERE=%d richiesto → sconosciuta, NACK", where)
                self._send(NACK)
                return
            light = self.plant.lights[where]
            stato = "spenta" if light.state == 0 else (f"livello {light.state}/10" if light.state > 1 else "accesa")
            log.info("💡 Stato %s (WHERE=%d): %s", light.name, where, stato)
            self._send(f"*1*{light.state}*{where}##")
            self._send(ACK)
            return

        # ── WHO=2: automazione ───────────────────────────────────────────────
        # Comando: *2*WHAT*WHERE##
        m = re.match(r"^\*2\*(\d+)\*(\d+)##$", frame)
        if m:
            what, where = int(m.group(1)), int(m.group(2))
            if self.error_cfg.is_silent_where(where):
                return
            if where not in self.plant.automations:
                log.info("🪟 Automazione WHERE=%d sconosciuta → NACK", where)
                self._send(NACK)
                return
            auto = self.plant.automations[where]
            auto.state = what
            azione = {0: "stop", 1: "su ↑", 2: "giù ↓"}.get(what, f"WHAT={what}")
            log.info("🪟 %s (WHERE=%d) → %s", auto.name, where, azione)
            self._send(ACK)
            await self._broadcast_event(2, what, where)
            return

        # Stato: *#2*WHERE##
        m = re.match(r"^\*#2\*(\d+)##$", frame)
        if m:
            where = int(m.group(1))
            if self.error_cfg.is_silent_where(where):
                return
            if where not in self.plant.automations:
                log.info("🪟 Stato automazione WHERE=%d richiesto → sconosciuta, NACK", where)
                self._send(NACK)
                return
            auto = self.plant.automations[where]
            stato = {0: "ferma", 1: "in salita", 2: "in discesa"}.get(auto.state, f"stato={auto.state}")
            log.info("🪟 Stato %s (WHERE=%d): %s", auto.name, where, stato)
            self._send(f"*2*{auto.state}*{where}##")
            self._send(ACK)
            return

        # ── WHO=4: termostato ────────────────────────────────────────────────
        # Cambio modalità: *4*WHAT*WHERE##
        m = re.match(r"^\*4\*(\d+)\*(\d+)##$", frame)
        if m:
            what, where = int(m.group(1)), int(m.group(2))
            if self.error_cfg.is_silent_where(where):
                return
            thermo = self.plant.thermos.get(where)
            if thermo is None:
                log.info("🌡  Zona WHERE=%d sconosciuta → NACK", where)
                self._send(NACK)
                return
            thermo.mode = what
            modalita = {THERMO_MANUAL: "manuale", THERMO_AUTO: "automatica",
                        THERMO_OFF: "spenta", THERMO_ANTIFROST: "antigelo"}.get(what, f"modo={what}")
            log.info("🌡  %s (WHERE=%d) → modalità %s", thermo.name, where, modalita)
            self._send(ACK)
            await self._broadcast_event(4, what, where)
            return

        # Scrittura setpoint: *#4*WHERE*#14*TEMP*MODE##
        m = re.match(r"^\*#4\*(\d+)\*#14\*(\d{4})\*(\d+)##$", frame)
        if m:
            where, temp_s, mode = int(m.group(1)), m.group(2), int(m.group(3))
            if self.error_cfg.is_silent_where(where):
                return
            thermo = self.plant.thermos.get(where)
            if thermo is None:
                log.info("🌡  Setpoint WHERE=%d richiesto → zona sconosciuta, NACK", where)
                self._send(NACK)
                return
            temp = decode_temp(temp_s)
            if temp is not None:
                log.info("🌡  %s (WHERE=%d) setpoint %.1f°C → %.1f°C",
                         thermo.name, where, thermo.setpoint, temp)
                thermo.setpoint = temp
                thermo.function = mode
            self._send(ACK)
            await self._broadcast_dim_event(4, where, 14,
                                            [encode_temp(thermo.setpoint),
                                             str(thermo.function)])
            return

        # Stato completo zona: *#4*WHERE##
        m = re.match(r"^\*#4\*(\d+)##$", frame)
        if m:
            where = int(m.group(1))
            if self.error_cfg.is_silent_where(where):
                return
            thermo = self.plant.thermos.get(where)
            if thermo is None:
                # Prova come sonda
                probe = self.plant.probes.get(where)
                if probe is None:
                    log.info("🌡  Stato completo WHERE=%d richiesto → sconosciuto, NACK", where)
                    self._send(NACK)
                    return
                log.info("🌡  Stato sonda %s (WHERE=%d): %.1f°C", probe.name, where, probe.temp)
                self._send(f"*#4*{where}*0*{encode_temp(probe.temp)}##")
                self._send(ACK)
                return
            modalita = {THERMO_MANUAL: "manuale", THERMO_AUTO: "automatica",
                        THERMO_OFF: "spenta", THERMO_ANTIFROST: "antigelo"}.get(thermo.mode, f"modo={thermo.mode}")
            log.info("🌡  Stato completo %s (WHERE=%d): %.1f°C misurata, setpoint %.1f°C, %s",
                     thermo.name, where, thermo.measured_temp, thermo.setpoint, modalita)
            self._send_thermo_full_status(thermo)
            return

        # Temperatura misurata: *#4*WHERE*0##
        m = re.match(r"^\*#4\*(\d+)\*0##$", frame)
        if m:
            where = int(m.group(1))
            if self.error_cfg.is_silent_where(where):
                return
            thermo = self.plant.thermos.get(where)
            probe  = self.plant.probes.get(where)
            if thermo is not None:
                log.info("🌡  Temperatura %s (WHERE=%d): %.1f°C", thermo.name, where, thermo.measured_temp)
                self._send(f"*#4*{where}*0*{encode_temp(thermo.measured_temp)}##")
                self._send(ACK)
            elif probe is not None:
                log.info("🌡  Temperatura sonda %s (WHERE=%d): %.1f°C", probe.name, where, probe.temp)
                self._send(f"*#4*{where}*0*{encode_temp(probe.temp)}##")
                self._send(ACK)
            else:
                log.info("🌡  Temperatura WHERE=%d richiesta → sconosciuto, NACK", where)
                self._send(NACK)
            return

        # Setpoint: *#4*WHERE*14##
        m = re.match(r"^\*#4\*(\d+)\*14##$", frame)
        if m:
            where = int(m.group(1))
            if self.error_cfg.is_silent_where(where):
                return
            thermo = self.plant.thermos.get(where)
            if thermo is None:
                log.info("🌡  Setpoint WHERE=%d richiesto → zona sconosciuta, NACK", where)
                self._send(NACK)
                return
            log.info("🌡  Setpoint %s (WHERE=%d): %.1f°C", thermo.name, where, thermo.setpoint)
            self._send(f"*#4*{where}*14*{encode_temp(thermo.setpoint)}*{thermo.function}##")
            self._send(ACK)
            return

        # Frame sconosciuto
        log.warning("[%s] Frame sconosciuto: %s", self._peer, frame)
        self._send(NACK)

    def _send_thermo_full_status(self, t: Thermo):
        """Risposta completa WHO=4: temperatura, setpoint, modalità + ACK."""
        # DIM 0: temperatura misurata
        self._send(f"*#4*{t.where}*0*{encode_temp(t.measured_temp)}##")
        # DIM 14: setpoint + funzione
        self._send(f"*#4*{t.where}*14*{encode_temp(t.setpoint)}*{t.function}##")
        # Evento modalità corrente come frame normale
        self._send(f"*4*{t.mode}*{t.where}##")
        self._send(ACK)

    # ── Broadcast ─────────────────────────────────────────────────────────────

    def _broadcast_frames(self, frames: list):
        self._events.extend(frames)
        broadcast(self.monitor_sessions, frames)

    async def _broadcast_event(self, who: int, what: int, where: int):
        frame = f"*{who}*{what}*{where}##"
        for s in list(self.monitor_sessions):
            if s is not self:
                try:
                    s._send(frame)
                except Exception:
                    pass

    async def _broadcast_dim_event(self, who: int, where: int, dim: int,
                                    values: list):
        vals = "*".join(values)
        frame = f"*#{who}*{where}*{dim}*{vals}##"
        for s in list(self.monitor_sessions):
            try:
                s._send(frame)
            except Exception:
                pass

def broadcast(sessions: set, frames: list):
    for s in list(sessions):
        for frame in frames:
            try:
                s._send(frame)
            except Exception:
                break


# ── Server principale ─────────────────────────────────────────────────────────

class GatewaySimulator:
    def __init__(self, host: str, port: int, plant: VirtualPlant,
                 error_cfg: ErrorConfig, password: Optional[str],
                 probe_interval_s: float = 5.0,
                 auth_method: str = "open", video_port: int = 0):
        self.host = host
        self.port = port
        self.plant = plant
        self.error_cfg = error_cfg
        self.password = password
        self.probe_interval_s = probe_interval_s
        self.auth_method = auth_method
        self.video_port = video_port
        self.monitor_sessions: set[Session] = set()
        self._server = None

    async def start(self):
        self._server = await asyncio.start_server(
            self._handle_client, self.host, self.port
        )
        addrs = [str(s.getsockname()) for s in self._server.sockets]
        log.info("Gateway simulatore in ascolto su %s", ", ".join(addrs))
        asyncio.create_task(self._probe_ticker())
        self.plant.ext.emit = lambda frames: broadcast(self.monitor_sessions, frames)
        self.plant.ext.start()
        if self.video_port:
            self._video = await asyncio.start_server(
                self._handle_video, self.host, self.video_port)
            log.info("Video server su http://%s:%d/telecamera.php", self.host, self.video_port)
        async with self._server:
            await self._server.serve_forever()

    async def _handle_client(self, reader, writer):
        session = Session(
            reader, writer, self.plant,
            self.error_cfg, self.password,
            self.monitor_sessions,
            auth_method=self.auth_method,
        )
        asyncio.create_task(session.run())

    async def _handle_video(self, reader, writer):
        """Immagine della telecamera attiva (WHO 7 §4)."""
        try:
            request = await asyncio.wait_for(reader.readline(), timeout=5)
            while (await asyncio.wait_for(reader.readline(), timeout=5)).strip():
                pass
            ext = self.plant.ext
            cam = ext.cameras.get(ext.active_camera)
            path = request.split()[1].decode().split("?")[0] if len(request.split()) > 1 else ""
            if path == "/telecamera.php" and cam:
                body = (self.plant.base_dir / cam.image).read_bytes()
                head = "200 OK\r\nServer: grabtofile"
            else:
                body, head = b"", "404 Not Found"
            writer.write((f"HTTP/1.1 {head}\r\nConnection: close\r\n"
                          f"Content-Length: {len(body)}\r\n"
                          "Content-Type: image/jpeg\r\n\r\n").encode() + body)
            await writer.drain()
        except (asyncio.TimeoutError, ConnectionError, OSError) as exc:
            log.warning("Video server: %s", exc)
        finally:
            writer.close()

    async def _probe_ticker(self):
        """Aggiorna temperature sonde e invia eventi monitor."""
        while True:
            await asyncio.sleep(self.probe_interval_s)
            for probe in self.plant.probes.values():
                new_temp = probe.tick()
                if new_temp is not None and self.monitor_sessions:
                    frame = f"*#4*{probe.where}*0*{encode_temp(new_temp)}##"
                    log.debug("Sonda %d → %.1f°C → %s", probe.where, new_temp, frame)
                    for s in list(self.monitor_sessions):
                        try:
                            s._send(frame)
                        except Exception:
                            pass

# ── CLI ───────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Simulatore gateway BTicino MyHome (OpenWebNet)"
    )
    p.add_argument("--host", default="0.0.0.0", help="Indirizzo di ascolto")
    p.add_argument("--port", type=int, default=20000, help="Porta TCP (default 20000)")
    p.add_argument("--password", default="", help="Password gateway (vuoto = nessuna)")
    p.add_argument(
        "--auth-method", default="open",
        choices=["open", "hmac-sha1", "hmac-sha256"],
        help="Metodo di autenticazione: open (default, gateway legacy), "
             "hmac-sha1 o hmac-sha256 (gateway firmware recente)",
    )
    p.add_argument(
        "--preset", choices=["small", "medium", "large", "full"],
        help="Usa impianto preset"
    )
    p.add_argument("--plant", help="Percorso file YAML impianto custom")
    p.add_argument("--probe-interval", type=float, default=5.0,
                   help="Intervallo aggiornamento sonde in secondi (default 5)")
    p.add_argument(
        "--log-level", default="DEBUG",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Livello di log (default DEBUG: mostra tutti i frame grezzi; "
             "INFO: solo eventi in linguaggio naturale)",
    )
    p.add_argument("--video-port", type=int, default=0,
                   help="Porta HTTP per le immagini delle telecamere (0=disattivo)")
    # Scenari di errore
    err = p.add_argument_group("scenari di errore")
    err.add_argument("--latency-ms", type=float, default=0,
                     help="Latenza fissa aggiunta a ogni risposta (ms)")
    err.add_argument("--latency-jitter-ms", type=float, default=0,
                     help="Latenza casuale aggiuntiva max (ms)")
    err.add_argument("--nack-rate", type=float, default=0,
                     help="Probabilità NACK casuale 0.0–1.0")
    err.add_argument("--disconnect-after", type=float, default=0,
                     help="Disconnetti sessioni dopo N secondi (0=mai)")
    err.add_argument("--malformed-rate", type=float, default=0,
                     help="Probabilità frame malformato 0.0–1.0")
    err.add_argument("--no-response-where", type=int, nargs="+", default=[],
                     metavar="WHERE",
                     help="Indirizzi WHERE che non rispondono")
    err.add_argument("--silent-gateway", action="store_true",
                     help="Il gateway non risponde a nessun comando")
    return p


def resolve_plant_path(args) -> Path:
    if args.plant:
        return Path(args.plant)
    if args.preset:
        here = Path(__file__).parent
        return here / "plants" / f"{args.preset}.yaml"
    # default: small
    here = Path(__file__).parent
    return here / "plants" / "small.yaml"


def main():
    parser = build_parser()
    args = parser.parse_args()

    logging.getLogger().setLevel(getattr(logging, args.log_level))

    plant_path = resolve_plant_path(args)
    if not plant_path.exists():
        print(f"Errore: file impianto non trovato: {plant_path}", file=sys.stderr)
        sys.exit(1)

    plant = VirtualPlant(plant_path)
    error_cfg = ErrorConfig(
        latency_ms=args.latency_ms,
        latency_jitter_ms=args.latency_jitter_ms,
        nack_rate=args.nack_rate,
        disconnect_after_s=args.disconnect_after,
        malformed_rate=args.malformed_rate,
        no_response_where=args.no_response_where,
        silent_gateway=args.silent_gateway,
    )
    password = args.password if args.password else None

    sim = GatewaySimulator(
        host=args.host,
        port=args.port,
        plant=plant,
        error_cfg=error_cfg,
        password=password,
        probe_interval_s=args.probe_interval,
        auth_method=args.auth_method,
        video_port=args.video_port,
    )

    try:
        asyncio.run(sim.start())
    except KeyboardInterrupt:
        log.info("Simulatore fermato.")


if __name__ == "__main__":
    main()
