FROM debian:bookworm-slim
# HEIGHT is derived in entrypoint from ASPECT_RATIO × WIDTH when unset (16:10 → 800).
ENV DEBIAN_FRONTEND=noninteractive DISPLAY=:1 ASPECT_RATIO=16:10 WIDTH=1280
# Seat utilities (Kimoyo) — opt-in; gateway proxies POST /utility when enabled.
ENV UTILITY_TOOLS=0 SEAT_WORK_DIR=/home/agent/work SEAT_WORK_MAX_BYTES=268435456 KIMOYO_BIN=/usr/local/bin/kimoyo

RUN apt-get update && apt-get install -y --no-install-recommends \
    xvfb xfce4 xfce4-terminal dbus-x11 x11vnc novnc websockify \
    xdotool scrot xclip firefox-esr python3 python3-venv \
    ffmpeg fonts-dejavu ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

# Kimoyo: single static binary for file/image/PDF utilities (spike seat toolbox).
ARG TARGETARCH
ARG KIMOYO_VERSION=0.3.2
RUN set -eux; \
    case "${TARGETARCH}" in \
      amd64) pkg=kimoyo-linux-x64 ;; \
      arm64) pkg=kimoyo-linux-arm64 ;; \
      *) echo "unsupported TARGETARCH=${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://registry.npmjs.org/${pkg}/-/${pkg}-${KIMOYO_VERSION}.tgz" \
      | tar -xz -C /tmp; \
    install -m 0755 /tmp/package/bin/kimoyo /usr/local/bin/kimoyo; \
    rm -rf /tmp/package; \
    kimoyo --version

# --system-site-packages: /opt/venv/bin/python must import apt's websockify
# (python3-websockify lives in /usr/lib/python3/dist-packages) for watch_server.
RUN python3 -m venv --system-site-packages /opt/venv && /opt/venv/bin/pip install fastapi uvicorn
RUN useradd -m -u 1000 agent \
    && mkdir -p /home/agent/work \
    && chown -R agent:agent /home/agent/work

COPY server /opt/server
COPY entrypoint.sh /entrypoint.sh
COPY scripts/start-firefox.sh /opt/start-firefox.sh
COPY profile/user.js /home/agent/.mozilla/firefox/relay-agent/user.js
COPY profile/profiles.ini /home/agent/.mozilla/firefox/profiles.ini

RUN chmod +x /entrypoint.sh /opt/start-firefox.sh \
    && chown -R agent:agent /home/agent/.mozilla

USER agent
WORKDIR /home/agent
EXPOSE 6080 8000
ENTRYPOINT ["/entrypoint.sh"]
