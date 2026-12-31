.PHONY: up down build logs build-openalex \
        platform-up platform-down platform-logs platform-migrate platform-create-admin \
        platform-create-admin-dev platform-psql platform-test test-flow \
        platform-create-flow-test-user

PROJECT_ROOT := $(shell pwd)
COMPOSE := docker compose -f "$(PROJECT_ROOT)/docker-compose.yml"
DEDUPLICATOR_PATH := /home/santi/Documentos/Prebi/Modulo-Nacho/Backend
DEDUPLICATOR_COMPOSE := docker compose -f "$(DEDUPLICATOR_PATH)/docker-compose.yml"
DSPACE_COMPOSE := docker compose -f "/home/santi/Documentos/Prebi/DSpace/docker/docker-compose.yml"
METADATA_EXTRACTOR_PATH := /home/santi/Documentos/Prebi/extraccion_metadatos
AIRA_PATH := /home/santi/Documentos/Prebi/AIRA
# Solo la API de AIRA, en el 8020: su puerto por defecto (8000) es el del deduplicador
AIRA_COMPOSE := AIRA_API_PORT=8020 docker compose -f "$(AIRA_PATH)/docker-compose.yml"
METADATA_EXTRACTOR_COMPOSE := docker compose -f "$(METADATA_EXTRACTOR_PATH)/api/app/docker-compose.yml"

# ─── Levantar todo ────────────────────────────────────────────────────────────
up:
	@echo "▶  Starting DSpace..."
	$(DSPACE_COMPOSE) up -d
	@echo "▶  Switching Deduplicator to branch develop..."
	git -C "$(DEDUPLICATOR_PATH)" checkout develop
	@echo "▶  Starting external services (Deduplicator)..."
	$(DEDUPLICATOR_COMPOSE) up -d
	@echo "▶  Starting MCPs..."
	$(COMPOSE) up -d
	@echo "▶  Switching Metadata Extractor to branch develop..."
	git -C "$(METADATA_EXTRACTOR_PATH)" checkout develop
	@echo "▶  Starting Metadata Extractor..."
	$(METADATA_EXTRACTOR_COMPOSE) up -d
	@echo "▶  Starting AIRA (enriquecimiento)..."
	$(AIRA_COMPOSE) up -d citas-extractor
	@echo "▶  Starting local LangGraph Platform..."
	LANGGRAPH_STARTUP_TIMEOUT=30 langgraph dev

# ─── Build images ─────────────────────────────────────────────────────────────
# NOTE: OpenAlex MCP uses stdio transport → not in docker-compose, built standalone.
build:
	@echo "▶  Building MCP images..."
	$(DEDUPLICATOR_COMPOSE) build
	$(COMPOSE) build
	@echo "▶  Building OpenAlex MCP image (stdio, on-demand)..."
	docker build -t multi-servicesproject-openalex-mcp "$(PROJECT_ROOT)/mcps/openalex_mcp"

# ─── Build solo OpenAlex MCP ──────────────────────────────────────────────────
build-openalex:
	@echo "▶  Building OpenAlex MCP image..."
	docker build -t multi-servicesproject-openalex-mcp "$(PROJECT_ROOT)/mcps/openalex_mcp"

# ─── Build solo ORCHESTRATOR MCP ──────────────────────────────────────────────
up-metadata-extractor:
	@echo "▶  Starting Metadata Extractor..."
	$(METADATA_EXTRACTOR_COMPOSE) up -d

# ─── Detener todo ─────────────────────────────────────────────────────────────
down:
	@echo "▶  Stopping MCPs "
	$(COMPOSE) stop
	@echo "▶  Stopping external services (Deduplicator)..."
	$(DEDUPLICATOR_COMPOSE) stop
	@echo "▶  Stopping DSpace..."
	$(DSPACE_COMPOSE) stop
	@echo "▶  Stopping ORCHESTRATOR MCP..."
	$(METADATA_EXTRACTOR_COMPOSE) stop
	@echo "▶  Stopping AIRA..."
	$(AIRA_COMPOSE) stop citas-extractor

# ─── Logs en tiempo real ──────────────────────────────────────────────────────
logs:
	$(COMPOSE) logs -f

# ─── Reiniciar solo los MCPs ──────────────────────────────────────────────────
restart:
	$(COMPOSE) restart

# ═════════════════════════════════════════════════════════════════════════════
# Plataforma web (api + worker + PostgreSQL) — ver docs/platform/desarrollo.md
# Independiente de `make up`: no levanta DSpace, MCPs ni `langgraph dev`.
# ═════════════════════════════════════════════════════════════════════════════
PLATFORM_COMPOSE := docker compose -f "$(PROJECT_ROOT)/docker-compose.platform.yml"
ADMIN_EMAIL ?=
ADMIN_NAME ?= Administrador

# Construye la imagen, aplica migraciones y levanta postgres, api y worker.
platform-up:
	$(PLATFORM_COMPOSE) up -d --build
	@echo "▶  Plataforma en http://localhost:8010  (Postgres en localhost:5433)"

platform-down:
	$(PLATFORM_COMPOSE) down

platform-logs:
	$(PLATFORM_COMPOSE) logs -f api worker worker-pipeline

# Aplica migraciones pendientes (también corren solas en cada platform-up).
platform-migrate:
	$(PLATFORM_COMPOSE) run --rm migrate

# Crea un administrador pidiendo la contraseña por prompt.
# Uso: make platform-create-admin ADMIN_EMAIL=persona@unlp.edu.ar ADMIN_NAME="Nombre Apellido"
platform-create-admin:
	@test -n "$(ADMIN_EMAIL)" || (echo "Falta ADMIN_EMAIL=..."; exit 1)
	$(PLATFORM_COMPOSE) exec api python -m apps.api.cli create-admin --email "$(ADMIN_EMAIL)" --name "$(ADMIN_NAME)"

# Crea el admin de DESARROLLO con las credenciales de .env.example (solo local).
platform-create-admin-dev:
	@set -a; . ./.env.example; set +a; \
	$(PLATFORM_COMPOSE) exec -T -e APP_ADMIN_PASSWORD="$$APP_DEV_ADMIN_PASSWORD" api \
		python -m apps.api.cli create-admin --email "$$APP_DEV_ADMIN_EMAIL" --name "Admin Desarrollo" --reset-password

# Consola psql dentro del contenedor de Postgres.
platform-psql:
	$(PLATFORM_COMPOSE) exec postgres psql -U platform -d platform

# Flujo completo, en lugar de la corrida manual: importación por la plataforma y por el servidor de
# LangGraph hasta el dry-run en DSpace, rechazando la importación definitiva. Requiere `make up` y
# `make platform-up`; usa un LLM real (consume tokens).
# Inicia sesión con el usuario APP_FLOW_TEST_* del .env (`make platform-create-flow-test-user`).
FLOW_TEST_EMAIL = $(shell sed -n 's/^APP_FLOW_TEST_EMAIL=//p' .env 2>/dev/null)
FLOW_TEST_PASSWORD = $(shell sed -n 's/^APP_FLOW_TEST_PASSWORD=//p' .env 2>/dev/null)

test-flow:
	@test -n "$(FLOW_TEST_PASSWORD)" || (echo "Falta APP_FLOW_TEST_PASSWORD en .env"; exit 1)
	APP_DEV_ADMIN_EMAIL="$(FLOW_TEST_EMAIL)" APP_DEV_ADMIN_PASSWORD="$(FLOW_TEST_PASSWORD)" \
		pytest tests/integration/platform/test_platform_import.py -v -m integration -rs
	pytest "tests/integration/server/test_langgraph_server.py::test_csv_pipeline_reaches_import_approval[sin_enriquecimiento]" -v -m integration -rs

# Crea (o redefine) el usuario de `make test-flow` con los datos APP_FLOW_TEST_* del .env.
platform-create-flow-test-user:
	@test -n "$(FLOW_TEST_PASSWORD)" || (echo "Falta APP_FLOW_TEST_PASSWORD en .env"; exit 1)
	@$(PLATFORM_COMPOSE) exec -T -e APP_ADMIN_PASSWORD="$(FLOW_TEST_PASSWORD)" api \
		python -m apps.api.cli create-admin --email "$(FLOW_TEST_EMAIL)" --name "Test del flujo" --reset-password

# Tests de la plataforma: unitarios (offline) + integración (requiere platform-up).
platform-test:
	pytest tests/unit/platform -q
	pytest tests/integration/platform -q -m integration
	pytest tests/integration/imports -q -m integration
