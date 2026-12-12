CONFIG ?= baseline
CONCURRENCY ?= 4
TARGETS = up core gpu health seed test eval load switch rollout release down clean
.PHONY: $(TARGETS)
$(TARGETS):
	python manage.py $@ --config $(CONFIG) --concurrency $(CONCURRENCY)
