# FRITZ!Box USB Bridge

This app lets Home Assistant use USB serial devices that are plugged into a FRITZ!Box. It talks to the FRITZ!Box feature *USB-Fernanschluss* (AVM's AURA protocol), so you need no extra hardware and no modified firmware. Each device is served as a plain TCP byte stream. Other apps open that stream instead of a local serial port.

Typical uses:

- **Thread radio** (OpenThread RCP, for example an ESP32-C6) for the OpenThread Border Router app.
- **Z-Wave stick** for the Z-Wave JS app.
- **Zigbee stick** for ZHA or the Zigbee2MQTT app. Tested with one stick so far, without paired devices; see "Zigbee sticks" below.

The FRITZ!Box can be in the same network as Home Assistant or at another site, reached over a VPN.

## Before you start

- **The device must use a supported USB serial chip.**
  - CDC-ACM: ESP32 USB-Serial/JTAG and nRF52840 boards, both tested as Thread radios. The ConBee II and many others should work too, but are **not tested yet**.
  - Silicon Labs CP210x: many Z-Wave and Zigbee sticks.
  - FTDI (for example FT232R, FT230X, FT232H): supported, but **not tested yet** with real hardware.
  - WCH CH340/CH341: supported. The setup of a real CH340 works, but data transfer is **not tested yet**.
  - PL2303 chips are not supported.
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

## Adding a device

1. Start the app, then choose *Open Web UI* on its page. To keep it at hand, turn on *Show in sidebar*.
2. Choose *Add a device*. Pick the FRITZ!Box, or enter its address the first time. Then choose *Show its devices*.
   - The list shows what the FRITZ!Box offers right now: manufacturer, product, USB ID and serial number.
   - A device that another computer uses, or that is already added, is marked as such.
3. Pick the device, then the app that will use it. The bridge suggests one from the product name and USB ID.
   - For the **OpenThread Border Router**, **Z-Wave JS** and **Zigbee2MQTT** apps, the bridge fills in everything: the address it serves the device on, the line speed, and restarting the app after a FRITZ!Box restart.
   - For the **Extra Thread Border Routers** app from this repository, the bridge also adds the radio to that app's configuration and restarts it, so there is nothing to enter. See "More than one Thread radio" below.
   - For any other app, or for Home Assistant itself (ZHA), it picks a free address on the internal app network.
   - *Advanced settings* shows the values it chose. You can change them there.
4. The first time you add a device on a FRITZ!Box, enter the login of the FRITZ!Box user from the setup above. The bridge checks the login before it saves anything.
5. Choose *Add device*. The bridge starts serving the device right away, without a restart. The page then tells you what to enter in the app, for example `tcp://172.30.32.1:6638` as the Z-Wave JS socket.

The device list shows the state of each device:

- *Working*: the device is connected and an app uses it.
- *Waiting for the app*: the device is connected, but no app uses it yet. *How to connect …* then opens by itself.
- *Waiting for the device*, with the reason: for example, it is not plugged in, or another computer holds it.

Each device also shows the address to enter in its app, with a *Copy* button, and how long it has been connected. *Remove* stops serving a device and deletes its entry.

The web UI saves its changes in the app's configuration, so the *Configuration* tab shows the same entries. You can edit them there too; the reference below describes every field. Changes on the *Configuration* tab apply when the app restarts.

## Configuration reference

You don't need this section if you add devices in the web UI.

`devices` is a list with one entry per device. Each entry has these fields:

| Field | Required | Meaning |
|---|---|---|
| `name` | yes | Short name for the log, for example `thread` or `zwave`. Lowercase letters, digits, `-` and `_`. |
| `box` | yes | IPv4 address of the FRITZ!Box. |
| `vidpid` | yes | USB vendor and product ID, for example `303a:1001` (ESP32 USB-Serial/JTAG) or `10c4:ea60` (CP210x). The web UI lists the IDs of all devices a FRITZ!Box offers. |
| `listen` | yes | Address and port where the app serves the device. See "Choosing the listen address" below. |
| `restart_app` | no | The app that uses this device, for example `core_openthread_border_router` or `core_zwave_js`. If it crashed while the device was away, the bridge starts it again once the device is back. See "When the FRITZ!Box restarts" below. You find an app's name (its *slug*) in the address of its page in Home Assistant. |
| `serial` | no | USB serial number. Set it to bind to exactly one device when several identical ones are plugged in. |
| `username`, `password` | yes | The FRITZ!Box user from step 2 of the FRITZ!Box setup. |
| `driver` | no | `auto` (default): `cdc-acm` if the device has a CDC data interface; otherwise `cp210x`, `ftdi` or `ch34x` for chips from Silicon Labs, FTDI or WCH; else `raw`. `raw` does no line setup. The `ftdi` driver is not tested yet with real hardware; for `ch34x`, only the setup of a real CH340 is. |
| `baud` | no | Line speed. Default 115200, which suits Z-Wave and most Zigbee sticks behind a UART bridge such as the CP210x. A Thread radio behind a UART bridge usually needs 460800. Devices with native USB, like the ESP32 USB-Serial/JTAG and the ConBee II, ignore it. |
| `lines` | no | DTR/RTS at session start. `auto` (default) sets them, as Linux does when a program opens the port. An nRF52840 dongle, for example, stays silent until DTR is set. The exception is the ESP32 USB-Serial/JTAG (USB vendor ID `303a`): there they are left alone, because the chip resets when they change. `on` and `off` force a state. |
| `framing` | no | A passive check of the device's output, counted in the log. `auto` (default) recognizes the format from the first frames and logs `framing detected: …`. If no known format shows up in the first 64 KB, the check stays off. `hdlc` (Thread/Spinel), `zwave` (Z-Wave Serial API), `ezsp` (Zigbee, Silicon Labs EZSP/ASH), `znp` (Zigbee, Texas Instruments Z-Stack), `deconz` (Zigbee, ConBee/RaspBee) and `none` set it explicitly. |
| `depth` | no | USB read requests kept queued on the FRITZ!Box. Default 64. 16 is plenty for Z-Wave. |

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
    vidpid: "303a:1001"
    listen: 127.0.0.1:6638
    restart_app: core_openthread_border_router
    username: ha-usb
    password: "your password"
verbose: false
```

In the OpenThread Border Router app's Configuration tab, enter `127.0.0.1:6638` as *Network Device* (`network_device`). The app also requires a *Device*. Any serial device from its list works as a placeholder, because *Network Device* takes precedence. The app uses one radio at a time.

### More than one Thread radio

The OpenThread Border Router app takes one radio. For more radios, for example on other floors or at other sites, install the **Extra Thread Border Routers** app from this repository. It runs one more border router for each radio, next to the official app's, and all of them form one Thread network.

In the web UI, choose *Extra Thread Border Routers* as the app for the radio. The bridge then keeps that app's list of radios:

- Adding a device adds the radio to the app's *Radios* and restarts the app, or starts it if it is stopped.
- Removing the device takes the radio out again and restarts the app if it runs.
- The app then adds or removes the border router in Home Assistant by itself.

Restarting the app briefly restarts all of its border routers. The official app's border router keeps running.

Devices you set up on the *Configuration* tab instead are not synchronized. For those, set `restart_app` to the app's slug, for example `385788ac_extra_otbr`, and add the radio to the app's *Radios* yourself. That app's Documentation tab has the details.

### Example: Z-Wave stick

```yaml
devices:
  - name: zwave
    box: 192.168.178.1
    vidpid: 10c4:ea60
    listen: 172.30.32.1:6639
    restart_app: core_zwave_js
    username: ha-usb
    password: "your password"
    baud: 115200
    depth: 16
verbose: false
```

In the Z-Wave JS app's Configuration tab, leave *Device* empty and enter `tcp://172.30.32.1:6639` as *Socket* (`socket`).

Some sticks have their radio chip directly on USB, with no separate USB serial chip. On those sticks, a controller soft reset makes the stick reconnect to USB, and the stream is interrupted. If you see that, set the Z-Wave JS app's `soft_reset` to `Disabled`. Sticks with a CP210x are not affected.

### Zigbee sticks

**Pairing devices is not tested yet.** So far, only a Sonoff ZBDongle-P (Z-Stack) has run through the bridge: Zigbee2MQTT and the ZHA library, both outside Home Assistant, formed a network with it and resumed it after a restart. The bridge recognizes the three common Zigbee stick protocols, and the setup below follows the documentation of ZHA and Zigbee2MQTT. If you try it, please report how it went.

Which sticks can work:

- **CP210x** (USB ID `10c4:ea60`): for example Home Assistant SkyConnect and Connect ZBT-1, Sonoff ZBDongle-P, and many others.
- **CDC-ACM**: ConBee II (`1cf1:…`), and some sticks with a WCH CH9102 chip, such as the Sonoff ZBDongle-E. Whether a CH9102 stick works depends on how it reports itself over USB. If the log line `device layout:` starts with `raw` and the stick stays silent, it is not supported.
- **FTDI**: the ConBee III and some other sticks. The bridge's FTDI driver is not tested yet with real hardware.
- **Not supported**: sticks with a PL2303 chip.

```yaml
devices:
  - name: zigbee
    box: 192.168.178.1
    vidpid: 10c4:ea60
    listen: 172.30.32.1:6640
    username: ha-usb
    password: "your password"
verbose: false
```

- **ZHA**: add the *Zigbee Home Automation* integration and choose to enter the serial port manually. Pick your stick's radio type: *EZSP* for Silicon Labs, *ZNP* for Texas Instruments, *deCONZ* for ConBee. As the serial device path, enter `socket://172.30.32.1:6640`.
- **Zigbee2MQTT**: in the app's configuration under `serial`, set `port` to `tcp://172.30.32.1:6640` and `adapter` to `ember` (Silicon Labs), `zstack` (Texas Instruments) or `deconz` (ConBee). Add `restart_app` with the Zigbee2MQTT app's slug, which the web UI fills in for you.

The log shows `framing detected: EZSP/ASH …`, `Z-Stack ZNP …` or `deCONZ …` once ZHA or Zigbee2MQTT talks to the stick. If the stick never answers, try `baud: 460800` or `baud: 230400`: some firmwares use a faster line speed.

### Several devices

Add more entries to `devices`. They can be on the same FRITZ!Box or on different ones. Each device has its own connection and recovery.

## Checking the link

Once a minute the log shows one line per device, for example:

```
stats: ready=True client=True rx=992184 tx=618545 dropped_tx=0 sessions=1 restarts=0 in_errors=0 hdlc ok=16359 bad=1 in_low=63/64; health rtt median 53 p90 53 max 53 ms (n=3)
```

- `ready`: the device is connected. `client`: an app is using the stream.
- `hdlc ok/bad`, `zwave ok/bad` and so on, one for each format: frames from the device with a valid or invalid checksum. A few bad frames after a restart can be normal. A steadily rising count is not. `framing ?` means the format is not recognized yet, usually because no app has talked to the device so far.
- `zwave nak/can/junk`, `znp junk`: the stick rejected frames, or sent bytes outside any frame. Rising `junk` usually means a wrong `baud`.
- `line_errors` (FTDI only): packets in which the chip reported an overrun, parity or framing error. Rising counts usually mean a wrong `baud`.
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

To start other apps, the bridge needs the Supervisor role *manager*. That is why Home Assistant shows this app with a lower security rating. The bridge uses that role only to read the state of the `restart_app` apps and to start them. For the Extra Thread Border Routers app, it also reads and changes that app's list of radios and restarts it.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `USB-Fernanschluss not answering … switched off, or the box is unreachable` in the log, or *No answer from USB-Fernanschluss* in the web UI | USB-Fernanschluss is off, or the IP address is wrong. Check that `http://<box>:49000/aura.xml` loads. |
| `device … not offered by the box`, or the device is missing from the web UI's list | The device is not plugged in, *Andere (z. B. Scanner)* is off, or `vidpid`/`serial` don't match. The log line lists the devices the box does offer. |
| *The login works for USB-Fernanschluss, but not for the FRITZ!Box web interface* | The user can connect devices, but the automatic recovery can't log in to the web interface. Check that the user may log in from the home network. |
| `ConnectDevice: HTTP 401` | Wrong username or password, or the user lacks *FRITZ!Box Einstellungen*. |
| `cannot listen on 172.30.32.1:…` | The address is wrong for your installation. Use `127.0.0.1` and an app on the host network, or check the address of the `hassio` network interface. |
| `restart_app …: HTTP 404 …; not watching it` | No app with that slug is installed. Check the name in the address of the app's page. |
| The client app connects but gets no answers | The wrong `baud` for a UART bridge, the wrong `driver`, or another app connected to the same port. |
