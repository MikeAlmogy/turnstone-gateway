# Turnstone Gateway. Builds natively on amd64 and arm64 from this one file.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TG_CONFIG=/config/config.yaml

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir --disable-pip-version-check . \
    && rm -rf /app/src /app/build /app/pyproject.toml

# Runs as an unprivileged user; compose can override the ids to match the owner of ./data.
USER 3000:3000
EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import json,sys,urllib.request; d=json.load(urllib.request.urlopen('http://127.0.0.1:8787/health', timeout=3)); sys.exit(0 if d.get('service')=='turnstone-gateway' else 1)"]

CMD ["python", "-m", "turnstone_gateway"]
