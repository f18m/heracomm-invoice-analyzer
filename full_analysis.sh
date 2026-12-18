#!/bin/bash
# Runs the full pipeline (step1 -> step2 -> step3) and stops at the first failing step.
set -euo pipefail

FOLDER="${1:-./francesco-electricity}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "Selected folder: ${FOLDER}"

"${SCRIPT_DIR}/step1_invoice_analyzer.py" "${FOLDER}" \
    --output-csv "${FOLDER}/bollette_hera_riepilogo.csv"

"${SCRIPT_DIR}/step2_interpolate.py" \
    --input "${FOLDER}/bollette_hera_riepilogo.csv" \
    --output-csv "${FOLDER}/bollette_hera_riepilogo_processato.csv"

"${SCRIPT_DIR}/step3_create_html_page.py" \
    --input "${FOLDER}/bollette_hera_riepilogo_processato.csv" \
    --output-html "${FOLDER}/bollette_hera_riepilogo_interattivo.html" \
    --output-yearly-html "${FOLDER}/bollette_hera_riepilogo_annuale.html"
