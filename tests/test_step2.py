import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

import step2_interpolate as step2

REPO = Path(__file__).resolve().parent.parent


def bills_csv(tmp_path, rows):
    """Write a step1-style CSV; rows are (inizio, fine, kwh, materia_eur, totale_eur[, data_emissione])."""
    cols = ['periodo_inizio', 'periodo_fine', 'consumo_totale_kwh', 'materia_energia_eur', 'totale_bolletta_eur']
    if any(len(r) == 6 for r in rows):
        cols.append('data_emissione')
    path = tmp_path / 'bills.csv'
    pd.DataFrame(rows, columns=cols).to_csv(path, index=False)
    return path


def weekly(tmp_path, rows):
    return step2.process_all_years(step2.load_and_process_data(bills_csv(tmp_path, rows)))


def flat(inizio, fine, kwh_al_giorno=10.0, eur_al_giorno=2.0, **extra):
    giorni = (pd.Timestamp(fine) - pd.Timestamp(inizio)).days + 1
    return (inizio, fine, kwh_al_giorno * giorni, eur_al_giorno * giorni / 2, eur_al_giorno * giorni, *extra.values())


BIMONTHLY_2025 = [
    flat('2025-01-01', '2025-02-28'), flat('2025-03-01', '2025-04-30'), flat('2025-05-01', '2025-06-30'),
    flat('2025-07-01', '2025-08-31'), flat('2025-09-01', '2025-10-31'), flat('2025-11-01', '2025-12-31'),
]


def test_fully_billed_year_counts_every_day(tmp_path):
    out = weekly(tmp_path, BIMONTHLY_2025)
    assert len(out) == 52
    assert out['giorni_coperti'].sum() == 365
    assert out['consumo_settimanale_kwh'].sum() == pytest.approx(3650)
    assert out['costo_totale_settimana_eur'].sum() == pytest.approx(730)


def test_leap_year_counts_366_days(tmp_path):
    out = weekly(tmp_path, [flat('2024-01-01', '2024-06-30'), flat('2024-07-01', '2024-12-31')])
    assert out['giorni_coperti'].sum() == 366
    assert out['consumo_settimanale_kwh'].sum() == pytest.approx(3660)


def test_week_split_between_two_bills_sums_both(tmp_path):
    # different daily rates so a lost share would show up in the weekly total
    out = weekly(tmp_path, [flat('2025-01-01', '2025-01-10', 10), flat('2025-01-11', '2025-01-31', 20)])
    week2 = out[(out['anno'] == 2025) & (out['settimana'] == 2)].iloc[0]  # 8-14 Jan
    assert week2['giorni_coperti'] == 7
    assert week2['num_periodi'] == 2
    assert week2['consumo_settimanale_kwh'] == pytest.approx(3 * 10 + 4 * 20)


def test_last_week_absorbs_31_december(tmp_path):
    out = weekly(tmp_path, BIMONTHLY_2025)
    last = out[out['settimana'] == 52].iloc[0]
    assert last['periodo_inizio'] == pd.Timestamp('2025-12-24')
    assert last['periodo_fine'] == pd.Timestamp('2025-12-31')
    assert last['giorni_coperti'] == 8
    assert last['consumo_giornaliero_kwh'] == pytest.approx(10)


def test_bill_across_new_year_is_split_between_years(tmp_path):
    out = weekly(tmp_path, [flat('2024-12-01', '2025-01-31')])
    per_year = out.groupby('anno')['giorni_coperti'].sum()
    assert per_year[2024] == 31
    assert per_year[2025] == 31


def test_newer_bill_wins_on_overlap_by_period_end(tmp_path):
    # the re-billing covers Feb-Apr and ends later than the original Feb-Mar bill
    out = weekly(tmp_path, [flat('2025-02-01', '2025-03-31', 10), flat('2025-02-01', '2025-04-30', 30)])
    assert out['giorni_coperti'].sum() == 89
    assert out['consumo_settimanale_kwh'].sum() == pytest.approx(89 * 30)


def test_newer_bill_wins_on_overlap_by_issue_date(tmp_path):
    # with an issue date, it decides even when the newer bill ends earlier
    out = weekly(tmp_path, [
        flat('2025-02-01', '2025-04-30', 10, data_emissione='2025-05-10'),
        flat('2025-02-01', '2025-03-31', 30, data_emissione='2025-06-20'),
    ])
    assert out['consumo_settimanale_kwh'].sum() == pytest.approx(59 * 30 + 30 * 10)


def test_gap_leaves_weeks_empty(tmp_path):
    out = weekly(tmp_path, [flat('2025-01-01', '2025-01-31'), flat('2025-03-01', '2025-03-31')])
    feb = out[(out['periodo_inizio'] >= '2025-02-05') & (out['periodo_fine'] <= '2025-02-25')]
    assert len(feb) > 0
    assert (feb['giorni_coperti'] == 0).all()
    assert feb['consumo_settimanale_kwh'].isna().all()


def test_missing_cost_stays_missing_but_kwh_is_kept(tmp_path):
    rows = [flat('2025-01-01', '2025-01-31')]
    rows[0] = rows[0][:4] + (None,)
    out = weekly(tmp_path, rows)
    jan = out[out['giorni_coperti'] > 0]
    assert jan['consumo_settimanale_kwh'].sum() == pytest.approx(310)
    assert jan['costo_totale_settimana_eur'].isna().all()


def test_cli_exits_nonzero_on_missing_input(tmp_path):
    result = subprocess.run(
        [sys.executable, str(REPO / 'step2_interpolate.py'), '-i', str(tmp_path / 'missing.csv'),
         '-o', str(tmp_path / 'out.csv')],
        capture_output=True, text=True,
    )
    assert result.returncode != 0
