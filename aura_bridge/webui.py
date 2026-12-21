#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Web UI: see the devices, add one from the list a FRITZ!Box offers, remove one.

A small HTTP/1.1 server on asyncio streams, so the app needs no extra packages. Inside Home Assistant it
listens on the app's ingress port and accepts only the Supervisor's ingress proxy, which has already
checked that the user is a Home Assistant administrator. Standalone (no Supervisor, e.g. in Docker), it
offers the services themselves instead of apps, and asks for a password (HTTP Basic) if one is set.
JSON API, all relative to the page:

  GET  api/state            configured devices with live status, known boxes, installed apps
  POST api/scan             {box}: the USB devices this box offers
  POST api/preview          {box, vidpid, serial, product, app, ...}: the device entry that adding would save
  POST api/add              the same, plus username/password for a box without a configured device
  POST api/remove           {name}

POST bodies must be application/json: a cross-site form can't send that without a CORS preflight.
"""
import asyncio
import base64
import errno
import hmac
import json
import logging
import os
import re
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aura_bridge as B  # noqa: E402
import fritz_web  # noqa: E402
from aura_soap import Aura  # noqa: E402

log = logging.getLogger("aura-bridge.web")
HTML = os.path.join(os.path.dirname(os.path.abspath(__file__)), "webui.html")
BOX = re.compile(r"^[A-Za-z0-9.-]{1,253}$")
FIRST_PORT = 6638
# Saved entries keep the order of the schema in config.yaml, as the Configuration tab shows them.
FIELDS = ("name", "box", "vidpid", "listen", "restart_app", "serial", "username", "password",
          "driver", "baud", "lines", "framing", "depth")
REASONS = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
           405: "Method Not Allowed", 413: "Payload Too Large", 415: "Unsupported Media Type",
           500: "Internal Server Error"}
REALM = 'Basic realm="FRITZ!Box USB Bridge", charset="UTF-8"'

# Apps the bridge knows how to set up; any other app, ZHA and software outside Home Assistant get GENERIC.
# OpenThread Border Router and Z-Wave JS are tested; Zigbee2MQTT follows its documentation.
# Hints: one paragraph per line; `code`, and a line that is only `code` becomes a block with a Copy button.
# Option names as the app's Configuration tab shows them.
ADAPTER = ("Set adapter to your stick's type: `ember` (Silicon Labs), `zstack` (Texas Instruments) or "
           "`deconz` (ConBee).")
Z2M = {"label": "Zigbee2MQTT", "name": "zigbee", "host": "172.30.32.1", "address": "tcp://{listen}",
       "hint": "Open the Zigbee2MQTT app, go to its Configuration tab, and under serial set port to:\n"
               "`tcp://{listen}`\n" + ADAPTER}
PRESETS = {
    "core_openthread_border_router": {
        "label": "OpenThread Border Router", "name": "thread", "host": "127.0.0.1", "baud": 460800,
        "address": "{listen}",
        "hint": "Open the OpenThread Border Router app, go to its Configuration tab, and enter this as "
                "Network Device:\n"
                "`{listen}`\n"
                "The app also requires a Device. Pick any one: Network Device takes precedence."},
    "core_zwave_js": {
        "label": "Z-Wave JS", "name": "zwave", "host": "172.30.32.1", "baud": 115200, "address": "tcp://{listen}",
        "hint": "Open the Z-Wave JS app, go to its Configuration tab, leave Device empty, and enter this "
                "as Socket:\n"
                "`tcp://{listen}`"},
    "45df7312_zigbee2mqtt": Z2M,
    "45df7312_zigbee2mqtt_edge": Z2M | {"label": "Zigbee2MQTT Edge"},
}
GENERIC = {"host": "172.30.32.1", "address": "socket://{listen}",
           "hint": "For ZHA: add the Zigbee Home Automation integration, choose to enter the serial port "
                   "manually, pick your stick's radio type, and enter this as the serial device path:\n"
                   "`socket://{listen}`\n"
                   "Other software takes `socket://{listen}` or `tcp://{listen}`, depending on the software."}
# Standalone (no Supervisor): the services themselves. Saved as "service", which only tells this page
# what to show; restarting a service (restart_app) needs the Supervisor.
SERVICES = {
    "openthread_border_router": {
        "label": "OpenThread Border Router", "name": "thread", "baud": 460800, "address": "{listen}",
        "hint": "otbr-agent needs a serial device. Run socat next to it, in the same container:\n"
                "`socat -d tcp:{listen},forever,interval=10 pty,raw,echo=0,link=/tmp/ttyOTBR`\n"
                "Then give otbr-agent this radio URL:\n"
                "`spinel+hdlc+uart:///tmp/ttyOTBR?uart-baudrate=460800`"},
    "zwave_js": {
        "label": "Z-Wave JS UI", "name": "zwave", "baud": 115200, "address": "tcp://{listen}",
        "hint": "In Z-Wave JS UI, under Settings → Z-Wave, set the serial port to:\n"
                "`tcp://{listen}`"},
    "zigbee2mqtt": {
        "label": "Zigbee2MQTT", "name": "zigbee", "address": "tcp://{listen}",
        "hint": "In Zigbee2MQTT's configuration.yaml, under serial, set port to:\n"
                "`tcp://{listen}`\n" + ADAPTER},
}

# Telling devices apart by the names the box reports, for the app the wizard suggests.
ZIGBEE = re.compile(r"zigbee|skyconnect|\bzbt-|conbee|slzb|zbdongle|smlight", re.I)
ZWAVE = re.compile(r"z-?wave|z-stick|\bzst\d|zooz", re.I)
VID_DRESDEN = "1cf1:"                            # dresden elektronik (ConBee)


def why(e):
    """A short, readable reason for a network error: "Connection refused", "timed out", "HTTP 404"."""
    while getattr(e, "reason", None) is not None and isinstance(e.reason, BaseException):
        e = e.reason  # urllib wraps the socket error
    if isinstance(getattr(e, "code", None), int):  # urllib.error.HTTPError
        return f"HTTP {e.code} {getattr(e, 'reason', '')}".strip()
    if isinstance(e, OSError) and e.strerror:
        return e.strerror
    if isinstance(e, (TimeoutError, socket.timeout)):
        return "timed out"
    text = str(getattr(e, "reason", None) or e).strip()
    return text[:160] or e.__class__.__name__


class HttpError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status


class BadRequest(Exception):
    """Not an HTTP request we can answer: close the connection."""


def check_login(box, user, password):
    """Why this login can't be used for the bridge, or None. Checks AURA SOAP (connect) and the web API
    (the automatic recovery); changes nothing."""
    try:
        Aura(box, (user, password), timeout=10).call("ConnectDevice", NewDeviceHandle="31337")
    except RuntimeError as e:
        if "HTTP 401" in str(e) or "HTTP 403" in str(e):
            return ("The FRITZ!Box refused the login. Check the username and the password, and that the user "
                    "has the right “FRITZ!Box Einstellungen”.")
    except OSError as e:
        return f"The FRITZ!Box did not answer ({why(e)})."
    web = fritz_web.FritzWeb(box, user, password)
    try:
        web.login()
        web.get_aura()
    except Exception as e:  # noqa: BLE001 - any failure means the recovery can't work
        return ("The login works for USB-Fernanschluss, but not for the FRITZ!Box web interface, which the "
                f"automatic recovery needs ({why(e)}).")
    finally:
        try:
            web.logout()
        except Exception:  # noqa: BLE001
            pass
    return None


def port_free(host, port):
    """False only if something already listens there; an address this host lacks doesn't make a port busy."""
    with socket.socket() as s:
        try:
            s.bind((host, port))
        except OSError as e:
            return e.errno != errno.EADDRINUSE
        return True


def slugify(text, fallback="device"):
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:24].strip("-")
    return s or fallback


def is_zigbee(text, vidpid=""):
    return bool(ZIGBEE.search(text or "")) or vidpid.startswith(VID_DRESDEN)


def guess_app(d, installed):
    """The app (or, standalone, the service) a device from the box's list is most likely for: an installed
    app's slug or a SERVICES key, "" for ZHA, or None for no guess. Products named after Zigbee or Z-Wave
    first, then the USB vendor."""
    text = f"{d.get('manufacturer') or ''} {d.get('name') or ''}"
    if is_zigbee(text, d["vidpid"]):
        order = ("45df7312_zigbee2mqtt", "45df7312_zigbee2mqtt_edge", "zigbee2mqtt", "")
    elif ZWAVE.search(text) or d["vidpid"].startswith("10c4:"):   # a plain CP210x: Z-Wave is likelier
        order = ("core_zwave_js", "zwave_js")
    elif d["vidpid"].startswith("303a:"):                          # Espressif: a Thread radio
        order = ("core_openthread_border_router", "openthread_border_router")
    else:
        return None
    return next((s for s in order if s == "" or s in installed), None)


def preset_for(d):
    return PRESETS.get(d.get("restart_app") or "") or SERVICES.get(d.get("service") or "") or GENERIC


def hint_for(d, key="hint"):
    """What to set in the app or service that uses device d (key "hint"), or the address as it takes it
    ("address")."""
    return preset_for(d)[key].format(listen=d.get("listen", ""))


def local_name(host):
    """Whether a Host header names this computer's loopback address: localhost, 127.x.x.x or [::1]."""
    host = host.strip().lower()
    if host.startswith("["):
        host = host[1:].partition("]")[0]
    else:
        host = host.rpartition(":")[0] if host.count(":") == 1 else host
    return host == "localhost" or host == "::1" or re.fullmatch(r"127(\.\d{1,3}){3}", host) is not None


class WebUI:
    """api: the Supervisor API (inside Home Assistant), or None: standalone. password: if set, every
    request needs it (HTTP Basic, any user name). listen_host: standalone, the address new devices are
    served on unless the user enters one."""

    def __init__(self, mgr, host, port, allowed=None, api=None, own_slug=None, login_check=check_login,
                 port_check=port_free, password=None, listen_host="127.0.0.1"):
        self.mgr, self.host, self.port, self.allowed = mgr, host, port, allowed
        self.api, self.own_slug = api, own_slug
        self.standalone = api is None
        self.password, self.listen_host = password or None, listen_host
        self.login_check, self.port_check = login_check, port_check
        self.apps, self.apps_at = [], 0.0
        self.server = None

    async def start(self):
        self.server = await asyncio.start_server(self.handle, self.host, self.port)
        log.info("web UI on %s:%d", self.host, self.port)

    def close(self):
        if self.server is not None:
            self.server.close()

    # ---------- HTTP ----------
    async def handle(self, reader, writer):
        try:
            peer = writer.get_extra_info("peername")
            if self.allowed is not None and (not peer or peer[0] not in self.allowed):
                return
            try:
                method, path, headers, body = await self.read_request(reader)
                if not self.authorized(headers):
                    await asyncio.sleep(1)      # slows down guessing
                    raise HttpError(401, "This page needs the password set in WEB_PASSWORD.")
                if self.standalone and self.password is None and not local_name(headers.get("host", "")):
                    # Without a password the page is served on 127.0.0.1 only; a request naming another
                    # host there comes from a web page that rebound its own name to 127.0.0.1.
                    raise HttpError(403, f"Open this page as http://127.0.0.1:{self.port}/, or set WEB_PASSWORD.")
                ctype, data = await self.route(method, path, headers, body)
                status = 200
            except HttpError as e:
                status, ctype, data = e.status, "application/json", json.dumps({"error": str(e)}).encode()
            except Exception as e:  # noqa: BLE001 - report, keep serving
                log.exception("web UI request failed")
                status, ctype = 500, "application/json"
                data = json.dumps({"error": f"{e.__class__.__name__}: {e}"}).encode()
            head = (f"HTTP/1.1 {status} {REASONS.get(status, 'Error')}\r\nContent-Type: {ctype}\r\n"
                    f"Content-Length: {len(data)}\r\nCache-Control: no-store\r\n"
                    + (f"WWW-Authenticate: {REALM}\r\n" if status == 401 else "")
                    + "X-Content-Type-Options: nosniff\r\nConnection: close\r\n\r\n")
            writer.write(head.encode() + data)
            await writer.drain()
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, OSError, BadRequest):
            pass            # client gone, or not HTTP: just close
        finally:
            writer.close()

    def authorized(self, headers):
        """True without a password, or if the request carries it (HTTP Basic; the user name is ignored)."""
        if self.password is None:
            return True
        kind, _, value = headers.get("authorization", "").partition(" ")
        if kind.lower() != "basic":
            return False
        try:
            given = base64.b64decode(value.strip(), validate=True).decode("utf-8").partition(":")[2]
        except (ValueError, UnicodeDecodeError):
            return False
        return hmac.compare_digest(given.encode(), self.password.encode())

    @staticmethod
    async def read_request(reader):
        """(method, path, headers, body) of one request."""
        parts = (await asyncio.wait_for(reader.readline(), 10)).decode("latin-1").split()
        if len(parts) != 3:
            raise BadRequest()
        headers = {}
        while True:
            h = await asyncio.wait_for(reader.readline(), 10)
            if h in (b"\r\n", b"\n", b""):
                break
            k, _, v = h.decode("latin-1").partition(":")
            headers[k.strip().lower()] = v.strip()
        try:
            n = int(headers.get("content-length") or 0)
        except ValueError:
            raise BadRequest() from None
        if n > 65536 or n < 0:
            raise HttpError(413, "request too large")
        body = await asyncio.wait_for(reader.readexactly(n), 10) if n else b""
        return parts[0], parts[1].split("?", 1)[0], headers, body

    async def route(self, method, path, headers, body):
        if path in ("/", "/index.html"):
            if method != "GET":
                raise HttpError(405, "GET only")
            with open(HTML, "rb") as f:
                return "text/html; charset=utf-8", f.read()
        routes = {"/api/state": ("GET", self.api_state), "/api/scan": ("POST", self.api_scan),
                  "/api/preview": ("POST", self.api_preview), "/api/add": ("POST", self.api_add),
                  "/api/remove": ("POST", self.api_remove)}
        if path not in routes:
            raise HttpError(404, "not found")
        want, fn = routes[path]
        if method != want:
            raise HttpError(405, f"{want} only")
        args = []
        if want == "POST":
            if not headers.get("content-type", "").startswith("application/json"):
                raise HttpError(415, "expected application/json")
            try:
                args.append(json.loads(body or b"{}"))
            except ValueError:
                raise HttpError(400, "invalid JSON") from None
            if not isinstance(args[0], dict):
                raise HttpError(400, "expected a JSON object")
        return "application/json", json.dumps(await fn(*args)).encode()

    # ---------- API ----------
    async def installed_apps(self):
        if self.standalone:     # no apps: offer the services
            return [{"slug": s, "name": p["label"], "state": "started"} for s, p in SERVICES.items()]
        if time.monotonic() - self.apps_at > 60:
            try:
                apps = await B.blocking(self.api.installed_apps)
                self.apps = sorted((a for a in apps if a.get("slug") != self.own_slug),
                                   key=lambda a: (a["slug"] not in PRESETS, (a.get("name") or "").lower()))
                self.apps_at = time.monotonic()
            except Exception as e:  # noqa: BLE001 - the list is a convenience
                log.warning("cannot list installed apps: %s", e)
        return self.apps

    async def api_state(self):
        apps = await self.installed_apps()
        names = ({s: p["label"] for s, p in (PRESETS | SERVICES).items()}
                 | {a["slug"]: a["name"] for a in apps})
        devices = self.mgr.status()
        for d in devices:
            used_by = d.get("restart_app") or d.get("service") or ""
            d["app_name"] = names.get(used_by, used_by)
            d["hint"] = self.hint(d)
            d["address"] = hint_for(d, "address")
        boxes = []
        for d in self.mgr.devices:
            if d.get("box") and d["box"] not in boxes:
                boxes.append(d["box"])
        return {"devices": devices, "boxes": boxes, "apps": apps, "standalone": self.standalone,
                "presets": sorted(SERVICES if self.standalone else PRESETS)}

    @staticmethod
    def box_arg(body):
        box = (body.get("box") or "").strip()
        if not BOX.match(box):
            raise HttpError(400, "Enter the FRITZ!Box address, for example 192.168.178.1.")
        return box

    async def api_scan(self, body):
        box = self.box_arg(body)
        try:
            offered = await B.blocking(B.offered_devices, Aura(box, timeout=5))
        except (RuntimeError, OSError) as e:
            raise HttpError(400, f"No answer from USB-Fernanschluss on {box} ({why(e)}). Check the "
                                 "address, and that USB-Fernanschluss is switched on.") from None
        try:
            ours = await B.blocking(B.local_ip_towards, box)
        except OSError:
            ours = ""
        configured = {(d.get("box"), d.get("vidpid"), d.get("serial") or ""): d["name"] for d in self.mgr.devices}
        loose = {(d.get("box"), d.get("vidpid")): d["name"] for d in self.mgr.devices if not d.get("serial")}
        installed = {a["slug"] for a in await self.installed_apps()}
        out = []
        for d in offered:
            name = configured.get((box, d["vidpid"], d["serial"])) or loose.get((box, d["vidpid"]))
            out.append({k: d[k] for k in ("vidpid", "serial", "name", "manufacturer", "status", "client_ip")}
                       | {"configured": name, "ours": d["client_ip"] == ours, "guess": guess_app(d, installed)})
        return {"box": box, "devices": out, "has_login": self.mgr.login_for(box) is not None}

    def build(self, body):
        """The device entry for an add request, with defaults filled in (password included)."""
        box = self.box_arg(body)
        vidpid = (body.get("vidpid") or "").lower()
        if not re.match(r"^[0-9a-f]{4}:[0-9a-f]{4}$", vidpid):
            raise HttpError(400, "Choose a device.")
        app = body.get("app") or ""
        if self.standalone:
            if app and app not in SERVICES:
                raise HttpError(400, "Choose the service from the list.")
            preset = SERVICES.get(app) or GENERIC
        else:
            if app and (not re.match(r"^[a-z0-9_]{1,64}$", app) or app == self.own_slug):
                raise HttpError(400, "Choose the app from the list.")
            preset = PRESETS.get(app) or GENERIC
        taken = {d.get("name") for d in self.mgr.devices}
        name = (body.get("name") or "").strip()
        if not name:
            base = preset.get("name") or ("zigbee" if is_zigbee(body.get("product"), vidpid)
                                          else slugify(body.get("product")))
            name, i = base, 2
            while name in taken:
                name = f"{base[:21]}-{i}"
                i += 1
        listen = (body.get("listen") or "").strip()
        if not listen:
            # 172.30.32.1 exists only inside Home Assistant; standalone, the configured address.
            host = self.listen_host if self.standalone else preset["host"]
            used = {d.get("listen", "").rpartition(":")[2] for d in self.mgr.devices} | {str(self.port)}
            port = next((p for p in range(FIRST_PORT, FIRST_PORT + 200)
                         if str(p) not in used and self.port_check(host, p)), None)
            if port is None:
                raise HttpError(400, "No free port found; enter an address under Advanced settings.")
            listen = f"{host}:{port}"
        d = {"name": name, "box": box, "vidpid": vidpid, "listen": listen}
        if body.get("serial"):
            d["serial"] = str(body["serial"])
        if app:
            d["service" if self.standalone else "restart_app"] = app
        baud = body.get("baud") or preset.get("baud")
        if baud:
            try:
                d["baud"] = int(baud)
            except (TypeError, ValueError):
                raise HttpError(400, "baud must be a number, for example 115200") from None
        for k, allowed in (("driver", B.DRIVERS), ("lines", ("auto", "on", "off"))):
            if body.get(k) and body[k] != "auto":
                if body[k] not in allowed:
                    raise HttpError(400, f"{k}: one of {', '.join(allowed)}")
                d[k] = body[k]
        if body.get("depth"):
            try:
                d["depth"] = max(1, min(256, int(body["depth"])))
            except (TypeError, ValueError):
                raise HttpError(400, "depth must be a number from 1 to 256") from None
        return d

    def hint(self, d):
        """hint_for(d), plus a note when another device is set up for the same app: the apps the bridge
        knows use one device at a time. Standalone, a service can run once per device: no note."""
        text = hint_for(d)
        preset = PRESETS.get(d.get("restart_app") or "")
        if self.standalone or not preset:
            return text
        others = [f"{o['name']} ({hint_for(o, 'address')})" for o in self.mgr.devices
                  if o.get("restart_app") == d["restart_app"] and o.get("name") != d.get("name")]
        if not others:
            return text
        listed = " and ".join([", ".join(others[:-1]), others[-1]] if len(others) > 1 else others)
        return (f"{text}\n{preset['label']} uses one device at a time, and {listed} "
                f"{'is' if len(others) == 1 else 'are'} set up for it too. The app uses the one whose address "
                "you enter.")

    async def api_preview(self, body):
        d = self.build(body)
        return {"device": d, "hint": self.hint(d), "has_login": self.mgr.login_for(d["box"]) is not None}

    async def api_add(self, body):
        d = self.build(body)
        user, password = (body.get("username") or "").strip(), body.get("password") or ""
        if user or password:
            if not (user and password):
                raise HttpError(400, "Enter both the username and the password.")
            err = await B.blocking(self.login_check, d["box"], user, password)
            if err:
                raise HttpError(400, err)
        else:
            login = self.mgr.login_for(d["box"])
            if login is None:
                raise HttpError(400, "Enter the login of a FRITZ!Box user for this box.")
            user, password = login
        d.update(username=user, password=password)
        # Inside Home Assistant only the schema's fields; standalone, the service too.
        d = {k: d[k] for k in FIELDS + (("service",) if self.standalone else ()) if k in d}
        try:
            await self.mgr.add(d)
        except ValueError as e:
            raise HttpError(400, str(e)) from None
        except Exception as e:  # noqa: BLE001 - e.g. the Supervisor rejected the options
            raise HttpError(400, f"Could not save the configuration: {e}") from None
        log.info("device %s added from the web UI", d["name"])
        shown = {k: v for k, v in d.items() if k != "password"}
        return {"device": shown, "hint": self.hint(d)}

    async def api_remove(self, body):
        name = body.get("name") or ""
        try:
            await self.mgr.remove(name)
        except ValueError as e:
            raise HttpError(400, str(e)) from None
        except Exception as e:  # noqa: BLE001
            raise HttpError(400, f"Could not save the configuration: {e}") from None
        log.info("device %s removed from the web UI", name)
        return {"removed": name}
