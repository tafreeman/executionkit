PYTHON ?= python
PIP ?= $(PYTHON) -m pip

.PHONY: dev-setup lint format format-check type-check test coverage build clean archive check-hygiene docs-check docs-serve docs-build docs-deploy

dev-setup:
	$(PIP) install -e ".[dev,docs]" pip-audit

lint:
	ruff check .

format:
	ruff format .

format-check:
	ruff format . --check

type-check:
	mypy --strict executionkit/

test:
	pytest

coverage:
	pytest --cov=executionkit --cov-fail-under=80

build:
	$(PYTHON) -m build

clean:
	rm -rf build dist site mkdocs-site coverage.xml .pytest_cache .ruff_cache *.egg-info
	find . -path './.venv' -prune -o -path './.git' -prune -o -type d \( -name __pycache__ -o -name .mypy_cache \) -exec rm -rf {} +

archive:
	git archive --format=zip -o executionkit-clean.zip HEAD

check-hygiene:
	@! git ls-files | grep -E '^(site/|tempdatat\.md|_bmad/)' || (echo "Dirty artifact tracked!" && exit 1)
	@$(PYTHON) -c "import pathlib,sys; bad=[str(p) for p in pathlib.Path('executionkit').rglob('*.py') if b'\r\n' in p.read_bytes()]; sys.exit(f'CRLF found: {bad}' if bad else 0)"

docs-serve:
	mkdocs serve

docs-check:
	$(PYTHON) scripts/check_doc_facts.py
	$(PYTHON) -m mkdocs build --strict

docs-build:
	$(PYTHON) -m mkdocs build --strict

docs-deploy:
	mkdocs gh-deploy --force
