UV       ?= uv
FOLDER   ?= bills
DATA_DIR ?= data
HERA     := $(UV) run --locked hera --data-dir $(DATA_DIR)

.DEFAULT_GOAL := help

.PHONY: help venv install run import check report test clean-venv

help:
	@echo "Targets (need uv: https://docs.astral.sh/uv/):"
	@echo "  venv        create .venv with the pinned Python and locked dependencies (uv sync)"
	@echo "  run         import FOLDER (default: $(FOLDER)) and write the HTML report"
	@echo "  import      import the PDFs in FOLDER into DATA_DIR (default: $(DATA_DIR))"
	@echo "  check       run the consistency checks"
	@echo "  report      write the HTML report into DATA_DIR/report"
	@echo "  test        run the test suite"
	@echo "  clean-venv  remove the virtualenv"
	@echo "Example: make run FOLDER=bills/maurizio DATA_DIR=data/maurizio"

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

clean-venv:
	rm -rf .venv
