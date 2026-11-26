FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        iproute2 \
        nmap \
        python3 \
    && rm -rf /var/lib/apt/lists/*

COPY scanner-guard.py /usr/local/bin/expressvpn-scanner-guard

RUN chmod 755 /usr/local/bin/expressvpn-scanner-guard

ENTRYPOINT ["python3", "/usr/local/bin/expressvpn-scanner-guard"]
