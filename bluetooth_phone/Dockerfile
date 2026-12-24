FROM debian:trixie-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends bluez python3 python3-venv python3-dbus python3-gi git ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv --system-site-packages /opt/venv \
 && git clone -q https://github.com/virusz4274/hermes-phone-hfp /opt/hfp \
 && git -C /opt/hfp checkout -q 71106e7a4bbcb18d2b3886f7c49e793ee666a31e \
 && /opt/venv/bin/pip install --no-cache-dir -q "/opt/hfp[daemon]" "websockets>=15,<17" -c /opt/hfp/setup/test-constraints.txt
COPY app /app
CMD ["/opt/venv/bin/python", "-u", "/app/main.py"]
