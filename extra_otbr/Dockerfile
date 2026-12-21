# The official OpenThread Border Router app's image: otbr-agent, ot-ctl, socat, ip6tables and ipset
# exactly as Home Assistant builds them. A workflow in this repository moves OTBR_VERSION to each new
# release of that app.
ARG OTBR_VERSION=3.5.0
FROM ghcr.io/home-assistant/app-openthread-border-router:${OTBR_VERSION}

LABEL org.opencontainers.image.source="https://github.com/novag/ha-fritzbox-usb-bridge"

COPY bin/ipset /opt/extra-otbr/bin/ipset
COPY otbr_radios.py /opt/extra-otbr/
RUN chmod 755 /opt/extra-otbr/bin/ipset

# Not the image's s6 services (they run the official app's single border router).
ENTRYPOINT []
CMD ["python3", "-I", "/opt/extra-otbr/otbr_radios.py"]
