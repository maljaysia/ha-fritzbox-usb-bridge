# Running the bridge in Docker

Use this if Home Assistant runs as a container (*Home Assistant Container*), on a NAS such as a Synology, or if the device is for a service outside Home Assistant. On Home Assistant OS, install the app instead, as the [README](../README.md#installation) describes.

In Docker the bridge works like the app. It has the same web UI for adding devices, and it serves each device as a TCP stream. The differences:

- **The web UI asks for a password**, the one you set in `WEB_PASSWORD`. Home Assistant's login doesn't protect it here.
- **The bridge can't start the services again.** Inside Home Assistant, `restart_app` starts an app that crashed while its device was away, for example during a FRITZ!Box restart. In Docker, give the services' containers `restart: unless-stopped` instead; Docker keeps restarting them.
- **You choose a service, not an app.** The web UI knows the OpenThread Border Router, Z-Wave JS UI and Zigbee2MQTT, and shows how to connect each one. Any other service, and ZHA, gets the generic setup.

## Start it

Create a folder with this `compose.yaml`:

```yaml
services:
  fritzbox-usb-bridge:
    build: https://github.com/novag/ha-fritzbox-usb-bridge.git#main:aura_bridge
    container_name: fritzbox-usb-bridge
    restart: unless-stopped
    network_mode: host
    stop_grace_period: 30s
    volumes:
      - ./data:/data
    environment:
      WEB: 0.0.0.0:8099
      WEB_PASSWORD: choose-a-long-password
```

Then run `docker compose up -d`. There is no prebuilt image: Docker builds one from this repository, which takes about a minute. To update later, run `docker compose build --pull` and `docker compose up -d` again.

Open `http://<docker-host>:8099`. Your browser asks for a login: the user name can be anything, the password is `WEB_PASSWORD`. Then add a device as in the app: pick the FRITZ!Box, the device, and the service that uses it.

**On a Synology:** in *Container Manager*, create a project and paste the `compose.yaml` above.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `WEB` | none | Where the web UI listens, as `address:port`. Without it, the bridge runs the devices in `/data/options.json` and has no web UI. |
| `WEB_PASSWORD` | none | The web UI's password. Required unless `WEB` is on `127.0.0.1`. |
| `LISTEN_HOST` | `127.0.0.1` | The address new devices are served on. See below. Under *Advanced settings*, each device can have its own address. |

The bridge keeps its devices in `/data/options.json`. It creates the file on its first start. The file holds the FRITZ!Box logins in plain text, and only root can read it.

## Why host networking

With `network_mode: host`, the bridge reaches the FRITZ!Box from the Docker host's own address. That matters for recovery: when a connection drops, the FRITZ!Box keeps the device bound to the address that held it. The bridge recognizes its own address and frees the device right away. Behind Docker's default network, the box sees the host's address, while the bridge knows only the container's. It then treats its own old session as another computer's, and takes the device over only after 60 seconds.

Host networking also lets services on the same machine reach the devices on `127.0.0.1`.

## Where the devices are served

The device streams have no password. Anyone who can reach the port can use the device. So serve them only where the service that needs them can reach them:

- **Service on the same machine, natively or with `network_mode: host`:** keep the default `127.0.0.1`.
- **Service in a container on a Docker network:** set `LISTEN_HOST` to the Docker host's address on that network, for example `172.17.0.1` for Docker's default network. The container then connects to `172.17.0.1:6638`.
- **Service on another computer:** set `LISTEN_HOST` to the Docker host's LAN address. Do this only in a network you trust.

The web UI's password travels unencrypted, like everything over plain HTTP. If the web UI must be reachable beyond your home network, put a reverse proxy with HTTPS in front of it, and set `WEB` to `127.0.0.1:8099`.

## Connecting the services

The web UI shows these steps with the right address for each device. Below, replace `127.0.0.1:6638` with yours.

**Z-Wave JS UI:** under *Settings → Z-Wave*, set the serial port to `tcp://127.0.0.1:6638`.

**Zigbee2MQTT** (untested with a real stick): in `configuration.yaml`, under `serial`, set `port` to `tcp://127.0.0.1:6638`. Set `adapter` to your stick's type: `ember`, `zstack` or `deconz`.

**ZHA** (untested with a real stick): choose to enter the serial port manually, and use `socket://127.0.0.1:6638` as the path.

**OpenThread Border Router:** `otbr-agent` needs a serial device, not a TCP address. Run socat next to it, in the same container, to create one:

```sh
socat -d tcp:127.0.0.1:6638,forever,interval=10 pty,raw,echo=0,link=/tmp/ttyOTBR
```

Then give `otbr-agent` this radio URL:

```
spinel+hdlc+uart:///tmp/ttyOTBR?uart-baudrate=460800
```

The OpenThread Border Router app in Home Assistant does the same thing internally.

Each device serves one service at a time.

## Without Docker

The web UI also runs straight from a checkout, with Python 3.10 or newer and no other packages:

```sh
WEB=127.0.0.1:8099 python3 aura_bridge/run.py ./options.json
```

On `127.0.0.1` the web UI doesn't need a password. It then answers only requests addressed to `127.0.0.1` or `localhost`, so that other web pages can't reach it through their own domain names.
