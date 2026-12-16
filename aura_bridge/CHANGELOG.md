# Changelog

## 1.0.0

First release.

- Serves USB serial devices plugged into a FRITZ!Box as TCP streams, through USB-Fernanschluss: CDC-ACM devices such as the ESP32 USB-Serial/JTAG, and sticks with a Silicon Labs CP210x.
- Several devices, on one or several FRITZ!Boxes, in one app.
- Automatic recovery from unclean disconnects. It keeps the FRITZ!Box's printer and storage settings.
- `restart_app`: after a FRITZ!Box restart, the bridge starts the app that uses the device again, if that app crashed while the device was away. This needs the Supervisor role `manager`.
- A passive frame check for Thread (Spinel/HDLC) and the Z-Wave Serial API, counted in the log.
- Probe tools in the image: `spinel_probe.py` and `zwave_probe.py`.
