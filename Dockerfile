FROM python:3.12-slim

# MALLOC_ARENA_MAX=2 снижает потребление RAM в Linux-контейнере на 15-30% (экономит $1 на Railway!)
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MALLOC_ARENA_MAX=2

WORKDIR /app

COPY requirements-railway.txt ./
RUN pip install --no-cache-dir -r requirements-railway.txt

COPY avito_node_v4_ultimate.py cloud_runner.py ./

RUN mkdir -p /app/.sessions /app/.profiles

CMD ["python", "-u", "cloud_runner.py"]