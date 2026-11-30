# Этап 1: собираем свежий awg-wireproxy (WireGuard + AmneziaWG 1.0–3.1)
FROM golang:bookworm AS awg-builder
ENV CGO_ENABLED=0 \
    GOTOOLCHAIN=auto

RUN git clone --depth 1 https://github.com/bropines/awg-wireproxy.git /src \
    && cd /src \
    && go build -trimpath -ldflags="-s -w" -o /usr/local/bin/wireproxy ./cmd/wireproxy

# Этап 2: минимальный финальный образ Python + wireproxy (~60-70 MB RAM)
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MALLOC_ARENA_MAX=2

WORKDIR /app

COPY --from=awg-builder /usr/local/bin/wireproxy /usr/local/bin/wireproxy
COPY requirements-railway.txt ./
RUN pip install --no-cache-dir -r requirements-railway.txt

COPY avito_node_v4_ultimate.py cloud_runner.py ./

RUN mkdir -p /app/.sessions /app/.profiles

CMD ["python", "-u", "cloud_runner.py"]
