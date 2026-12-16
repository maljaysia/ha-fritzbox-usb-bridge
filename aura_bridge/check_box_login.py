#!/usr/bin/env python3
"""Check a FRITZ!Box login for the AURA bridge, read-only: Digest auth on AURA SOAP and the web REST API.

usage: check_box_login.py BOX < "user:password"   (e.g. piped from the cred file, never as an argument)

1. ConnectDevice on a handle that does not exist: an authorised user gets a UPnP error for the handle,
   a wrong login or missing right gets HTTP 401/403 or a 6xx/8xx error. Nothing is connected.
2. Web login (login_sid.lua v2), GET /api/v0/generic/aura, logout: shows the USB-Fernanschluss settings
   that the bridge's automatic recovery toggles. Nothing is changed.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fritz_web  # noqa: E402
from aura_soap import Aura  # noqa: E402


def main():
    if len(sys.argv) != 2:
        sys.exit("usage: check_box_login.py BOX < credfile")
    box = sys.argv[1]
    line = sys.stdin.readline().rstrip("\r\n")
    if ":" not in line:
        sys.exit("stdin: expected 'user:password'")
    user, pw = line.split(":", 1)
    ok = True
    try:
        r = Aura(box, (user, pw), timeout=10).call("ConnectDevice", NewDeviceHandle="31337")
        print(f"AURA SOAP: ConnectDevice on a bogus handle unexpectedly succeeded: {r}")
        ok = False
    except RuntimeError as e:
        msg = str(e)
        if "HTTP 401" in msg or "HTTP 403" in msg:
            print(f"AURA SOAP: login refused ({msg})")
            ok = False
        else:
            print(f"AURA SOAP: authenticated; bogus handle rejected as expected ({msg})")
    web = fritz_web.FritzWeb(box, user, pw)
    try:
        web.login()
        a = web.get_aura()
        print("web API: login ok; USB-Fernanschluss settings:",
              {k: a.get(k) for k in ("enabled", "aura4other", "aura4printer", "aura4storage", "status")})
    except Exception as e:  # noqa: BLE001 - report any failure of the check
        print(f"web API: FAILED ({e.__class__.__name__}: {e})")
        ok = False
    finally:
        try:
            web.logout()
        except Exception:  # noqa: BLE001
            pass
    print("OK" if ok else "PROBLEM")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
