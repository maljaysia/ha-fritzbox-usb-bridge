#!/usr/bin/env python3
"""Ask a Z-Wave controller behind a TCP serial stream (e.g. the AURA bridge) for version, vendor and home ID.

usage: zwave_probe.py HOST:PORT [--expect-home HOMEID]

Do not run it while Z-Wave JS is connected: the bridge serves one client, and this one would replace it.
Exit status: 0 ok, 1 no or bad answer, 2 answer but a different home ID than --expect-home.
"""
import argparse
import os
import socket
import struct
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aura_proto as P  # noqa: E402

FUNC_SERIAL_API_GET_CAPABILITIES, FUNC_GET_VERSION, FUNC_MEMORY_GET_ID = 0x07, 0x15, 0x20
LIB_TYPES = {1: "static controller", 2: "controller", 3: "enhanced slave", 4: "slave", 5: "installer",
             6: "routing slave", 7: "bridge controller", 8: "device under test"}


def transact(sock, dec, cmd, timeout):
    """Send a request, ACK every frame from the controller, return (acked, payload of the response)."""
    sock.sendall(P.zwave_frame(cmd))
    end = time.monotonic() + timeout
    acked = False
    while time.monotonic() < end:
        sock.settimeout(max(0.05, end - time.monotonic()))
        try:
            data = sock.recv(4096)
        except socket.timeout:
            break
        if not data:
            raise ConnectionError("the bridge closed the connection")
        for kind, ok, raw in dec.feed(data):
            if kind == "ack":
                acked = True
            elif kind in ("nak", "can"):
                raise RuntimeError(f"controller answered {kind.upper()} to request 0x{cmd:02x}")
            elif kind == "frame":
                if not ok:
                    sock.sendall(bytes([P.ZW_NAK]))
                    print(f"  frame with a bad checksum: {raw.hex()}")
                    continue
                sock.sendall(bytes([P.ZW_ACK]))
                if raw[2] == P.ZW_RESPONSE and raw[3] == cmd:
                    return acked, raw[4:-1]
                print(f"  (unsolicited frame, type {raw[2]} function 0x{raw[3]:02x}, {len(raw)} bytes)")
            else:
                print(f"  stray byte(s) {raw.hex()}")
    raise TimeoutError(f"no response to request 0x{cmd:02x} (ACK {'seen' if acked else 'not seen'})")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("target", help="HOST:PORT of the serial stream")
    ap.add_argument("--expect-home", default="", help="home ID in hex, e.g. c0ffee42")
    ap.add_argument("--timeout", type=float, default=3)
    a = ap.parse_args()
    host, port = a.target.rsplit(":", 1)
    sock = socket.create_connection((host, int(port)), timeout=5)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    dec = P.ZwaveDecoder()
    try:
        sock.sendall(bytes([P.ZW_NAK]))         # like Z-Wave JS: put the Serial API in a defined state
        time.sleep(0.3)
        sock.settimeout(0.2)
        try:
            sock.recv(4096)                     # discard whatever was pending
        except socket.timeout:
            pass

        t0 = time.monotonic()
        acked, p = transact(sock, dec, FUNC_GET_VERSION, a.timeout)
        ms = (time.monotonic() - t0) * 1000
        text = p[:12].split(b"\x00")[0].decode("ascii", "replace")
        lib = p[12] if len(p) > 12 else None
        print(f"version: {text}, library {lib} ({LIB_TYPES.get(lib, '?')}); ACK {'yes' if acked else 'NO'}; "
              f"round trip {ms:.0f} ms")

        _, p = transact(sock, dec, FUNC_SERIAL_API_GET_CAPABILITIES, a.timeout)
        if len(p) >= 8:
            app_v, app_r, mfr, ptype, pid = struct.unpack_from(">BBHHH", p)
            print(f"serial API: firmware {app_v}.{app_r}, manufacturer 0x{mfr:04x}, product type 0x{ptype:04x}, "
                  f"product id 0x{pid:04x}")

        _, p = transact(sock, dec, FUNC_MEMORY_GET_ID, a.timeout)
        home = p[:4].hex()
        node = int.from_bytes(p[4:], "big") if len(p) > 4 else None
        print(f"home ID: {home}, controller node ID: {node}")
    except (OSError, RuntimeError, TimeoutError) as e:
        print(f"FAILED: {e}")
        return 1
    finally:
        sock.close()
    if a.expect_home and home.lower() != a.expect_home.lower():
        print(f"MISMATCH: expected home ID {a.expect_home}")
        return 2
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
