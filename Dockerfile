FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/root

WORKDIR /app

COPY pyproject.toml README.md migrate.py ./
COPY esxi2prox ./esxi2prox

RUN pip install --no-cache-dir . && \
    mkdir -p /root/.esxi2prox

VOLUME ["/root/.esxi2prox"]

ENTRYPOINT ["python", "/app/migrate.py"]
CMD ["--help"]
