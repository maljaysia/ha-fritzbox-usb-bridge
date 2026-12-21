#!/bin/sh
# SPDX-License-Identifier: MIT
# Checks a built Extra Thread Border Routers image: the official app's image must still have what the
# app uses, where it expects it. Run by CI and by the workflow that follows the official app.
#   check_extra_otbr_image.sh IMAGE
set -eu
docker run --rm "${1:?usage: $0 IMAGE}" sh -euc '
    for f in /opt/otbr-stable/sbin/otbr-agent /opt/otbr-stable/sbin/ot-ctl /usr/sbin/ipset; do
        test -x "$f" || { echo "missing: $f" >&2; exit 1; }
    done
    for c in socat ip6tables python3; do
        command -v "$c" >/dev/null || { echo "missing: $c" >&2; exit 1; }
    done
    got=$(OTBR_INSTANCE=1 IPSET_BIN=/bin/echo /opt/extra-otbr/bin/ipset list otbr-ingress-deny-src)
    test "$got" = "list otbr1-ingress-deny-src" || { echo "ipset wrapper: $got" >&2; exit 1; }
    python3 -I -c "import sys; sys.path.insert(0, \"/opt/extra-otbr\"); import otbr_radios"
    echo "image ok: $(python3 --version), $(socat -V 2>/dev/null | grep -m1 "socat version" || echo socat)"
'
