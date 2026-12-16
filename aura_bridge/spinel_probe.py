#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Ask an OpenThread RCP behind a TCP serial stream (e.g. the bridge) for its Spinel versions.

usage: spinel_probe.py HOST:PORT

Do not run it while the OpenThread Border Router is connected: the bridge serves one client, and
this one would replace it. Exit status: 0 ok, 1 no or bad answer.
"""
import os
import socket
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aura_proto as P  # noqa: E402

PROPS = [("protocol version", P.SPINEL_PROP_PROTOCOL_VERSION), ("firmware", P.SPINEL_PROP_NCP_VERSION),
         ("RCP API version", P.SPINEL_PROP_RCP_API_VERSION)]


def get(sock, dec, tid, prop, timeout=3.0):
    sock.sendall(P.hdlc_encode(P.spinel_get(tid, prop)))
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        sock.settimeout(max(0.05, end - time.monotonic()))
        try:
            data = sock.recv(4096)
        except socket.timeout:
            break
        if not data:
            raise ConnectionError("the bridge closed the connection")
        for body, ok in dec.feed(data):
            if not ok or len(body) < 3:
                continue
            if body[0] & 0x0F != tid or body[1] != P.SPINEL_CMD_PROP_VALUE_IS:
                continue
            got, i = P.spinel_unpack_uint(body, 2)
            if got == prop:
                return body[i:]
    raise TimeoutError(f"no answer for property {prop}")


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__.strip().splitlines()[2])
    host, port = sys.argv[1].rsplit(":", 1)
    sock = socket.create_connection((host, int(port)), timeout=5)
    dec = P.HdlcDecoder()
    try:
        for tid, (label, prop) in enumerate(PROPS, start=1):
            v = get(sock, dec, tid, prop)
            if prop == P.SPINEL_PROP_NCP_VERSION:
                text = v.split(b"\x00")[0].decode("utf-8", "replace")
            elif prop == P.SPINEL_PROP_PROTOCOL_VERSION:
                major, i = P.spinel_unpack_uint(v, 0)
                minor, _ = P.spinel_unpack_uint(v, i)
                text = f"{major}.{minor}"
            else:
                text = str(P.spinel_unpack_uint(v, 0)[0])
            print(f"{label}: {text}")
    except (OSError, TimeoutError, IndexError) as e:
        print(f"FAILED: {e}")
        return 1
    finally:
        sock.close()
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
