FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive
ARG THREEPROXY_VERSION=0.9.6

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        iproute2 \
        iptables \
        kmod \
        libatomic1 \
        libglib2.0-0 \
        libnl-3-200 \
        libnl-route-3-200 \
        psmisc \
        procps; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
        amd64) threeproxy_arch="x86_64" ;; \
        arm64) threeproxy_arch="aarch64" ;; \
        armhf) threeproxy_arch="arm" ;; \
        *) echo "unsupported 3proxy architecture: $arch" >&2; exit 1 ;; \
    esac; \
    curl -fsSL \
        -o /tmp/3proxy.deb \
        "https://github.com/3proxy/3proxy/releases/download/${THREEPROXY_VERSION}/3proxy-${THREEPROXY_VERSION}.${threeproxy_arch}.deb"; \
    apt-get install -y --no-install-recommends /tmp/3proxy.deb; \
    if ! command -v 3proxy >/dev/null 2>&1; then \
        ln -s /usr/local/3proxy/bin/3proxy /usr/local/bin/3proxy; \
    fi; \
    rm -f /tmp/3proxy.deb; \
    rm -rf /var/lib/apt/lists/*

COPY entrypoint.sh /usr/local/bin/expressvpn-sidecar-entrypoint
COPY healthcheck.sh /usr/local/bin/expressvpn-sidecar-healthcheck

RUN chmod +x \
        /usr/local/bin/expressvpn-sidecar-entrypoint \
        /usr/local/bin/expressvpn-sidecar-healthcheck

EXPOSE 1080/tcp

HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD /usr/local/bin/expressvpn-sidecar-healthcheck

ENTRYPOINT ["/usr/local/bin/expressvpn-sidecar-entrypoint"]
