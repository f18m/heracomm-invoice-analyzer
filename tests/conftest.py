"""Shared fixtures and made-up bills. Nothing here comes from a real bill."""

import os
from datetime import date
from pathlib import Path

import pymupdf
import pytest

from hera_analyzer.config import DataDir
from hera_analyzer.db import Database


@pytest.fixture(autouse=True)
def no_hera_environment(monkeypatch):
    """Run every test without the HERA_* variables of the shell that runs pytest.

    On a machine set up for `hera`, they would change what the tests see: HERA_UI_AUTH=off
    made `hera serve --host 0.0.0.0` start a real server instead of refusing, and pytest
    waited for it forever; HERA_DATA_DIR would point commands at real data. Tests that need
    one set it themselves.
    """
    for name in [n for n in os.environ if n.startswith("HERA_")]:
        monkeypatch.delenv(name)


# Hand-written text shaped like the Hera bill layouts the parsers target.
# Not taken from a real bill: names, codes and amounts are made up.

POD = "IT001E00000001"
POD_2 = "IT001E00000002"
PDR = "00000000000001"


def legacy_bill(
    start="01.01.2025",
    end="28.02.2025",
    f1="120",
    f23="230",
    total_kwh="350",
    materia="61,25",
    trasporto="40,10",
    oneri="12,00",
    imposte="30,50",
    totale="143,85",
    pod=POD,
    issued="10.03.2025",
    acconti=None,
):
    """Return the text of a made-up electricity bill page in the legacy layout."""
    lines = [
        "Bolletta energia elettrica",
        f"Periodo: dal {start} al {end}",
        f"POD (Punto di prelievo): {pod}" if pod else "",
        f"Consumo fatturato (Chilowatt orari) {f1} {f23} {total_kwh} kWh",
        f"Spesa per la materia energia {materia} €" if materia else "",
        f"Acconti spesa per la materia energia\n{acconti} €" if acconti else "",
        f"Spesa per il trasporto e la gestione del contatore {trasporto} €" if trasporto else "",
        f"Spesa per oneri di sistema {oneri} €" if oneri else "",
        f"Totale imposte e IVA {imposte} €" if imposte else "",
        f"Totale bolletta/contratto {totale} €" if totale else "",
        # long lines are cut at the page edge: keep each under ~60 characters
        f"> Segue fattura elettronica Hera Comm\nn. 400000000001 del {issued}" if issued else "",
    ]
    return "\n".join(line for line in lines if line) + "\n"


def bill_2026(start="01.03.2026", end="30.04.2026", pod=POD):
    """Return the text of a made-up electricity bill page in the 2026 layout."""
    return f"""Energia elettrica
Data emissione:
15.05.2026
Periodo oggetto di fatturazione: dal {start} al {end}
Punto di prelievo (POD):
{pod}
Consumo fatturato (Chilowatt orari) 100 200 300
Quota per consumi 300 kWh 90,00 €
0,300000 €/kWh
di cui spesa per la vendita di energia elettrica*
66,00 €
0,220000 €/kWh
di cui spesa per la rete e gli oneri generali di sistema**
24,00 €
0,080000 €/kWh
Quota fissa e quota potenza 2 mesi 25,00 €
12,500000 €/mese
di cui spesa per la vendita di energia elettrica*
20,00 €
10,000000 €/mese
3 kW per 2 mesi 10,00 €
Accise e IVA 20,00 €
Totale bolletta 145,00 €
"""


def gas_bill_2026(start="01.02.2026", end="28.02.2026", pdr=PDR, consumed=True):
    """Return the pages of a gas bill in the layout used from late 2025.

    One PDF per service, every page headed "Gas" and its page number, no "Bolletta gas".
    Its generic text mentions electricity.

    Args:
        start: First day billed, as printed.
        end: Last day billed, as printed.
        pdr: The supply's PDR.
        consumed: False for a summer month: 0 Smc and no "Quota per consumi" line.
    """
    smc = "17,267138" if consumed else "0,000000"
    quota = (
        (
            "Quota per consumi\n17,267138 Smc\n11,29 €\n0,653843 €/Smc\n"
            "di cui spesa per la vendita di gas naturale*\n8,29 €\n"
        )
        if consumed
        else ""
    )
    return [
        f"""Gas
pag.  1
Informazioni bolletta
Servizio fatturato:
Gas
Data emissione:
05.03.2026
Periodo oggetto di fatturazione:
dal {start} al {end}
Consumo totale fatturato del periodo:
{smc} Smc
Totale da pagare:
24,91 €
Il punto di prelievo dell’energia elettrica (POD) o di riconsegna del gas naturale (PDR)
""",
        f"""Gas
pag.  2
Punto di riconsegna (PDR):
{pdr}
Scontrino dell'energia
{quota}Quota fissa
1,000000 mesi
8,76 €
Altre partite
0,45 €
Accise e IVA
4,41 €
Totale bolletta
24,91 €
""",
        f"""Gas
pag.  3
Sintesi consumi fatturati
Consumo fatturato (Standard metri cubi)
{smc} Smc
""",
    ]


WATER_CONTRACT = "1234567890"


def water_bill(first=False, contract=WATER_CONTRACT, with_waste=True):
    """Return the pages of a water bill as Hera prints it from 2025 (made-up figures).

    Args:
        contract: The contract code printed on the bill.
        first: The first bill of a contract, with nothing to net out; otherwise it deducts
            the previous estimate.
        with_waste: Followed by a waste (TARI) bill with its own contract and total.
    """
    deduct_eur = "" if first else "Acconti precedenti riportati in detrazione\n-6,59 €\n"
    deduct_mc = "" if first else "Consumi detratti già fatturati in acconto\n-3,000 mc\n"
    total, vat_base, vat = ("44,11", "40,10", "4,01") if first else ("46,99", "42,72", "4,27")
    fixed, aqueduct, sewer, treatment, equalisation, leaks = (
        ("2,62", "14,15", "5,89", "14,15", "2,01", "1,28")
        if first
        else ("3,58", "17,28", "7,20", "17,28", "2,49", "1,48")
    )
    measured = (
        "Consumo rilevato dal 01.07.2025 al 10.08.2025 (41 giorni)\n15,000 mc\n"
        if first
        else "Consumo rilevato dal 11.08.2025 al 29.09.2025 (50 giorni)\n16,000 mc\n"
    )
    estimated = (
        "Consumo stimato dal 11.08.2025 al 21.08.2025 (11 giorni)\n3,000 mc\n"
        if first
        else "Consumo stimato dal 30.09.2025 al 20.10.2025 (21 giorni)\n6,000 mc\n"
    )
    billed = "18,000" if first else "19,000"
    pages = [
        "Gentile cliente,\nla bolletta del servizio idrico integrato: acqua fognature e depurazione\n",
        f"""Data emissione {"27.08.2025" if first else "24.10.2025"}
Codice contratto: {contract}
Tariffa: Uso domestico residente
Riepilogo quota fissa
{fixed} €
Riepilogo quota acquedotto
{aqueduct} €
Riepilogo quota fognatura
{sewer} €
Riepilogo quota depurazione
{treatment} €
Riepilogo oneri perequazione
{equalisation} €
{deduct_eur}Riepilogo quota adesione fondo fughe
{leaks} €
IVA 10%  su imponibile {vat_base} €
{vat} €
Totale contratto
{total} €
Sintesi consumi fatturati
{measured}{deduct_mc}{estimated}Consumo fatturato (metri cubi)
{billed} mc
""",
    ]
    if with_waste:
        pages.append("""Tariffa rifiuti (TARI)
Codice contratto: 9876543210
IVA 10%  su imponibile 50,00 €
5,00 €
Totale contratto
55,00 €
""")
    return pages


def gas_bill(start="01.01.2025", end="28.02.2025", smc="80", materia="60,00", totale="99,00", pdr=PDR, combined=False):
    """Return the text of a made-up legacy gas bill page."""
    transport = (
        "Spesa per il trasporto, la gestione del contatore ed oneri di sistema\n15,00 €"
        if combined
        else "Spesa per il trasporto e la gestione del contatore\n10,00 €\nSpesa per oneri di sistema\n5,00 €"
    )
    return f"""Bolletta gas
Periodo: dal {start} al {end}
PDR (Punto di riconsegna): {pdr}
Spesa per la materia gas naturale
{materia} €
{transport}
Totale imposte e IVA
24,00 €
Totale bolletta/contratto
{totale} €
Consumo fatturato (Standard metri cubi)
{smc} Smc
> Segue fattura elettronica Hera Comm
n. 400000000002 del 10.03.2025
"""


GAS_PAGE = gas_bill()


def make_pdf(path: Path, pages: list[str]) -> Path:
    """Write a PDF whose pages carry exactly these lines of text."""
    doc = pymupdf.open()
    for text in pages:
        page = doc.new_page()
        # china-s is a built-in font that has the € and ’ glyphs
        page.insert_text((40, 60), text, fontname="china-s", fontsize=9)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)
    return path


def flat_bill(start: date, end: date, kwh_per_day=10.0, eur_per_day=2.0, pod=POD) -> str:
    """A legacy bill with a constant daily consumption and cost."""
    days = (end - start).days + 1
    eur = f"{eur_per_day * days:.2f}".replace(".", ",")
    materia = f"{eur_per_day * days / 2:.2f}".replace(".", ",")
    kwh = f"{kwh_per_day * days:g}".replace(".", ",")
    return legacy_bill(
        start=f"{start:%d.%m.%Y}",
        end=f"{end:%d.%m.%Y}",
        f1="0",
        f23=kwh,
        total_kwh=kwh,
        materia=materia,
        totale=eur,
        pod=pod,
    )


@pytest.fixture
def data(tmp_path) -> DataDir:
    """Return a data folder in the test's temporary directory."""
    return DataDir(tmp_path / "data")


@pytest.fixture
def conn(data):
    """Yield a connection to a new, migrated database in the data folder."""
    connection = Database.open(data.db_path).conn
    yield connection
    connection.close()


def import_bills(conn, data: DataDir, folder: Path, bills: list[str]):
    """Write one single-page PDF per bill text and import them all."""
    from hera_analyzer.analysis import DailyUsage
    from hera_analyzer.importer import Importer

    for index, text in enumerate(bills):
        make_pdf(folder / f"bill{index:02d}.pdf", [text])
    report = Importer(conn, data).import_paths([folder])
    DailyUsage(conn).rebuild()
    return report
