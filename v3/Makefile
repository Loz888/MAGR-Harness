UV ?= uv
export UV_CACHE_DIR ?= $(CURDIR)/.local/uv-cache
export UV_PYTHON_DOWNLOADS = never
COMPOSE_PROJECT ?= mgar-v3
COMPOSE = docker compose --project-name $(COMPOSE_PROJECT) --env-file .env -f deploy/compose.yaml -f deploy/compose.local.yaml
RUNTIME_RUN = $(UV) run --frozen --no-editable --no-dev
EVALUATION_ENV ?= $(CURDIR)/.local/evaluation-venv
EVAL_UV = UV_PROJECT_ENVIRONMENT="$(EVALUATION_ENV)" $(UV)

.PHONY: setup setup-evaluation evaluation-source deps-up deps-stop migrate doctor verify lint typecheck test dev live-preflight install-github-mcp
setup:
	$(UV) sync --frozen --no-editable --no-dev
	$(RUNTIME_RUN) python scripts/bootstrap.py
evaluation-source:
	@test -f src/mgar_v3/quality_eval/h12.py || { echo "Use the full source release of this revision for evaluation." >&2; exit 1; }
setup-evaluation: evaluation-source
	$(EVAL_UV) sync --frozen
deps-up:
	$(COMPOSE) up -d --wait
deps-stop:
	$(COMPOSE) stop
migrate:
	$(RUNTIME_RUN) python -m mgar_v3.store.migrate
doctor:
	$(RUNTIME_RUN) mgar doctor
RELEASE_OUTPUT ?= $(CURDIR)/.local/releases/magr-harness.tar.gz
FULL_RELEASE_OUTPUT ?= $(CURDIR)/.local/releases/magr-harness-full.tar.gz
REVISION ?= HEAD
.PHONY: release release-full
release:
	$(UV) run --frozen --no-sync python scripts/build_harness_release.py --profile runtime --revision "$(REVISION)" --output "$(RELEASE_OUTPUT)"
release-full:
	$(UV) run --frozen --no-sync python scripts/build_harness_release.py --profile full --revision "$(REVISION)" --output "$(FULL_RELEASE_OUTPUT)"
install-github-mcp:
	$(RUNTIME_RUN) python scripts/install_github_mcp.py
live-preflight:
	$(RUNTIME_RUN) mgar live-preflight --profile "$(PROFILE)"
verify: evaluation-source
	$(EVAL_UV) run --frozen python scripts/verify.py --task "$(TASK)"
lint: evaluation-source
	$(EVAL_UV) run --frozen ruff check src tests scripts
typecheck: evaluation-source
	$(EVAL_UV) run --frozen mypy
test: evaluation-source
	$(EVAL_UV) run --frozen pytest
dev:
	$(RUNTIME_RUN) uvicorn mgar_v3.api:create_app --factory --host 127.0.0.1 --port 18080

.PHONY: rag-models rag-train rag-demo rag-eval data-demo
rag-models:
	UV_PROJECT_ENVIRONMENT="$(CURDIR)/.local/bge-runtime" $(UV) sync --frozen --project config/bge-runtime
	$(RUNTIME_RUN) mgar memory model-prepare --model BAAI/bge-m3 --output .local/models/bge-lock.json
rag-train:
	$(RUNTIME_RUN) --extra rag-models python scripts/r4.py train
rag-demo:
	$(RUNTIME_RUN) python scripts/r4.py seed
rag-eval:
	$(RUNTIME_RUN) python scripts/r4.py eval
data-demo:
	$(RUNTIME_RUN) python scripts/r4.py data

.PHONY: r4-local
r4-local:
	$(RUNTIME_RUN) python scripts/r4_local.py

.PHONY: sandbox-build sandbox-build-r5 sandbox-build-r03 r5-demo
sandbox-build: sandbox-build-r03
sandbox-build-r5:
	$(RUNTIME_RUN) python scripts/build_r5_sandbox.py
sandbox-build-r03:
	$(RUNTIME_RUN) python scripts/build_r03_sandbox.py
r5-demo: evaluation-source
	$(EVAL_UV) run --frozen python scripts/r5_demo.py

.PHONY: demo demo-repo
demo: evaluation-source
	$(EVAL_UV) run --frozen python scripts/run_eval.py --suite dev --mode fixture --task v35-adversarial-help-name-retry --out .local/demo-v35/report-$$(date -u +%Y%m%dT%H%M%SZ)
demo-repo: evaluation-source
	$(EVAL_UV) run --frozen python scripts/demo_v35.py --out .local/demo-v35


.PHONY: watchdog-setup watchdog-once
watchdog-setup:
	$(RUNTIME_RUN) python scripts/setup_watchdog.py
watchdog-once:
	env -i PATH="$(PATH)" LANG=C.UTF-8 "$(CURDIR)/.venv/bin/python" -m mgar_v3.recovery.watchdog --config "$(CURDIR)/.local/watchdog/client.json" --once
