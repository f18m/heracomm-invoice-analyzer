import subprocess
import sys
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parent.parent


def test_renders_html_from_any_working_directory(tmp_path):
    weekly = tmp_path / 'weekly.csv'
    pd.DataFrame([{
        'anno': 2025, 'settimana': 1, 'periodo_inizio': '2025-01-01', 'periodo_fine': '2025-01-07',
        'consumo_giornaliero_kwh': 10.0, 'consumo_settimanale_kwh': 70.0,
        'costo_materia_energia_settimana_eur': 7.0, 'costo_totale_settimana_eur': 14.0,
        'giorni_coperti': 7, 'num_periodi': 1,
    }]).to_csv(weekly, index=False)

    result = subprocess.run(
        [sys.executable, str(REPO / 'step3_create_html_page.py'), '-i', str(weekly),
         '-o', str(tmp_path / 'weekly.html'), '--output-yearly-html', str(tmp_path / 'yearly.html')],
        cwd=tmp_path, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert '"consumo_settimanale_kwh"' in (tmp_path / 'weekly.html').read_text()
    assert (tmp_path / 'yearly.html').exists()


def test_exits_nonzero_on_missing_input(tmp_path):
    result = subprocess.run(
        [sys.executable, str(REPO / 'step3_create_html_page.py'), '-i', str(tmp_path / 'missing.csv'),
         '-o', str(tmp_path / 'out.html'), '--output-yearly-html', str(tmp_path / 'y.html')],
        cwd=tmp_path, capture_output=True, text=True,
    )
    assert result.returncode != 0
