# Extra Thread Border Routers

The official OpenThread Border Router app runs one border router with one radio. This app runs one more border router for each additional Thread radio. All of them, the official app's included, form one Thread network.

That helps when one radio can't reach the whole home, or when the radios are in different places. The border routers on the Home Assistant host reach each other over the LAN (TREL, Thread over the infrastructure link), so radios far apart from each other still form one network. A Thread device joins through whichever radio it reaches.

## What you need

- The official **OpenThread Border Router** app, set up and running. Its network is Home Assistant's preferred Thread network (*Settings → Devices & services → Thread*), and this app's border routers join it. This app is made to run next to the official app; only that combination is tested.
- For each border router, a Thread radio with OpenThread RCP firmware that is reachable over TCP. An example is a radio plugged into a FRITZ!Box and served by the **FRITZ!Box USB Bridge** app from this repository. Any other server that passes the radio's serial bytes through unchanged should work too, as with the official app's *Network Device*.

## Adding a radio

**With the FRITZ!Box USB Bridge:** in the bridge's web UI, add the radio and choose *Extra Thread Border Routers* as the app. The bridge adds the radio to this app's configuration and restarts this app. There is nothing else to enter.

**By hand:** on the *Configuration* tab, add an entry under *Radios*, then restart the app:

```yaml
radios:
  - name: thread-2
    network_device: 127.0.0.1:6640
```

For each radio, the app then:

1. waits until the radio answers;
2. starts a border router with its own Thread interface (`wpan1`, `wpan2`, …) and its own REST API port (8082, 8083, …);
3. adds the border router to Home Assistant, under *Settings → Devices & services → OpenThread Border Router*. Home Assistant gives it the preferred Thread network;
4. joins that network, usually as a router within a minute or two.

The log shows each step:

```
INFO extra-otbr.thread-2: radio 127.0.0.1:6640, Thread interface wpan1, REST API 172.30.32.1:8082
INFO extra-otbr.thread-2: added to Home Assistant as an OpenThread Border Router (http://…:8082). …
INFO extra-otbr.thread-2: [N] Mle-----------: Role detached -> router
```

Home Assistant names every entry *OpenThread Border Router*, the official app's too. Rename them to tell them apart.

## Removing a radio

Remove the device in the bridge's web UI, or remove its entry under *Radios* and restart the app. At its next start, the app removes that border router's entry from Home Assistant and deletes its data.

## Configuration

| Option | Meaning |
|---|---|
| `radios` | One entry per radio. `name`: a short name, with lowercase letters, digits, `-` and `_`, at most 24 characters. `network_device`: the radio's address as host:port, for example `127.0.0.1:6640`. A radio keeps its Thread interface and REST port across restarts, by name. |
| `firewall` | On by default. As in the official app: from outside the Thread network, unicast traffic reaches only the Thread network's own addresses. |
| `otbr_log_level` | The log level of each border router. Default `notice`. |
| `backbone_interface` | The network interface the border routers use, for example `end0` or `eth0`. Leave it empty for the host's primary interface, which the official app uses too. |

There is no line speed to set. It is set where the radio is plugged in, for example with the bridge's `baud`.

## How it works

- The app's image is the official app's image, with this app's start script added. `otbr-agent`, `ot-ctl`, `socat` and the firewall tools are Home Assistant's builds, in the same version as the official app.
- For each radio, `socat` turns the radio's TCP address into a serial device and reconnects by itself while the radio is away. An `otbr-agent` uses that device, with its own Thread interface, REST API port, data folder, firewall chains and firewall address lists.
- After the start, the app applies the same settings as the official app: TREL, mDNS and transmit power.
- Each border router announces itself over mDNS as `<host>-otbr-<name>`. The official app's is `<host>-otbr`.
- If a border router stops, for example because its radio went away, the app starts it again: after 5 seconds, then after longer pauses, up to a minute.

## Limitations

- **The official app's border router is the Backbone Border Router.** A Backbone Border Router forwards multicast between the LAN and the Thread network, for example Matter group commands. Its service on the LAN, UDP port 61631, can exist only once per host. The official app's border router normally has it.
  - At its start, this app waits up to two minutes for the official app's border router, so that the official one gets the port first, for example after a reboot.
  - Each of this app's border routers then logs `Failed to bind UDP socket to [::]:61631` and `Start Backbone TMF agent: Failed`, and switches its Backbone Border Router role off. A border router without that service must not take over the role.
  - The same warning for ports 49153 and 49154 can be ignored: otbr-agent moves those sockets to other ports.
- **All border routers run on the Home Assistant host.** Radios elsewhere are reached over TCP, for example through the FRITZ!Box USB Bridge.
- **The radios must be in different places to help.** Two radios side by side add little range.

## Security

- The app needs the same privileges as the official app: the host network, `NET_ADMIN`, `NET_RAW`, `IPC_LOCK` and `/dev/net/tun`.
- It also has access to Home Assistant's API. It uses that access only to add its border routers with the OpenThread Border Router integration, and to remove their entries.
- The REST API ports listen on the internal app network (`172.30.32.1`), as the official app's port 8081 does.
