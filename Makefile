UV       ?= uv
FOLDER   ?= bills
DATA_DIR ?= data
HERA     := $(UV) run --locked hera --data-dir $(DATA_DIR)
# compose-bundle: the image version compose.yaml is pinned to, and where the bundle goes
VERSION  ?= latest
DIST     ?= dist
IMAGE    := ghcr.io/f18m/heracomm-invoice-analyzer

.DEFAULT_GOAL := help

.PHONY: help venv install run import check report test lint compose-bundle clean-venv

help:
	@echo "Targets (need uv: https://docs.astral.sh/uv/):"
	@echo "  venv        create .venv with the pinned Python and locked dependencies (uv sync)"
	@echo "  run         import FOLDER (default: $(FOLDER)) and write the HTML report"
	@echo "  import      import the PDFs in FOLDER into DATA_DIR (default: $(DATA_DIR))"
	@echo "  check       run the consistency checks"
	@echo "  report      write the HTML report into DATA_DIR/report"
	@echo "  test        run the test suite"
	@echo "  lint        ruff (lint and format check) and mypy"
	@echo "  compose-bundle  DIST/hera-compose.tar.gz for Docker Compose users, image pinned to VERSION"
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

# What a Docker Compose user needs, attached to each GitHub release: compose.yaml with the
# image pinned to VERSION, example.env, the Grafana provisioning and the settings reference.
compose-bundle:
	rm -rf $(DIST)/compose && mkdir -p $(DIST)/compose/docker $(DIST)/compose/docs
	sed 's#$(IMAGE):latest#$(IMAGE):$(VERSION)#' compose.yaml > $(DIST)/compose/compose.yaml
	cp example.env $(DIST)/compose/
	cp docs/configuration.md $(DIST)/compose/docs/
	cp -R docker/grafana $(DIST)/compose/docker/
	COPYFILE_DISABLE=1 tar -czf $(DIST)/hera-compose.tar.gz -C $(DIST)/compose compose.yaml example.env docker docs
	rm -rf $(DIST)/compose
	@echo "Wrote $(DIST)/hera-compose.tar.gz (image $(IMAGE):$(VERSION))"

clean-venv:
	rm -rf .venv
