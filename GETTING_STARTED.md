# Getting started

For people who have not used a terminal before. You don't need to write code, only copy a few commands. The first time takes about half an hour, most of it installing.

## 1. Install Python

Download it from <https://www.python.org/downloads/> and run the installer.

**Windows:** on the first screen of the installer, tick the box that adds Python to PATH.

## 2. Download the tool

On the [project page](https://github.com/waleedsoil/hsi_pipeline), click the green **Code** button, then **Download ZIP**. Unzip it. You get a folder called `hsi_pipeline-main`.

## 3. Open a terminal in that folder

**Mac:** press Cmd + Space, type `Terminal` and press Enter. Type `cd` and a space, drag the folder onto the window and press Enter.

**Windows:** open the folder in File Explorer, click the address bar, type `cmd` and press Enter.

## 4. Install what the tool needs

Mac:

```
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Windows:

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

The start of the line now shows `(.venv)`. You install only once, but **every time you open a new terminal, repeat step 3 and the `activate` line**.

## 5. Test it

These commands make four artificial scans and analyse them:

```
python Scripts/generate_synthetic_hsi.py --out ./data --plants 4
python hsi_pipeline.py --input ./data --output ./results
```

The last line should say `Run complete: 4/4 processed successfully.` Open the new `Run_...` folder in `results` and look at `HSI_Factorial_Dashboard.xlsx`.

Then delete the four test plants from `data`, so they don't end up among your own scans.

## 6. Add your scans

Copy your Specim IQ scan folders into `data`. They can stay as the camera saved them, with a `capture` folder inside:

```
data/
  Sample01/
    capture/
      Sample01.hdr
      Sample01.raw
      DARKREF_Sample01.hdr and .raw
      WHITEREF_Sample01.hdr and .raw
  Sample02/
    capture/
      ...
```

If none of your scans has a `capture` folder, put the `.hdr` and `.raw` files directly into `Sample01`, `Sample02` and so on.

The DARKREF and WHITEREF files are the dark and white references. The tool runs without them, but the values are then only rough and can't be compared with calibrated scans.

## 7. List your treatments

Skip this step if your experiment has no treatments.

In Excel, make a table with a `filename` column that has the exact names of your scan folders, and one column for each factor:

| filename | Water | Fertilizer |
|---|---|---|
| Sample01 | Low | Low |
| Sample02 | Low | High |
| Sample03 | High | Low |
| Sample04 | High | High |

Save it as `design.xlsx` in the tool's folder, next to `hsi_pipeline.py`. You can use your own factor names and as many factors as you need.

## 8. Run it

With treatments:

```
python hsi_pipeline.py --input ./data --output ./results --metadata design.xlsx
```

Without:

```
python hsi_pipeline.py --input ./data --output ./results
```

Near the top it says `Discovered N capture(s)`. Check that N is the number of your scans.

## 9. Look at the results

Every run makes a new folder in `results`. Start with these:

1. **The pictures in `visuals`.** Each shows which pixels were taken as plant. If the mask is wrong, the numbers are wrong too.
2. **`HSI_Factorial_Dashboard.xlsx`.** `Tidy_Data` has all values, `Summary_Stats` has the mean and spread per treatment with a chart. `Dashboard_Guide` explains how to build a chart with filter buttons in Excel.

The [README](README.md#results) lists all the files.

## If something goes wrong

| Problem | What to do |
|---|---|
| `python` or `python3` not found | Mac: use `python3` for the first line of step 4. Windows: run the installer again and tick the PATH box. |
| `No module named ...` | Run the `activate` line from step 4 again. |
| `No captures found` | `--input` must be the folder that contains your scan folders, not one scan. |
| Some scans are missing | Some have a `capture` folder and some don't. Use one layout for all. |
| `No valid plant pixels found` | The plant is too small, dark or yellow for the default limits. Add `--ndvi-threshold 0.15` or `--min-plant-area-px 100` and check the mask. |
| Treatments show as `Unspecified` | The names in `filename` don't match the folder names exactly. |

If you are stuck, [open an issue](https://github.com/waleedsoil/hsi_pipeline/issues) and paste the last lines from the terminal.

## Using the browser instead

Do steps 1 to 4, then:

```
pip install -r requirements-ui.txt
streamlit run app.py
```

A page opens in your browser. On the first tab, enter your data folder, fill in the treatments and click **Run analysis**. The second tab shows the charts. To stop, press Ctrl + C in the terminal.
