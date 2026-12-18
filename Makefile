UV     ?= uv
FOLDER ?= bills/francesco

.DEFAULT_GOAL := help

.PHONY: help venv install run step1 step2 step3 test check clean clean-venv

help:
	@echo "Targets (need uv: https://docs.astral.sh/uv/):"
	@echo "  venv        create .venv with the pinned Python and locked dependencies (uv sync)"
	@echo "  run         run the full pipeline (step1+2+3) on FOLDER (default: $(FOLDER))"
	@echo "  step1|2|3   run a single step on FOLDER"
	@echo "  test        run the test suite"
	@echo "  check       run 'pip check' inside the virtualenv"
	@echo "  clean       remove debug files"
	@echo "  clean-venv  remove the virtualenv"
	@echo "Example: make run FOLDER=bills/maurizio"

venv install:
	$(UV) sync --locked

run: venv
	$(UV) run --locked ./full_analysis.sh $(FOLDER)

step1: venv
	$(UV) run --locked python step1_invoice_analyzer.py $(FOLDER) --output-csv $(FOLDER)/bollette_hera_riepilogo.csv

step2: venv
	$(UV) run --locked python step2_interpolate.py --input $(FOLDER)/bollette_hera_riepilogo.csv --output-csv $(FOLDER)/bollette_hera_riepilogo_processato.csv

step3: venv
	$(UV) run --locked python step3_create_html_page.py --input $(FOLDER)/bollette_hera_riepilogo_processato.csv --output-html $(FOLDER)/bollette_hera_riepilogo_interattivo.html --output-yearly-html $(FOLDER)/bollette_hera_riepilogo_annuale.html

test: venv
	$(UV) run --locked pytest

check: venv
	$(UV) pip check

clean:
	rm -f $(FOLDER)/*_debug_*.txt

clean-venv:
	rm -rf .venv
