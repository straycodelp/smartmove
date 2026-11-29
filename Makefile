.PHONY: format lint fix test test-quick test-root test-performance clean install-dev all

format:
	uv run black .
	uv run isort . --profile black

lint:
	uv run ruff check .
	uv run black --check .
	uv run isort . --check-only --profile black

fix:
	uv run ruff check . --fix
	uv run black .
	uv run isort . --profile black

# Whole suite unprivileged, then as root (loop-device filesystems), with coverage
test:
	rm -f .coverage*
	uv run pytest tests/ --cov=. --cov-report=xml --cov-report=html --junitxml=test-results.xml
	sudo .venv/bin/python3 -m pytest tests/ --cov=. --cov-append --cov-report=xml --cov-report=html
	@echo "Coverage report: htmlcov/index.html"

test-quick:
	uv run pytest tests/ -q -x

test-root:
	sudo .venv/bin/python3 -m pytest tests/ -q

test-performance:
	sudo RUN_LARGE_SCALE_TESTS=1 .venv/bin/python3 -m pytest tests/test_e2e.py::TestLargeScalePerformance -v

clean:
	rm -rf .pytest_cache/ .coverage* htmlcov/ coverage.xml test-results.xml
	rm -rf build/ dist/ *.egg-info/
	find . -type d -name __pycache__ -exec rm -rf {} +

install-dev:
	uv sync --extra dev
	uv run pre-commit install

all: fix test
