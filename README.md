# FRITZ!Box USB Bridge for Home Assistant

Use USB serial devices that are plugged into a **FRITZ!Box** from **Home Assistant**. Examples are a Thread radio for the OpenThread Border Router app, or a Z-Wave stick for the Z-Wave JS app. Zigbee sticks for ZHA and Zigbee2MQTT are supported too; so far, one stick has been tested, without paired devices.

![The app's web UI with two devices: a Thread radio for the OpenThread Border Router and a Z-Wave stick for Z-Wave JS, both working](docs/web-ui.png)

The repository has a second app, **Extra Thread Border Routers**. The official OpenThread Border Router app takes one Thread radio; this app runs one more border router for each extra radio, all in one Thread network. The bridge sets it up for you. See [extra_otbr/DOCS.md](extra_otbr/DOCS.md).

The bridge speaks the protocol of the FRITZ!Box feature *USB-Fernanschluss* (USB remote connection, internally called AURA). AVM's own client for it exists only for Windows. The bridge needs no extra hardware and no modified firmware. The FRITZ!Box can sit wherever the radio works best, in the same network or at another site behind a VPN.

[![Open your Home Assistant instance and show the add app repository dialog with this repository URL pre-filled.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fnovag%2Fha-fritzbox-usb-bridge)

```
 USB device ── FRITZ!Box ──── LAN / VPN ──── Home Assistant
              (USB-Fernanschluss)            FRITZ!Box USB Bridge app
                                               └─ TCP stream, e.g. 127.0.0.1:6638
                                                    └─ OpenThread Border Router, Z-Wave JS, …
```

## What has been tested

| FRITZ!Box | FRITZ!OS | Device | Status |
|---|---|---|---|
| 6660 Cable | 8.51 | ESP32-C6 Super Mini running OpenThread RCP firmware (USB-Serial/JTAG, CDC-ACM), reached over WireGuard | In use with the OpenThread Border Router app since December 2026. Survives FRITZ!Box restarts with `restart_app` |
| 6660 Cable | 8.51 | nRF52840 Super Mini running OpenThread RCP firmware (USB, CDC-ACM) | Tested with default settings: the radio answers Spinel requests and scans all 16 channels, also after a reconnect. Not yet used with the OpenThread Border Router app |
| 7530 | 8.25 | Aeotec Z-Stick 7 (Z-Wave 700 series, CP2102N), same LAN as Home Assistant | In use with the Z-Wave JS app since December 2026. An existing Z-Wave network moved over with all its devices |
| 7530 | 8.25 | ESP32-C6 Super Mini running OpenThread RCP firmware, a second Thread radio | Tested in December 2026 with the Extra Thread Border Routers app, on the same box as the Z-Wave stick: joins the Thread network of the radio on the 6660 as a router |
| 7580 | 7.30 | Silicon Labs CP2102 USB-to-TTL serial adapter (`10c4:ea60`), TX/RX loopback over LAN | Tested in December 2026 at 115200 baud (AURA server `0.9.4`, protocol `1.01`): 20×32 B median RTT 6.58 ms (min 5.63, max 8.48), 1024 B and 4096 B binary blocks lossless (~91.3 kbit/s). `login_sid.lua?version=2` (PBKDF2) works, `/api/v0/generic/aura` returns 404 (no web-API recovery on FRITZ!OS 7.30) |
| 7580 | 7.30 | Sonoff ZBDongle-P (CP2102N `10c4:ea60`, bulk `0x02`/`0x82`), Koenkk Z-Stack `2.7.1` (rev. `20230507`) | Tested in December 2026: 10/10 ZNP `SYS_PING` + `SYS_VERSION` cycles succeeded in 155.4 ms (~7.8 ms RTT), and `--framing auto` detected `Z-Stack ZNP`. Zigbee2MQTT `2.13.0` (`zstack`) and the ZHA library `2.5.2` (`znp`), both run outside Home Assistant, formed a new network, resumed it after a restart, and switched joining on and off. Pairing a device is not tested yet |
| 7580 | 7.30 | WCH CH340 (`1a86:7523`, version `0x30`, ESP32-CAM-MB) | Init and session verified in December 2026 (`CH34x version 0x30, limited prescaler`, `bulk 0x02/0x82`, `BULK_IN` streaming). Payload loopback / bootlog test still pending |

Other combinations will probably work, but nobody has checked them yet. That includes Zigbee sticks in actual use: the bridge recognizes their protocols (EZSP, Z-Stack, deCONZ), and the setup follows the ZHA and Zigbee2MQTT documentation, but so far only one Z-Stack stick has run with them, without paired devices (see the table). It also includes every device with an FTDI chip: that driver follows the Linux kernel's and passes tests against a simulated chip, but has not met a real one yet. The CH340/CH341 driver has set up a real CH340, but a data transfer check is still missing. Reports are welcome, whether it worked or not.

## Installation

1. Click the button above, or add this repository by hand: in Home Assistant, open the app store, choose *⋮ → Repositories*, and add `https://github.com/novag/ha-fritzbox-usb-bridge`.
2. Install **FRITZ!Box USB Bridge**. Home Assistant builds it on your machine, which takes a minute.
3. On the FRITZ!Box, enable USB-Fernanschluss and create a user for the app, as the app's *Documentation* tab describes.
4. Start the app and choose *Open Web UI*. Under *Add a device*, the bridge lists the USB devices the FRITZ!Box offers. Pick yours and the app that will use it.
5. The page tells you what to enter in that app, for example the socket address for Z-Wave JS.

For a second Thread radio, also install **Extra Thread Border Routers** and choose it as the app in step 4. There is nothing to enter afterwards.

The app runs on 64-bit Home Assistant OS and Supervised installations (aarch64, amd64). With Home Assistant Container, or for services outside Home Assistant, run the bridge in Docker, with the same web UI: see [docs/docker.md](docs/docker.md).

## Limitations

- **Supported devices.** Only USB serial devices that use bulk transfers with a CDC-ACM, Silicon Labs CP210x, FTDI or WCH CH340/CH341 chip. That covers ESP32 USB-Serial/JTAG, nRF52840 dongles, and many Z-Wave and Zigbee sticks.
  - The FTDI and CH34x drivers are new. FTDI is not tested yet with real hardware; for CH34x, only the setup of a real CH340 is.
  - PL2303 chips need a driver that the bridge does not have yet.
  - The FRITZ!Box does not offer USB storage, printers or audio this way.
- **One computer per device.** The FRITZ!Box gives each device to one computer at a time, and the bridge serves one client app per device.
- **Latency.** Every USB transfer crosses the network.
  - Over a VPN, a USB request takes about one round trip; 40–50 ms in the tested setup.
  - Thread and Z-Wave cope with that. Zigbee should too, since its protocols are built for slow serial links, but that is untested.
  - Latency-critical or high-bandwidth devices may not.
- **Recovery switches USB-Fernanschluss off and on.**
  - When a connection drops uncleanly, the FRITZ!Box never releases the device.
  - The only way out is restarting its USB-Fernanschluss service. The bridge does that by itself, through the FRITZ!Box web API, at most once a minute.
  - Every other USB-Fernanschluss device on that box is disconnected for a few seconds when that happens.
- **Takeover.** A device that another computer holds for more than 60 seconds is taken over the same way.
- **A FRITZ!Box restart takes the devices away for a few minutes.** The bridge reconnects by itself.
  - The apps that use the devices usually crash in the meantime, and Home Assistant's watchdog stops restarting them after 10 attempts.
  - With the option `restart_app`, the bridge starts such an app again once its device is back.
- **IPv4 only.** The FRITZ!Box ties a device to the IPv4 address that requested it. The bridge's two connections to the box, for control and for data, must therefore come from the same address. That works through NAT and VPNs.
- **Unofficial.** The protocol is undocumented. A FRITZ!OS update can change it at any time.

## Security

- **The FRITZ!Box user needs the right *FRITZ!Box Einstellungen*.** Connecting a device requires it. That right allows changing every setting of the box.
  - Create a separate user just for this app, and turn off its internet access.
  - Home Assistant stores the password in plain text in its configuration and in backups.
  - Turn on the FRITZ!Box two-factor authentication. Security-sensitive changes then need a second confirmation, such as a button press on the box or a code from an authenticator app. USB-Fernanschluss needs no confirmation, so the bridge keeps working, including its off/on recovery. Someone who learns the password can then do much less with it.
- **The app has the Supervisor role *manager*.** It uses that role only to read the state of the app named in `restart_app` and to start it again, and for the Extra Thread Border Routers app to change its list of radios and restart it. Home Assistant therefore shows a lower security rating for this app.
- **USB-Fernanschluss traffic between the box and the bridge is not encrypted.** Anyone on the path can read and inject USB traffic. Across sites, run it through a VPN.
- **The bridge's TCP ports have no authentication.** Listen on `127.0.0.1`, or on the internal app network `172.30.32.1`, never on `0.0.0.0`. The web UI picks one of these two for you.
- **Inside Home Assistant, the web UI is reachable only through Home Assistant.** It accepts connections only from Home Assistant's ingress proxy, which lets in only Home Assistant administrators. It never shows stored passwords.
- **In Docker, the web UI asks for a password** (`WEB_PASSWORD`). It won't start on a network address without one. See [docs/docker.md](docs/docker.md).

## Using it without Home Assistant

To set up devices in the web UI, run the bridge in Docker, as [docs/docker.md](docs/docker.md) describes.

The bridge itself is a single Python 3.10+ program without dependencies. It runs on any Linux or macOS machine. For a single device, it needs no web UI:

```sh
printf 'user:password\n' > fritz.cred && chmod 600 fritz.cred
python3 aura_bridge/aura_bridge.py --box 192.168.178.1 --cred fritz.cred \
    --vidpid 10c4:ea60 --baud 115200 --framing zwave --listen 127.0.0.1:6639
```

Programs that need a serial device instead of a TCP address can use socat. It creates a pseudo-terminal:

```sh
socat pty,link=/tmp/ttyFRITZ,raw,echo=0 tcp:127.0.0.1:6639
```

Run `python3 aura_bridge/aura_bridge.py --help` for all options.

The `aura_bridge/` folder also has small tools:
- `check_box_login.py` checks a login;
- `aura_soap.py list` lists the devices a box offers;
- `zwave_probe.py` and `spinel_probe.py` check a Z-Wave stick or a Thread RCP through the bridge.

## How it works

[docs/PROTOCOL.md](docs/PROTOCOL.md) describes the protocol as far as the bridge uses it:
- control actions over UPnP SOAP;
- the data connection on TCP port 2066, which carries USB requests;
- the session sequence;
- the quirks of the box that the bridge works around.

## Development

```sh
python3 -m unittest discover -s tests -v
```

The tests cover both apps. `extra_otbr/` has no tests that run otbr-agent; those need Home Assistant OS and a radio.

To try the web UI outside Home Assistant, start the simulated FRITZ!Box and the bridge in standalone mode. On `127.0.0.1` the web UI needs no password, and the bridge creates the options file:

```sh
python3 tests/fake_aura_box.py --ip 127.0.0.1 --profile esp32c6 &
WEB=127.0.0.1:8099 python3 aura_bridge/run.py /tmp/options.json
```

The simulator has no FRITZ!Box web interface, so the login check fails when you add a device. Write the device into the options file instead.

The tests run the bridge against a simulated FRITZ!Box (`tests/fake_aura_box.py`). The simulator imitates an ESP32-C6 and a Z-Wave controller behind a CP2102N, FT232R or CH340. The FT232R and CH340 profiles mirror what the Linux drivers expect from those chips; they are no substitute for real hardware. It binds TCP ports 2066 and 49000 on `127.0.0.1`, plus `127.0.0.2` and `127.0.0.3` for the multi-device test, which runs on Linux only.

## Disclaimer

This project is not affiliated with or endorsed by the manufacturer of the FRITZ!Box. FRITZ!Box and FRITZ!OS are trademarks of their respective owner.

The protocol support was written for interoperability. It contains no code or files from FRITZ!OS or from AVM's client software. Use it at your own risk.

## License

[MIT](LICENSE)
