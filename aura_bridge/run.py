#!/usr/bin/env python3
"""App entrypoint: read the options and run one bridge per configured device, all in this process.

The FRITZ!Box logins stay in memory: they never show up in process arguments or the environment.
The bridges share one asyncio loop. Supervisor's SIGTERM stops all of them, and each one releases
its device cleanly (abort endpoints, DisconnectDevice) within the app's stop timeout.
"""
import asyncio
import json
import logging
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aura_bridge as B  # noqa: E402

OPTIONAL = ("serial", "driver", "baud", "depth", "lines", "framing", "restart_app")
SLUG = re.compile(r"^[a-z0-9_]{1,64}$")


def device_argv(d):
    argv = ["--name", d["name"], "--box", d["box"], "--listen", d["listen"], "--vidpid", d["vidpid"]]
    for k in OPTIONAL:
        v = d.get(k)
        if v not in (None, ""):
            argv += [f"--{k.replace('_', '-')}", str(v)]
    return argv


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "/data/options.json"
    with open(path, encoding="utf-8") as f:
        o = json.load(f)
    devices = o.get("devices") or []
    if not devices:
        sys.exit("No devices configured: add at least one entry under 'devices'.")
    names = [d.get("name") for d in devices]
    listens = [d.get("listen") for d in devices]
    if len(set(names)) != len(names) or len(set(listens)) != len(listens):
        sys.exit("Each device needs its own name and listen address.")
    for d in devices:
        if not d.get("username") or not d.get("password"):
            sys.exit(f"Device '{d['name']}': set username and password, a FRITZ!Box user with the "
                     "'FRITZ!Box Einstellungen' right (needed for ConnectDevice and the off/on recovery).")
        if d.get("restart_app") and not SLUG.match(d["restart_app"]):
            sys.exit(f"Device '{d['name']}': restart_app must be an app slug such as "
                     "core_openthread_border_router or core_zwave_js.")

    logging.basicConfig(level=logging.DEBUG if o.get("verbose") else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = B.build_parser()
    bridges = []
    for d in devices:
        a = parser.parse_args(device_argv(d))
        bridges.append(B.Bridge(a, (d["username"], d["password"])))
        B.log.info("device %s: box %s, %s, listen %s, %s", d["name"], a.box, a.vidpid, a.listen,
                   f"driver {a.driver}, {a.baud} baud, lines {a.lines}, framing {a.framing}, depth {a.depth}"
                   + (f", restart app {a.restart_app}" if a.restart_app else ""))
    B.log.info("aura-bridge starting %d bridge(s) (pid %d)", len(bridges), os.getpid())
    asyncio.run(B.run_bridges(bridges))


if __name__ == "__main__":
    main()
