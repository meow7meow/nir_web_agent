# nir_web_agent — сборка и приёмка
# make check  — качество кода + тесты (ФТ-5.4)
# make doctor — исполняемая приёмка каркаса (verify.py)

PYTHON ?= python

.PHONY: install check doctor test lint

install:
	$(PYTHON) -m pip install -r requirements.txt

check: lint test

lint:
	ruff check src tests verify.py

test:
	$(PYTHON) -m pytest -q

doctor:
	$(PYTHON) verify.py
