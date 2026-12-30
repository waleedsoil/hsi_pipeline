# HSI Analyzer

Turns Specim IQ hyperspectral scans of plants into vegetation indices. For every scan it calibrates the cube with the dark and white references, finds the plant, averages its spectrum and calculates NDVI, GDVI, GNDVI and red-edge NDVI. The results come as Excel workbooks, CSV files and one diagnostic picture per scan.

There are two ways to run it: from the terminal (`hsi_pipeline.py`) or in the browser (`app.py`). If you have never used a terminal, follow [GETTING_STARTED.md](GETTING_STARTED.md) instead of this page.

## Install

Needs Python 3.10 or newer.

```bash
git clone https://github.com/waleedsoil/hsi_pipeline.git
cd hsi_pipeline
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

On Windows, type `python` instead of `python3`.

## Try it without data

The first command writes four made-up plants to `data/`, the second analyses them.

```bash
python Scripts/generate_synthetic_hsi.py --out ./data --plants 4
python hsi_pipeline.py --input ./data --output ./results
```

The log should end with `Run complete: 4/4 processed successfully.` An example of the output is in [`examples/`](examples/).

## Your own scans

Specim IQ folders work as they are:

```
data/
  Plant_A/
    capture/
      Plant_A.hdr            must list the wavelengths
      Plant_A.raw
      DARKREF_Plant_A.hdr    optional, with its .raw
      WHITEREF_Plant_A.hdr   optional, with its .raw
```

The scan is named after the folder that contains `capture`. If there is no `capture` folder anywhere, the tool looks for `.hdr` files directly inside each scan folder (`data/412/412.hdr`). Don't mix the two layouts in one run: as soon as one `capture` folder exists, scans without one are skipped.

Record both references if you can. Without them the whole cube is divided by a single number, which does not correct for the lamp or the sensor. The indices change (synthetic Plant_A: NDVI 0.690 with references, 0.658 without), so don't compare calibrated and uncalibrated scans.

If a scan can't be read, the run carries on with the others and lists the problem in `failed_plants.csv`.

## Treatments

To group scans by treatment, make a table with a `filename` column (the scan names) and one column per factor:

```csv
filename,Water,Fertilizer
Plant_A,Low,Low
Plant_B,Low,High
```

```bash
python hsi_pipeline.py -i ./data -o ./results -m design.csv
```

CSV and Excel files both work, with any number of factors. Two examples are in `configs/`. If the treatments are part of the folder names, `factorial.filename_pattern` in the config can read them from there.

## Options

| Option | What it does |
|---|---|
| `-i`, `--input` | Folder with the scans |
| `-o`, `--output` | Where to write the results (default `results`) |
| `-m`, `--metadata` | Treatment table |
| `-c`, `--config` | Settings file, see `configs/config.yaml` |
| `--ndvi-threshold` | Lowest NDVI that counts as plant (default 0.25) |
| `--min-plant-area-px` | Smallest patch that counts as plant (default 500 pixels) |
| `--tile-size` | Pixels read at a time (default 256); smaller needs less memory |
| `--init-config` | Write a fresh settings file and stop |

An option on the command line wins over the settings file.

## Results

Each run gets its own folder, `results/Run_<number>_<date>_<time>/`:

| File | Content |
|---|---|
| `Master_Plant_Summary.csv` | The four indices for each scan |
| `Tidy_Long_Data.csv` | The same values, one per row, with treatments; for R or JASP |
| `HSI_Factorial_Dashboard.xlsx` | The same table, mean, SD and SEM per treatment, a chart, and steps for a pivot chart |
| `HSI_Complete_Analysis.xlsx` | Report workbook with summary, statistics, charts and run settings |
| `<scan>_spectral_profile.csv` | Mean spectrum and standard deviation |
| `visuals/` | Per scan: colour image, plant mask, spectrum and index map |
| `Final_Visualizations.png` | All scans in one figure |
| `Run_Interpretation_Report.md` | The results as text |
| `pipeline_log.txt`, `executed_script.py` | Log and a copy of the code that ran |

The report workbook stores your computer's name and the input path. Remove them before you share it.

## How the values are calculated

| Index | Formula |
|---|---|
| NDVI | (NIR − Red) / (NIR + Red) |
| GDVI | NIR − Green |
| GNDVI | (NIR − Green) / (NIR + Green) |
| Red-edge NDVI | (NIR − Red edge) / (NIR + Red edge) |

The bands are 795–805 nm (NIR), 670–680 nm (red), 545–555 nm (green) and 715–725 nm (red edge). Change them in the config for another sensor.

A pixel counts as plant if it is greener than it is red, bright in the near infrared and above the NDVI threshold. Small patches are then removed. Check the mask in `visuals/` before you trust the numbers, especially with yellow or dry leaves, which can fail the green test.

The workbooks also give a health score from 0 to 100 and labels such as "Moderate Stress". The score is a weighted sum of the four indices. Its weights and limits are defaults, not fitted to measured plant stress. Use it to sort scans, not as a result.

## Browser app

```bash
pip install -r requirements-ui.txt
streamlit run app.py
```

It runs the same analysis with a form for the folders and treatments, and shows the results as filterable charts.

## Licence

[MIT](LICENSE)
