#!/usr/bin/env python3
"""AURA (FRITZ!Box USB-Fernanschluss) control plane: UPnP SOAP with HTTP Digest auth.

usage:
  aura_soap.py [--box IP] [--cred FILE] list
  aura_soap.py [--box IP] [--cred FILE] connect HANDLE
  aura_soap.py [--box IP] [--cred FILE] disconnect HANDLE

The credential file holds one line "user:password" and must not be readable by others.
It is never printed.
"""
import argparse
import os
import re
import stat
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fritz_tls  # noqa: E402


def escape(s):
    """XML text escape (HAOS's Python ships without the xml package)."""
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

SERVICE = "urn:schemas-any-com:service:aura:1"
CONTROL = "/upnp/control/aura"


def load_cred(path):
    if path == "-":  # read "user:password" from stdin, e.g. piped over ssh, never stored
        line = sys.stdin.readline().rstrip("\r\n")
        if ":" not in line:
            sys.exit("stdin: expected 'user:password'")
        user, pw = line.split(":", 1)
        return user, pw
    st = os.stat(path)
    if st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        sys.exit(f"{path}: permissions too open; chmod 600 it")
    line = open(path, encoding="utf-8").readline().rstrip("\r\n")
    if ":" not in line:
        sys.exit(f"{path}: expected 'user:password'")
    user, pw = line.split(":", 1)
    return user, pw


class Aura:
    def __init__(self, box, cred=None, timeout=10, tls=False, tls_sha256="", tls_insecure=False):
        self.box = box
        self.timeout = timeout
        scheme = "https" if tls else "http"
        port = 49443 if tls else 49000
        self.url = f"{scheme}://{box}:{port}{CONTROL}"
        handlers = []
        if cred:
            mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
            mgr.add_password(None, self.url, *cred)
            handlers.append(urllib.request.HTTPDigestAuthHandler(mgr))
        self.opener = fritz_tls.build_opener(
            tls=tls, tls_sha256=tls_sha256, tls_insecure=tls_insecure, extra_handlers=handlers
        )

    def call(self, action, **args):
        body = "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in args.items())
        env = (
            '<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
            f'<u:{action} xmlns:u="{SERVICE}">{body}</u:{action}></s:Body></s:Envelope>'
        )
        req = urllib.request.Request(
            self.url,
            data=env.encode(),
            headers={"Content-Type": 'text/xml; charset="utf-8"', "SOAPAction": f'"{SERVICE}#{action}"'},
        )
        try:
            with self.opener.open(req, timeout=self.timeout) as r:
                xml = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            xml = e.read().decode("utf-8", "replace")
            err = dict(re.findall(r"<(errorCode|errorDescription)>([^<]*)<", xml))
            raise RuntimeError(f"{action}: HTTP {e.code} {err or ''}") from None
        return dict(re.findall(r"<(New[A-Za-z]+)>([^<]*)<", xml))

    def devices(self):
        n = int(self.call("GetListInfo").get("NewNumber", 0))
        return [self.call("GetDeviceByIndex", NewIndex=i) for i in range(n)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--box", default="192.168.178.1", help="FRITZ!Box IPv4 address")
    ap.add_argument("--cred", default="-", help="file with one line user:password (mode 600), or - for stdin")
    ap.add_argument("--tls", action="store_true", help="use HTTPS on port 49443 instead of HTTP on port 49000")
    ap.add_argument("--tls-sha256", default="", help="pin the FRITZ!Box certificate SHA-256 fingerprint")
    ap.add_argument("--tls-insecure", action="store_true", help="skip TLS certificate verification (testing only)")
    ap.add_argument("cmd", choices=["list", "connect", "disconnect"])
    ap.add_argument("handle", nargs="?")
    a = ap.parse_args()

    tls_opts = dict(tls=a.tls, tls_sha256=a.tls_sha256, tls_insecure=a.tls_insecure)
    if a.cmd == "list":
        aura = Aura(a.box, **tls_opts)
        print("version:", aura.call("GetVersion"))
        for d in aura.devices():
            print(d)
        return
    if not a.handle:
        ap.error("handle required")
    aura = Aura(a.box, load_cred(a.cred), **tls_opts)
    action = "ConnectDevice" if a.cmd == "connect" else "DisconnectDevice"
    print(action, aura.call(action, NewDeviceHandle=a.handle))
    print(aura.call("GetDeviceByHandle", NewDeviceHandle=a.handle))


if __name__ == "__main__":
    main()
