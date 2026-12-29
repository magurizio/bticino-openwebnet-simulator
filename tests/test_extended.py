"""Test delle funzioni estese (own_extended.py), con frame presi dai PDF Legrand."""

import asyncio
import re
import urllib.error
import urllib.request

import pytest

from test_simulator import (
    ACK, NACK, PLANTS_DIR, ErrorConfig, GatewaySimulator, OwnClient,
    VirtualPlant, free_port, run_simulator_in_thread,
)


@pytest.fixture
def ext():
    return VirtualPlant(PLANTS_DIR / "full.yaml").ext


def ask(ext, frame):
    """Risposte senza ACK finale; fallisce se il frame viene rifiutato."""
    r = ext.handle(frame)
    assert r is not None and r.replies[-1] == ACK, f"{frame} → {r}"
    return r.replies[:-1]


def events(ext, frame):
    r = ext.handle(frame)
    assert r is not None and r.replies[-1] == ACK, f"{frame} → {r}"
    return r.events


def refused(ext, frame):
    return ext.handle(frame).replies == [NACK]


# ── WHO 0 / 17: scenari ───────────────────────────────────────────────────────

def test_scenario_runs_actions(ext):
    ev = events(ext, "*0*2*01##")
    assert ev[0] == "*0*2*01##"
    assert all(x.state == 0 for x in ext.plant.lights.values())
    assert "*2*2*51##" in ev and "*2*2*52##" in ev and "*2*2*53##" not in ev


def test_scenario_recording(ext):
    events(ext, "*0*40#5*01##")
    for f in ("*1*1*23##", "*#1*23##"):
        ext.handle(f)
        ext.record(f)
    events(ext, "*0*41#5*01##")
    assert ext.modules["01"].scenarios[5] == ["*1*1*23##"]
    events(ext, "*0*42#5*01##")
    assert 5 not in ext.modules["01"].scenarios


@pytest.mark.parametrize("frame", [
    "*0*17*01##", "*0*1*09##", "*0*40#17*01##", "*0*41#1*01##"])
def test_scenario_refused(ext, frame):
    assert refused(ext, frame)


def test_scenario_lock(ext):
    events(ext, "*0*43*01##")
    assert refused(ext, "*0*1*01##")
    events(ext, "*0*44*01##")
    events(ext, "*0*1*01##")


def test_scene(ext):
    assert ask(ext, "*#17*1##") == ["*17*2*1##", "*17*3*1##"]
    assert events(ext, "*17*1*1##")[0] == "*17*1*1##"
    assert ext.plant.lights[12].state == 0
    assert ext.plant.thermos[1].mode == 303
    assert ask(ext, "*#17*1##") == ["*17*1*1##", "*17*3*1##"]
    events(ext, "*17*4*2##")
    assert events(ext, "*17*1*2##") == []          # scena disabilitata
    assert refused(ext, "*17*1*99##")


# ── WHO 1 / 2 ─────────────────────────────────────────────────────────────────

def test_light_general_area_group(ext):
    assert len(ask(ext, "*#1*0##")) == 8
    assert events(ext, "*1*1*2##") == ["*1*1*21##", "*1*1*22##", "*1*1*23##"]
    assert events(ext, "*1*0*#1##") == ["*1*0*11##", "*1*0*12##", "*1*0*13##"]
    assert refused(ext, "*1*1*9##")


@pytest.mark.parametrize("frame, who", [("*#1*0##", "1"), ("*#2*0##", "2")])
def test_general_status_shows_lights_and_automations_on_monitor(ext, frame, who):
    """Gateway reale: il client riceve il WHO chiesto, il monitor anche l'altro."""
    replies, seen = ask(ext, frame), events(ext, frame)
    assert {f.split("*")[1] for f in replies} == {who}
    assert set(replies) < set(seen) and len(seen) == len(set(seen))
    for plant_who, devices in (("1", ext.plant.lights), ("2", ext.plant.automations)):
        assert [f.split("*")[3] for f in seen if f.startswith(f"*{plant_who}*")] == [
            f"{w}##" for w in devices]


def test_light_point_to_point_left_to_base(ext):
    assert ext.handle("*1*1*12##") is None
    assert ext.handle("*#1*12##") is None


def test_light_dimmer(ext):
    assert ask(ext, "*#1*12*1##") == ["*#1*12*1*170*255##"]
    assert events(ext, "*#1*12*#1*150*10##") == ["*#1*12*1*150*10##"]
    assert ext.plant.lights[12].state == 5
    assert events(ext, "*1*30*12##") == ["*1*6*12##"]
    assert events(ext, "*1*31*12##") == ["*1*5*12##"]
    assert events(ext, "*1*0#20*12##") == ["*#1*12*1*100*20##"]
    assert ext.plant.lights[12].state == 0


def test_light_blinking_and_translation(ext):
    assert events(ext, "*1*21*11##") == ["*1*21*11##"]
    assert ask(ext, "*#1*11##") == ["*1*21*11##"]
    ext.record("*1*0*11##")
    assert ext.handle("*#1*11##") is None
    assert events(ext, "*1*1000#1*11##") == ["*1*1000#1*11##", "*1*1*11##"]


def test_light_timer(ext):
    async def run():
        sent = []
        ext.emit = sent.extend
        assert events(ext, "*1*18*11##") == ["*1*1*11##"]
        await asyncio.sleep(0.7)
        return sent
    assert asyncio.run(run()) == ["*1*0*11##"]
    assert ext.plant.lights[11].state == 0


def test_shutter_travel_stops(ext):
    async def run():
        sent = []
        ext.emit = sent.extend
        a = ext.plant.automations[51]
        a.travel_s = 0.2
        assert events(ext, "*2*2*51##") == ["*2*2*51##"]
        await asyncio.sleep(0.4)
        return sent, a.level, a.state
    assert asyncio.run(run()) == (["*2*0*51##"], 0, 0)


def test_shutter_advanced(ext):
    assert ask(ext, "*#2*53*10##") == ["*#2*53*10*10*60*000*0##"]

    async def run():
        ext.plant.automations[53].travel_s = 0.2
        ev = events(ext, "*2*12#20#001*53##")
        await asyncio.sleep(0.3)
        return ev
    assert asyncio.run(run()) == ["*2*2*53##", "*#2*53*10*12*60*000*0##"]
    assert ext.plant.automations[53].level == 40
    assert refused(ext, "*2*11#20#001*51##")        # non è un attuatore avanzato


# ── WHO 4 ─────────────────────────────────────────────────────────────────────

def test_zone_documented_status(ext):
    assert ask(ext, "*#4*1##") == [
        "*#4*1*0*0202##", "*#4*1*12*0220*3##", "*4*1*1##", "*#4*1*13*01##", "*#4*1*14*0210*3##"]
    assert ask(ext, "*#4*3*11##") == ["*#4*3*11*2##"]
    assert ask(ext, "*#4*1*19##") == ["*#4*1*19*0*1##"]
    assert ask(ext, "*#4*1#1*20##") == ["*#4*1#1*20*1##"]


def test_zone_via_central(ext):
    assert ask(ext, "*#4*#1##") == ["*4*111*#1##"]
    assert events(ext, "*#4*#1*#14*0215*1##")[-1] == "*4*110*#1##"
    assert ext.plant.thermos[1].setpoint == 21.5
    assert events(ext, "*4*303*#1##") == ["*4*303*1##", "*4*103*#1##"]
    assert refused(ext, "*4*202*#1##")              # protezione termica in riscaldamento
    assert refused(ext, "*#4*#1*#14*0450*1##")      # oltre 40 °C
    events(ext, "*4*40*1##")
    assert ext.plant.thermos[1].offset == 0


def test_central_unit(ext):
    assert ask(ext, "*#4*#0##") == ["*4*21*#0##", "*4*24*#0##", "*4*1101*#0##"]
    assert "*4*110#0200*#0##" in events(ext, "*#4*#0*#14*0200*1##")
    assert "*4*1102*#0##" in events(ext, "*4*3102*#0##")
    events(ext, "*#4*#0*#30*12*06*2027##")
    assert ask(ext, "*#4*#0*30##") == ["*#4*#0*30*12*06*2027##"]


# ── WHO 5 / 9: antifurto ──────────────────────────────────────────────────────

def test_alarm(ext):
    out = ask(ext, "*#5*0##")
    assert out[:4] == ["*5*1**##", "*5*9**##", "*5*5**##", "*5*7**##"]
    assert "*5*18*#3##" in out
    assert ask(ext, "*#5*#1##") == ["*5*11*#1##"]
    ext.inject("*5*8**##")
    ext.inject("*5*15*#2##")
    out = ask(ext, "*#5##")
    assert "*5*8**##" in out and "*5*15*#2##" in out
    ext.inject("*5*9**##")
    assert "*5*15*#2##" not in ask(ext, "*#5##")
    assert refused(ext, "*5*8**##")                 # inserimento non documentato
    assert ask(ext, "*#9##")[0] == "*9*1*1##"


# ── WHO 7 / 13 / 15 / 25 ──────────────────────────────────────────────────────

def test_cameras(ext):
    assert events(ext, "*7*0*4000##") == ["*7*0*4000*##"]
    assert events(ext, "*7*120##") == ["*7*120##"]
    assert events(ext, "*7*9**##") == ["*7*9**##"]
    assert ext.active_camera is None
    assert refused(ext, "*7*0*4050##")


def test_gateway_info(ext):
    assert ask(ext, "*#13**10##") == ["*#13**10*192*168*1*35##"]
    assert ask(ext, "*#13**12##") == ["*#13**12*0*3*80*0*18*52##"]
    assert ask(ext, "*#13**15##") == ["*#13**15*4##"]
    assert ask(ext, "*#13**16##") == ["*#13**16*1*0*19##"]
    assert re.fullmatch(r"\*#13\*\*0\*\d\d\*\d\d\*\d\d\*[01]\d\d##", ask(ext, "*#13**0##")[0])
    assert re.fullmatch(r"\*#13\*\*1\*0[0-6]\*\d\d\*\d\d\*\d{4}##", ask(ext, "*#13**1##")[0])
    events(ext, "*#13**#0*21*10*00*001##")
    assert ask(ext, "*#13**0##")[0].startswith("*#13**0*21*10*0")
    assert refused(ext, "*#13**#0*25*10*00*001##")


def test_cen(ext):
    assert events(ext, "*15*02*22##") == ["*15*02*22##"]
    assert events(ext, "*15*02#1*22##") == ["*15*02#1*22##", "*1*1*22##"]
    assert events(ext, "*25*21#1*21##") == ["*25*21#1*21##", "*1*1*31##"]
    assert events(ext, "*15*06#1*36#4#01##") == ["*15*06#1*36#4#01##"]


def test_contacts(ext):
    assert ask(ext, "*#25*311##") == ["*25*32#0*311##"]
    assert events(ext, "*25*31#1*311##") == ["*25*31#1*311##"]
    assert ask(ext, "*#25*311##") == ["*25*31#0*311##"]
    assert refused(ext, "*#25*399##")


# ── WHO 18: energia ───────────────────────────────────────────────────────────

def test_energy_instant_and_subscription(ext):
    assert re.fullmatch(r"\*#18\*51\*113\*\d+##", ask(ext, "*#18*51*113##")[0])
    ev = events(ext, "*#18*51*#1200#1*1##")
    assert ev[0] == "*#18*51*1200#1*1##" and "*113*" in ev[1]
    ext._power_subs["51"][1:] = [0, -1]
    assert any(f.startswith("*#18*51*113*") for f in ext.tick())
    events(ext, "*#18*51*#1200#1*0##")
    assert ext.tick() == [] or all("*#18*" not in f for f in ext.tick())


def test_energy_graphs_are_consistent(ext):
    def value(f):
        return int(f[:-2].split("*")[-1])
    day = ask(ext, "*#18*51*511#1#15##")
    assert len(day) == 25
    assert sum(map(value, day[:24])) == value(day[24]) > 0
    month = events(ext, "*18*59#1*51##")
    assert len(month) == 31 and month[0].startswith("*#18*51*513#1*1*")
    assert value(month[14]) == value(day[24])
    year = ext.now().year % 100
    total = value(ask(ext, f"*#18*51*52#{year}#1##")[0])
    assert total == sum(map(value, month))
    assert len(events(ext, "*18*58#1*51##")) == 25
    assert len(events(ext, "*18*510#2*51##")) in (28, 29)
    assert value(ask(ext, "*#18*51*51##")[0]) > 12_500_000
    assert value(ask(ext, "*#18*51*54##")[0]) <= value(ask(ext, "*#18*51*53##")[0])
    assert refused(ext, "*#18*51*511#2#30##")


def test_energy_loads(ext):
    assert ask(ext, "*#18*71#0*71##") == ["*#18*71#0*71*0*0*1*0*0*1##"]
    assert events(ext, "*18*73#6*71#0##") == ["*#18*71#0*71*0*1*1*0*0*1##"]
    assert events(ext, "*18*74*71#0##") == ["*#18*71#0*71*0*0*1*0*0*1##"]
    assert ask(ext, "*#18*71#0*72#1##")[0].startswith("*#18*71#0*72#1*48200*")
    events(ext, "*18*75#1*71#0##")
    assert ask(ext, "*#18*71#0*72#1##")[0].startswith("*#18*71#0*72#1*0*")
    assert ask(ext, "*#18*71#0*72#2##")[0].startswith("*#18*71#0*72#2*5100*")


def test_stop_and_go(ext):
    assert ask(ext, "*#18*11*250##") == ["*#18*11*250*0000000000000##"]
    events(ext, "*18*27*11##")
    assert ask(ext, "*#18*11*258##") == ["*#18*11*258*1##"]
    assert ask(ext, "*#18*11*250##") == ["*#18*11*250*0000010000000##"]


# ── WHO 22: diffusione sonora ─────────────────────────────────────────────────

def test_sound_speakers(ext):
    assert ask(ext, "*#22*3#1#1*1##") == ["*#22*3#1#1*1*12##"]
    assert events(ext, "*22*3#2*3#1#1##") == ["*#22*3#1#1*1*14##"]
    assert events(ext, "*#22*3#1#1*#1*20##") == ["*#16*11*1*20##", "*#22*3#1#1*1*20##"]
    assert events(ext, "*22*1#4#2*3#2#1##") == ["*#22*3#2#1*12*1*4##", "*#22*3#2#1*1*10##"]
    assert len(events(ext, "*22*0#4#1*4#1##")) == 2
    assert events(ext, "*22*35#4#1#2*3#1#2##")[-2:] == [
        "*#22*3#1#2*12*1*4##", "*#22*3#1#2*1*10##"]
    assert ext.sources[2].state == 1
    assert refused(ext, "*#22*3#1#1*#1*32##")
    assert refused(ext, "*22*1#4#1*3#9#9##")


def test_sound_status_lists_whole_system(ext):
    """WHO 22 §3.3.1: con WHERE 5#2#sorgente un frame per ogni sorgente e diffusore."""
    ev = events(ext, "*#22*5#2#1##")
    assert len(ev) == len(ext.sources) + len(ext.speakers) > 2
    assert "*#22*2#1*12*1*4##" in ev and any(f.startswith("*#22*3#1#1*12*") for f in ev)
    assert refused(ext, "*#22*5#2#9##")


def test_sound_tuner(ext):
    assert ask(ext, "*#22*5#2#1*11##") == ["*#22*5#2#1*11*1*8750*1##"]
    assert events(ext, "*22*9#*2#1##")[-1] == "*#22*2#1*6*2##"
    assert events(ext, "*22*5#1*2#1##") == ["*#22*5#2#1*5*1*9475##"]
    events(ext, "*22*33#6*2#1##")
    assert ext.sources[1].stations[5] == 9475
    assert events(ext, "*#22*2#1##") == ["*#22*2#1*12*1*4##"]
    assert refused(ext, "*22*9#*2#2##")             # non è una radio


# ── Rete ──────────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def sim_full():
    sim = GatewaySimulator("127.0.0.1", free_port(), VirtualPlant(PLANTS_DIR / "full.yaml"),
                           ErrorConfig(no_response_where=[23]), None, video_port=free_port())
    run_simulator_in_thread(sim)
    return sim


def test_network_scene_reaches_monitor(sim_full):
    mon = OwnClient("127.0.0.1", sim_full.port)
    mon.connect_mon()
    cmd = OwnClient("127.0.0.1", sim_full.port)
    cmd.connect_cmd()
    assert cmd.send("*17*1*2##") == ACK
    assert [mon.recv_event() for _ in range(2)] == ["*17*1*2##", "*1*1*11##"]
    assert len(cmd.send_multi("*#1*0##")) == 8
    assert cmd.send("*#16*11##") == NACK            # WHO 16 non documentato
    assert cmd.send_multi("*#1*23*1##", timeout=0.3) == []   # dispositivo muto
    mon.close()
    cmd.close()


@pytest.mark.parametrize("frame, expected", [
    # osservati su un gateway reale
    ("*#1*11##", ["*1*0*11##"]),
    ("*#2*51##", ["*2*0*51##"]),
    # PDF WHO 4 e ricerca dispositivi di BitDomo
    ("*#4*1*14##", ["*#4*1*14*0210*1##"]),
    ("*#4*#1##", None),
])
def test_status_reply_reaches_monitor_once(frame, expected):
    sim = GatewaySimulator("127.0.0.1", free_port(), VirtualPlant(PLANTS_DIR / "full.yaml"),
                           ErrorConfig(), None)
    run_simulator_in_thread(sim)
    mon, cmd = (OwnClient("127.0.0.1", sim.port) for _ in range(2))
    mon.connect_mon()
    cmd.connect_cmd()

    def seen():
        """Frame arrivati al monitor fino a un comando usato come segnale di fine."""
        assert cmd.send("*1*1*12##") == ACK
        frames = list(iter(mon.recv_event, "*1*1*12##"))
        return [f for f in frames if not re.match(r"\*#4\*\d+\*0\*", f)]  # temperature spontanee

    replies = [f for f in cmd.send_multi(frame) if f != ACK]
    assert replies and (expected is None or replies == expected)
    assert seen() == replies                            # né doppioni né ACK
    assert cmd.send("*#1*99##") == NACK
    assert seen() == []                                 # i rifiuti restano a chi chiede
    mon.close()
    cmd.close()


def test_network_camera_image(sim_full):
    url = f"http://127.0.0.1:{sim_full.video_port}/telecamera.php"
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(url, timeout=3)
    cmd = OwnClient("127.0.0.1", sim_full.port)
    cmd.connect_cmd()
    assert cmd.send("*7*0*4000##") == ACK
    with urllib.request.urlopen(url, timeout=3) as r:
        assert r.headers["Content-Type"] == "image/jpeg"
        assert r.read(2) == b"\xff\xd8"
    cmd.close()


def test_old_presets_have_no_extended_devices():
    ext = VirtualPlant(PLANTS_DIR / "medium.yaml").ext
    assert not ext.has_data
    for frame in ("*0*1*01##", "*#5##", "*#18*51*113##", "*#22*3#1#1*1##", "*17*1*1##"):
        assert refused(ext, frame)
