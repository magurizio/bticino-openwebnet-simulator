# Simulatore Gateway BTicino MyHome

Server TCP che emula un gateway BTicino F453AV (protocollo OpenWebNet) per testare l'app senza un impianto reale.

## Requisiti

- Python 3.11+
- `pyyaml` (impianto YAML)
- `pytest` (solo per i test)

```bash
pip install pyyaml pytest
```

## Avvio rapido

```bash
# Impianto piccolo, porta 20000, nessuna password
python3 gateway_simulator.py --preset small

# Impianto medio con password (uguale al gateway reale)
python3 gateway_simulator.py --preset medium --password 54321

# Impianto con tutte le funzioni (scenari, energia, audio, antifurto, telecamere…)
python3 gateway_simulator.py --preset full --video-port 8080

# Impianto custom
python3 gateway_simulator.py --plant plants/mio_impianto.yaml --port 20000
```

Nella app Flutter: aggiungi un gateway con host `127.0.0.1` (o IP del Mac sulla LAN), porta `20000`.

## Preset impianti

| Preset   | Luci | Tapparelle | Zone | Sonde |
|----------|------|-----------|------|-------|
| `small`  | 5    | 2         | 1    | 1     |
| `medium` | 20   | 8         | 5    | 3     |
| `large`  | 80   | 20        | 15   | 8     |
| `full`   | 8    | 5         | 3    | 1     |

`full` ha pochi dispositivi per tipo, ma è l'unico che comprende tutte le [funzioni estese](#funzioni-estese).

## Impianto custom (YAML)

```yaml
name: casa_mia

lights:
  - where: 11        # indirizzo BTicino (area 1, punto 1)
    name: "Soggiorno"
    dimmable: false
    state: 1         # 0=spento, 1=acceso, 2-10=livello dimmer

automations:
  - where: 51
    name: "Tapparella cucina"
    type: shutter    # shutter | curtain | awning | gate | garage | velux | screen
    state: 0         # 0=stop, 1=su, 2=giù

thermos:
  - where: 1
    name: "Zona giorno"
    setpoint: 21.0
    mode: 311        # 310=manuale, 311=auto, 303=off, 102=antigelo
    function: 1      # 1=riscaldamento, 2=raffrescamento, 3=generico
    measured_temp: 20.5

probes:
  - where: 501
    name: "Sonda esterna"
    temp: 9.0
    drift_rate: 0.05   # °C per tick (ogni ~5s)
    drift_min: 4.0
    drift_max: 15.0
```

## Scenari di errore

Utili per testare la robustezza dell'app (reconnect, timeout, gestione NACK).

| Opzione                       | Descrizione                                      |
|-------------------------------|--------------------------------------------------|
| `--latency-ms 200`            | Aggiunge 200ms fissi a ogni risposta             |
| `--latency-jitter-ms 150`     | Latenza casuale aggiuntiva 0–150ms               |
| `--nack-rate 0.2`             | 20% di probabilità di NACK casuale               |
| `--disconnect-after 30`       | Disconnette tutte le sessioni dopo 30s           |
| `--malformed-rate 0.05`       | 5% di frame malformati inviati al client         |
| `--no-response-where 11 12`   | I dispositivi WHERE=11 e 12 non rispondono       |
| `--silent-gateway`            | Il gateway non risponde a nessun comando         |

Esempio — simula connessione instabile:

```bash
python3 gateway_simulator.py --preset medium \
    --latency-ms 300 --latency-jitter-ms 200 \
    --nack-rate 0.05 --disconnect-after 60
```

## Protocollo implementato

Comandi di base usati dall'app HomeAura (per gli altri vedi [Funzioni estese](#funzioni-estese)):

### WHO=1 — Luci e dimmer

| Frame inviato dall'app         | Risposta simulatore                         |
|-------------------------------|---------------------------------------------|
| `*1*WHAT*WHERE##`             | `*#*1##` (ACK) oppure `*#*0##` (NACK)      |
| `*#1*WHERE##`                 | `*1*WHAT*WHERE##` + ACK                     |

`WHAT`: 0=spento, 1=acceso, 2–10=livello dimmer.

### WHO=2 — Automazioni / tapparelle

| Frame inviato dall'app         | Risposta simulatore                         |
|-------------------------------|---------------------------------------------|
| `*2*WHAT*WHERE##`             | ACK / NACK                                  |
| `*#2*WHERE##`                 | `*2*WHAT*WHERE##` + ACK                     |

`WHAT`: 0=stop, 1=su, 2=giù.

### WHO=4 — Termostati e sonde

| Frame inviato dall'app                   | Risposta simulatore                                      |
|-----------------------------------------|----------------------------------------------------------|
| `*#4*WHERE##`                           | `*#4*W*0*TEMP##` + `*#4*W*14*SP*FUN##` + `*4*MODE*W##` + ACK |
| `*#4*WHERE*0##`                         | `*#4*WHERE*0*TEMP##` + ACK                               |
| `*#4*WHERE*14##`                        | `*#4*WHERE*14*SP*FUN##` + ACK                            |
| `*4*WHAT*WHERE##`                       | ACK (cambio modalità)                                    |
| `*#4*WHERE*#14*TEMP*MODE##`            | ACK (scrittura setpoint)                                 |

### Sessione monitor

La sessione `*99*1##` riceve in push tutti gli eventi di cambio stato e le variazioni di temperatura delle sonde (ogni ~5s).

Riceve anche una copia di ogni risposta di stato data alle sessioni comandi, senza ACK/NACK. Le app che cercano i dispositivi, come BitDomo, ascoltano proprio queste. Da dove viene questo comportamento:

| Richiesta | Sul monitor | Fonte |
|---|---|---|
| `*#1*WHERE##`, `*#2*WHERE##` | la stessa risposta | gateway reale, PDF WHO 1 e 2 |
| `*#1*0##`, `*#2*0##` | luci **e** automazioni, qualunque dei due WHO sia stato chiesto | gateway reale; non è nei PDF |
| `*#1*0*3##` (luci accese) | la stessa risposta, solo le luci accese | gateway reale; il PDF WHO 1 non lo riporta |
| `*#4*...##` | la stessa risposta | PDF WHO 4, ricerca di BitDomo |
| `*#22*5#2#N##` | un frame per ogni sorgente e per ogni diffusore | PDF WHO 22 §3.3.1 |
| altre letture | la stessa risposta | regola estesa per analogia, provata con BitDomo |

Accendendo una luce dall'interruttore a muro, il gateway reale manda `*1*1000#1*WHERE##` e subito dopo `*1*1*WHERE##`. Per simularlo basta inviare `*1*1000#1*WHERE##` da una sessione comandi.

### Durata delle sessioni

La sessione comandi si chiude dopo 30 s senza richieste, come misurato sul gateway reale; la sessione monitor resta aperta finché non la chiude il client (sul gateway reale lo era ancora dopo 100 s). I PDF Legrand non indicano nessun tempo.

### Autenticazione

- **Nessuna password**: il server risponde con ACK dopo il tipo sessione.
- **Password OPEN** (`--password XXXXX`): il server manda un nonce `*#NONCE##`, il client calcola la risposta con l'algoritmo BTicino OPEN e la invia come `*#RISPOSTA##`.
- **Password HMAC** (`--password XXXXX --auth-method hmac-sha1` oppure `hmac-sha256`), secondo il [PDF Legrand](https://developer.legrand.com/uploads/2019/12/Hmac.pdf) e i client openwebnet4j e OWNd; mai provata su un gateway HMAC reale:
  1. il server annuncia il metodo con `*98*1##` (sha1) o `*98*2##` (sha256), il client accetta con ACK;
  2. il server manda `*#Ra##`;
  3. il client risponde `*#Rb*HMAC(Ra,Rb,A,B,Kab)##`;
  4. il server conferma con `*#HMAC(Ra,Rb,Kab)##`, il client chiude con ACK.

  Con password errata il simulatore manda NACK e chiude. Il blocco di 60 secondi dopo 3 tentativi falliti, previsto dal PDF, non è simulato.

## Funzioni estese

Implementate in `own_extended.py` seguendo i [PDF ufficiali Legrand](https://developer.legrand.com/Documentation/pdf-documentation/).
Si attivano descrivendo i dispositivi nel file YAML: `plants/full.yaml` contiene un esempio commentato di ogni sezione.
I comandi generali, di area e di gruppo per luci e automazioni funzionano con tutti gli impianti.

| WHO | Funzione | Sezione YAML | Cosa è simulato |
|-----|----------|--------------|-----------------|
| 0   | Scenari F420 / IR 3456 | `scenario_modules` | attivazione, registrazione, cancellazione, blocco |
| 1   | Luci | `lights` (`groups`) | generale/area/gruppo, temporizzate, lampeggio, dimmer a 100 livelli |
| 2   | Automazioni | `automations` (`groups`, `travel_s`, `advanced`, `level`) | generale/area/gruppo, stop a fine corsa, posizione in % |
| 4   | Termoregolazione | `thermos` (`offset`, `fan`), `documented_status` | centrale, zone via centrale, offset locale, fan coil, valvole, attuatori |
| 5, 9 | Antifurto e ausiliari | `alarm` | lettura dello stato e allarmi sul monitor |
| 7   | Telecamere | `cameras` | attivazione, regolazioni, JPEG su `/telecamera.php` con `--video-port` |
| 13  | Dati gateway | `gateway` | ora, data, IP, MAC, modello, versioni, uptime |
| 14  | Abilita/disabilita attuatori | – | ACK ed evento; il blocco non viene applicato |
| 15, 25 | CEN e CEN PLUS | `cen` | pressioni virtuali, con azioni facoltative |
| 17  | Scene MH200N / MH202 | `scenes` | avvio, arresto, abilitazione, stato |
| 18  | Energia | `meters`, `load_actuators`, `stop_go` | potenza, totalizzatori, grafici orari/giornalieri, carichi, Stop&Go |
| 22  | Diffusione sonora | `sources`, `speakers` | sorgenti, radio, volume, toni, bilanciamento, preset |
| 25  | Contatti e IR | `contacts` | stato e variazioni |

La sezione `events` genera eventi "fisici" a tempo, ad esempio una finestra che si apre o un allarme:

```yaml
events:
  - { at: 30, every: 120, frame: "*25*31#1*311##" }   # dopo 30s, poi ogni 120s
  - { at: 60, frame: "*5*15*#2##" }                   # una volta sola
```

### Limiti: cosa i PDF non documentano

Questi frame ricevono NACK, perché il simulatore non inventa comportamenti:

- **WHO 5**: comandi di inserimento/disinserimento. I PDF descrivono solo lettura dello stato ed eventi.
- **WHO 16** (vecchia diffusione sonora): nessun PDF pubblicato. Vengono inviati solo gli eventi WHO 16 citati nel documento WHO 22.
- **Umidità** (WHO 4): non compare nel documento. BitDomo la chiede con `*#4*ZONA*60##`, ma non sappiamo cosa risponda un gateway.
- **WHO 9**: comandi agli ausiliari; è documentata solo la lettura dello stato.

Il testo RDS (WHO 22) è documentato ma non simulato: la richiesta riceve solo ACK.

### Differenze note rispetto al gateway reale

Letture fatte il 29 dicembre 2026 su un gateway con luci e automazioni (modello `12`, firmware 3.0.14). Il simulatore non le riproduce:

- `*#1*0##` e `*#2*0##` impiegano circa 1,2 s; per avvicinarsi si può usare `--latency-ms`;
- `*#4*#0##`, in un impianto senza centrale termica, non ha avuto risposta entro 8 s; il simulatore risponde NACK;
- `*#17*0##` e `*#17*1##`...`*#17*5##` hanno avuto NACK. Il simulatore fa lo stesso solo se l'impianto non ha `scenes`: la causa sul gateway reale non è accertata;

### Convenzioni scelte dal simulatore

Dove i PDF sono ambigui o incompleti:

- frequenza radio in centesimi di MHz (`8750` = 87,5 MHz);
- le azioni CEN partono al rilascio dopo pressione breve, quelle CEN PLUS alla pressione breve;
- la forzatura di un carico senza durata vale 2 ore;
- `*1*17*WHERE##` dura 30 secondi, come nella tabella WHAT (il paragrafo dedicato dice 30 minuti);
- le richieste di dimensione WHO 1 restituiscono il valore anche sulla sessione comandi, secondo la regola generale del protocollo;
- i consumi sono inventati ma ripetibili: la stessa ora dà sempre lo stesso valore, e i totali coincidono con la somma dei grafici.

## Eseguire i test

```bash
python3.11 -m pytest tests -v
```

I test coprono:
- Handshake senza password, con password OPEN e HMAC
- Comandi e lettura stato per luci, dimmer, tapparelle
- Stato completo termostato (multi-frame)
- Cambio modalità e setpoint
- Propagazione eventi su sessioni monitor multiple
- Copia sul monitor delle risposte di stato
- Scenari di errore: NACK rate, latenza, silence per WHERE, disconnect_after
- Caricamento dei tre preset (small, medium, large)
- Sessioni comandi concorrenti
- Funzioni estese (`tests/test_extended.py`)

## Struttura file

```
simulator/
├── gateway_simulator.py       # server principale
├── own_extended.py            # funzioni estese (scenari, energia, audio, antifurto…)
├── assets/camera.jpg          # immagine delle telecamere simulate
├── plants/
│   ├── small.yaml             # 5 luci, 2 tap, 1 zona, 1 sonda
│   ├── medium.yaml            # 20 luci, 8 tap, 5 zone, 3 sonde
│   ├── large.yaml             # 80 luci, 20 tap, 15 zone, 8 sonde
│   └── full.yaml              # tutte le funzioni estese
├── tests/
│   ├── test_simulator.py      # pytest: funzioni di base
│   └── test_extended.py       # pytest: funzioni estese
└── README.md
```
