# Hitachi / Hisense i-EZ for Home Assistant

Control the air conditioners behind a Hitachi/Hisense **i-EZ / Hi-MIT controller**
directly from Home Assistant — over the LAN, no vendor cloud account, no mobile
app in the loop.

This integration is a faithful port of the controller's UDP application protocol
as implemented by the official Android client, packaged as a Home Assistant
custom component that can be installed with [HACS](https://hacs.xyz/).

```
Home Assistant  ──UDP 8795 → 9002──►  i-EZ controller  ──►  indoor units
                                    (same LAN / VLAN)
```

> **Status** — first release. The protocol layer is a byte-for-byte port of the
> official Android client and passes end-to-end tests against the bundled
> controller simulator, but it has **not been driven by a physical controller
> yet**. If you have one, feedback on the differences is very welcome.

---

## Contents

- [Why only the LAN path](#why-only-the-lan-path)
- [Requirements](#requirements)
- [Installation](#installation)
- [Adding a controller](#adding-a-controller)
- [What you get](#what-you-get)
- [Services](#services)
- [Behaviour you should know about](#behaviour-you-should-know-about)
- [Troubleshooting](#troubleshooting)
- [中文使用说明](#中文使用说明)
- [Development](#development)
- [Protocol cheat sheet](#protocol-cheat-sheet)
- [License](#license)

---

## Why only the LAN path

The Android client can reach a controller two ways:

| path | transport | implemented here |
| --- | --- | --- |
| LAN | UDP, client port `8795` → controller port `9002` | ✅ yes |
| Vendor cloud | TCP to a relay plus an HTTP account API | ❌ deliberately not |

The cloud path was left out on purpose:

* the relay is a self-hosted server from around 2015 with a hardcoded address,
  reachable over plain HTTP;
* the controller allows **one session per client port**, so an integration
  logging in through the cloud would keep fighting the mobile app for it;
* every command would depend on an external service, which is the opposite of
  what a local home automation hub is for.

Remote access should be solved by Home Assistant itself (HA Cloud, WireGuard,
Tailscale, …), not by the vendor cloud.

## Requirements

* Home Assistant **2024.4** or newer.
* An i-EZ / Hi-MIT controller with the indoor units attached to its bus.
* The controller and Home Assistant in the same broadcast domain (the discovery
  step uses a UDP broadcast; unicast works without it if you type the address).
* No Python dependencies beyond what Home Assistant already ships.

## Installation

### Via HACS

1. Open **HACS → Integrations → ⋮ → Custom repositories**.
2. Add `https://github.com/ybcswz/hass-iez` as an **Integration** repository.
3. Search for **Hitachi / Hisense i-EZ** and install it.
4. Restart Home Assistant.

<details>
<summary>The repository is private (this is the case today)</summary>

HACS can only clone a private repository with a token that has `repo` scope:

* export it in the HACS configuration as the `token` option, or
* set `GITHUB_TOKEN` in the HACS settings under **Credentials**.

Then add the custom repository with its full URL as usual. Without a token the
repository simply does not show up in the list.

</details>

### Manually

Copy `custom_components/iezu/` into `config/custom_components/iezu/` and restart
Home Assistant. Nothing else to install — the integration has no requirements.

## Adding a controller

**Settings → Devices & Services → Add Integration → Hitachi / Hisense i-EZ**,
then pick one of the two paths:

* **Scan the LAN** — the integration broadcasts AFN `0x0F`; every controller that
  answers gives away its IP and its MAC, so you only pick one from the list.
* **Enter IP and MAC manually** — the MAC is the 12 hex digit controller number
  the mobile app shows under device/controller information (the first six bytes
  of its auth code). Colons, dashes and spaces are ignored.

The flow then logs in, reads the indoor unit table (AFN `0x0E`) and creates one
entity per unit. If the controller refuses to enumerate its bus (it does that
while still initialising after a power cut), you are asked for the addresses by
hand — `1, 2, 5-7` style.

> Give the controller a **static IP** or a DHCP reservation. If the address
> changes anyway, adding it again updates the existing entry instead of
> duplicating it.

## What you get

Per **indoor unit** (one device per bus address):

| entity | description |
| --- | --- |
| `climate` | on/off, `cool` / `heat` / `dry` / `fan_only` / `off`, target temperature, fan as preset (`low` / `medium` / `high`), room temperature from the return air sensor |
| `sensor` — Return air temperature | the measured room temperature |
| `sensor` — Warning code | the raw fault byte from the status frame (diagnostic) |
| `binary_sensor` — Alarm | on when that warning byte is non-zero (diagnostic) |

Per **controller**:

| entity | description |
| --- | --- |
| `sensor` — Indoor units | how many units are configured |
| `binary_sensor` — Connection | on while the controller answers the 15 s keep-alive (diagnostic) |

Temperature limits come from the protocol itself: **17–30 °C in heat mode**,
**19–30 °C** in every other mode. Switching mode clamps the set point so the
controller does not reject the command.

## Services

| service | what it does |
| --- | --- |
| `iezu.sync_time` | sends the Home Assistant clock to the controller (AFN `0x07`) — needed for the controller's own timer/scene features after a power cut |
| `iezu.search_indoor` | re-reads the indoor unit table (AFN `0x0E`) and adopts new addresses, reloading the entry so new entities appear |

Both accept an optional `host` (MAC or IP) and default to every configured
controller.

## Behaviour you should know about

* **Status feedback is slow, and that is the controller, not this integration.**
  The vendor buglist measures roughly 1 min 15 s for the state of a single unit
  to reflect a command, and about 4 min when 17 units are involved. The official
  client therefore never re-queries right after a command. This integration does
  the same: the command is applied optimistically to the cache, and a
  verification read happens after a configurable settle delay (default 45 s).
* **UDP port `8795` is exclusive.** The controller answers back to the client's
  source port, so only one process can hold it. All controllers configured in
  one Home Assistant share a single socket; if the mobile app or the CLI script
  is bound to it, one of them will not work.
* **Swing / louvre control is not exposed.** The protocol carries it in one
  byte, but the reference client always sends `0xff` ("leave untouched") and the
  meaning of the other values is unverified. It is only reachable through the
  experimental `--swing` option of the CLI until somebody with hardware confirms
  it.
* **Timers, scenes and energy readings are out of scope.** The controller
  supports timer functions (AFN `0x08`–`0x0B`) and pushes their results; this
  integration consumes those pushes to keep its state fresh but does not let you
  program them — Home Assistant automations do that better.
* **One poll per controller.** The default interval is 60 s; raising it makes the
  UI snappier but puts more traffic on a bus that is shared with the controller's
  own control logic.

## Troubleshooting

| symptom | check |
| --- | --- |
| scan finds nothing | controller in the same subnet/VLAN? UDP `9002` not filtered by the router/firewall? is UDP `8795` free on the HA host (`ss -lunp sport = :8795`)? |
| login fails | MAC correct? the mobile app may be holding the session — close it and retry |
| entities stay unavailable | the keep-alive declares the controller offline after 20 s of silence; look for `i-EZ` warnings in **Settings → System → Logs** |
| state does not match reality for a minute | expected, see [Behaviour](#behaviour-you-should-know-about) |
| a unit never answers | it is probably not on the bus: check `iezu.search_indoor` and the configured addresses |

Enable protocol level debugging without a packet capture:

```yaml
logger:
  logs:
    custom_components.iezu: debug
```

Every frame in both directions is then logged, as hex plus a decoded AFN and
sequence number.

## 中文使用说明

本组件让 Home Assistant 通过局域网 UDP(本机 `8795` → 控制器 `9002`)直接控制
日立/海信 i-EZ(Hi-MIT)控制器所连接的空调，完全不需要厂商云账号，也不需要
手机 App 参与。

* **安装**：HACS → 集成 → 自定义仓库，添加本仓库地址，搜索 *Hitachi / Hisense
  i-EZ* 安装后重启。仓库为私有时，需要在 HACS 里配置一个带 `repo` 权限的
  GitHub token。
* **添加控制器**：设置 → 设备与服务 → 添加集成，选择扫描局域网，或手动输入
  控制器 IP 与 12 位十六进制 MAC(手机 App 设备信息里显示的控制器编号)。
* **生成的实体**：每台室内机一个 `climate`(开关、模式、设定温度、风速作为
  preset、回风温度作为当前温度)，另有回风温度、故障码传感器与告警
  `binary_sensor`。
* **温度范围**由协议决定：制热 17–30 ℃，其余模式 19–30 ℃。
* **状态回读很慢**：官方客户端实测一条指令要 1 分钟以上才会反映到状态里，
  因此本组件采用"乐观更新 + 延时校验"，这是控制器的特性而非本组件的缺陷。
* **端口独占**：控制器会把应答发回客户端的源端口 `8795`，所以同一台机器上
  只能有一个进程占用它(多个控制器共用同一个 socket，但不能与手机 App 或
  命令行脚本同时使用)。
* **暂不支持**：摆风/导风板、定时与场景编程、能耗数据。

## Development

The protocol stack (`protocol.py`, `transport.py`, `host.py`, `const.py`) has no
Home Assistant import, so it can be driven from a plain terminal:

```bash
# what answers on the LAN?
python3 scripts/iezu_cli.py discover

# read the bus, then one unit
python3 scripts/iezu_cli.py addresses --ip 192.168.1.40 --mac 001122334455
python3 scripts/iezu_cli.py status    --ip 192.168.1.40 --mac 001122334455 --units 1,2
python3 scripts/iezu_cli.py control   --ip 192.168.1.40 --mac 001122334455 --units 1 --mode cool --temp 24 --fan high
python3 scripts/iezu_cli.py watch     --ip 192.168.1.40 --mac 001122334455 --units 1,2 --interval 5
python3 scripts/iezu_cli.py sync      --ip 192.168.1.40 --mac 001122334455
```

`-v` logs every frame. The CLI binds UDP `8795`, so stop Home Assistant first or
run it from another machine in the same LAN.

No hardware on the bench? Run the controller in software:

```bash
python3 scripts/iezu_simulator.py --mac 001122334455 --units 1,2,3 --slow-status --push 20
python3 scripts/iezu_cli.py discover
```

The simulator reproduces the awkward parts of the real device: one status frame
per unit, delayed feedback, unsolicited pushes that have to be acknowledged, and
negative answers with an error number.

Tests use the standard library only:

```bash
python3 -m unittest discover -s tests -t .
```

`tests/test_protocol.py` pins the frame encoding against the Android
implementation; `tests/test_e2e_simulator.py` runs the real transport and session
code against the simulator (login, discovery, control, split answers, pushes).
The Home Assistant layer itself is not covered yet - that needs
`pytest-homeassistant-custom-component`.

## Protocol cheat sheet

```
+0    0x68        start
+1    control     bit7 = PRM, bit0..6 = frame sequence (0..127)
+2    length      number of data bytes after the AFN byte
+3    AFN         application function code
+4..  data
-2    checksum    sum of all preceding bytes, mod 256
-1    0x16        end
```

* Requests are sent with `PRM=1` (`0x80 | seq`); the answer echoes the sequence.
* **Every received frame with `PRM=1` must be acknowledged** with
  `68 <seq> 00 00 <cksum> 16`, replies and unsolicited pushes alike.
* `AFN 0x01` is a negative answer whose data is a 4 digit ASCII error number.

| AFN | meaning |
| --- | --- |
| `0x00` / `0x01` | positive / negative acknowledgement |
| `0x02` | login, data = controller MAC (6 bytes) |
| `0x03` | heartbeat, empty |
| `0x04` | control: `[count][addr…][B0 on/mode][B1 fan][B2 swing][B3 setpoint]` |
| `0x05` / `0x06` | status query / one status record per unit (7 bytes) |
| `0x07` | time sync, 7 BCD fields ending with ISO weekday |
| `0x08`–`0x0B` | timer set / delete / query / run report |
| `0x0E` | indoor unit address table |
| `0x0F` | broadcast discovery; the answer's auth code starts with the MAC |

## License

MIT — see [LICENSE](LICENSE). The protocol knowledge comes from reverse reading
of the official Android client that ships with the controller; this project is
independent and not endorsed by Hitachi or Hisense.
