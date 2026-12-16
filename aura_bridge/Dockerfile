FROM python:3.13-alpine

LABEL org.opencontainers.image.source="https://github.com/novag/ha-fritzbox-usb-bridge"

WORKDIR /app
COPY aura_bridge.py aura_proto.py aura_soap.py fritz_web.py run.py supervisor_api.py webui.py webui.html \
     zwave_probe.py spinel_probe.py check_box_login.py /app/

CMD ["python3", "-I", "/app/run.py"]
