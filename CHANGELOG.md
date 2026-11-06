# Changelog

Release tags are what HACS lists as versions, so keep one entry per tag.

## 1.0.0

First public build.

### Added

- LAN/UDP control of i-EZ / Hi-MIT controllers: login (AFN `0x02`), keep-alive
  (`0x03`), status query (`0x05`/`0x06`), command (`0x04`), time sync (`0x07`),
  address table (`0x0E`) and broadcast discovery (`0x0F`).
- Config flow with two pairing paths — LAN broadcast scan, or IP + MAC typed by
  hand — plus a fallback step for the addresses when the controller refuses to
  enumerate its bus.
- One `climate` entity per indoor unit, with fan speed exposed as preset mode
  and the return air temperature as the current temperature.
- Return air temperature, raw warning code and per unit alarm entities, a
  controller connectivity sensor, and a diagnostics dump for support.
- Options flow for the indoor unit addresses, the poll interval and the
  post-command verification delay.
- Services `iezu.sync_time` and `iezu.search_indoor`.
- English and Simplified Chinese UI translations.
- `scripts/iezu_cli.py` (drive a controller without Home Assistant),
  `scripts/iezu_simulator.py` (a software controller) and standard library tests
  for both the frame encoding and the whole stack.

### Known limitations

- **Not yet verified against real hardware.** The protocol layer reproduces the
  official Android client byte for byte and passes an end-to-end run against the
  bundled simulator, but no physical controller has been attached yet.
- Swing/louvre control is not exposed; the reference client never drives it, so
  the value meanings are unconfirmed.
- Timer, scene and energy features of the controller are read but not
  programmable.
- The Home Assistant layer (config flow, entities) has no automated test coverage
  yet; it needs `pytest-homeassistant-custom-component`.
