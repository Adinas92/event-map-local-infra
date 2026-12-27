COMPOSE := ./bin/compose
SERVICE ?=
NAME ?=
PROFILE ?=core
CONTAINER_ENGINE ?=docker
E2E_REPO ?=../event-map-e2e
# Pliki testów z event-map-e2e po przecinku (suita dev); lista obsługiwanych: bin/test-ui.
FILES ?=entry.spec.ts
STACK_MODE ?=start
BASE_URL ?=http://127.0.0.1:4200
# deterministic (domyślnie), live albo off (stack bez event-ai i Qdrant, tylko pliki bez AI).
E2E_AI_MODE ?=deterministic
export CONTAINER_ENGINE
# Przełączniki make up (bin/local-up): źródło konfiguracji, tryb awaryjny, nadpisanie, seed.
export CONFIG_SOURCE CONFIG_FALLBACK CONFIG_OVERWRITE SEED
# Separate project: `.env` sets COMPOSE_PROJECT_NAME for the application stack.
TELEMETRY_COMPOSE := $(CONTAINER_ENGINE) compose -p event-map-telemetry -f compose.telemetry.yaml
EVENT_MAP_TELEMETRY_DIR ?= $(HOME)/.local/share/event-map/telemetry
TELEMETRY_UID ?= $(shell id -u)
TELEMETRY_GID ?= $(shell id -g)
export EVENT_MAP_TELEMETRY_DIR TELEMETRY_UID TELEMETRY_GID

.PHONY: telemetry-up telemetry-down telemetry-status telemetry-logs setup config-sync secrets-init secrets-list secrets-status secrets-check secrets-set secrets-remove config build up postgis-image infra-up down reset logs status test-e2e test-e2e-mocked test-runner seed-synthetic embeddings-cache-fill embeddings-cache-check embeddings-cache-prune seed-reference grant-admin test-accounts smoke-oauth docker-prune model-cache-status model-cache-remove

setup:
	@test -f .env || cp .env.example .env
	@./bin/secrets init
	@./bin/secrets status

secrets-init:
	@./bin/secrets init

secrets-list:
	@./bin/secrets status

secrets-status:
	@./bin/secrets status

secrets-check:
	@./bin/secrets check "$(PROFILE)"

secrets-set:
	@./bin/secrets set "$(SERVICE)" "$(NAME)"

secrets-remove:
	@./bin/secrets remove "$(SERVICE)" "$(NAME)"

config: secrets-init
	@$(COMPOSE) config --quiet

build: secrets-init
	@$(COMPOSE) build

# Konfiguracja LOCAL z OCI, start, odtworzenie zmienionych serwisów, healthchecki, seed (SEED=0 pomija).
# EVENT_MAP_AI_MODE=off startuje stack bez event-ai i Qdrant (bez seeda wydarzeń); zob. README.
up: secrets-init
	@./bin/local-up

# Tylko pobranie/weryfikacja konfiguracji LOCAL z OCI i projekcja do katalogu sekretów.
config-sync: secrets-init
	@./bin/local-up --config-only

postgis-image: secrets-init
	@$(COMPOSE) build postgres

infra-up: secrets-init
	@$(COMPOSE) up -d postgres qdrant redis mailhog

down:
	@$(COMPOSE) down --remove-orphans

# Podgląd, potem usuwanie z CONFIRM=yes: nieużywane obrazy projektów event-map-* starsze niż MIN_AGE_HOURS
# (domyślnie 24) i nieużywany build cache. PROJECT=<projekt> sprząta obrazy jednego projektu bez progu wieku
# (finalize), CACHE_ONLY=yes tylko cache. Nigdy nie dotyka tagów spoza <projekt>-<usługa> ani wolumenów.
MIN_AGE_HOURS ?=24
# PROJECT ze środowiska powłoki jest ignorowany: tryb projektu włącza tylko jawne PROJECT=<projekt> w poleceniu.
docker-prune:
	@./bin/docker-prune --engine "$(CONTAINER_ENGINE)" --min-age-hours "$(MIN_AGE_HOURS)" --project "$(if $(filter-out environment,$(origin PROJECT)),$(PROJECT))" $(if $(findstring x$(CACHE_ONLY)x,xyesx),--cache-only) $(if $(findstring x$(CONFIRM)x,xyesx),--confirm)

reset:
	@test "$(CONFIRM)" = "yes" || (echo "Odmowa: użyj 'make reset CONFIRM=yes', aby usunąć lokalne wolumeny."; exit 1)
	@$(COMPOSE) down --volumes --remove-orphans

# Wspólny cache modelu embeddingów (wolumen external): down i reset go nie usuwają.
MODEL_CACHE_VOLUME = $(or $(EVENT_AI_MODEL_CACHE_VOLUME),$(shell ./bin/model-cache-name))

model-cache-status:
	@$(CONTAINER_ENGINE) volume inspect "$(MODEL_CACHE_VOLUME)" --format 'Wolumen {{.Name}}: {{.Mountpoint}}' 2>/dev/null \
		|| echo "Wolumen $(MODEL_CACHE_VOLUME) nie istnieje; powstanie przy pierwszym make up (pierwszy start event-ai pobierze model)."

# Jedyny sposób usunięcia wspólnego cache. Silnik odmówi, gdy używa go jakikolwiek kontener (też zatrzymany).
model-cache-remove:
	@test "$(CONFIRM)" = "yes" || (echo "Odmowa: użyj 'make model-cache-remove CONFIRM=yes', aby usunąć wspólny cache modelu (kolejny start event-ai pobierze go ponownie)."; exit 1)
	@$(CONTAINER_ENGINE) volume rm "$(MODEL_CACHE_VOLUME)"

logs:
	@$(COMPOSE) logs --follow --tail=200 $(SERVICE)

status:
	@$(COMPOSE) ps

test-e2e: config-sync
	$(if $(SUITE),$(error SUITE nie jest obsługiwane; wskaż pliki przez FILES=<plik>[,<plik>]))
	@./bin/test-ui --engine "$(CONTAINER_ENGINE)" --e2e-repo "$(E2E_REPO)" --files "$(FILES)" --stack-mode "$(STACK_MODE)" --base-url "$(BASE_URL)" --ai-mode "$(E2E_AI_MODE)" $(if $(PROJECT),--project "$(PROJECT)") $(if $(FIXTURE),--fixture "$(FIXTURE)") $(if $(TEST_TIMEOUT),--test-timeout "$(TEST_TIMEOUT)")

# Projekt: PROJECT albo COMPOSE_PROJECT_NAME z lokalnego .env, domyślnie event-map-local.
SEED_PROJECT = $(or $(PROJECT),$(shell sed -n 's/^COMPOSE_PROJECT_NAME=//p' .env 2>/dev/null | tail -1 | tr -d '"'"'"'"'),event-map-local)

seed-synthetic:
	@./bin/seed-synthetic-events --engine "$(CONTAINER_ENGINE)" --project "$(SEED_PROJECT)"

# Cache wektorów embeddingów (fixtures/embeddings-cache). fill: wektory fraz wyszukiwania ze skryptów LLM_SCRIPTS_DIR
# (domyślnie E2E_REPO/config/llm-scripts; klucze semanticQuery, vectorQuery, semanticPhrase) i z E2E_QUERIES_FILE albo E2E_REPO/config/embedding-queries.json (gdy istnieje); wymaga działającego stacku z kluczem
# Voyage dla fraz spoza cache. prune: podgląd, usuwanie z CONFIRM=yes (po seedzie i fill, które zapisują użyte klucze).
embeddings-cache-fill:
	@./bin/embeddings-cache fill-queries --engine "$(CONTAINER_ENGINE)" --project "$(SEED_PROJECT)" --e2e-repo "$(E2E_REPO)" $(if $(E2E_QUERIES_FILE),--e2e-queries "$(E2E_QUERIES_FILE)")

embeddings-cache-check:
	@./bin/embeddings-cache check

embeddings-cache-prune:
	@./bin/embeddings-cache prune $(if $(findstring x$(CONFIRM)x,xyesx),--confirm)

# Dane referencyjne (miasta, role) wstawia serwis reference-seed przy każdym starcie stacku;
# ten cel uruchamia go ponownie na działającym projekcie (PROJECT albo COMPOSE_PROJECT_NAME).
seed-reference:
	@$(COMPOSE) -p "$(SEED_PROJECT)" run --rm --no-deps reference-seed

# Rola ADMIN dla istniejącego konta (konto przez UI albo API): make grant-admin EMAIL=<adres> [PROJECT=<projekt>].
# Adres idzie przez zmienną środowiska, nie przez tekst polecenia powłoki.
grant-admin: export GRANT_ADMIN_EMAIL := $(EMAIL)
grant-admin:
	@test -n "$$GRANT_ADMIN_EMAIL" || (echo "Odmowa: podaj EMAIL=<adres istniejącego konta>."; exit 2)
	@./bin/grant-admin --engine "$(CONTAINER_ENGINE)" --project "$(SEED_PROJECT)" --email "$$GRANT_ADMIN_EMAIL"

# Konta testowe USER i ADMIN dla smoke i Playwright: make test-accounts [PROJECT=<projekt>].
# Hasła i stan sesji tylko w prywatnym katalogu poza repo (EVENT_MAP_TEST_ACCOUNTS_DIR).
test-accounts:
	@./bin/test-accounts --engine "$(CONTAINER_ENGINE)" --project "$(SEED_PROJECT)"

# Smoke S2S OAuth LOCAL (ADR 0025) na działającym stacku: make up, potem make smoke-oauth.
smoke-oauth:
	@./bin/smoke-oauth

test-runner:
	@python3 -m unittest discover -s tests -v

test-e2e-mocked: secrets-init
	@$(COMPOSE) --profile test run --rm playwright

telemetry-up:
	@mkdir -p "$(EVENT_MAP_TELEMETRY_DIR)" && chmod 700 "$(EVENT_MAP_TELEMETRY_DIR)"
	@$(TELEMETRY_COMPOSE) up -d

telemetry-down:
	@$(TELEMETRY_COMPOSE) down --remove-orphans

telemetry-status:
	@$(TELEMETRY_COMPOSE) ps
	@ls -l "$(EVENT_MAP_TELEMETRY_DIR)" 2>/dev/null || echo "Brak katalogu $(EVENT_MAP_TELEMETRY_DIR)"

telemetry-logs:
	@$(TELEMETRY_COMPOSE) logs --tail=50 otel-collector
