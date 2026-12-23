# Imágenes de la plataforma: un Dockerfile, dos targets (decisión D2 de la fase 2).
#
#   platform  →  imagen 1: `api`, `worker` liviano y `migrate`.
#                Solo `apps/` y los paquetes de la plataforma: nunca lleva
#                `packages/bulk_import` (el pipeline).
#   pipeline  →  imagen 2: `worker-pipeline`. Suma `packages/bulk_import/`, `mcps/`,
#                `agent_prompts/` y las dependencias de requirements.txt.
#
# Construir un target:  docker build -f deploy/docker/app.Dockerfile --target pipeline .

# ─── Base común ──────────────────────────────────────────────────────────────
FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN useradd --create-home --uid 1000 app \
    && mkdir -p /data && chown app /data

# ─── Imagen 1: plataforma liviana ────────────────────────────────────────────
FROM base AS platform

# Primero solo los metadatos, para cachear la capa de dependencias.
COPY pyproject.toml ./
RUN mkdir -p apps packages \
    && touch apps/__init__.py packages/__init__.py \
    && pip install ".[platform]" \
    && pip uninstall -y sedici-bulk-platform \
    && rm -rf apps packages

# El código real se monta por bind-mount en desarrollo (ver docker-compose.platform.yml).
# Paquetes uno por uno: `packages/bulk_import` (el pipeline) no entra en esta imagen
# (spec 016, D2). Un paquete nuevo de la plataforma se suma acá y en el compose.
COPY apps ./apps
COPY packages/__init__.py ./packages/__init__.py
COPY packages/platform ./packages/platform
COPY packages/csv_rules ./packages/csv_rules
COPY alembic.ini ./

RUN chown -R app /app
USER app

EXPOSE 8010
CMD ["uvicorn", "apps.api.main:app", "--host", "0.0.0.0", "--port", "8010"]

# ─── Imagen 2: worker del pipeline ───────────────────────────────────────────
FROM base AS pipeline

# torch para CPU (N5): la variante por defecto trae CUDA (~3 GB) y el único uso
# es un modelo de embeddings chico de la memoria episódica. Se instala antes de
# requirements.txt para que sentence-transformers no traiga la variante con CUDA.
RUN pip install torch --index-url https://download.pytorch.org/whl/cpu

# Dependencias del pipeline. Las herramientas de desarrollo (langgraph-cli,
# pytest) no van en la imagen.
COPY requirements.txt ./
RUN grep -vE '^(langgraph-cli|pytest)' requirements.txt > /tmp/requirements.worker.txt \
    && pip install -r /tmp/requirements.worker.txt

COPY pyproject.toml ./
RUN mkdir -p apps packages \
    && touch apps/__init__.py packages/__init__.py \
    && pip install ".[platform]" \
    && pip uninstall -y sedici-bulk-platform \
    && rm -rf apps packages

COPY apps ./apps
COPY packages ./packages
COPY mcps ./mcps
COPY agent_prompts ./agent_prompts

RUN chown -R app /app
USER app

CMD ["procrastinate", "--app=apps.worker.pipeline_main.app", "worker", "--queues=bulk_import", "--concurrency=1"]
