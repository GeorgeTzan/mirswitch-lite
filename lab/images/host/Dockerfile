FROM debian:bookworm-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends iperf3 iproute2 iputils-ping python3 \
 && rm -rf /var/lib/apt/lists/*
# E5: one UDP flow with a fixed sport/dport
COPY flowgen /usr/local/bin/flowgen
RUN chmod 0755 /usr/local/bin/flowgen && flowgen --help > /dev/null
CMD ["sleep", "infinity"]
