# FRITZ!Box USB Bridge

This app lets Home Assistant use USB serial devices that are plugged into a FRITZ!Box. It talks to the FRITZ!Box feature *USB-Fernanschluss* (AVM's AURA protocol), so you need no extra hardware and no modified firmware. Each device is served as a plain TCP byte stream. Other apps open that stream instead of a local serial port.

Typical uses:

- **Thread radio** (OpenThread RCP, for example an ESP32-C6) for the OpenThread Border Router app.
- **Z-Wave stick** for the Z-Wave JS app.

The FRITZ!Box can be in the same network as Home Assistant or at another site, reached over a VPN.

## Before you start

- **The device must use a supported USB serial chip.**
  - CDC-ACM: ESP32 USB-Serial/JTAG, nRF52840 dongles, many others.
  - Silicon Labs CP210x: many Z-Wave and Zigbee sticks.
  - FTDI, CH34x and PL2303 chips are not supported.
- **The FRITZ!Box offers each device to one computer at a time.** While this app uses a device, nothing else can. That includes the AVM Windows client.
- **USB-Fernanschluss is not encrypted.** If the FRITZ!Box is at another site, run the traffic through a VPN, for example the FRITZ!Box WireGuard.

## FRITZ!Box setup

Do this on every FRITZ!Box with a device plugged in.

1. Under *Heimnetz → USB / Speicher → USB-Fernanschluss* (*Home Network → USB / Storage → USB Remote Connection*), enable USB-Fernanschluss. Then enable *Andere (z. B. Scanner)* (*Other devices*).
2. Under *System → FRITZ!Box-Benutzer*, create a user for this app. Give it the right *FRITZ!Box Einstellungen* (*FRITZ!Box settings*) and turn off its internet access.
   - The right is required to connect a device.
   - The automatic recovery also uses it to switch USB-Fernanschluss off and on.
3. Recommended: turn on the FRITZ!Box two-factor authentication. Under *System → FRITZ!Box-Benutzer → Anmeldung im Heimnetz*, enable *Ausführung bestimmter Einstellungen und Funktionen zusätzlich bestätigen*.
   - Security-sensitive changes then need a second confirmation, for example a button press on the FRITZ!Box or a code from an authenticator app. Examples are new users and port sharing.
   - USB-Fernanschluss needs no confirmation. Connecting a device and switching USB-Fernanschluss off and on keep working.
   - So the right from step 2 is much less dangerous: someone who learns the app's password still can't make those changes.

The FRITZ!Box offers a device only while it is plugged in. You can configure the app first and plug the device in later.

## Configuration

`devices` is a list with one entry per device. Each entry has these fields:

| Field | Required | Meaning |
|---|---|---|
| `name` | yes | Short name for the log, for example `thread` or `zwave`. Lowercase letters, digits, `-` and `_`. |
| `box` | yes | IPv4 address of the FRITZ!Box. |
| `username`, `password` | yes | The FRITZ!Box user from step 2. |
| `vidpid` | yes | USB vendor and product ID, for example `303a:1001` (ESP32 USB-Serial/JTAG) or `10c4:ea60` (CP210x). |
| `serial` | no | USB serial number. Set it to bind to exactly one device when several identical ones are plugged in. |
| `listen` | yes | Address and port where the app serves the device. See "Choosing the listen address" below. |
| `driver` | no | `auto` (default): `cdc-acm` if the device has a CDC data interface, `cp210x` for Silicon Labs chips, else `raw`. `raw` does no line setup. |
| `baud` | no | Line speed for UART bridges such as the CP210x. Default 460800. Z-Wave sticks need `115200`. CDC devices like the ESP32 USB-Serial/JTAG ignore it. |
| `lines` | no | DTR/RTS at session start. `auto` (default) sets them for `cp210x`, as Linux does when a program opens the port. It leaves them alone for `cdc-acm`, because an ESP32 resets when they change. `on` and `off` force a state. |
| `framing` | no | A passive check of the device's output, counted in the log: `hdlc` (default, Thread/Spinel), `zwave` (Z-Wave Serial API) or `none`. |
| `depth` | no | USB read requests kept queued on the FRITZ!Box. Default 64. 16 is plenty for Z-Wave. |
| `restart_app` | no | The app that uses this device, for example `core_openthread_border_router` or `core_zwave_js`. If it crashed while the device was away, the bridge starts it again once the device is back. See "When the FRITZ!Box restarts" below. You find an app's name (its *slug*) in the address of its page in Home Assistant. |

`verbose` turns on debug logging.

**The password is stored in plain text** in Home Assistant's data folder and in its backups. That is why the FRITZ!Box user should be one that exists only for this app.

### Choosing the listen address

The stream has no authentication. Never use `0.0.0.0`.

- `127.0.0.1:<port>` is for apps that use the host network, such as the OpenThread Border Router app and Home Assistant Core (ZHA).
- `172.30.32.1:<port>` is for all other apps, such as Z-Wave JS and Zigbee2MQTT. It is the host's address on Home Assistant's internal app network. Other apps can reach it. Devices on your LAN cannot, unless someone routes `172.30.32.0/23` to your Home Assistant host.

Use a separate port for each device.

### Example: Thread radio

```yaml
devices:
  - name: thread
    box: 192.168.178.1
    username: ha-usb
    password: "your password"
    vidpid: "303a:1001"
    listen: 127.0.0.1:6638
    restart_app: core_openthread_border_router
verbose: false
```

In the OpenThread Border Router app, set `network_device` to `127.0.0.1:6638`. Some versions of that app also require a `device`. Any serial device from its list works as a placeholder, because `network_device` takes precedence.

### Example: Z-Wave stick

```yaml
devices:
  - name: zwave
    box: 192.168.178.1
    username: ha-usb
    password: "your password"
    vidpid: 10c4:ea60
    listen: 172.30.32.1:6639
    baud: 115200
    framing: zwave
    depth: 16
    restart_app: core_zwave_js
verbose: false
```

In the Z-Wave JS app, leave `device` empty and set `socket` to `tcp://172.30.32.1:6639`.

Some sticks have their radio chip directly on USB, with no separate USB serial chip. On those sticks, a controller soft reset makes the stick reconnect to USB, and the stream is interrupted. If you see that, set the Z-Wave JS app's `soft_reset` to `Disabled`. Sticks with a CP210x are not affected.

### Several devices

Add more entries to `devices`. They can be on the same FRITZ!Box or on different ones. Each device has its own connection and recovery.

## Checking the link

Once a minute the log shows one line per device, for example:

```
stats: ready=True client=True rx=992184 tx=618545 dropped_tx=0 sessions=1 restarts=0 in_errors=0 hdlc ok=16359 bad=1 in_low=63/64; health rtt median 53 p90 53 max 53 ms (n=3)
```

- `ready`: the device is connected. `client`: an app is using the stream.
- `hdlc ok/bad` or `zwave ok/bad`: frames from the device with a valid or invalid checksum. A few bad frames after a restart can be normal. A steadily rising count is not.
- `zwave nak/can/junk`: the stick rejected frames, or sent bytes outside any frame. Rising `junk` usually means a wrong `baud`.
- `in_low`: the fewest queued read requests seen in the last minute, out of `depth`. Values near 0 mean the box can't keep up.
- `health rtt`: round-trip time of a USB request to the FRITZ!Box.
- `app_starts`: how often the bridge started the `restart_app` app again. Shown only when `restart_app` is set.

The image also has small probe tools. You can run them from a shell on the host, for example the *Advanced SSH & Web Terminal* app with protection mode off. Stop the app that uses the device first, because a probe replaces its connection.

```
C=$(docker ps --format '{{.Names}}' | grep aura_bridge)
docker exec $C python3 /app/zwave_probe.py 172.30.32.1:6639 --expect-home <home id>
docker exec $C python3 /app/spinel_probe.py 127.0.0.1:6638
```

## Behaviour

- **One client per device.** A new TCP client replaces the previous one. Do not point health checks at the ports.
- **Device missing.** If the FRITZ!Box does not offer the device, for example because it is unplugged, the app keeps checking. It logs the reason once and then every 10 minutes, and connects as soon as the device appears.
- **Automatic recovery.** If a connection drops uncleanly, the FRITZ!Box keeps the device assigned to Home Assistant and never releases it. Asking it to disconnect at that point would hang its USB service. So the app switches USB-Fernanschluss off and on through the FRITZ!Box web API instead, at most once a minute.
  - This briefly disconnects **every** USB-Fernanschluss device on that FRITZ!Box.
  - It keeps your printer and storage settings.
- **Takeover.** If another computer holds the device for more than 60 seconds, the app takes it over the same way. This also covers the case where Home Assistant's own IP address has changed.
- **Clean stop.** When the app stops, it releases every device properly.

### When the FRITZ!Box restarts

While the FRITZ!Box restarts, for example after an update, its devices are gone for a few minutes. The bridge reconnects by itself afterwards. The apps that use the devices usually don't survive the outage:

- The OpenThread Border Router app exits a few seconds after every start when its radio does not answer.
- Home Assistant's watchdog restarts a crashed app at most 10 times in 30 minutes. A restart of the FRITZ!Box takes longer than those 10 attempts last. After that the app stays stopped, and your Thread devices stay unavailable.

Set `restart_app` to prevent this. Once the device is back, the bridge checks that app. It starts the app if all of these are true:

- the device has been connected for 30 seconds and no app has connected to its port;
- Home Assistant reports the app as crashed (state *error*) on two checks 15 seconds apart. The second check lets a watchdog restart that is already under way go first.

The bridge leaves an app alone that you stopped yourself. If an app crashes 3 times in a row although its device is connected, the bridge gives up and logs an error until that app connects again.

To start other apps, the bridge needs the Supervisor role *manager*. That is why Home Assistant shows this app with a lower security rating. The bridge uses that role only to read the state of the `restart_app` apps and to start them.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `USB-Fernanschluss not answering … switched off, or the box is unreachable` | USB-Fernanschluss is off, or the IP address is wrong. Check that `http://<box>:49000/aura.xml` loads. |
| `device … not offered by the box` | The device is not plugged in, *Andere (z. B. Scanner)* is off, or `vidpid`/`serial` don't match. The FRITZ!Box page *USB-Fernanschluss* lists the devices it offers. |
| `ConnectDevice: HTTP 401` | Wrong username or password, or the user lacks *FRITZ!Box Einstellungen*. |
| `cannot listen on 172.30.32.1:…` | The address is wrong for your installation. Use `127.0.0.1` and an app on the host network, or check the address of the `hassio` network interface. |
| `restart_app …: HTTP 404 …; not watching it` | No app with that slug is installed. Check the name in the address of the app's page. |
| The client app connects but gets no answers | The wrong `baud` for a UART bridge, the wrong `driver`, or another app connected to the same port. |
