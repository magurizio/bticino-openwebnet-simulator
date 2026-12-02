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

Il simulatore risponde ai frame usati dall'app. Solo le aree implementate:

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

### Autenticazione

- **Nessuna password**: il server risponde con ACK dopo il tipo sessione.
- **Password OPEN** (`--password XXXXX`): il server manda un nonce `*#NONCE##`, il client calcola la risposta con l'algoritmo BTicino OPEN e la invia come `*#RISPOSTA##`.

## Eseguire i test

```bash
cd simulator
python3.11 -m pytest tests/test_simulator.py -v
```

I test coprono:
- Handshake senza e con password
- Comandi e lettura stato per luci, dimmer, tapparelle
- Stato completo termostato (multi-frame)
- Cambio modalità e setpoint
- Propagazione eventi su sessioni monitor multiple
- Scenari di errore: NACK rate, latenza, silence per WHERE, disconnect_after
- Caricamento dei tre preset (small, medium, large)
- Sessioni comandi concorrenti

## Struttura file

```
simulator/
├── gateway_simulator.py       # server principale
├── plants/
│   ├── small.yaml             # 5 luci, 2 tap, 1 zona, 1 sonda
│   ├── medium.yaml            # 20 luci, 8 tap, 5 zone, 3 sonde
│   └── large.yaml             # 80 luci, 20 tap, 15 zone, 8 sonde
├── tests/
│   └── test_simulator.py      # pytest
└── README.md
```
