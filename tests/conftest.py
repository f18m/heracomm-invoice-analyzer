from datetime import date
from pathlib import Path

import pymupdf
import pytest

from hera_analyzer.config import DataDir
from hera_analyzer.db import connect

# Hand-written text shaped like the two Hera electricity layouts the parser targets.
# Not taken from a real bill.


def legacy_bill(start="01.01.2025", end="28.02.2025", f1="120", f23="230", total_kwh="350",
                materia="61,25", trasporto="40,10", oneri="12,00", imposte="30,50", totale="143,85"):
    lines = [
        "Bolletta energia elettrica",
        f"Periodo: dal {start} al {end}",
        f"Consumo fatturato (Chilowatt orari) {f1} {f23} {total_kwh} kWh",
        f"Spesa per la materia energia {materia} €" if materia else "",
        f"Spesa per il trasporto e la gestione del contatore {trasporto} €" if trasporto else "",
        f"Spesa per oneri di sistema {oneri} €" if oneri else "",
        f"Totale imposte e IVA {imposte} €" if imposte else "",
        f"Totale bolletta/contratto {totale} €" if totale else "",
    ]
    return "\n".join(line for line in lines if line) + "\n"


def bill_2026(start="01.03.2026", end="30.04.2026"):
    return f"""Bolletta energia elettrica
Periodo oggetto di fatturazione: dal {start} al {end}
Consumo fatturato (Chilowatt orari) 100 200 300
Quota per consumi 300 kWh 90,00 €
Quota fissa e quota potenza 2 mesi 25,00 €
3 kW per 2 mesi 10,00 €
Accise e IVA 20,00 €
Totale bolletta 145,00 €
"""


GAS_PAGE = """Bolletta gas
Periodo: dal 01.01.2025 al 28.02.2025
Consumo fatturato 80 Smc
Totale bolletta/contratto 99,00 €
"""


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


def flat_bill(start: date, end: date, kwh_per_day=10.0, eur_per_day=2.0) -> str:
    """A legacy bill with a constant daily consumption and cost."""
    days = (end - start).days + 1
    eur = f"{eur_per_day * days:.2f}".replace(".", ",")
    materia = f"{eur_per_day * days / 2:.2f}".replace(".", ",")
    kwh = f"{kwh_per_day * days:g}".replace(".", ",")
    return legacy_bill(start=f"{start:%d.%m.%Y}", end=f"{end:%d.%m.%Y}", f1="0", f23=kwh, total_kwh=kwh,
                       materia=materia, totale=eur)


@pytest.fixture
def data(tmp_path) -> DataDir:
    return DataDir(tmp_path / "data")


@pytest.fixture
def conn(data):
    connection = connect(data.db_path)
    yield connection
    connection.close()


def import_bills(conn, data: DataDir, folder: Path, bills: list[str]):
    """Write one single-page PDF per bill text and import them all."""
    from hera_analyzer.analysis import rebuild_daily_usage
    from hera_analyzer.importer import import_paths

    for index, text in enumerate(bills):
        make_pdf(folder / f"bill{index:02d}.pdf", [text])
    report = import_paths(conn, data, [folder])
    rebuild_daily_usage(conn)
    return report
