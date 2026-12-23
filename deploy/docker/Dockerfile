# Getrennte Images aus einer Datei: `web`, `worker` und `cashier`.
# Alle enthalten nur, was sie brauchen, und laufen ohne Root-Rechte.
FROM python:3.13-slim-trixie@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534 AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH=/venv/bin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
# Feste IDs: web 10001, worker 10002, collector 10003, cashier 10004, gemeinsame Gruppe 10100 für den Spool.
RUN groupadd -g 10100 coffee \
 && useradd -u 10001 -g 10100 -M -s /usr/sbin/nologin web \
 && useradd -u 10002 -g 10100 -M -s /usr/sbin/nologin worker \
 && useradd -u 10003 -g 10100 -M -s /usr/sbin/nologin collector \
 && useradd -u 10004 -U -M -s /usr/sbin/nologin cashier \
 && install -d -m 0755 /data /data/spool \
 && install -d -o 10001 -g 10100 -m 2770 /data/spool/in \
 && install -d -o 10003 -g 10100 -m 2770 /data/spool/out \
 && install -d -o 10003 -g 10100 -m 2770 /data/media
WORKDIR /app

FROM base AS build
RUN pip install --no-cache-dir uv==0.11.32
ENV UV_PROJECT_ENVIRONMENT=/venv UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock ./

FROM build AS build-web
RUN uv sync --locked --no-default-groups --group web

FROM build AS build-worker
RUN uv sync --locked --no-default-groups --group worker

FROM build AS build-cashier
RUN uv sync --locked --no-default-groups --group cashier

FROM base AS cashier
COPY --from=build-cashier /venv /venv
COPY cashier ./cashier
USER 10004:10004
EXPOSE 8000
CMD ["uvicorn", "--factory", "cashier.app:create_app", "--host", "0.0.0.0", "--port", "8000", \
     "--no-access-log", "--no-server-header", "--limit-concurrency", "50"]

FROM base AS worker
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*
COPY --from=build-worker /venv /venv
COPY media_contract ./media_contract
COPY media_worker ./media_worker
USER 10002:10100
CMD ["python", "-m", "media_worker"]

FROM base AS web
COPY --from=build-web /venv /venv
COPY migrations ./migrations
COPY media_contract ./media_contract
COPY cashier ./cashier
COPY coffeeshop ./coffeeshop
USER 10001:10100
EXPOSE 8000
CMD ["uvicorn", "--factory", "coffeeshop.main:create_app", "--host", "0.0.0.0", "--port", "8000", \
     "--no-access-log", "--no-server-header", "--limit-concurrency", "1000", "--timeout-keep-alive", "10"]
