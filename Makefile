PYTHON ?= python
PIP ?= $(PYTHON) -m pip
RUFF_PATHS := executionkit/ tests/ scripts/
ARCHIVE_ZIP := dist/executionkit-clean.zip
# Tracked paths check-hygiene rejects: site/ and _bmad/ directories and files
# named exactly tempdatat.md, at any depth (tempdatat.md.example is allowed).
HYGIENE_ARTIFACT_RE := (^|/)(site|_bmad)/|(^|/)tempdatat\.md$$

.PHONY: dev-setup lint format format-check type-check test coverage security check build clean archive check-hygiene docs-check docs-serve docs-build docs-deploy

dev-setup:
	$(PIP) install -e ".[dev,docs]" pip-audit

lint:
	$(PYTHON) -m ruff check $(RUFF_PATHS)

format:
	$(PYTHON) -m ruff format $(RUFF_PATHS)

format-check:
	$(PYTHON) -m ruff format --check $(RUFF_PATHS)

type-check:
	$(PYTHON) -m mypy --strict executionkit/

test:
	$(PYTHON) -m pytest

coverage:
	$(PYTHON) -m pytest --cov=executionkit --cov-fail-under=80

security:
	$(PYTHON) -m bandit -r executionkit/ -c pyproject.toml
	$(PYTHON) -m pip_audit --requirement requirements.lock

check: lint format-check type-check docs-check check-hygiene test security

build:
	$(PYTHON) -m build

clean:
	rm -rf build dist site mkdocs-site coverage.xml .pytest_cache .ruff_cache *.egg-info
	find . -path './.venv' -prune -o -path './.git' -prune -o -type d \( -name __pycache__ -o -name .mypy_cache \) -exec rm -rf {} +

archive:
	mkdir -p $(dir $(ARCHIVE_ZIP))
	git archive --format=zip -o $(ARCHIVE_ZIP) HEAD

check-hygiene:
	@files=$$(git ls-files) || { echo "check-hygiene: 'git ls-files' failed; cannot check tracked artifacts" >&2; exit 1; }; \
	bad=$$(printf '%s\n' "$$files" | grep -E '$(HYGIENE_ARTIFACT_RE)'); rc=$$?; \
	if [ $$rc -gt 1 ]; then echo "check-hygiene: grep failed (exit $$rc)" >&2; exit 1; fi; \
	if [ -n "$$bad" ]; then echo 'check-hygiene: dirty artifacts tracked:' >&2; printf '%s\n' "$$bad" | sed 's/^/  /' >&2; exit 1; fi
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
