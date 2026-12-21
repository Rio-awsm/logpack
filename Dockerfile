FROM python:3.13-slim

# Only the CLI, to follow other containers when /var/run/docker.sock is mounted
COPY --from=docker:cli /usr/local/bin/docker /usr/local/bin/docker

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY pyproject.toml README.md LICENSE ./
COPY logpack ./logpack
RUN pip install --no-cache-dir --no-deps .

ENV LOGPACK_HOST=0.0.0.0 LOGPACK_DATA_DIR=/data PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 7575 5514/udp 5514/tcp
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD ["python", "-c", "import os, urllib.request as u; u.urlopen(f\"http://127.0.0.1:{os.environ.get('LOGPACK_PORT') or 7575}/healthz\", timeout=4)"]
ENTRYPOINT ["logpack"]
CMD ["serve"]
