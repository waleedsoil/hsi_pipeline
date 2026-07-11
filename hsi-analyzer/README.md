# HSI Analyzer

A robust, portable command-line tool for analysing **Specim IQ hyperspectral
plant captures**. Point it at a folder of captures, run one command, and get
back calibrated vegetation indices, per-plant diagnostic figures, a master
dashboard, a Markdown report, and a multi-sheet Excel workbook.

> **New to this / never used a terminal?** Start with
> **[GETTING_STARTED.md](GETTING_STARTED.md)** — a step-by-step guide written for
> absolute beginners (Windows & Mac). Released under the MIT License.
>
> **Prefer buttons to commands?** There's a browser-based **point-and-click app**
> (`app.py`) with folder pickers, dropdowns, a Run button, and interactive charts —
> no command line, no Excel. Install with `pip install -r requirements-ui.txt`, then
> run `streamlit run app.py`.


The pipeline discovers capture folders, radiometrically calibrates each cube
against its dark/white references, segments plant tissue, extracts mean canopy
spectra, and computes NDVI, GDVI, GNDVI, and Red-Edge NDVI — all while
streaming the cube in spatial tiles so memory stays flat regardless of cube
size.

---

## Highlights

- **Zero code edits to run.** Every path and parameter is a CLI flag or a YAML
  value. Clone, install, point at your data, go.
- **Memory-safe.** Cubes are read in tiles via the `spectral` library's
  memory-mapped `read_subregion` / `read_bands`. Peak RAM scales with a single
  tile, not the whole cube. Mean/standard-deviation spectra are accumulated
  with running sums in float64.
- **Fails gracefully, per plant.** A missing `.hdr`, a truncated `.raw`, or a
  stripped wavelength axis fails *that plant only* — the traceback is logged,
  the plant is written to `failed_plants.csv`, and the batch continues.
- **Reference-less fallback.** If dark/white references are missing, the tool
  normalises by a single global scalar (which preserves inter-band ratios and
  therefore keeps NDVI valid) rather than per-band, and warns you in the log.
- **Reproducible.** Every run is timestamped, the exact executed script is
  archived alongside the outputs, and run metadata (config, versions, counts)
  is written into the workbook.
- **No proprietary data required to try it.** A synthetic Specim IQ generator
  is included (`scripts/generate_synthetic_hsi.py`).

---

## Repository layout

```
hsi-analyzer/
├── hsi_pipeline.py           # The pipeline (single-file, runnable as-is)
├── requirements.txt          # Pinned, validated dependencies
├── README.md
├── configs/
│   └── config.yaml           # Default configuration (regenerate any time)
├── scripts/
│   └── generate_synthetic_hsi.py   # Make test cubes — no real data needed
├── data/                     # (git-ignored) your input captures live here
│   └── <PlantID>/capture/    #   ENVI .hdr/.raw + DARKREF_*/WHITEREF_*
├── results/                  # (git-ignored) timestamped run outputs
│   └── Run_001_<timestamp>/
├── tests/                    # room for unit tests
└── hsi_analyzer/             # room for the split-out package (see below)
```

`data/` and `results/` should be in `.gitignore` — they hold large binaries
and generated artifacts, not source.

### Expected input structure

Each plant is a folder containing a `capture/` sub-folder with an ENVI cube and
(optionally) its references:

```
data/
  Plant_A/
    capture/
      Plant_A.hdr            # ENVI header (must list wavelengths)
      Plant_A.raw            # ENVI cube, shape (lines, samples, bands)
      DARKREF_Plant_A.hdr    # optional — dark reference
      DARKREF_Plant_A.raw
      WHITEREF_Plant_A.hdr   # optional — white reference
      WHITEREF_Plant_A.raw
```

The plant ID is taken from the folder path, so the tool works with any nesting
depth as long as a `capture` folder sits at the leaf. The `capture` token
itself is configurable (`capture_dir_token` in the YAML).

**No `capture` sub-folder?** The tool also handles a flat layout where cubes sit
directly inside their plant folders (common when captures are exported or
renamed by hand):

```
data/
  412/
    412.hdr
    412.raw
    DARKREF_412.hdr   # optional
    ...
  413/
    413.hdr
    ...
```

If no `capture` folder is found anywhere under the input, each folder that
directly holds a non-reference `.hdr` is treated as its own capture, keyed by
that folder's name (`412`, `413`, …). You don't have to restructure anything.

---

## Single-file design (and how it maps to a package)

The pipeline ships as one file for painless copying and running, but it is
written in clearly banded sections that map one-to-one onto a conventional
package. To grow this into a multi-module project, lift each band into its own
module under `hsi_analyzer/`:

| Section in `hsi_pipeline.py`         | Would become            | Responsibility                                   |
|--------------------------------------|-------------------------|--------------------------------------------------|
| Exceptions + dataclass config + logging | `config.py`          | `PipelineConfig` hierarchy, YAML load/dump        |
| I/O layer                            | `io.py`                 | capture discovery, cube/reference reads, tiling   |
| Analysis layer                       | `analysis.py`           | segmentation, streaming spectra, indices          |
| Reporting layer + Excel builder      | `reporting.py`          | figures, dashboard, Markdown, workbook            |
| Orchestration + `main()`             | `cli.py`                | `HSIPipeline`, the click entry point              |

The I/O layer never imports the reporting layer, and the analysis functions are
pure (cube handle in, arrays out), so the split is mechanical.

---

## Installation

Python 3.10+ recommended.

```bash
git clone <your-repo-url>
cd hsi-analyzer
python -m venv .venv && source .venv/bin/activate   # optional but recommended
pip install -r requirements.txt
```

---

## Quick start (with synthetic data)

No hyperspectral data on hand? Generate some:

```bash
# 4 synthetic plants of increasing vigour under ./data
python scripts/generate_synthetic_hsi.py --out ./data --plants 4

# Run the pipeline
python hsi_pipeline.py --input ./data --output ./results
```

Open the newest `results/Run_*/HSI_Complete_Analysis.xlsx` and the
`visuals/` folder to see the output.

---

## Usage

```bash
# Basic run
python hsi_pipeline.py --input ./data --output ./results

# Use a config file, override two parameters inline
python hsi_pipeline.py -i ./data -o ./out -c configs/config.yaml \
    --ndvi-threshold 0.3 --tile-size 512

# Write a fresh default config you can edit
python hsi_pipeline.py --init-config configs/config.yaml
```

Key flags (`--help` for the full list):

| Flag | Purpose |
|------|---------|
| `-i, --input` | Root folder of captures |
| `-o, --output` | Where run outputs go (default `results`) |
| `-c, --config` | YAML config; **CLI flags override its values** |
| `-m, --metadata` | Experiment-design table (CSV/Excel) of factor levels per scan |
| `--tile-size` | Tile edge in px — the memory/speed dial |
| `--ndvi-threshold` | Override segmentation NDVI cutoff |
| `--min-plant-area-px` | Override minimum plant blob size |
| `--log-level` | `DEBUG`/`INFO`/`WARNING`/`ERROR` |
| `--init-config` | Dump defaults and exit |
| `-V, --version` | Print version |

### Configuration precedence

`built-in defaults` → overridden by `--config` YAML → overridden by explicit
`CLI flags`. So a YAML file sets your project baseline, and one-off flags let
you experiment without editing it.

---

## What a run produces

Inside `results/Run_<n>_<timestamp>/`:

- `HSI_Complete_Analysis.xlsx` — 6 sheets: Executive Summary (with conditional
  formatting + links to each plant's figure), Scientific Conclusions, Spectral
  Statistics, Charts & Distributions, Run Metadata, and an Image Interpretation
  Guide.
- `HSI_Factorial_Dashboard.xlsx` — tidy long data as an Excel Table + Summary
  Stats + chart, the engine for your PivotChart dashboard (see below).
- `Tidy_Long_Data.csv` — the same tidy long-format data as a plain CSV.
- `Final_Visualizations.png` — the master multi-plant dashboard.
- `visuals/<PlantID>/<PlantID>_diagnostic_dashboard.png` — a 4-panel diagnostic
  per plant (pseudo-RGB, mask, mean spectrum, index bars).
- `Master_Plant_Summary.csv` and per-plant `*_spectral_profile.csv`.
- `Run_Interpretation_Report.md` — a plain-language write-up.
- `pipeline_log.txt` — the full run log.
- `executed_script.py` — the exact code that produced this run.
- `failed_plants.csv` — only if any capture failed, with the reason.

---

## Factorial designs & the interactive Excel dashboard

Every run also produces **`HSI_Factorial_Dashboard.xlsx`** — a tidy, long-format
data engine designed to drive an Excel PivotChart dashboard. It works for
2-factorial, 3-factorial, or any N-factor design.

**Give it your design with `-m/--metadata`.** Provide a CSV or Excel table whose
`filename` column matches each scan id (the plant folder name), plus one column
per experimental factor:

```csv
filename,Water,Fertilizer,Light
Plant_A,Low,Low,Shade
Plant_B,Low,Low,Sun
...
```

```bash
python hsi_pipeline.py -i ./data -o ./results -m configs/design_metadata_3factor_example.csv
```

The factor columns are auto-detected (or pin them with `factorial.factor_columns`
in the YAML). No metadata file? The dashboard is still built with
`filename / trait / trait_value`. No `filename` column handy? Set a
`factorial.filename_pattern` regex with named groups (e.g.
`(?P<Water>W\d)_(?P<Fert>F\d)`) to pull factors straight out of the scan ids.

The workbook contains:

- **`Tidy_Data`** — one row per scan × trait, formatted as an official **Excel
  Table** (`HSI_Data`) with banded rows and a colour scale. Because it's a
  Table, appended rows automatically flow into any PivotTable built on it.
- **`Summary_Stats`** — mean / SD / n / SEM per factor combination and trait, as
  a second Excel Table, next to a column chart with SD error bars.
- **`Dashboard_Guide`** — in-workbook steps for adding your PivotChart + slicers.

Two sample design files live in `configs/`
(`design_metadata_2factor_example.csv`, `design_metadata_3factor_example.csv`).



| Index | Formula | Reads on |
|-------|---------|----------|
| NDVI | (NIR − Red) / (NIR + Red) | canopy greenness / vigour |
| GDVI | NIR − Green | biomass proxy |
| GNDVI | (NIR − Green) / (NIR + Green) | chlorophyll sensitivity |
| Red-Edge NDVI | (NIR − RedEdge) / (NIR + RedEdge) | stress / senescence |

Band windows (in nm) are set in the config, and each is resolved to the nearest
actual band centre in the cube's wavelength axis, so the tool adapts to
different spectral samplings.

---

## Notes for contributors

- Third-party imports (`spectral`, `matplotlib`, `openpyxl`, `scipy`, `yaml`)
  are done lazily inside functions, so `--help` and `--init-config` stay
  instant and the module imports even if a heavy optional dep is absent.
- The custom exception hierarchy (`HSIError` → `ConfigError`, `CubeLoadError`,
  `ReferenceError`, `SegmentationError`) is what enables per-plant isolation;
  raise the specific type so the orchestrator can log and continue.
- Segmentation uses `scipy.ndimage` (not OpenCV) to keep installation
  cross-platform and lightweight.
