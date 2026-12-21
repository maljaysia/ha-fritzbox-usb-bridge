#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Extra Thread Border Routers: one OpenThread border router (otbr-agent) per Thread radio on the
network, next to the official OpenThread Border Router app and in the same Thread network.

The image is the official app's, so otbr-agent, ot-ctl, socat and the firewall tools are Home
Assistant's own builds. For each radio in the options this runs:
- socat, which turns the radio's TCP address (host:port, for example from the FRITZ!Box USB Bridge)
  into a serial device for otbr-agent and reconnects by itself;
- otbr-agent on its own Thread interface (wpan1, wpan2, ...), REST port (8082, 8083, ...), data
  folder and firewall chains, with TREL on the backbone interface. Over TREL the border routers on
  this host reach each other, so radios in different places form one Thread network;
- the settings the official app applies after the start (TREL, mDNS, transmit power 6).
Then it adds the border router to Home Assistant with the OpenThread Border Router integration's own
setup, which gives a border router without a network Home Assistant's preferred Thread network.
(Supervisor discovery can't be used: it keeps one message per app and service, so a second border
router would replace the first one's entry.)

otbr-agent keeps its firewall address lists in ipsets with fixed names. Those are shared by every
container on the host network, and the official app uses them. bin/ipset, first in otbr-agent's
PATH, gives each instance its own: otbr1-ingress-..., otbr2-ingress-...

The Backbone Border Router's service on the LAN (UDP 61631, for multicast between the LAN and
Thread) exists once per host: the first otbr-agent to start takes it. So this app first waits for
the official app's border router, and turns the Backbone Border Router off in each of its border
routers that couldn't take the port: with its service missing, it must not become the primary one.
"""
import asyncio
import errno
import http.client
import itertools
import json
import logging
import os
import re
import shutil
import signal
import socket
import sys
import threading
import time

log = logging.getLogger("extra-otbr")

HERE = os.path.dirname(os.path.abspath(__file__))
WRAPPERS = os.path.join(HERE, "bin")
OTBR_BIN = "/opt/otbr-stable/sbin"
OPTIONS = "/data/options.json"
STATE = "/data/radios.json"
THREAD_DATA = "/data/thread"
FIRST_PORT = 8082           # 8081 is the official app's REST port
OFFICIAL = "core_openthread_border_router"
BACKBONE_PORT = 61631       # the Backbone Border Router's UDP port on the LAN, one per host
NO_BACKBONE = "Start Backbone TMF agent: Failed"
# The radio URL needs a line speed. otbr-agent talks to socat's pseudo-terminal, where it changes
# nothing: the speed to the radio is set where it is plugged in (the bridge's baud).
BAUD = 460800
SETS = ("deny-src", "deny-src-swap", "allow-dst", "allow-dst-swap")
LOG_LEVELS = {"emergency": 0, "alert": 1, "critical": 2, "error": 3, "warning": 4, "notice": 5, "info": 6,
              "debug": 7}
NAME = re.compile(r"^[a-z0-9_-]{1,24}$")           # as the bridge's device names
ADDRESS = re.compile(r"^\[?[A-Za-z0-9.:-]+\]?:\d{1,5}$")


# ---------- planning (pure, tested) ----------

class Instance:
    """One radio's border router. n numbers its interface, firewall chains and ipsets."""

    def __init__(self, name, n, port, network_device):
        self.name, self.n, self.port, self.network_device = name, n, port, network_device

    ifname = property(lambda self: f"wpan{self.n}")
    pty = property(lambda self: f"/tmp/ttyOTBR{self.n}")
    chain_in = property(lambda self: f"OTBR{self.n}_FORWARD_INGRESS")
    chain_out = property(lambda self: f"OTBR{self.n}_FORWARD_EGRESS")
    data_dir = property(lambda self: os.path.join(THREAD_DATA, self.name))

    def ipset(self, kind):
        """This instance's name for the official set otbr-ingress-<kind> (what the wrapper makes of it)."""
        return f"otbr{self.n}-ingress-{kind}"

    def __repr__(self):
        return f"Instance({self.name!r}, n={self.n}, port={self.port}, {self.network_device})"


def check_radios(radios):
    """(usable radios, problems): entries with a bad or repeated name or address are left out."""
    ok, problems, names, addresses = [], [], set(), set()
    for r in radios:
        name, address = str(r.get("name") or ""), str(r.get("network_device") or "").strip()
        if not NAME.match(name):
            problems.append(f"radio {name!r}: the name may use a-z, 0-9, _ and -, at most 24 characters")
        elif name in names:
            problems.append(f"radio {name!r} is listed twice")
        elif not ADDRESS.match(address):
            problems.append(f"radio {name}: network_device must be host:port, for example 127.0.0.1:6640")
        elif address in addresses:
            problems.append(f"radio {name}: {address} is already used by another radio")
        else:
            names.add(name)
            addresses.add(address)
            ok.append(dict(r, network_device=address))
    return ok, problems


def plan(radios, state, port_free):
    """Instances for the radios, numbered and with REST ports kept per radio name across restarts.

    state: {name: {"n", "port", "entry_id"?}} from the last start. port_free(port): whether a new
    radio may take that port. Returns (instances by number, new state, removed): removed holds the
    state of radios no longer in the options."""
    state = state or {}
    names = {r["name"] for r in radios}
    used_n = {s["n"] for name, s in state.items() if name in names and isinstance(s.get("n"), int)}
    used_ports = {s["port"] for name, s in state.items() if name in names and isinstance(s.get("port"), int)}
    new_state, out = {}, []
    for r in radios:
        s = dict(state.get(r["name"]) or {})
        if not isinstance(s.get("n"), int):
            s["n"] = next(i for i in itertools.count(1) if i not in used_n)
            used_n.add(s["n"])
        if not isinstance(s.get("port"), int):
            s["port"] = next(p for p in range(FIRST_PORT, 65536) if p not in used_ports and port_free(p))
            used_ports.add(s["port"])
        new_state[r["name"]] = s
        out.append(Instance(r["name"], s["n"], s["port"], r["network_device"]))
    removed = {name: s for name, s in state.items() if name not in new_state}
    return sorted(out, key=lambda i: i.n), new_state, removed


def socat_command(inst):
    # Connects before it creates the serial device, and keeps reconnecting while the radio is away.
    return ["socat", "-d", f"tcp:{inst.network_device},connect-timeout=10,forever,interval=10",
            f"pty,raw,echo=0,link={inst.pty},ignoreeof"]


def agent_command(inst, backbone, rest_address, level):
    return [os.path.join(OTBR_BIN, "otbr-agent"), "-I", inst.ifname, "-B", backbone,
            "--data-path", inst.data_dir, "--rest-listen-address", rest_address,
            "--rest-listen-port", str(inst.port), f"-d{LOG_LEVELS.get(level, 5)}", "-v", "-s",
            f"spinel+hdlc+uart://{inst.pty}?uart-baudrate={BAUD}", f"trel://{backbone}"]


def agent_env(inst, base=None):
    env = dict(os.environ if base is None else base)
    env["OTBR_INSTANCE"] = str(inst.n)
    env["PATH"] = f"{WRAPPERS}:{OTBR_BIN}:{env.get('PATH') or '/usr/sbin:/usr/bin:/sbin:/bin'}"
    return env


def firewall_setup(inst, enabled):
    """ip6tables commands that set up this instance's chains, as the official app does for wpan0:
    with the firewall, unicast from outside reaches only the Thread network's own prefixes."""
    i, o, ifn = inst.chain_in, inst.chain_out, inst.ifname
    cmds = [["-N", i], ["-F", i], ["-N", o], ["-F", o]]
    if enabled:
        cmds += [["-A", i, "-m", "pkttype", "--pkt-type", "unicast", "-i", ifn, "-j", "DROP"],
                 ["-A", i, "-m", "set", "--match-set", inst.ipset("deny-src"), "src", "-j", "DROP"],
                 ["-A", i, "-m", "set", "--match-set", inst.ipset("allow-dst"), "dst", "-j", "ACCEPT"],
                 ["-A", i, "-m", "pkttype", "--pkt-type", "unicast", "-j", "DROP"]]
    return cmds + [["-A", i, "-j", "ACCEPT"], ["-A", o, "-j", "ACCEPT"]]


def firewall_jumps(inst):
    """The FORWARD rules that send this instance's traffic to its chains (inserted at the top)."""
    return [(1, ["-o", inst.ifname, "-j", inst.chain_in]), (2, ["-i", inst.ifname, "-j", inst.chain_out])]


def mdns_hostname(host, name):
    """The border router's mDNS host name: the host's own name and the radio's (the official app uses
    <host>-otbr)."""
    return re.sub(r"[^a-z0-9-]+", "-", f"{host}-otbr-{name}".lower()).strip("-")[:63].rstrip("-")


def port_free(host, port):
    with socket.socket() as s:
        try:
            s.bind((host, port))
        except OSError as e:
            return e.errno != errno.EADDRINUSE
        return True


def udp_port_bound(port, paths=("/proc/net/udp6", "/proc/net/udp")):
    """Whether a socket on this host is bound to UDP port. Reads the kernel's socket tables (the app
    shares the host's network) instead of binding the port, which could keep another program off it."""
    want = f":{port:04X}"
    for path in paths:
        try:
            with open(path, encoding="ascii") as f:
                next(f, None)                               # header
                if any(len(fields) > 1 and fields[1].endswith(want) for fields in map(str.split, f)):
                    return True
        except OSError:
            pass
    return False


def wait_for_official(info, uptime):
    """Whether to wait for the official app's border router before starting ours: it runs, or this is
    a boot and it will start."""
    return info.get("state") in ("started", "startup") or (info.get("boot") == "auto" and uptime < 600)


# ---------- Supervisor and Home Assistant API ----------

class ApiError(Exception):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("supervisor", timeout=timeout)
        self.unix_path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        try:
            s.connect(self.unix_path)
        except OSError:
            s.close()
            raise
        self.sock = s


class Api:
    """The Supervisor API, and Home Assistant's REST API through the Supervisor's proxy (/core/api,
    needs homeassistant_api: true). Over the app's Unix socket when the Supervisor offers one,
    otherwise over TCP with SUPERVISOR_TOKEN."""

    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.socket_path, self.token = env.get("SUPERVISOR_SOCKET"), env.get("SUPERVISOR_TOKEN")

    def request(self, method, path, body=None, timeout=30):
        if self.socket_path:
            conn, headers = _UnixConnection(self.socket_path, timeout), {}
        elif self.token:
            conn = http.client.HTTPConnection("supervisor", timeout=timeout)
            headers = {"Authorization": f"Bearer {self.token}"}
        else:
            raise ApiError("not running as a Home Assistant app (no SUPERVISOR_SOCKET or SUPERVISOR_TOKEN)", 0)
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        try:
            conn.request(method, path, body=data, headers=headers)
            r = conn.getresponse()
            status, text = r.status, r.read().decode(errors="replace")
        except (OSError, http.client.HTTPException) as e:
            raise ApiError(f"{method} {path}: {e.__class__.__name__}: {e}") from None
        finally:
            conn.close()
        try:
            parsed = json.loads(text) if text.strip() else None
        except ValueError:
            parsed = None
        if status >= 400:
            msg = parsed.get("message") if isinstance(parsed, dict) else None
            raise ApiError(f"{method} {path}: HTTP {status} {(msg or text).strip()[:200]}", status)
        return parsed

    def supervisor(self, method, path, body=None):
        d = self.request(method, path, body)
        if not isinstance(d, dict) or d.get("result") != "ok":
            raise ApiError(f"{method} {path}: {d.get('message') if isinstance(d, dict) else d}")
        return d.get("data") or {}

    def core(self, method, path, body=None):
        return self.request(method, "/core/api" + path, body)


def add_to_home_assistant(api, url):
    """Add the border router at url with the OpenThread Border Router integration's setup, as
    *Add integration* does. Returns ("added", entry_id) or ("exists", None), which Home Assistant
    reports when an entry already has this border router's border agent ID."""
    flow = api.core("POST", "/config/config_entries/flow", {"handler": "otbr", "show_advanced_options": False})
    if not isinstance(flow, dict) or flow.get("type") != "form" or not flow.get("flow_id"):
        raise ApiError(f"the OpenThread Border Router setup didn't start: {flow}")
    fid = flow["flow_id"]
    r = api.core("POST", f"/config/config_entries/flow/{fid}", {"url": url})
    if isinstance(r, dict) and r.get("type") == "create_entry":
        result = r.get("result")
        return "added", result.get("entry_id") if isinstance(result, dict) else None
    try:
        api.core("DELETE", f"/config/config_entries/flow/{fid}")
    except ApiError:
        pass
    errors = (r.get("errors") if isinstance(r, dict) else None) or {}
    if errors.get("base") == "already_configured":
        return "exists", None
    raise ApiError(f"Home Assistant didn't add {url}: {errors or r}")


def entry_exists(api, entry_id):
    entries = api.core("GET", "/config/config_entries/entry") or []
    return any(isinstance(e, dict) and e.get("entry_id") == entry_id and e.get("domain") == "otbr"
               for e in entries)


def remove_from_home_assistant(api, entry_id):
    api.core("DELETE", f"/config/config_entries/entry/{entry_id}")


# ---------- running ----------

def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def run_quiet(*cmd):
    """Run a short command; returns (returncode, output)."""
    import subprocess
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return -1, str(e)
    return p.returncode, (p.stdout + p.stderr).strip()


class Context:
    def __init__(self, api, backbone, rest_address, ha_host, host, level, firewall, state):
        self.api, self.backbone, self.rest_address = api, backbone, rest_address
        self.ha_host, self.host, self.level, self.firewall = ha_host, host, level, firewall
        self.state = state
        self.stop = asyncio.Event()
        self.lock = threading.Lock()     # the state is changed from worker threads

    def save_state(self):
        with self.lock:
            save_json(STATE, self.state)


class Radio:
    def __init__(self, inst, ctx):
        self.inst, self.ctx = inst, ctx
        self.log = logging.getLogger(f"extra-otbr.{inst.name}")
        self.agent = self.socat = None
        self.no_backbone = False        # this otbr-agent run couldn't take the Backbone port

    # firewall and ipsets
    def setup_firewall(self):
        for kind in SETS:
            run_quiet("/usr/sbin/ipset", "create", "-exist", self.inst.ipset(kind), "hash:net", "family", "inet6")
        for cmd in firewall_setup(self.inst, self.ctx.firewall):
            rc, out = run_quiet("ip6tables", *cmd)
            if rc and cmd[0] != "-N":            # -N fails if the chain is left over: it is flushed next
                self.log.warning("ip6tables %s: %s", " ".join(cmd), out)
        for pos, rule in firewall_jumps(self.inst):
            if run_quiet("ip6tables", "-C", "FORWARD", *rule)[0]:
                rc, out = run_quiet("ip6tables", "-I", "FORWARD", str(pos), *rule)
                if rc:
                    self.log.warning("ip6tables -I FORWARD %s: %s", " ".join(rule), out)

    def remove_firewall(self):
        for _, rule in firewall_jumps(self.inst):
            while run_quiet("ip6tables", "-D", "FORWARD", *rule)[0] == 0:
                pass
        for chain in (self.inst.chain_in, self.inst.chain_out):
            run_quiet("ip6tables", "-F", chain)
            run_quiet("ip6tables", "-X", chain)
        for kind in SETS:
            run_quiet("/usr/sbin/ipset", "destroy", self.inst.ipset(kind))

    # processes
    async def pump(self, stream, prefix):
        async for line in stream:
            text = line.decode(errors="replace").rstrip()
            if text:
                self.log.info("%s%s", prefix, text)
                if NO_BACKBONE in text:
                    self.no_backbone = True

    async def sleep(self, seconds):
        try:
            await asyncio.wait_for(self.ctx.stop.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    async def keep_socat(self):
        while not self.ctx.stop.is_set():
            self.socat = await asyncio.create_subprocess_exec(
                *socat_command(self.inst), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            pump = asyncio.create_task(self.pump(self.socat.stdout, "socat: "))
            rc = await self.socat.wait()
            await pump
            if not self.ctx.stop.is_set():
                self.log.warning("socat exited (%s); starting it again in 5 s", rc)
                await self.sleep(5)

    async def ot_ctl(self, *args):
        p = await asyncio.create_subprocess_exec(
            os.path.join(OTBR_BIN, "ot-ctl"), "-I", self.inst.ifname, *args,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out = (await asyncio.wait_for(p.communicate(), 30))[0].decode(errors="replace").replace("\r", "")
        lines = [ln for ln in out.split("\n") if ln.strip()]
        return p.returncode == 0 and bool(lines) and lines[-1].strip() == "Done", lines

    async def configure(self):
        """What the official app sets after otbr-agent starts, and the Backbone Border Router off if its
        service on the LAN is missing."""
        cmds = [["trel", "enable"], ["mdns", "localhostname", mdns_hostname(self.ctx.host, self.inst.name)],
                ["mdns", "enable"], ["txpower", "6"]]
        if self.no_backbone:
            self.log.info("UDP port %d is taken, by the OpenThread Border Router app's border router or another "
                          "one on this host: this one is no Backbone Border Router", BACKBONE_PORT)
            cmds.append(["bbr", "disable"])
        for cmd in cmds:
            ok, lines = await self.ot_ctl(*cmd)
            if not ok:
                self.log.warning("ot-ctl %s: %s", " ".join(cmd), " / ".join(lines)[-200:])

    async def wait_ready(self, timeout=90):
        """Until otbr-agent's control socket and REST API answer, or it exits."""
        sock, end = f"/run/openthread-{self.inst.ifname}.sock", time.monotonic() + timeout
        while time.monotonic() < end and self.agent.returncode is None and not self.ctx.stop.is_set():
            if os.path.exists(sock) and await asyncio.to_thread(self.rest_answers):
                return True
            await self.sleep(2)
        return False

    def rest_answers(self):
        conn = http.client.HTTPConnection(self.ctx.rest_address, self.inst.port, timeout=5)
        try:
            conn.request("GET", "/node/state")
            return conn.getresponse().status == 200
        except (OSError, http.client.HTTPException):
            return False
        finally:
            conn.close()

    def ensure_in_home_assistant(self):
        """Blocking: add this border router to Home Assistant unless its entry is still there."""
        with self.ctx.lock:
            entry_id = (self.ctx.state.get(self.inst.name) or {}).get("entry_id")
        api = self.ctx.api
        if entry_id and entry_exists(api, entry_id):
            return
        url = f"http://{self.ctx.ha_host}:{self.inst.port}"
        result, entry_id = add_to_home_assistant(api, url)
        if result == "added":
            with self.ctx.lock:
                self.ctx.state.setdefault(self.inst.name, {})["entry_id"] = entry_id
            self.ctx.save_state()
            self.log.info("added to Home Assistant as an OpenThread Border Router (%s). Without a Thread network "
                          "of its own it gets Home Assistant's preferred one", url)
        else:
            self.log.info("already in Home Assistant (%s)", url)

    async def run(self):
        i = self.inst
        os.makedirs(i.data_dir, exist_ok=True)
        await asyncio.to_thread(self.setup_firewall)
        self.log.info("radio %s, Thread interface %s, REST API %s:%d", i.network_device, i.ifname,
                      self.ctx.rest_address, i.port)
        socat_task = asyncio.create_task(self.keep_socat())
        stopper = asyncio.create_task(self.stop_on_signal())
        backoff, in_ha = 5, False
        try:
            while not self.ctx.stop.is_set():
                while not os.path.exists(i.pty) and not self.ctx.stop.is_set():
                    await self.sleep(1)                 # socat creates it once the radio answers
                if self.ctx.stop.is_set():
                    break
                started, self.no_backbone = time.monotonic(), False
                self.agent = await asyncio.create_subprocess_exec(
                    *agent_command(i, self.ctx.backbone, self.ctx.rest_address, self.ctx.level),
                    env=agent_env(i), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
                pump = asyncio.create_task(self.pump(self.agent.stdout, ""))
                if await self.wait_ready():
                    await self.configure()
                    if not in_ha:
                        try:
                            await asyncio.to_thread(self.ensure_in_home_assistant)
                            in_ha = True
                        except ApiError as e:
                            self.log.warning("could not add it to Home Assistant: %s. Add it under Settings → "
                                             "Devices & services → OpenThread Border Router with the URL "
                                             "http://%s:%d", e, self.ctx.ha_host, i.port)
                            in_ha = True        # don't retry on every agent restart
                rc = await self.agent.wait()
                await pump
                if self.ctx.stop.is_set():
                    break
                backoff = 5 if time.monotonic() - started > 120 else min(backoff * 2, 60)
                self.log.warning("otbr-agent exited (%s); starting it again in %d s", rc, backoff)
                await self.sleep(backoff)
        finally:
            await self.stop_processes()
            socat_task.cancel()
            stopper.cancel()
            await asyncio.to_thread(self.remove_firewall)

    async def stop_on_signal(self):
        await self.ctx.stop.wait()
        await self.stop_processes()

    async def stop_processes(self):
        """otbr-agent first: socat still carries what it sends the radio while it shuts down."""
        for p in (self.agent, self.socat):
            if p is not None and p.returncode is None:
                p.terminate()
                try:
                    await asyncio.wait_for(p.wait(), 10)
                except asyncio.TimeoutError:
                    p.kill()
                    await p.wait()


def primary_interface(api):
    for iface in api.supervisor("GET", "/network/info").get("interfaces") or []:
        if iface.get("primary"):
            return iface.get("interface")
    return None


async def official_first(api, ctx, timeout=120):
    """Let the official app's border router take the Backbone port first, for example when both apps
    start at boot: wait until the port is taken, at most timeout seconds."""
    try:
        info = await asyncio.to_thread(api.supervisor, "GET", f"/addons/{OFFICIAL}/info")
        with open("/proc/uptime", encoding="ascii") as f:
            uptime = float(f.read().split()[0])
    except (ApiError, OSError, ValueError):
        return                                  # not installed, or no way to tell
    if udp_port_bound(BACKBONE_PORT) or not wait_for_official(info, uptime):
        return
    log.info("waiting up to %d s for the OpenThread Border Router app's border router to start first", timeout)
    end = time.monotonic() + timeout
    while time.monotonic() < end and not ctx.stop.is_set():
        try:
            await asyncio.wait_for(ctx.stop.wait(), 2)
        except asyncio.TimeoutError:
            pass
        if udp_port_bound(BACKBONE_PORT):
            return
    if not ctx.stop.is_set():
        log.warning("the OpenThread Border Router app's border router didn't start within %d s; starting anyway",
                    timeout)


async def amain():
    opts = load_json(OPTIONS, {})
    radios, problems = check_radios(opts.get("radios") or [])
    for p in problems:
        log.error("%s: left out", p)
    api = Api()
    info = api.supervisor("GET", "/addons/self/info")
    rest_address = info.get("ip_address") or "172.30.32.1"
    ha_host = info.get("hostname") or rest_address
    backbone = (opts.get("backbone_interface") or "").strip() or primary_interface(api)
    if not backbone:
        log.error("no primary network interface found: set backbone_interface in the Configuration tab")
        return 1
    state = load_json(STATE, {})
    instances, new_state, removed = plan(radios, state, lambda p: port_free(rest_address, p))
    for name, s in removed.items():
        log.info("radio %s was removed", name)
        if s.get("entry_id"):
            try:
                remove_from_home_assistant(api, s["entry_id"])
                log.info("removed its OpenThread Border Router entry from Home Assistant")
            except ApiError as e:
                log.warning("could not remove its entry from Home Assistant: %s", e)
        shutil.rmtree(os.path.join(THREAD_DATA, name), ignore_errors=True)
    save_json(STATE, new_state)

    ctx = Context(api, backbone, rest_address, ha_host, socket.gethostname(), opts.get("otbr_log_level") or "notice",
                  opts.get("firewall", True), new_state)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, ctx.stop.set)
    try:
        with open("/proc/sys/net/ipv6/conf/all/forwarding", encoding="ascii") as f:
            if f.read().strip() != "1":
                log.warning("IPv6 forwarding is off on this host; border routers need it")
    except OSError:
        pass
    if not instances:
        log.info("no radios configured yet: add one in the Configuration tab, or choose this app for a Thread "
                 "radio in the FRITZ!Box USB Bridge's web UI")
        await ctx.stop.wait()
        return 0
    log.info("backbone %s, %d radio(s): %s", backbone, len(instances), ", ".join(i.name for i in instances))
    await official_first(api, ctx)
    if ctx.stop.is_set():
        return 0
    await asyncio.gather(*(Radio(i, ctx).run() for i in instances))
    log.info("stopped")
    return 0


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        stream=sys.stdout)
    sys.exit(asyncio.run(amain()))


if __name__ == "__main__":
    main()
