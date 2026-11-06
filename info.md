# Hitachi / Hisense i-EZ

LAN control of air conditioners behind an i-EZ / Hi-MIT controller, without the
vendor cloud.

**How it works**
Home Assistant talks the controller's own UDP protocol on port `9002` — the same
one the official Android client uses when your phone is on the controller's
network. Login, keep-alive, status polling and command delivery are all local;
no account, no internet, no certificate pinning.

**Entities**
One `climate` per indoor unit (on/off, cool / heat / dry / fan only, target
temperature, fan speed as preset, room temperature from the return air sensor),
plus a return-air temperature sensor, a raw warning code sensor and an alarm
binary sensor. A controller device groups them and exposes its own availability.

**Requirements**
Home Assistant 2024.4+, the controller reachable in the same LAN/VLAN, and UDP
port `8795` free on the Home Assistant host — the controller answers back to that
fixed source port, so it can only be owned by one process.

**Before you install**
Status feedback is slow by design of the device: a command can take around a
minute before the unit reports its new state. The integration applies commands
optimistically and verifies them after a configurable delay, exactly like the
vendor client avoids an immediate re-read. Swing/louvre control, timers, scenes
and energy data are not exposed.

Full documentation, CLI and simulator tooling, and the protocol notes live in the
[repository README](https://github.com/ybcswz/hass-iez#readme).
