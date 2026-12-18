# heracomm-invoice-analyzer

Household bill analyzer.
Developed for the [HERA Italian Utility](https://www.gruppohera.it/) bill format.
Right now it only deals with **electricity** expenses. Natural gas will be added later.

## Agent policy

Automated agent permissions and validation-command authorization are documented in [AGENTS.md](AGENTS.md).

## How to use 

1. Collect all bills you have in a single folder, in PDF format. 
The filenames do not matter and with the first Python script you will be able to do a bulk-rename.
This project only works with PDF files.

2. Install prerequisites with [uv](https://docs.astral.sh/uv/), which installs the pinned
Python (see `.python-version`; supported: 3.11 to 3.14) and the locked dependencies (`uv.lock`):

```
cd heracomm-invoice-analyzer
make venv          # same as: uv sync --locked
```

Shortcut: `make run FOLDER=<path-to-folder-with-all-bills>` runs steps 3 to 5 below in one go
and stops at the first failing step. Run `make test` to run the test suite.
For single steps, prefix the commands below with `uv run`.

3. Run the first step:

```
./step1_invoice_analyzer.py --output-csv <step1out.csv>  <path-to-folder-with-all-bills>
```

Cost lines that can't be found in a bill are left empty (and reported), never set to 0.

This step will produce a CSV file with all important data extracted from PDF files.
Check the CSV file and validate for at least a couple of rows that extracted data is valid.

4. Run second step, interpolation:

```
./step2_interpolate.py --input step1out.csv --output-csv step2out.csv
```

This step will produce another CSV file containing the data from step 1 interpolated so that
consumed energy is presented on a weekly-basis for all years where data is available.
Each bill is spread evenly over its days; where two bills cover the same days, the newer one wins
(the one with the later `data_emissione` if that column exists, otherwise the later end of period).
Each year has 52 weeks of 7 days counted from 1 January, so a week covers the same dates every
year; week 52 also takes 31 December (and 30 December in leap years).
Open the CSV file produced and try to check if it contains meaningful data.
E.g. sum all kWh consumed in a year and check the original PDF bill, the numbers won't be _identical_ but should be _close_ enough.

5. Run third step, data presentation layer:


```
./step3_create_html_page.py --input step2out.csv --output-html page.html
```

Open the HTML page produced and check it renders correctly in your browser.

And that's it :)

