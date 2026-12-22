# Changelog

## Unreleased

- The bridge also runs without Home Assistant's Supervisor, for example in Docker next to Home Assistant Container or on a NAS, with the same web UI. There, the web UI asks for a password (`WEB_PASSWORD`). It offers services instead of apps (OpenThread Border Router, Z-Wave JS UI, Zigbee2MQTT) and shows how to connect each one. See [docs/docker.md](https://github.com/novag/ha-fritzbox-usb-bridge/blob/main/docs/docker.md).
- Setup hints in the web UI are easier to follow: addresses and commands stand on lines of their own with a *Copy* button, and options are named as the app's Configuration tab shows them.
- When two devices are set up for the same app, their cards say so: the OpenThread Border Router, Z-Wave JS and Zigbee2MQTT apps each use one device at a time.
- More than one Thread radio: the new **Extra Thread Border Routers** app in this repository runs one more border router for each extra radio, in the same Thread network. Choose it in the web UI, and the bridge adds the radio to that app's configuration and restarts the app; removing the device takes the radio out again. Once a device is set up for the OpenThread Border Router app, the web UI suggests the new app for the next Thread radio.
- The web UI recognizes Nordic radios (USB vendor ID `1915`, for example nRF52840 dongles) as Thread radios.
- Fixed: in the first minute after Home Assistant started, the web UI offered no apps to choose from.
- Fixed: on a FRITZ!OS without the web API for USB-Fernanschluss (seen on 7.30), the automatic recovery reported that it had switched USB-Fernanschluss off and on, although nothing happened. The web UI now says when you add a device that there is no automatic recovery, and the bridge asks you to switch USB-Fernanschluss off and on by hand when that is needed.

## 1.0.0

First release.

- Serves USB serial devices plugged into a FRITZ!Box as TCP streams, through USB-Fernanschluss: CDC-ACM devices such as the ESP32 USB-Serial/JTAG, and sticks with a Silicon Labs CP210x. Drivers for FTDI and WCH CH340/CH341 chips are included too, but not tested yet with real hardware.
- DTR/RTS are switched on at session start, as Linux does when a program opens the port, so that nRF52840 dongles answer. On an ESP32's USB-Serial/JTAG they are left alone, because the chip resets when they change.
- A web UI (*Open Web UI*, optionally in the sidebar) that lists the USB devices a FRITZ!Box offers. Pick a device and the app that will use it, and the bridge fills in the rest. For the OpenThread Border Router, Z-Wave JS and Zigbee2MQTT apps, that includes the listen address, the line speed and `restart_app`. Devices are added and removed without restarting the app, and each one shows its state and what to enter in its app.
- Several devices, on one or several FRITZ!Boxes, in one app.
- Automatic recovery from unclean disconnects. It keeps the FRITZ!Box's printer and storage settings.
- `restart_app`: after a FRITZ!Box restart, the bridge starts the app that uses the device again, if that app crashed while the device was away. This needs the Supervisor role `manager`.
- A passive frame check for Thread (Spinel/HDLC), the Z-Wave Serial API and Zigbee (EZSP, Z-Stack, deCONZ), counted in the log. The format is recognized from the device's first frames.
- Zigbee sticks for ZHA and Zigbee2MQTT, not tested yet.
- Probe tools in the image: `spinel_probe.py` and `zwave_probe.py`.
