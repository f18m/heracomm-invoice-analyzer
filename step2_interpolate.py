#!/usr/bin/env python3

import pandas as pd
from datetime import datetime, timedelta
import argparse
import calendar
import sys
import traceback

def load_and_process_data(csv_file: str):
    """Carica e processa i dati dal file CSV"""
    df = pd.read_csv(csv_file)
    
    # Converte le date in formato datetime
    df['periodo_inizio'] = pd.to_datetime(df['periodo_inizio'])
    df['periodo_fine'] = pd.to_datetime(df['periodo_fine'])
    print(f"Dati caricati: {len(df)} record dal {df['periodo_inizio'].min().strftime('%Y-%m-%d')} al {df['periodo_fine'].max().strftime('%Y-%m-%d')}")
    
    # Calcola il punto medio del periodo
    df['data_media'] = df['periodo_inizio'] + (df['periodo_fine'] - df['periodo_inizio']) / 2
    
    # Calcola i giorni del periodo
    df['giorni_periodo'] = (df['periodo_fine'] - df['periodo_inizio']).dt.days + 1
    
    # Normalizza rispetto al GIORNO le quantita che distribuiremo uniformemente
    df['consumo_giornaliero_kwh'] = df['consumo_totale_kwh'] / df['giorni_periodo']
    df['costo_materia_energia_giornaliero_eur'] = df['materia_energia_eur'] / df['giorni_periodo']
    df['costo_totale_giornaliero_eur'] = df['totale_bolletta_eur'] / df['giorni_periodo']

    # Segnala le bollette con valori non estratti: le settimane che coprono avranno costo vuoto
    colonne_valori = ['consumo_totale_kwh', 'materia_energia_eur', 'totale_bolletta_eur']
    incomplete = df[df[colonne_valori].isna().any(axis=1)]
    for _, b in incomplete.iterrows():
        mancanti = [c for c in colonne_valori if pd.isna(b[c])]
        nome = b['file'] if 'file' in df.columns else f"{b['periodo_inizio']:%Y-%m-%d}"
        print(f"⚠️ Attenzione: valori mancanti {mancanti} nella bolletta {nome}")
    
    # Informazioni sui periodi di fatturazione
    print("\nINFORMAZIONI PERIODI DI FATTURAZIONE")
    print("-" * 50)
    first_year = int(df['periodo_inizio'].min().year)
    last_year = int(df['periodo_fine'].max().year)
    for year in range(first_year, last_year + 1):
        year_start = datetime(year, 1, 1)
        year_end = datetime(year, 12, 31)

        year_data = df[
            (df['periodo_inizio'] <= year_end) &
            (df['periodo_fine'] >= year_start)
        ]

        if len(year_data) == 0:
            continue

        num_periods = len(year_data)
        sum_period_length = 0
        covered_days = set()

        for _, row in year_data.iterrows():
            clipped_start = max(row['periodo_inizio'], year_start)
            clipped_end = min(row['periodo_fine'], year_end)
            if clipped_start > clipped_end:
                continue

            giorni_intersezione = (clipped_end - clipped_start).days + 1
            sum_period_length += giorni_intersezione

            for day in pd.date_range(clipped_start, clipped_end, freq='D'):
                covered_days.add(day.date())

        days_in_year = 366 if calendar.isleap(year) else 365
        unique_covered_days = len(covered_days)
        coverage = (unique_covered_days / days_in_year) * 100

        print(
            f"Anno {year}: {num_periods} periodi, durata totale {sum_period_length:.1f} giorni, "
            f"copertura {coverage:.1f}% ({unique_covered_days}/{days_in_year} giorni unici)"
        )

    return df

SETTIMANE_PER_ANNO = 52


def build_daily_series(df: pd.DataFrame) -> pd.DataFrame:
    """Espande ogni bolletta in una riga per giorno, distribuendo uniformemente consumi e costi.

    Dove due bollette coprono gli stessi giorni (es. bolletta di ricalcolo/conguaglio),
    vince la bolletta piu' recente: quella con data_emissione piu' recente se la colonna
    esiste, altrimenti quella con periodo_fine piu' recente.
    """
    priorita = df['periodo_fine']
    if 'data_emissione' in df.columns:
        priorita = pd.to_datetime(df['data_emissione']).fillna(df['periodo_fine'])
    bollette = df.assign(_priorita=priorita).sort_values(['_priorita', 'periodo_inizio'], kind='stable')

    giornaliero = []
    for bolletta_id, b in bollette.iterrows():
        giorni = pd.date_range(b['periodo_inizio'], b['periodo_fine'], freq='D')
        giornaliero.append(pd.DataFrame({
            'giorno': giorni,
            'bolletta_id': bolletta_id,
            'consumo_kwh': b['consumo_giornaliero_kwh'],
            'costo_materia_energia_eur': b['costo_materia_energia_giornaliero_eur'],
            'costo_totale_eur': b['costo_totale_giornaliero_eur'],
        }))

    daily = pd.concat(giornaliero, ignore_index=True)
    # le bollette sono ordinate dalla meno alla piu' recente: per ogni giorno tieni l'ultima
    daily = daily.drop_duplicates('giorno', keep='last').sort_values('giorno').reset_index(drop=True)
    daily['anno'] = daily['giorno'].dt.year
    daily['settimana'] = settimana_dell_anno(daily['giorno'])
    return daily


def settimana_dell_anno(giorni: pd.Series) -> pd.Series:
    """Settimane di 7 giorni contati dal 1 gennaio, cosi' la stessa settimana copre le stesse
    date in ogni anno. I giorni oltre 52*7 (il 31 dicembre, e il 30 negli anni bisestili)
    confluiscono nella settimana 52, che quindi dura 8 o 9 giorni."""
    return ((giorni.dt.dayofyear - 1) // 7 + 1).clip(upper=SETTIMANE_PER_ANNO)


def get_week_dates(year: int):
    """Restituisce inizio e fine di ognuna delle 52 settimane dell'anno (vedi settimana_dell_anno)."""
    weeks = []
    for week_num in range(1, SETTIMANE_PER_ANNO + 1):
        inizio = datetime(year, 1, 1) + timedelta(days=(week_num - 1) * 7)
        fine = datetime(year, 12, 31) if week_num == SETTIMANE_PER_ANNO else inizio + timedelta(days=6)
        weeks.append({'settimana': week_num, 'inizio': inizio, 'fine': fine})
    return weeks


def _somma_o_nan(valori: pd.Series) -> float:
    """Somma che resta NaN se anche un solo giorno ha un valore mancante,
    cosi' un costo non estratto non diventa una sottostima silenziosa."""
    return valori.sum(skipna=False)


def process_all_years(df: pd.DataFrame) -> pd.DataFrame:
    """Aggrega la serie giornaliera in settimane, per ogni anno coperto dai dati.
    Ogni giorno coperto da una bolletta finisce in esattamente una settimana."""
    daily = build_daily_series(df)

    settimanale = daily.groupby(['anno', 'settimana']).agg(
        consumo_settimanale_kwh=('consumo_kwh', 'sum'),
        costo_materia_energia_settimana_eur=('costo_materia_energia_eur', _somma_o_nan),
        costo_totale_settimana_eur=('costo_totale_eur', _somma_o_nan),
        giorni_coperti=('giorno', 'count'),
        num_periodi=('bolletta_id', 'nunique'),
    )

    griglia = pd.DataFrame([
        {'anno': year, 'settimana': w['settimana'], 'periodo_inizio': w['inizio'], 'periodo_fine': w['fine']}
        for year in sorted(daily['anno'].unique())
        for w in get_week_dates(int(year))
    ])

    risultato = griglia.merge(settimanale.reset_index(), on=['anno', 'settimana'], how='left')
    risultato['giorni_coperti'] = risultato['giorni_coperti'].fillna(0).astype(int)
    risultato['num_periodi'] = risultato['num_periodi'].fillna(0).astype(int)
    risultato['consumo_giornaliero_kwh'] = risultato['consumo_settimanale_kwh'] / risultato['giorni_coperti'].where(risultato['giorni_coperti'] > 0)

    return risultato[[
        'anno', 'settimana', 'periodo_inizio', 'periodo_fine',
        'consumo_giornaliero_kwh', 'consumo_settimanale_kwh',
        'costo_materia_energia_settimana_eur', 'costo_totale_settimana_eur',
        'giorni_coperti', 'num_periodi',
    ]]


def generate_summary(interp_df: pd.DataFrame):

    # Statistiche per settimana
    weekly_stats_all_years = interp_df.groupby('settimana').agg({
        'consumo_giornaliero_kwh': ['mean', 'std'],
        'consumo_settimanale_kwh': ['mean', 'std'],
        'giorni_coperti': 'mean'
    }).round(2)
    
    print("\nSTATISTICHE PER SETTIMANA")
    print("-" * 50)
    for week in weekly_stats_all_years.index:
        mean_daily = weekly_stats_all_years.loc[week, ('consumo_giornaliero_kwh', 'mean')]
        std_daily = weekly_stats_all_years.loc[week, ('consumo_giornaliero_kwh', 'std')]
        mean_weekly = weekly_stats_all_years.loc[week, ('consumo_settimanale_kwh', 'mean')]
        std_weekly = weekly_stats_all_years.loc[week, ('consumo_settimanale_kwh', 'std')]
        #total_yearly = weekly_stats_all_years.loc[year, ('Consumo Totale (kWh)', 'sum')]
        #total_days = weekly_stats_all_years.loc[year, ('giorni_periodo', 'sum')]
        print(f"Settimana {week}: {mean_daily:.2f} ± {std_daily:.2f} kWh/giorno; {mean_weekly:.2f} ± {std_weekly:.2f} kWh/settimana")
        #print(f"          Totale: {total_yearly:.1f} kWh in {total_days} giorni coperti")
    
    # Statistiche per anno
    yearly_stats = interp_df.groupby('anno').agg({
        'costo_totale_settimana_eur': ['sum'], 
        'costo_materia_energia_settimana_eur': ['sum'],
        'consumo_giornaliero_kwh': ['sum'],
        'consumo_settimanale_kwh': ['sum'],
        'giorni_coperti': 'sum'
    }).round(2)
    
    print("\nSTATISTICHE PER ANNO")
    print("-" * 50)
    for year in yearly_stats.index:
        # this is not accurate because not for all weeks we have full-week coverage, 7 days long:
        #consumo_totale1 = yearly_stats.loc[year, ('consumo_giornaliero', 'sum')] * 7

        consumo_totale2 = yearly_stats.loc[year, ('consumo_settimanale_kwh', 'sum')]
        costo_totale_anno_eur = yearly_stats.loc[year, ('costo_totale_settimana_eur', 'sum')]
        costo_materia_energia_anno_eur = yearly_stats.loc[year, ('costo_materia_energia_settimana_eur', 'sum')]
        
        giorni_coperti = yearly_stats.loc[year, ('giorni_coperti', 'sum')]
        print(f"Anno {year}: Consumo totale: {consumo_totale2:.2f} kWh; Costo totale: {costo_totale_anno_eur}€; Costo materia energia: {costo_materia_energia_anno_eur}€ [copertura: {giorni_coperti}gg]")

    print(yearly_stats.to_html(index=False))

def main():
    """Funzione principale"""
    # Configurazione argomenti da riga di comando
    parser = argparse.ArgumentParser(
        description='Analizza i consumi elettrici e crea una interpolazione settimanale uniforme',
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    
    parser.add_argument(
        '-i', '--input',
        default='bollette_hera_riepilogo.csv',
        help='Nome del file CSV con i dati (default: bollette_hera_riepilogo.csv)'
    )
    parser.add_argument(
        '-o', '--output-csv',
        default='bollette_hera_riepilogo_processato.csv',
        help='Nome del file di output (default: bollette_hera_riepilogo_processato.csv)'
    )
    
    args = parser.parse_args()
    csv_file = args.input

    try:
        print("Caricamento dati da '{}'...".format(csv_file))
        df = load_and_process_data(csv_file)
        
        print("\nProcessamento dati...")
        print("\nModalità: DISTRIBUZIONE UNIFORME")
        print("- I consumi vengono distribuiti uniformemente sui giorni di ogni periodo")
        print("- Dove due bollette coprono gli stessi giorni vale la più recente")
        print("- Ogni giorno coperto finisce in una sola settimana (52 per anno, la 52a dura 8-9 giorni)")
        print("- Le settimane senza dati restano vuote")
        interp_df = process_all_years(df)
        
        # save to disk as CSV the dataframe
        interp_df.to_csv(args.output_csv, index=False)
        print(f"✅ File CSV creato: {args.output_csv}")

        # stats
        generate_summary(interp_df)

        print("\n" + "="*50)
        print("COMPLETATO CON SUCCESSO!")
        print("="*50)
        
    except FileNotFoundError:
        print(f"ERRORE: File '{csv_file}' non trovato.")
        print("Usa l'opzione -i per specificare un percorso diverso.")
        sys.exit(1)
    except Exception as e:
        print(f"ERRORE durante l'esecuzione: {e}")
        traceback.print_exc()
        sys.exit(1)

if __name__ == "__main__":
    main()