UV       ?= uv
FOLDER   ?= bills
DATA_DIR ?= data
HERA     := $(UV) run --locked hera --data-dir $(DATA_DIR)

.DEFAULT_GOAL := help

.PHONY: help venv install run import check report test lint clean-venv

help:
	@echo "Targets (need uv: https://docs.astral.sh/uv/):"
	@echo "  venv        create .venv with the pinned Python and locked dependencies (uv sync)"
	@echo "  run         import FOLDER (default: $(FOLDER)) and write the HTML report"
	@echo "  import      import the PDFs in FOLDER into DATA_DIR (default: $(DATA_DIR))"
	@echo "  check       run the consistency checks"
	@echo "  report      write the HTML report into DATA_DIR/report"
	@echo "  test        run the test suite"
	@echo "  lint        ruff (lint and format check) and mypy"
	@echo "  clean-venv  remove the virtualenv"
	@echo "Example: make run FOLDER=bills/casa DATA_DIR=data/casa"

venv install:
	$(UV) sync --locked

run: import report

import: venv
	$(HERA) import $(FOLDER)

check: venv
	$(HERA) check

report: venv
	$(HERA) report

test: venv
	$(UV) run --locked pytest

lint: venv
	$(UV) run --locked ruff check
	$(UV) run --locked ruff format --check
	$(UV) run --locked mypy

clean-venv:
	rm -rf .venv
