# Spirála Heat Pump – Home Assistant Integration

This custom component integrates **Tepelná čerpadla Spirála** heat pumps with Home Assistant via Modbus RTU/TCP.

It provides real-time monitoring and control of heating, domestic hot water (DHW), and passive cooling functions, automatically detecting the hardware configuration from the controller.

---

## 🌡️ Features

| Category | Description |
|-----------|--------------|
| **Temperature Sensors** | Reads all main temperatures (tank, DHW, outlet/inlet, outdoor, room, etc.) |
| **Operating State** | Reports errors, not-running reason, active circuit, compressor status |
| **Setpoints** | Displays and allows adjusting heating/DHW setpoints |
| **Counters** | Compressor start count and runtime hours |
| **Cooling** | Detects if passive cooling is installed and active |
| **Hardware Detection** | Automatically detects:  |
| | – Passive cooling (reg 88) |
| | – Separate cooling circuit (reg 89) |
| | – Second heating circuit (reg 90) |
| | – Boiler / DHW circuit installed (reg 87) |
| | – Outdoor temperature sensor presence |
| **Device Identification** | Reads serial number and model type from registers 170–177 |
| **Write Support** | Allows writing selected Modbus registers (e.g. DHW enable, setpoints) |
| **Hot-water controller** | Optional: comfort windows from a Schedule helper, weekly hygiene cycle, PV boost, away mode (see below) |

---

## ⚙️ Supported Devices

All **Spirála heat pumps** using the 2019+ Modbus interface (`Modbus protokol Spirála 7-2019.pdf`):

- WW-F series (F…)
- WW-H series (H…)
- WW-R series (R…)
  
Connection may be either **Modbus TCP** (via RS-485 → TCP bridge) or **Modbus RTU** if supported by your setup.

---

## 🧰 Installation

### HACS (recommended)

1. Go to **HACS → Integrations → Custom repositories**.
2. Add the repository URL of this component.
3. Search for **Spirála Heat Pump** and install.
4. Restart Home Assistant.

### Manual

1. Copy the folder `custom_components/spirala_heat_pump` into your Home Assistant `config/custom_components/` directory.
2. Restart Home Assistant.

---

## 🔌 Configuration

The integration is configured through the **UI (Integrations → Add Integration → Spirála Heat Pump)**.

### Required fields
| Field | Description |
|--------|-------------|
| **Host** | IP address or hostname of your Modbus-TCP converter |
| **Port** | TCP port (default `502`) |
| **Unit ID** | Modbus device ID (default `60`) |
| **Scan interval** | Optional polling interval in seconds (default 30s) |

### Auto-detected from device
No manual topology setup is needed — the component automatically reads:
- serial number (`db170–177`)
- model series (F/H/R)
- passive cooling / second circuit / DHW boiler / sensors presence

---

## 🏠 Entities

| Domain | Example entity | Description |
|---------|----------------|--------------|
| `climate` | `climate.spirala_heating` | Main heating circuit control |
| `sensor` | `sensor.spirala_outdoor_temp` | Outdoor temperature |
| `sensor` | `sensor.spirala_error_code` | Current error code (with translation) |
| `sensor` | `sensor.spirala_not_running_reason` | Reason why compressor is not running |
| `binary_sensor` | `binary_sensor.spirala_passive_cooling_installed` | Hardware feature flags |
| `switch` / `button` | `button.spirala_enable_dhw` | Optional DHW enable/disable |

All entity names follow the Home Assistant naming and translation system.

---

## 💧 Hot-water controller (2.0)

Off by default. Turn it on under **Configure → Control the hot water (DHW) from Home Assistant**.
The integration then owns registers 40 (enable), 20 (setpoint) and 52 (differential); the raw
`Setpoint DHW`, `Differential DHW` and `Enable DHW heating` entities refuse writes, and a change made
at the heat pump's panel is written back. Turn the option off to get them back.

The heat pump stays the inner loop (it starts a run when the tank is below *setpoint − differential*
and stops at the setpoint). The controller only decides those numbers:

| Mode | Setpoint | Differential | When |
|---|---|---|---|
| eco | 50 °C (adjustable up to 55) | 8 K | the default |
| comfort | as eco | 3 K | while the **comfort schedule** (a Schedule helper) is on |
| boost | 57 °C | 2 K | by hand, or grid export above a threshold for a while (optional) |
| off | – | – | the alarm has been in an away state for the set time (optional) |

`DHW mode` is *auto* (the rules above) or a manual override. A **charge request** (the *top-up* and
*hygiene* buttons, or the automatic hygiene cycle) overrides every mode and makes the heat pump start
at once.

**Hygiene.** The tank must hold the hygiene temperature (default 60 °C) for 30 minutes once a week.
The cycle starts by itself on the configured weekday and time (default Saturday 11:00, retried the next
day), gives up after the time limit, and is skipped while the hot water is off. A tank that something
else heated (a PV element) counts too. `DHW last hygiene` and `DHW hygiene due` show where it stands, and
a repair issue appears when a cycle is overdue.

**Safety.** The limits are in the code, not in the options (`limits.py`): the setpoint is 40–55 °C
(58 °C in boost, 60 °C only during hygiene), the differential 2–10 K, a request lasts at most 4 h and
automatic hygiene runs at least 6 days apart. An unavailable schedule means eco, an unavailable alarm
means not away, unavailable PV sensors mean no boost, and a tank sensor fault (the heat pump reports about
200 °C) starts nothing. On a clean Home Assistant stop a running request or boost is ended.

Diagnostics also read registers 3, 51, 98 and 148 (outdoor temperature, the panel's hot-water setpoint
and the heat pump's own outlet limits) that are not polled.

---

## 🧠 Device Information

The integration uses data read directly from the heat pump:

| Attribute | Source | Example |
|------------|--------|----------|
| **Model** | decoded from serial (H-series → `WW-H`) | `WW-H` |
| **Serial number** | registers 170–177 | `H1gm30350:151120` |
| **Firmware version** | if exposed | `1.23` |
| **Hardware configuration** | derived from regs 87–90 | `Passive cooling, 1 circuit` |

You can view these in the **Device Info** panel in Home Assistant.

---

## 🧪 Developer Notes

### Modbus implementation
- Uses `pymodbus.AsyncModbusTcpClient`
- Registers read in efficient batches defined by `REG_BATCHES`
- Uses `device_id` parameter to address the correct slave

### Register Map Highlights
| Purpose | Address | Notes |
|----------|----------|-------|
| Temperature tank 1 | 0 | external sensor |
| Outdoor temp | 3 | sentinel `-51/-52/-53` = invalid/missing |
| Error code | 27 | enum decoded to readable text |
| Not running reason | 28 | enum decoded to readable text |
| DHW enable | 40 | writable |
| DHW installed | 87 | read-only |
| Passive cooling installed | 88 | read-only |
| Separate cooling circuit | 89 | read-only |
| Second circuit installed | 90 | read-only |
| Serial number | 170–177 | ASCII, 16 chars |

---

## 🔧 Services (optional)

| Service | Description |
|----------|-------------|
| `spirala_heat_pump.set_dhw_allowed` | Write register 40 (enable/disable DHW) |
| `spirala_heat_pump.request_refresh` | Force immediate data poll |

---

Enable debug logging for detailed Modbus traces:
```yaml
logger:
  default: info
  logs:
    custom_components.spirala_heat_pump: debug
    pymodbus: warning
