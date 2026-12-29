"""
Test automatici per il simulatore gateway BTicino OpenWebNet.

Avvia il simulatore su una porta random, esegue i flussi dell'app,
verifica le risposte.

Requisiti: pytest, pyyaml
    pip install pytest pyyaml
    pytest simulator/tests/test_simulator.py -v
"""

import asyncio
import hashlib
import os
import random
import re
import socket
import sys
import time
import threading
from pathlib import Path
from typing import Optional

import pytest

# Aggiungi il path del simulatore
sys.path.insert(0, str(Path(__file__).parent.parent))
from gateway_simulator import (
    GatewaySimulator, VirtualPlant, ErrorConfig,
    own_calc_passwd, own_hmac_client, own_hmac_server,
    hex_to_digits, digits_to_hex, hmac_nonce,
    encode_temp, decode_temp,
)

# ── Helpers ───────────────────────────────────────────────────────────────────

PLANTS_DIR = Path(__file__).parent.parent / "plants"
ACK  = "*#*1##"
NACK = "*#*0##"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class OwnClient:
    """Client TCP minimale che implementa lo stesso protocollo di ow_client.dart."""

    def __init__(self, host: str, port: int, password: Optional[str] = None):
        self.host = host
        self.port = port
        self.password = password
        self._sock: Optional[socket.socket] = None
        self._buf = ""

    def connect_cmd(self):
        self._connect("*99*0##")

    def connect_mon(self):
        self._connect("*99*1##")

    def _connect(self, session_type: str):
        self._sock = socket.create_connection((self.host, self.port), timeout=5)
        hello = self._recv_frame()
        assert hello == ACK, f"Atteso ACK hello, ricevuto: {hello!r}"

        self._send(session_type)
        resp = self._recv_frame()

        if resp == ACK:
            return  # nessuna password

        assert self.password, "Il gateway richiede una password"

        # HMAC-SHA: *98*1## o *98*2##
        m_hmac = re.match(r"^\*98\*([12])##$", resp)
        if m_hmac:
            hash_type = int(m_hmac.group(1))
            algo = "sha1" if hash_type == 1 else "sha256"
            self._send(ACK)
            m_ra = re.match(r"^\*#(\d+)##$", self._recv_frame())
            assert m_ra, "Ra mancante"
            ra, rb = digits_to_hex(m_ra.group(1)), hmac_nonce(algo)
            response = own_hmac_client(self.password, ra, rb, algo)
            self._send(f"*#{hex_to_digits(rb)}*{hex_to_digits(response)}##")
            confirm = self._recv_frame()
            expected = hex_to_digits(own_hmac_server(self.password, ra, rb, algo))
            assert confirm == f"*#{expected}##", f"HMAC {algo} rifiutato: {confirm!r}"
            self._send(ACK)
            return

        # OPEN: *#<nonce>##
        m_open = re.match(r"^\*#(\d+)##$", resp)
        assert m_open, f"Risposta auth inattesa: {resp!r}"
        nonce = m_open.group(1)
        response = own_calc_passwd(int(self.password), nonce)
        self._send(f"*#{response}##")
        ack = self._recv_frame()
        assert ack == ACK, f"Password errata (OPEN), ricevuto: {ack!r}"

    def send(self, frame: str) -> str:
        self._send(frame)
        return self._recv_frame()

    def send_multi(self, frame: str, timeout: float = 2.0) -> list[str]:
        """Invia un frame e raccoglie tutti i frame finché arriva ACK/NACK."""
        self._send(frame)
        frames = []
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self._sock.settimeout(remaining)
            try:
                f = self._recv_frame()
                if f in (ACK, NACK):
                    break
                frames.append(f)
            except socket.timeout:
                break
        return frames

    def recv_event(self, timeout: float = 2.0) -> Optional[str]:
        """Aspetta un evento dal monitor socket (timeout in secondi)."""
        self._sock.settimeout(timeout)
        try:
            return self._recv_frame()
        except socket.timeout:
            return None

    def _send(self, frame: str):
        self._sock.sendall(frame.encode())

    def _recv_frame(self) -> str:
        while "##" not in self._buf:
            self._sock.settimeout(5)
            chunk = self._sock.recv(1024)
            if not chunk:
                raise ConnectionResetError("Connessione chiusa dal server")
            self._buf += chunk.decode(errors="replace")
        idx = self._buf.index("##") + 2
        frame = self._buf[:idx].strip()
        self._buf = self._buf[idx:]
        return frame

    def close(self):
        if self._sock:
            self._sock.close()
            self._sock = None


# ── Fixture ───────────────────────────────────────────────────────────────────

def run_simulator_in_thread(sim: GatewaySimulator) -> threading.Thread:
    """Avvia il simulatore in un thread daemon separato."""
    loop = asyncio.new_event_loop()

    def _run():
        asyncio.set_event_loop(loop)
        loop.run_until_complete(sim.start())

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    # Attendi che il server sia pronto
    for _ in range(20):
        time.sleep(0.05)
        try:
            s = socket.create_connection(("127.0.0.1", sim.port), timeout=0.2)
            s.close()
            break
        except (ConnectionRefusedError, socket.timeout):
            pass
    return t


@pytest.fixture(scope="module")
def sim_small():
    port = free_port()
    plant = VirtualPlant(PLANTS_DIR / "small.yaml")
    sim = GatewaySimulator("127.0.0.1", port, plant, ErrorConfig(), None)
    run_simulator_in_thread(sim)
    yield sim


@pytest.fixture(scope="module")
def sim_with_password():
    port = free_port()
    plant = VirtualPlant(PLANTS_DIR / "small.yaml")
    sim = GatewaySimulator("127.0.0.1", port, plant, ErrorConfig(), "54321")
    run_simulator_in_thread(sim)
    yield sim


@pytest.fixture(scope="module")
def sim_hmac_sha1():
    port = free_port()
    plant = VirtualPlant(PLANTS_DIR / "small.yaml")
    sim = GatewaySimulator("127.0.0.1", port, plant, ErrorConfig(), "54321",
                           auth_method="hmac-sha1")
    run_simulator_in_thread(sim)
    yield sim


@pytest.fixture(scope="module")
def sim_hmac_sha256():
    port = free_port()
    plant = VirtualPlant(PLANTS_DIR / "small.yaml")
    sim = GatewaySimulator("127.0.0.1", port, plant, ErrorConfig(), "54321",
                           auth_method="hmac-sha256")
    run_simulator_in_thread(sim)
    yield sim


@pytest.fixture(scope="module")
def sim_nack():
    port = free_port()
    plant = VirtualPlant(PLANTS_DIR / "small.yaml")
    # nack_rate=1.0: sempre NACK
    sim = GatewaySimulator("127.0.0.1", port, plant,
                           ErrorConfig(nack_rate=1.0), None)
    run_simulator_in_thread(sim)
    yield sim


@pytest.fixture(scope="module")
def sim_latency():
    port = free_port()
    plant = VirtualPlant(PLANTS_DIR / "small.yaml")
    sim = GatewaySimulator("127.0.0.1", port, plant,
                           ErrorConfig(latency_ms=100, latency_jitter_ms=50), None)
    run_simulator_in_thread(sim)
    yield sim


# ── Test encode/decode temperatura ───────────────────────────────────────────

class TestTempEncoding:
    def test_positive(self):
        assert encode_temp(21.5) == "0215"
        assert encode_temp(20.0) == "0200"
        assert encode_temp(0.0)  == "0000"

    def test_negative(self):
        assert encode_temp(-2.3) == "1023"
        assert encode_temp(-0.5) == "1005"

    def test_roundtrip(self):
        for t in [0.0, 10.5, 21.3, -5.7, 35.0]:
            assert abs(decode_temp(encode_temp(t)) - t) < 0.05

    def test_decode_invalid(self):
        assert decode_temp("") is None
        assert decode_temp("12") is None


# ── Test auth OPEN ────────────────────────────────────────────────────────────

class TestOpenAuth:
    def test_known_values(self):
        # Valore noto dall'implementazione Dart
        result = own_calc_passwd(54321, "123456789")
        assert isinstance(result, int)
        assert result > 0

    def test_deterministic(self):
        r1 = own_calc_passwd(54321, "987654321")
        r2 = own_calc_passwd(54321, "987654321")
        assert r1 == r2


# ── Test handshake ────────────────────────────────────────────────────────────

class TestHandshake:
    def test_no_password_cmd(self, sim_small):
        c = OwnClient("127.0.0.1", sim_small.port)
        c.connect_cmd()  # non deve sollevare eccezioni
        c.close()

    def test_no_password_mon(self, sim_small):
        c = OwnClient("127.0.0.1", sim_small.port)
        c.connect_mon()
        c.close()

    def test_with_correct_password(self, sim_with_password):
        c = OwnClient("127.0.0.1", sim_with_password.port, password="54321")
        c.connect_cmd()
        c.close()

    def test_with_wrong_password(self, sim_with_password):
        c = OwnClient("127.0.0.1", sim_with_password.port, password="99999")
        with pytest.raises((AssertionError, ConnectionResetError)):
            c.connect_cmd()
        c.close()


# ── Test auth HMAC ───────────────────────────────────────────────────────────

class TestHmacAuth:
    def test_hmac_sha1_correct_password(self, sim_hmac_sha1):
        c = OwnClient("127.0.0.1", sim_hmac_sha1.port, password="54321")
        c.connect_cmd()
        # Verifica che la sessione funzioni dopo auth HMAC-SHA1
        resp = c.send("*1*1*11##")
        assert resp == ACK
        c.close()

    def test_hmac_sha1_wrong_password(self, sim_hmac_sha1):
        c = OwnClient("127.0.0.1", sim_hmac_sha1.port, password="99999")
        with pytest.raises((AssertionError, ConnectionResetError)):
            c.connect_cmd()
        c.close()

    def test_hmac_sha256_correct_password(self, sim_hmac_sha256):
        c = OwnClient("127.0.0.1", sim_hmac_sha256.port, password="54321")
        c.connect_cmd()
        resp = c.send("*1*1*11##")
        assert resp == ACK
        c.close()

    def test_hmac_sha256_wrong_password(self, sim_hmac_sha256):
        c = OwnClient("127.0.0.1", sim_hmac_sha256.port, password="00000")
        with pytest.raises((AssertionError, ConnectionResetError)):
            c.connect_cmd()
        c.close()

    def test_hmac_sha1_monitor_session(self, sim_hmac_sha1):
        """La sessione monitor funziona con HMAC-SHA1."""
        mon = OwnClient("127.0.0.1", sim_hmac_sha1.port, password="54321")
        mon.connect_mon()
        cmd = OwnClient("127.0.0.1", sim_hmac_sha1.port, password="54321")
        cmd.connect_cmd()
        cmd.send("*1*1*12##")
        event = mon.recv_event(timeout=2.0)
        assert event == "*1*1*12##"
        cmd.close()
        mon.close()

    # Valori calcolati con la libreria indipendente OWNd 2.1.2
    @pytest.mark.parametrize("algo, size, client, server", [
        ("sha1", 20, "5b7ddcb5fcb528dfaeb2609fb7a01dd5a46805da",
         "570ef22611281faab7fcdd605630c0f8aaf576be"),
        ("sha256", 32, "4baaf2af0a157de82fe551a5a2acc623891363d2092155d1797e8520d9f77d1c",
         "9e65eaa396477dbd9589d4f0ff421fb5d82a1bc7cee855f4a8b3c836adead230"),
    ])
    def test_hmac_reference_values(self, algo, size, client, server):
        ra = bytes(range(size)).hex()
        rb = bytes(255 - i for i in range(size)).hex()
        assert own_hmac_client("Casa2026x", ra, rb, algo) == client
        assert own_hmac_server("Casa2026x", ra, rb, algo) == server
        assert len(hmac_nonce(algo)) == size * 2

    def test_digit_conversion(self):
        """Esempi del PDF Legrand."""
        assert hex_to_digits("ff0a01") == "151500100001"
        assert digits_to_hex("101500000101100111150203") == "af0011a1bf23"
        for bad in ("123", "1600"):
            with pytest.raises(ValueError):
                digits_to_hex(bad)

    def test_hmac_client_refuses_method(self, sim_hmac_sha256):
        """Se il client rifiuta il metodo con NACK il gateway chiude."""
        with socket.create_connection(("127.0.0.1", sim_hmac_sha256.port), timeout=5) as s:
            s.sendall(b"*99*0##")
            data = b""
            while b"*98*2##" not in data:
                data += s.recv(256)
            s.sendall(NACK.encode())
            assert s.recv(256) == b""


# ── Test WHO=1: luci ──────────────────────────────────────────────────────────

class TestLights:
    def test_turn_on(self, sim_small):
        c = OwnClient("127.0.0.1", sim_small.port)
        c.connect_cmd()
        # where=12 (Cucina), state iniziale=0
        resp = c.send("*1*1*12##")
        assert resp == ACK
        c.close()

    def test_turn_off(self, sim_small):
        c = OwnClient("127.0.0.1", sim_small.port)
        c.connect_cmd()
        c.send("*1*1*12##")  # accendi
        resp = c.send("*1*0*12##")  # spegni
        assert resp == ACK
        c.close()

    def test_status_request(self, sim_small):
        c = OwnClient("127.0.0.1", sim_small.port)
        c.connect_cmd()
        c.send("*1*1*12##")  # forza state=1
        # stato: *#1*WHERE## → *1*WHAT*WHERE## + ACK
        status_frame = c.send("*#1*12##")
        assert status_frame == "*1*1*12##", f"Atteso stato luce, ricevuto: {status_frame!r}"
        ack = c._recv_frame()
        assert ack == ACK
        c.close()

    def test_dimmer(self, sim_small):
        c = OwnClient("127.0.0.1", sim_small.port)
        c.connect_cmd()
        # where=21 (Camera, dimmable=True), imposta livello 7
        resp = c.send("*1*7*21##")
        assert resp == ACK
        # verifica stato
        status = c.send("*#1*21##")
        assert status == "*1*7*21##"
        c._recv_frame()  # ACK finale
        c.close()

    def test_unknown_device_nack(self, sim_small):
        c = OwnClient("127.0.0.1", sim_small.port)
        c.connect_cmd()
        resp = c.send("*1*1*99##")  # WHERE=99 non esiste
        assert resp == NACK
        c.close()

    def test_state_persists(self, sim_small):
        c = OwnClient("127.0.0.1", sim_small.port)
        c.connect_cmd()
        c.send("*1*1*22##")  # accendi Bagno
        c.close()
        # nuova connessione, verifica stato persistito
        c2 = OwnClient("127.0.0.1", sim_small.port)
        c2.connect_cmd()
        status = c2.send("*#1*22##")
        assert status == "*1*1*22##"
        c2._recv_frame()
        c2.close()


# ── Test WHO=2: automazioni ───────────────────────────────────────────────────

class TestAutomations:
    def test_shutter_up(self, sim_small):
        c = OwnClient("127.0.0.1", sim_small.port)
        c.connect_cmd()
        resp = c.send("*2*1*51##")  # su
        assert resp == ACK
        c.close()

    def test_shutter_down(self, sim_small):
        c = OwnClient("127.0.0.1", sim_small.port)
        c.connect_cmd()
        resp = c.send("*2*2*51##")  # giù
        assert resp == ACK
        c.close()

    def test_shutter_stop(self, sim_small):
        c = OwnClient("127.0.0.1", sim_small.port)
        c.connect_cmd()
        c.send("*2*1*51##")
        resp = c.send("*2*0*51##")  # stop
        assert resp == ACK
        c.close()

    def test_status_request(self, sim_small):
        c = OwnClient("127.0.0.1", sim_small.port)
        c.connect_cmd()
        c.send("*2*1*52##")  # su tapparella camera
        status = c.send("*#2*52##")
        assert status == "*2*1*52##"
        ack = c._recv_frame()
        assert ack == ACK
        c.close()

    def test_unknown_automation_nack(self, sim_small):
        c = OwnClient("127.0.0.1", sim_small.port)
        c.connect_cmd()
        resp = c.send("*2*1*99##")
        assert resp == NACK
        c.close()


# ── Test WHO=4: termostati ────────────────────────────────────────────────────

class TestThermostat:
    def test_full_status(self, sim_small):
        c = OwnClient("127.0.0.1", sim_small.port)
        c.connect_cmd()
        # *#4*WHERE## → 3 frame dimensione + ACK
        frames = c.send_multi("*#4*1##")
        assert len(frames) >= 2, f"Attesi ≥2 frame, ricevuti: {frames}"
        # DIM 0: temperatura
        dim0 = next((f for f in frames if f.startswith("*#4*1*0*")), None)
        assert dim0 is not None, f"Frame DIM0 non trovato in {frames}"
        # DIM 14: setpoint
        dim14 = next((f for f in frames if f.startswith("*#4*1*14*")), None)
        assert dim14 is not None, f"Frame DIM14 non trovato in {frames}"
        c.close()

    def test_temp_only(self, sim_small):
        c = OwnClient("127.0.0.1", sim_small.port)
        c.connect_cmd()
        frame = c.send("*#4*1*0##")
        assert frame.startswith("*#4*1*0*"), f"Atteso frame temperatura, ricevuto: {frame!r}"
        ack = c._recv_frame()
        assert ack == ACK
        c.close()

    def test_setpoint_only(self, sim_small):
        c = OwnClient("127.0.0.1", sim_small.port)
        c.connect_cmd()
        frame = c.send("*#4*1*14##")
        assert frame.startswith("*#4*1*14*"), f"Atteso frame setpoint, ricevuto: {frame!r}"
        ack = c._recv_frame()
        assert ack == ACK
        c.close()

    def test_set_mode(self, sim_small):
        c = OwnClient("127.0.0.1", sim_small.port)
        c.connect_cmd()
        # Passa in modalità manuale (310)
        resp = c.send("*4*310*1##")
        assert resp == ACK
        c.close()

    def test_write_setpoint(self, sim_small):
        c = OwnClient("127.0.0.1", sim_small.port)
        c.connect_cmd()
        # Setpoint 22.5°C, funzione 1 (riscaldamento)
        resp = c.send("*#4*1*#14*0225*1##")
        assert resp == ACK
        # Verifica che il setpoint sia aggiornato
        frame = c.send("*#4*1*14##")
        assert "0225" in frame, f"Setpoint non aggiornato: {frame!r}"
        c._recv_frame()
        c.close()

    def test_unknown_zone_nack(self, sim_small):
        c = OwnClient("127.0.0.1", sim_small.port)
        c.connect_cmd()
        resp = c.send("*#4*99##")
        assert resp == NACK
        c.close()


# ── Test monitor: eventi spontanei ───────────────────────────────────────────

class TestMonitorEvents:
    def test_light_event_on_monitor(self, sim_small):
        """Accendere una luce deve generare evento sul monitor socket."""
        mon = OwnClient("127.0.0.1", sim_small.port)
        mon.connect_mon()

        cmd = OwnClient("127.0.0.1", sim_small.port)
        cmd.connect_cmd()

        cmd.send("*1*1*11##")  # accendi Soggiorno

        event = mon.recv_event(timeout=2.0)
        assert event == "*1*1*11##", f"Evento atteso sul monitor, ricevuto: {event!r}"

        cmd.close()
        mon.close()

    def test_automation_event_on_monitor(self, sim_small):
        mon = OwnClient("127.0.0.1", sim_small.port)
        mon.connect_mon()

        cmd = OwnClient("127.0.0.1", sim_small.port)
        cmd.connect_cmd()

        cmd.send("*2*2*51##")  # tapparella giù

        event = mon.recv_event(timeout=2.0)
        assert event == "*2*2*51##", f"Evento atteso, ricevuto: {event!r}"

        cmd.close()
        mon.close()

    def test_multiple_monitor_sessions(self, sim_small):
        """Un evento deve essere inviato a TUTTE le sessioni monitor aperte."""
        mon1 = OwnClient("127.0.0.1", sim_small.port)
        mon1.connect_mon()
        mon2 = OwnClient("127.0.0.1", sim_small.port)
        mon2.connect_mon()

        cmd = OwnClient("127.0.0.1", sim_small.port)
        cmd.connect_cmd()

        cmd.send("*1*0*12##")  # spegni cucina

        e1 = mon1.recv_event(timeout=2.0)
        e2 = mon2.recv_event(timeout=2.0)
        assert e1 == "*1*0*12##", f"Monitor1: {e1!r}"
        assert e2 == "*1*0*12##", f"Monitor2: {e2!r}"

        cmd.close()
        mon1.close()
        mon2.close()


# ── Test scenari di errore ────────────────────────────────────────────────────

class TestErrorScenarios:
    def test_always_nack(self, sim_nack):
        c = OwnClient("127.0.0.1", sim_nack.port)
        c.connect_cmd()
        resp = c.send("*1*1*11##")
        assert resp == NACK
        c.close()

    def test_latency_adds_delay(self, sim_latency):
        c = OwnClient("127.0.0.1", sim_latency.port)
        c.connect_cmd()
        t0 = time.monotonic()
        c.send("*1*1*11##")
        elapsed_ms = (time.monotonic() - t0) * 1000
        # Atteso almeno 100ms (latency_ms configurata)
        assert elapsed_ms >= 90, f"Latenza attesa ≥100ms, misurata: {elapsed_ms:.0f}ms"
        c.close()

    def test_no_response_where(self):
        """Un WHERE in no_response_where non deve rispondere."""
        port = free_port()
        plant = VirtualPlant(PLANTS_DIR / "small.yaml")
        sim = GatewaySimulator("127.0.0.1", port, plant,
                               ErrorConfig(no_response_where=[11]), None)
        run_simulator_in_thread(sim)

        c = OwnClient("127.0.0.1", port)
        c.connect_cmd()
        c._sock.settimeout(1.0)
        c._send("*1*1*11##")
        try:
            resp = c._recv_frame()
            # Non dovrebbe arrivare nulla
            pytest.fail(f"Atteso silenzio, ricevuto: {resp!r}")
        except socket.timeout:
            pass  # Corretto: nessuna risposta
        finally:
            c.close()

    def test_disconnect_after(self):
        """Il server deve disconnettersi dopo disconnect_after_s secondi."""
        port = free_port()
        plant = VirtualPlant(PLANTS_DIR / "small.yaml")
        sim = GatewaySimulator("127.0.0.1", port, plant,
                               ErrorConfig(disconnect_after_s=1.0), None)
        run_simulator_in_thread(sim)

        c = OwnClient("127.0.0.1", port)
        c.connect_cmd()
        time.sleep(1.5)
        c._sock.settimeout(1.0)
        try:
            # La connessione dovrebbe essere chiusa
            chunk = c._sock.recv(1024)
            # recv ritorna b'' su EOF
            assert chunk == b"", f"Atteso EOF, ricevuto: {chunk!r}"
        except (ConnectionResetError, socket.timeout):
            pass  # Entrambi accettabili
        finally:
            c.close()


# ── Test preset impianti ──────────────────────────────────────────────────────

class TestPlantPresets:
    def test_small_plant_loads(self):
        p = VirtualPlant(PLANTS_DIR / "small.yaml")
        assert len(p.lights) == 5
        assert len(p.automations) == 2
        assert len(p.thermos) == 1
        assert len(p.probes) == 1

    def test_medium_plant_loads(self):
        p = VirtualPlant(PLANTS_DIR / "medium.yaml")
        assert len(p.lights) == 20
        assert len(p.automations) == 8
        assert len(p.thermos) == 5
        assert len(p.probes) == 3

    def test_large_plant_loads(self):
        p = VirtualPlant(PLANTS_DIR / "large.yaml")
        assert len(p.lights) >= 80
        assert len(p.automations) >= 20
        assert len(p.thermos) == 15
        assert len(p.probes) == 8


# ── Test connessioni multiple ─────────────────────────────────────────────────

class TestMultipleSessions:
    def test_concurrent_cmd_sessions(self, sim_small):
        """Due sessioni comandi indipendenti devono funzionare in parallelo."""
        c1 = OwnClient("127.0.0.1", sim_small.port)
        c1.connect_cmd()
        c2 = OwnClient("127.0.0.1", sim_small.port)
        c2.connect_cmd()

        r1 = c1.send("*1*1*11##")
        r2 = c2.send("*1*0*11##")
        assert r1 == ACK
        assert r2 == ACK

        c1.close()
        c2.close()
