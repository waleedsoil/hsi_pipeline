# Getting Started — A Beginner's Guide

Welcome! This guide takes you from zero to a finished, interactive dashboard of
your hyperspectral plant data — even if you have never used a command line
before. You will not write any code. You only copy and paste a few commands.

**Time needed:** about 20–30 minutes the first time. After that, analysing a new
experiment takes one command.

> ### Prefer buttons to typing commands?
> This project also has a **point-and-click app** — a dashboard that opens in
> your web browser with folder pickers, dropdowns, a Run button, and interactive
> charts, so you never touch the command line or Excel. Jump to
> **[Option B: the app](#option-b--the-point-and-click-app)** at the bottom if
> that sounds better. (You still do Steps 1–4 once to install things.)


---

## What this tool does

You point it at a folder of hyperspectral scans and one small spreadsheet
describing your experiment. It calibrates each scan, finds the plant in the
image, measures vegetation health indices (NDVI and others), and builds:

- an **Excel dashboard** you can filter by clicking (e.g. show only "high water"),
- a **summary table** of averages per treatment, with a chart,
- a **diagnostic picture** of each scan, and
- a **plain-language report**.

It works for 2-factor, 3-factor, or any experimental design.

---

## What you need

- A computer (Windows or Mac).
- Your hyperspectral scans as Specim IQ **ENVI files** — a `.hdr` header and a
  `.raw` cube for each scan.
- **No data yet?** No problem. Step 5 shows you how to create fake test scans so
  you can try the whole thing first.

---

## Step 1 — Install Python

Python is the free language this tool runs on.

1. Go to <https://www.python.org/downloads/> and click the big yellow **Download
   Python** button, then run the installer.
2. **Windows only:** on the very first installer screen, tick **"Add Python to
   PATH"** before clicking Install. (This one checkbox saves a lot of pain.)
3. To confirm it worked, open a terminal (Step 3) and type `python3 --version`
   on Mac, or `python --version` on Windows. You should see a version number
   like `Python 3.12.4`.

---

## Step 2 — Download the code

1. On the project's GitHub page, click the green **Code** button, then
   **Download ZIP**.
2. Unzip it (double-click on Mac; right-click → Extract All on Windows). You get
   a folder named `hsi-analyzer` containing `hsi_pipeline.py` and some others.

(If you happen to know Git, `git clone <repo-url>` does the same thing.)

---

## Step 3 — Open a terminal *in that folder*

A "terminal" is just a window where you type commands.

- **Mac:** press `Cmd + Space`, type `Terminal`, press Enter. Then type `cd `
  (with a space after it) and **drag the `hsi-analyzer` folder onto the window**
  to paste its location, then press Enter.
- **Windows:** open the `hsi-analyzer` folder in File Explorer, click the white
  address bar at the top, type `cmd`, and press Enter.

You are now "inside" the folder in the terminal.

---

## Step 4 — Install the tool's building blocks

Type this and press Enter (**Mac users: use `pip3`**):

```
pip install -r requirements.txt
```

Wait a minute or two while it downloads. If you see an error mentioning
**"externally-managed-environment"**, run these lines first, then repeat the
line above:

```
python3 -m venv .venv
source .venv/bin/activate      # Mac
.venv\Scripts\activate         # Windows (run this instead of the line above)
```

---

## Step 5 — Try it on test data first (recommended)

Prove everything works *before* using your real scans. These two commands make
fake scans and then analyse them (**Mac: use `python3`**):

```
python scripts/generate_synthetic_hsi.py --out ./data --plants 4
python hsi_pipeline.py --input ./data --output ./results
```

When it finishes, open the newest folder inside `results/` and double-click
`HSI_Factorial_Dashboard.xlsx`. If you see data there, the tool is installed
correctly and you are ready for your own scans.

---

## Step 6 — Arrange your own data

Put each scan in its own folder. **Both** of these layouts work:

**Layout A — a `capture` sub-folder per scan** (the standard Specim IQ export):

```
data/
  Sample01/
    capture/
      Sample01.hdr
      Sample01.raw
      DARKREF_Sample01.hdr   (optional)
      DARKREF_Sample01.raw   (optional)
      WHITEREF_Sample01.hdr  (optional)
      WHITEREF_Sample01.raw  (optional)
  Sample02/
    capture/ ...
```

**Layout B — the files directly inside each scan folder:**

```
data/
  Sample01/
    Sample01.hdr
    Sample01.raw
  Sample02/
    Sample02.hdr
    Sample02.raw
```

The white/dark **reference** files are optional. If they are present the tool
does a proper radiometric calibration; if not, it falls back sensibly and warns
you in the log.

---

## Step 7 — Describe your experiment (`design.csv`)

This is how the tool knows which scan received which treatment.

Make a spreadsheet (in Excel, Numbers, or Google Sheets) with a **`filename`**
column that matches your scan folder names, plus **one column per factor** you
varied. Then save it as a **CSV** file called `design.csv`.

Example — a 2-factor experiment (Water × Fertilizer):

```
filename,Water,Fertilizer
Sample01,Low,Low
Sample02,Low,High
Sample03,High,Low
Sample04,High,High
```

- Any number of factors works. For a 3-factor design, just add another column
  (e.g. `Light`).
- Name the columns and levels whatever your real treatments are.
- Two ready-made examples live in the `configs/` folder.

**No designed treatments?** Skip this step. Just leave off the `--metadata` part
in Step 8, and you will still get every measurement — only without the
treatment grouping.

---

## Step 8 — Run it on your data

```
python hsi_pipeline.py --input ./data --output ./results --metadata design.csv
```

Watch the log for **`Discovered N capture(s)`** (N should match your number of
scans) and, at the end, **`Run complete`**.

---

## Step 9 — Look at your results

Open the newest `Run_...` folder inside `results/`:

| File | What it is |
|------|-----------|
| `HSI_Factorial_Dashboard.xlsx` | Your tidy data + a **Summary_Stats** tab with averages and a chart. |
| `visuals/` | A diagnostic picture for each scan. |
| `Run_Interpretation_Report.md` | A plain-language summary you can read in any text app. |
| `HSI_Complete_Analysis.xlsx` | A detailed multi-sheet scientific report. |
| `Tidy_Long_Data.csv` | The same data as a plain spreadsheet. |

---

## Step 10 — Build the interactive dashboard (optional)

Inside `HSI_Factorial_Dashboard.xlsx`, click the **Dashboard_Guide** tab and
follow its three short steps. They add a **PivotChart** and **slicers** (clickable
filter buttons), turning the data into a point-and-click dashboard where you can
tick a treatment or a trait and watch the chart update.

To add next month's experiment: paste the new rows underneath the table in the
`Tidy_Data` tab (the table stretches to include them), then right-click the chart
and choose **Refresh**. Everything updates — no formulas to fix.

---

## Common problems

- **"Discovered 0 captures"** — the tool found no `.hdr` files. Re-check that your
  folders match Step 6, and that `--input` points at the folder that *contains*
  your scan folders (not at a single scan).
- **"externally-managed-environment"** — use the virtual-environment fix in Step 4.
- **`pip` or `python` not found** — on Mac use `pip3` / `python3`; on Windows,
  re-run the Python installer and tick "Add Python to PATH".
- **The Excel dashboard looks empty** — open it in Excel, Numbers, or LibreOffice
  (a real spreadsheet app), not a preview window.

---

## What this tool is (and isn't) built for

It is designed for **Specim IQ** and similar **VNIR reflectance** hyperspectral
cubes in **ENVI** format, for plant and vegetation analysis. If your sensor
exports ENVI files that include wavelength information, it should work — you may
just need to edit the band wavelengths in `configs/config.yaml` to match your
sensor's bands. It is not a general-purpose photo-editing tool.

Happy analysing! If something is unclear, open an "Issue" on the GitHub page and
describe what you tried and what happened.

---

## Option B — the point-and-click app

If you'd rather click buttons than type commands, use the browser dashboard. It
does everything the commands do — pick your data, describe your experiment, run
the analysis, and explore interactive charts — with no command line and no Excel.

You still need Python installed (Step 1) and the code downloaded (Step 2). Then:

1. **Open a terminal in the folder** (Step 3).
2. **Install the app's extras** (one time). Type (Mac users: `pip3`):
   ```
   pip install -r requirements-ui.txt
   ```
3. **Start the app.** Type:
   ```
   streamlit run app.py
   ```
   Your web browser opens automatically to the dashboard (if it doesn't, copy
   the `http://localhost:...` link it prints into your browser).

Inside the app:

- On **"1 · Run analysis"**: type or **Browse** to your data folder. The app
  lists the scans it found. Type your factor names (e.g. `Water, Fertilizer`),
  fill each scan's treatment in the little table, and click **▶ Run analysis**.
- On **"2 · Explore dashboard"**: pick a measurement from the dropdown, tick the
  treatments you want with the filter boxes, and the bar chart and summary table
  update instantly. There are download buttons if you ever *do* want the CSV or
  Excel file.

To stop the app, go back to the terminal and press `Ctrl + C`. To start it again
another day, just repeat step 3 (`streamlit run app.py`).

