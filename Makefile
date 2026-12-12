CONFIG ?= baseline
CONCURRENCY ?= 4
DC ?= docker compose
RUN = $(DC) exec -T api python src
export CONFIG
ifeq ($(OS),Windows_NT)
export UV_CACHE_DIR := D:\uv-cache
endif

.PHONY: up gpu health seed test eval load down clean deps switch release
deps:
	python init.py
	uv pip install --target .deps --python-platform x86_64-unknown-linux-gnu --python-version 3.12 -r requirements.txt --only-binary :all:
up: deps
	$(DC) build api
	$(DC) up -d --wait db domain api
gpu: up
	$(DC) --profile gpu up -d model
health:
	$(RUN)/cli.py health
seed:
	$(RUN)/indexer.py
test:
	python tools/validate_data.py
	$(RUN)/test_app.py
eval:
	$(RUN)/bench.py eval $(CONFIG)
load:
	$(RUN)/bench.py load $(CONFIG) $(CONCURRENCY)
switch:
	$(DC) up -d --no-deps --force-recreate api
release: test
	python score.py --gate
down:
	$(DC) --profile gpu down
clean:
	$(DC) --profile gpu down -v
