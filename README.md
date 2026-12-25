# Dahua ASI Access Control for Home Assistant

Home Assistant integration for Dahua **ASI1201E** (and likely other `BSC`-class
standalone access controllers) that speaks the device's private DHIP protocol
directly over TCP port **37777** — no CGI/HTTP interface, no ONVIF, no NVR
required.

Reverse-engineered by capturing traffic between Dahua's own ConfigTool/SmartPSS
and a real ASI1201E unit.

## Features

- **`lock`** entity — door state (closed = locked, open = unlocked) updated
  live via the device's push event stream, with a periodic poll as a
  fallback. Calling `lock.unlock` opens the door.
- **`sensor`** entity — last access event (card number, or method name for
  remote/keypad events), with a `history` attribute holding the last 10
  events. Updates live from the same push event stream, and seeds its
  history from the device's own access log on startup.

## Installation

### Via the Home Assistant Marketplace (HACS)

1. Settings → Marketplace (or HACS, on older versions) → the "⋮" menu →
   **Custom repositories**.
2. Add `https://github.com/deltacomware/dahua-asi-homeassistant` as an
   **Integration**.
3. Install **Dahua ASI Access Control**, then restart Home Assistant.

### Manual

Copy `custom_components/dahua_asi/` into your Home Assistant `config/custom_components/` folder and restart.

## Configuration

### Via the UI (recommended)

Settings → Devices & services → **Add integration** → search for
**Dahua ASI Access Control** → enter the device's host/port/username/password.
This creates both the `lock` and `sensor` entities for that device in one go,
and validates the login before saving.

### Via YAML (still supported)

```yaml
lock:
  - platform: dahua_asi
    host: 192.168.1.50
    port: 37777          # default, usually unchanged
    username: admin
    password: "your-password"
    name: "Front Door"

sensor:
  - platform: dahua_asi
    host: 192.168.1.50
    port: 37777
    username: admin
    password: "your-password"
    name: "Front Door Last Access"
```

Each YAML platform opens its own connection to the device, so the two
entities above can be configured independently (e.g. on different instances,
or skip the sensor if you only want the lock). Existing YAML configurations
keep working after updating; you don't need to migrate to the UI.

## Notes / limitations

- The device re-locks itself in hardware after a short timeout, so
  `lock.lock` is a no-op (there is no "lock" command in the protocol — only
  "open door").
- Tested against a single ASI1201E unit (firmware `DeviceType: ASI1201E`,
  `DeviceClass: BSC`). Other BSC-class Dahua standalone controllers likely
  work too, since they share the same protocol family.
- `UserName` is not populated on this device class — logging/history is by
  card number and numeric `UserID` only.
