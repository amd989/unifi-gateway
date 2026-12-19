FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN apt-get update && \
    apt-get install -y --no-install-recommends gcc libc6-dev iputils-ping && \
    pip install --no-cache-dir -r requirements.txt && \
    apt-get purge -y gcc libc6-dev && \
    apt-get autoremove -y && \
    rm -rf /var/lib/apt/lists/*

COPY . .

# Commit the image was built from, logged at start (set by .github/workflows/release.yml)
ARG VCS_REF=unknown
ENV UNIFI_GW_BUILD=$VCS_REF

ENV UNIFI_GW_CONFIG=/app/conf/unifi-gateway.conf
ENV UNIFI_GW_LOG_LEVEL=INFO

ENTRYPOINT ["python", "unifi_gateway.py"]
CMD ["run"]
