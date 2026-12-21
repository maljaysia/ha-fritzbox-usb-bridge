#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Minimal Home Assistant Supervisor API client: read another app's state and options, change its
options, start or restart it.

Inside a Home Assistant app the Supervisor API is reached over the app's own Unix socket, given in
SUPERVISOR_SOCKET; the socket identifies the app, so no token is sent. Supervisor versions without
that socket get the older TCP API at http://supervisor with the SUPERVISOR_TOKEN instead (Supervisor
now warns about TCP use and will drop it). Reading an app's info needs `hassio_api: true`; changing,
starting or restarting another app also needs `hassio_role: manager` in the calling app's config.yaml.
"""
import http.client
import json
import os
import socket


class Error(Exception):
    """A failed call. status is the HTTP status for answers from the Supervisor, 0 when there is no
    Supervisor to ask, None for network errors."""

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


def _connection(timeout):
    path, token = os.environ.get("SUPERVISOR_SOCKET"), os.environ.get("SUPERVISOR_TOKEN")
    if path:
        return _UnixConnection(path, timeout), {}
    if token:
        return http.client.HTTPConnection("supervisor", timeout=timeout), {"Authorization": f"Bearer {token}"}
    raise Error("no SUPERVISOR_SOCKET or SUPERVISOR_TOKEN: not running as a Home Assistant app", 0)


def _call(method, path, timeout, body=None):
    conn, headers = _connection(timeout)
    data = None
    if method == "POST":
        data = json.dumps(body).encode() if body is not None else b""
        headers = dict(headers, **{"Content-Type": "application/json"})
    try:
        conn.request(method, path, body=data, headers=headers)
        r = conn.getresponse()
        status, text = r.status, r.read().decode(errors="replace")
    except (OSError, http.client.HTTPException) as e:
        raise Error(f"{e.__class__.__name__}: {e}") from None
    finally:
        conn.close()
    try:
        d = json.loads(text or "{}")
    except ValueError:
        d = None
    if not isinstance(d, dict):
        d = {}
    if status != 200:
        raise Error(f"HTTP {status}: {(d.get('message') or text).strip()[:200]}", status)
    if d.get("result") != "ok":
        raise Error(d.get("message") or "Supervisor reported an error", status)
    return d.get("data") or {}


def app_state(slug, timeout=10):
    """startup, started, stopping, stopped, error (crashed) or unknown."""
    return _call("GET", f"/addons/{slug}/info", timeout).get("state", "unknown")


def start_app(slug, timeout=180):
    """Returns once the app has started (the Supervisor waits for its startup)."""
    _call("POST", f"/addons/{slug}/start", timeout)


def restart_app(slug, timeout=180):
    """Returns once the app has started again."""
    _call("POST", f"/addons/{slug}/restart", timeout)


def app_info(slug, timeout=10):
    """Another app's info: state, and options (its saved ones over the defaults)."""
    return _call("GET", f"/addons/{slug}/info", timeout)


def set_app_options(slug, options, timeout=20):
    """Save another app's options, all of them; the app uses them from its next start. The Supervisor
    checks them against that app's schema."""
    _call("POST", f"/addons/{slug}/options", timeout, {"options": options})


def installed_apps(timeout=10):
    """[{slug, name, state}] of the installed apps (needs the manager role)."""
    return [{k: a.get(k) for k in ("slug", "name", "state")}
            for a in _call("GET", "/addons", timeout).get("addons", [])]


def self_info(timeout=10):
    """This app's info, e.g. ingress_port."""
    return _call("GET", "/addons/self/info", timeout)


def set_self_options(options, timeout=20):
    """Save this app's options. The Supervisor checks them against the schema in config.yaml."""
    _call("POST", "/addons/self/options", timeout, {"options": options})
