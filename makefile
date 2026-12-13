.PHONY: all prep check test lint format migration-check run run_prod

UV_RUN = uv run --locked
CHECK_RUN = $(UV_RUN) --group lint --group test
CHECK_PATHS = src tests benchmarks

all: check

prep:
	uv sync --locked --group lint --group test

check: lint test migration-check
	git diff --check

test:
	$(CHECK_RUN) pytest -q

lint:
	$(CHECK_RUN) ruff check $(CHECK_PATHS)
	$(CHECK_RUN) ruff format --check $(CHECK_PATHS)

format:
	$(CHECK_RUN) ruff format $(CHECK_PATHS)

migration-check:
	@private_dir=$$(mktemp -d) && \
	trap 'rm -rf "$$private_dir"' EXIT && \
	$(CHECK_RUN) python benchmarks/verify_migration.py --synthetic "$$private_dir/copies"

run run_prod:
	$(UV_RUN) -m finfly
