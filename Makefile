PYTHON ?= python3

.PHONY: test lint typecheck build-pyz clean

test:
	PYTHONPATH=src $(PYTHON) -m pytest

lint:
	ruff check src tests scripts

typecheck:
	mypy src

build-pyz:
	$(PYTHON) scripts/build_pyz.py

clean:
	rm -rf build dist .pytest_cache .mypy_cache .ruff_cache
