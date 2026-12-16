#!/usr/bin/env python3
"""App entrypoint: run one bridge per configured device, all in this process, plus the web UI.

The FRITZ!Box logins stay in memory: they never show up in process arguments or the environment.
The bridges share one asyncio loop. Supervisor's SIGTERM stops all of them, and each one releases
its device cleanly (abort endpoints, DisconnectDevice) within the app's stop timeout.

Devices added or removed in the web UI are saved to the app's options through the Supervisor, and
started or stopped right away; the other devices keep running.

usage: run.py [OPTIONS_JSON] [--web HOST:PORT]
  Inside Home Assistant: no arguments (options from /data/options.json, web UI on the ingress port).
  For development: --web serves the UI on HOST:PORT without access control and saves to OPTIONS_JSON.
"""
import argparse
import asyncio
import json
import logging
import os
import re
import signal
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aura_bridge as B  # noqa: E402
import supervisor_api  # noqa: E402
import webui  # noqa: E402

OPTIONAL = ("serial", "driver", "baud", "depth", "lines", "framing", "restart_app")
SLUG = re.compile(r"^[a-z0-9_]{1,64}$")
NAME = re.compile(r"^[a-z0-9_-]{1,24}$")
VIDPID = re.compile(r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{4}$")
SUPERVISOR_IP = "172.30.32.2"      # the only peer allowed on the ingress port: the Supervisor's proxy
log = logging.getLogger("aura-bridge")


def device_argv(d):
    argv = ["--name", d["name"], "--box", d["box"], "--listen", d["listen"], "--vidpid", d["vidpid"]]
    for k in OPTIONAL:
        v = d.get(k)
        if v not in (None, ""):
            argv += [f"--{k.replace('_', '-')}", str(v)]
    return argv


def check_device(d, others):
    """Why this device entry can't be used next to the others, or None."""
    for k in ("name", "box", "username", "password", "vidpid", "listen"):
        if not d.get(k):
            return f"{k} is missing"
    if not NAME.match(d["name"]):
        return "name: use 1 to 24 lowercase letters, digits, - or _"
    if not VIDPID.match(d["vidpid"]):
        return "vidpid: expected the form 303a:1001"
    host, _, port = d["listen"].rpartition(":")
    if not host or not port.isdigit() or not 0 < int(port) < 65536:
        return "listen: expected an address and a port, for example 172.30.32.1:6639"
    if d.get("restart_app") and not SLUG.match(d["restart_app"]):
        return "restart_app must be an app slug such as core_openthread_border_router or core_zwave_js"
    for o in others:
        if o.get("name") == d["name"]:
            return f"there is already a device named {d['name']}"
        if o.get("listen") == d["listen"]:
            return f"{d['listen']} is already used by device {o.get('name')}"
    return None


class Manager:
    """The configured devices and their running bridges. Changes are saved through `save` first, then applied."""

    def __init__(self, options, save=None):
        self.options = dict(options, devices=list(options.get("devices") or []))
        self.save = save                # blocking callable(options); None: keep changes in memory only
        self.running = {}               # name -> (Bridge, task)
        self.errors = {}                # name -> why the device isn't running
        self.lock = asyncio.Lock()

    @property
    def devices(self):
        return list(self.options["devices"])

    def start(self, d):
        a = B.build_parser().parse_args(device_argv(d))
        bridge = B.Bridge(a, (d["username"], d["password"]))
        log.info("device %s: box %s, %s, listen %s, driver %s, baud %s, lines %s, framing %s, depth %s%s",
                 d["name"], a.box, a.vidpid, a.listen, a.driver, a.baud or "auto", a.lines, a.framing, a.depth,
                 f", restart app {a.restart_app}" if a.restart_app else "")
        self.running[d["name"]] = (bridge, asyncio.create_task(bridge.run()))

    async def stop(self, name):
        bridge, task = self.running.pop(name)
        bridge.stop.set()
        try:
            await asyncio.wait_for(task, 25)
        except asyncio.TimeoutError:
            task.cancel()
        except Exception as e:  # noqa: BLE001 - a failed bridge must not block the others
            bridge.log.error("bridge failed: %r", e)

    def start_all(self):
        seen = []
        for d in self.devices:
            err = check_device(d, seen)
            seen.append(d)
            if err:
                self.errors[d.get("name") or "?"] = err
                log.error("device %s not started: %s", d.get("name") or "?", err)
            else:
                self.start(d)
        if not self.devices:
            log.info("no devices configured yet: open the app's web UI to add one")

    async def stop_all(self):
        await asyncio.gather(*(self.stop(n) for n in list(self.running)))

    async def persist(self, new):
        if self.save is not None:
            await B.blocking(self.save, new)
        self.options = new

    async def add(self, d):
        async with self.lock:
            err = check_device(d, self.devices)
            if err:
                raise ValueError(err)
            await self.persist(dict(self.options, devices=self.devices + [d]))
            self.start(d)

    async def remove(self, name):
        async with self.lock:
            if name not in (d.get("name") for d in self.devices):
                raise ValueError(f"no device named {name}")
            await self.persist(dict(self.options, devices=[d for d in self.devices if d.get("name") != name]))
            self.errors.pop(name, None)
            if name in self.running:
                await self.stop(name)

    def login_for(self, box):
        """(username, password) of a configured device on this box, or None."""
        return next(((d["username"], d["password"]) for d in self.devices
                     if d.get("box") == box and d.get("username") and d.get("password")), None)

    def status(self):
        out = []
        for d in self.devices:
            s = {k: d.get(k) for k in ("name", "box", "vidpid", "serial", "listen", "restart_app")}
            bridge = self.running.get(d.get("name"), (None, None))[0]
            s.update(bridge.status() if bridge else {"error": self.errors.get(d.get("name"), "not running")})
            out.append(s)
        return out


def save_to_file(path):
    def save(options):
        tmp = path + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            json.dump(options, f, indent=1)
        os.replace(tmp, path)
    return save


async def amain(options, path, web_addr):
    supervised = bool(os.environ.get("SUPERVISOR_SOCKET") or os.environ.get("SUPERVISOR_TOKEN"))
    if supervised:
        mgr = Manager(options, save=supervisor_api.set_self_options)
    else:
        mgr = Manager(options, save=save_to_file(path) if web_addr else None)
    mgr.start_all()

    web = None
    try:
        if web_addr:
            host, port = web_addr.rsplit(":", 1)
            web = webui.WebUI(mgr, host, int(port), allowed=None, api=supervisor_api if supervised else None)
        elif supervised:
            info = await B.blocking(supervisor_api.self_info)
            web = webui.WebUI(mgr, info.get("ip_address") or "172.30.32.1", int(info["ingress_port"]),
                              allowed={SUPERVISOR_IP}, api=supervisor_api, own_slug=info.get("slug"))
        if web is not None:
            await web.start()
    except (supervisor_api.Error, OSError, KeyError, TypeError, ValueError) as e:
        log.error("web UI not available: %s: %s", e.__class__.__name__, e)
        web = None

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    if web is not None:
        web.close()
    await mgr.stop_all()
    log.info("all bridges stopped")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("options", nargs="?", default="/data/options.json")
    ap.add_argument("--web", default="", metavar="HOST:PORT")
    a = ap.parse_args()
    with open(a.options, encoding="utf-8") as f:
        options = json.load(f)
    logging.basicConfig(level=logging.DEBUG if options.get("verbose") else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log.info("aura-bridge starting (pid %d)", os.getpid())
    asyncio.run(amain(options, a.options, a.web))


if __name__ == "__main__":
    main()
