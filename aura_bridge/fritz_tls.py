# SPDX-License-Identifier: MIT
"""Optional TLS helpers with SHA-256 certificate fingerprint pinning for FRITZ!Box endpoints.

FRITZ!Box routers use a self-signed certificate on HTTPS ports 443 (web UI) and 49443 (TR-064/AURA)
by default. Instead of disabling verification globally, callers can pin the peer certificate's
SHA-256 digest (same certificate is served on both 443 and 49443 on FRITZ!OS 7.30).
"""
import hashlib
import hmac
import http.client
import re
import socket
import ssl
import urllib.request


def normalize_fingerprint(fp):
    """Strip colons/whitespace and validate a 64-character hex SHA-256 digest."""
    clean = re.sub(r"[:\s]", "", fp or "").lower()
    if len(clean) != 64 or not re.fullmatch(r"[0-9a-f]{64}", clean):
        raise ValueError(f"invalid SHA-256 fingerprint (expected 64 hex chars): {fp!r}")
    return clean


def verify_peer_fingerprint(sock, expected_sha256):
    """Verify the TLS peer certificate DER digest against expected_sha256."""
    der = sock.getpeercert(binary_form=True)
    if not der:
        raise ssl.SSLCertVerificationError("peer presented no TLS certificate")
    actual = hashlib.sha256(der).hexdigest()
    if not hmac.compare_digest(actual, expected_sha256):
        raise ssl.SSLCertVerificationError(
            f"TLS certificate SHA-256 mismatch: got {actual}, expected {expected_sha256}"
        )
    return actual


def make_pinned_connection_class(expected_sha256):
    """Return an HTTPSConnection subclass that enforces SHA-256 fingerprint pinning."""
    pinned = normalize_fingerprint(expected_sha256)

    class PinnedHTTPSConnection(http.client.HTTPSConnection):
        def connect(self):
            super().connect()
            try:
                verify_peer_fingerprint(self.sock, pinned)
            except BaseException:
                self.close()
                raise

    return PinnedHTTPSConnection


class PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    """urllib HTTPS handler that verifies the server certificate by SHA-256 fingerprint."""

    def __init__(self, expected_sha256):
        self.expected_sha256 = normalize_fingerprint(expected_sha256)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        super().__init__(context=ctx)
        self._conn_cls = make_pinned_connection_class(self.expected_sha256)

    def https_open(self, req):
        return self.do_open(self._conn_cls, req, context=self._context)


def build_opener(tls=False, tls_sha256="", tls_insecure=False, extra_handlers=()):
    """Build a urllib opener for HTTP or TLS (system CA, SHA-256 pin, or explicit insecure)."""
    handlers = list(extra_handlers)
    if tls:
        if tls_sha256:
            handlers.append(PinnedHTTPSHandler(tls_sha256))
        elif tls_insecure:
            handlers.append(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
        else:
            handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    return urllib.request.build_opener(*handlers)


def get_peer_sha256(host, port=49443, timeout=5):
    """Fetch the peer certificate SHA-256 hex digest without verifying trust."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, port), timeout=timeout) as raw:
        with ctx.wrap_socket(raw, server_hostname=host) as s:
            der = s.getpeercert(binary_form=True)
            if not der:
                raise ssl.SSLCertVerificationError("peer presented no TLS certificate")
            return hashlib.sha256(der).hexdigest()
