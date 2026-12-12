# Every target works on Linux/macOS/WSL with Docker. CI runs the same targets.
PROM_IMAGE    ?= prom/prometheus:v3.4.0
VMALERT_IMAGE ?= victoriametrics/vmalert:$(or $(VM_VERSION),v1.115.0)
AM_IMAGE      ?= prom/alertmanager:$(or $(ALERTMANAGER_VERSION),v0.28.1)

.PHONY: help up down logs test unit rules-test am-check leak-check lint dashboards smoke screenshots ci

help:  ## list targets
	@grep -E "^[a-z-]+:.*##" $(MAKEFILE_LIST) | sed "s/:.*##/\t/"

.env:
	cp .env.example .env && echo "Created .env - set GRAFANA_ADMIN_PASSWORD (and Telegram vars) before make up"

up: .env  ## start the stack (zero-touch)
	docker compose up -d --build --wait

down:  ## stop and remove containers (keeps data volumes)
	docker compose down

logs:  ## follow logs
	docker compose logs -f --tail 100

unit:  ## dispatcher unit tests
	python -m unittest discover -s alerts/tests -v

rules-test:  ## promtool syntax check + alert-rule unit tests, then vmalert (MetricsQL) dry-run
	docker run --rm -v "$(CURDIR)/vmalert:/w:ro" -w /w --entrypoint promtool $(PROM_IMAGE) check rules rules/recording.yml rules/network.yml rules/host-stack.yml
	docker run --rm -v "$(CURDIR)/vmalert:/w:ro" -w /w/tests --entrypoint promtool $(PROM_IMAGE) test rules rules.test.yml
	docker run --rm -v "$(CURDIR)/vmalert:/w:ro" $(VMALERT_IMAGE) -rule="/w/rules/*.yml" -dryRun

am-check:  ## validate alertmanager routing/inhibition config
	docker run --rm -v "$(CURDIR)/alertmanager:/w:ro" --entrypoint amtool $(AM_IMAGE) check-config /w/alertmanager.yml

leak-check:  ## fail on private IPs (except the documented bridge subnet) or Telegram-token-shaped strings
	@! git ls-files -z | xargs -0 grep -nE "(^|[^0-9.])(10\.[0-9]+\.[0-9]+\.[0-9]+|192\.168\.[0-9]+\.[0-9]+|172\.(1[6-9]|2[0-9]|3[01])\.[0-9]+\.[0-9]+)" | grep -v "172\.28\.0\.0/24" || { echo "private address found"; exit 1; }
	@! git ls-files -z | xargs -0 grep -nE "[0-9]{8,10}:[A-Za-z0-9_-]{35}" || { echo "token-shaped string found"; exit 1; }
	@echo "leak-check: clean"

lint: rules-test am-check leak-check  ## all static checks
	docker compose config -q
	shellcheck -S warning scripts/*.sh

test: unit lint  ## everything that needs no running stack

dashboards:  ## regenerate grafana/dashboards/*.json from scripts/gen_dashboards.py
	python scripts/gen_dashboards.py

smoke:  ## end-to-end checks against a running stack
	./scripts/smoke-test.sh

screenshots:  ## capture dashboards to docs/screenshots (needs GRAFANA_ANONYMOUS=true)
	./scripts/capture-screenshots.sh

ci: test up smoke  ## what the GitHub workflow runs
