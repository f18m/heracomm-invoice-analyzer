PYTHON ?= python3
VENV   ?= .venv
VENV_BIN := $(VENV)/bin
FOLDER ?= bills/francesco

.DEFAULT_GOAL := help

.PHONY: help venv install run step1 step2 step3 check clean clean-venv

help:
	@echo "Targets:"
	@echo "  venv        create the virtualenv in $(VENV) and install the project (editable)"
	@echo "  run         run the full pipeline (step1+2+3) on FOLDER (default: $(FOLDER))"
	@echo "  step1|2|3   run a single step on FOLDER"
	@echo "  check       run 'pip check' inside the virtualenv"
	@echo "  clean       remove debug files"
	@echo "  clean-venv  remove the virtualenv"
	@echo "Example: make run FOLDER=bills/maurizio"

$(VENV_BIN)/activate: pyproject.toml requirements.txt
	$(PYTHON) -m venv $(VENV)
	$(VENV_BIN)/python -m pip install --upgrade pip
	$(VENV_BIN)/python -m pip install -e .
	@touch $@

venv install: $(VENV_BIN)/activate
	@echo "Virtualenv ready. Activate it with: source $(VENV_BIN)/activate"

run: venv
	PATH="$(abspath $(VENV_BIN)):$$PATH" ./full_analysis.sh $(FOLDER)

step1: venv
	$(VENV_BIN)/python step1_invoice_analyzer.py $(FOLDER) --output-csv $(FOLDER)/bollette_hera_riepilogo.csv

step2: venv
	$(VENV_BIN)/python step2_interpolate.py --input $(FOLDER)/bollette_hera_riepilogo.csv --output-csv $(FOLDER)/bollette_hera_riepilogo_processato.csv

step3: venv
	$(VENV_BIN)/python step3_create_html_page.py --input $(FOLDER)/bollette_hera_riepilogo_processato.csv --output-html $(FOLDER)/bollette_hera_riepilogo_interattivo.html

check: venv
	$(VENV_BIN)/python -m pip check

clean:
	rm -f electricity/*_debug_?.txt

clean-venv:
	rm -rf $(VENV)
