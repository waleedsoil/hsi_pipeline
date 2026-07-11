"""HSI Analyzer - browser dashboard (Streamlit).

A point-and-click front end for the hyperspectral pipeline. No command line, no
Excel: choose your data folder, describe your experiment in a small table, press
Run, then explore interactive charts with dropdowns and filters.

Launch it with::

    streamlit run app.py

The heavy lifting is delegated to the already-validated ``hsi_pipeline`` module,
so this file only handles the interface and a little data shaping. The plain
functions below (``discover_scan_ids``, ``run_pipeline``, ``load_tidy``,
``compute_view``) contain no Streamlit calls and are unit-testable on their own.
"""
from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd

import hsi_pipeline as hp

# Columns that are never experimental factors in the tidy table.
_NON_FACTOR = {"filename", "trait", "trait_value", "factor_combo"}


# =============================================================================
# Pure logic (no Streamlit) - safe to import and unit-test
# =============================================================================
def discover_scan_ids(data_dir: Path) -> List[str]:
    """Return the sorted scan ids found under ``data_dir`` (empty on any error)."""
    try:
        records = hp.discover_captures(Path(data_dir), hp.PipelineConfig())
    except Exception:
        return []
    return sorted({r.plant_id for r in records})


def latest_run(output_dir: Path) -> Optional[Path]:
    """Return the most recent ``Run_*`` directory under ``output_dir``, or None."""
    output_dir = Path(output_dir)
    runs = sorted(output_dir.glob("Run_*")) if output_dir.exists() else []
    return runs[-1] if runs else None


def _design_has_values(design_df: Optional[pd.DataFrame]) -> bool:
    """True if the design table carries at least one non-empty factor value."""
    if design_df is None or design_df.empty:
        return False
    factor_cols = [c for c in design_df.columns if c != "filename"]
    if not factor_cols:
        return False
    vals = design_df[factor_cols].replace("", pd.NA)
    return not vals.isna().all().all()


def run_pipeline(data_dir: Path, output_dir: Path,
                 design_df: Optional[pd.DataFrame] = None,
                 ndvi_threshold: Optional[float] = None,
                 tile_size: Optional[int] = None) -> Path:
    """Run the full pipeline and return the created run directory.

    A design table, if it has values, is written to a temporary CSV and passed
    through as the factor metadata. Config knobs from the sidebar are applied on
    top of the defaults.

    Parameters
    ----------
    data_dir, output_dir : Path
        Input dataset root and output parent directory.
    design_df : pandas.DataFrame or None
        Optional ``filename`` + factor-columns table from the UI.
    ndvi_threshold : float or None
        Optional segmentation-threshold override.
    tile_size : int or None
        Optional streaming tile-size override.

    Returns
    -------
    Path
        The timestamped run directory that was created.
    """
    config = hp.PipelineConfig()
    if ndvi_threshold is not None:
        config.segmentation.ndvi_threshold = float(ndvi_threshold)
    if tile_size is not None:
        config.processing.tile_size = int(tile_size)

    meta_path: Optional[Path] = None
    if _design_has_values(design_df):
        tmp_dir = Path(tempfile.mkdtemp(prefix="hsi_design_"))
        meta_path = tmp_dir / "design.csv"
        design_df.to_csv(meta_path, index=False)

    hp.configure_logging(None, level="INFO")
    return hp.HSIPipeline(config).run(Path(data_dir), Path(output_dir),
                                      metadata_path=meta_path)


def load_tidy(run_dir: Path) -> Optional[pd.DataFrame]:
    """Load a run's tidy long data, or None if it isn't there."""
    path = Path(run_dir) / "Tidy_Long_Data.csv"
    if not path.is_file():
        return None
    return pd.read_csv(path)


def factor_columns(tidy: pd.DataFrame) -> List[str]:
    """Return the experimental-factor column names present in a tidy table."""
    return [c for c in tidy.columns if c not in _NON_FACTOR]


def compute_view(tidy: pd.DataFrame, trait: str,
                 factor_filters: Dict[str, List[str]]
                 ) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Filter to one trait + chosen factor levels and aggregate for charting.

    Parameters
    ----------
    tidy : pandas.DataFrame
        The tidy long data (``filename``, factors, ``trait``, ``trait_value`` ...).
    trait : str
        The trait to display.
    factor_filters : dict of {str: list of str}
        Selected levels to keep for each factor column.

    Returns
    -------
    agg : pandas.DataFrame
        Grouped mean/std/n (+ ymin/ymax) per group, ready for a bar chart.
    filtered : pandas.DataFrame
        The filtered row-level data behind the chart.
    """
    filtered = tidy[tidy["trait"] == trait].copy()
    for col, keep in factor_filters.items():
        if keep is not None and col in filtered.columns:
            filtered = filtered[filtered[col].isin(keep)]

    facs = [c for c in factor_columns(tidy) if c in filtered.columns]
    group = "factor_combo" if ("factor_combo" in filtered.columns and facs) else "filename"

    if filtered.empty:
        agg = pd.DataFrame(columns=[group, "mean", "std", "n", "ymin", "ymax"])
        return agg, filtered

    agg = (filtered.groupby(group)["trait_value"]
           .agg(mean="mean", std="std", n="count").reset_index())
    agg["std"] = agg["std"].fillna(0.0)
    agg["ymin"] = agg["mean"] - agg["std"]
    agg["ymax"] = agg["mean"] + agg["std"]
    for col in ("mean", "std", "ymin", "ymax"):
        agg[col] = agg[col].round(4)
    return agg.sort_values("mean", ascending=False).reset_index(drop=True), filtered


# =============================================================================
# User interface (Streamlit) - only runs under `streamlit run`
# =============================================================================
def main() -> None:  # pragma: no cover  (exercised via AppTest, not unit tests)
    import altair as alt
    import streamlit as st

    st.set_page_config(page_title="HSI Analyzer", page_icon="\U0001F33F", layout="wide")
    ss = st.session_state
    ss.setdefault("run_dir", None)

    # -- sidebar: advanced settings --------------------------------------
    with st.sidebar:
        st.header("Settings")
        st.caption("Sensible defaults - only touch these if you know you need to.")
        ndvi_threshold = st.slider("Plant-detection sensitivity (NDVI threshold)",
                                   0.0, 0.6, 0.25, 0.01,
                                   help="Lower = keeps more pixels as 'plant'.")
        tile_size = st.select_slider("Memory tile size (px)",
                                     options=[128, 256, 512, 1024], value=256,
                                     help="Smaller uses less memory; larger is faster.")
        st.divider()
        st.caption("Built on the hsi_pipeline engine. Nothing here needs Excel.")

    st.title("\U0001F33F HSI Analyzer")
    st.caption("Point it at your scans, describe your experiment, and explore the "
               "results - no command line, no Excel.")

    tab_run, tab_explore = st.tabs(["1 \u00b7 Run analysis", "2 \u00b7 Explore dashboard"])

    # -- TAB 1: RUN ------------------------------------------------------
    with tab_run:
        c1, c2 = st.columns(2)
        with c1:
            data_dir = st.text_input(
                "Data folder (the folder that contains your scan folders)",
                value=str(Path.home() / "Downloads" / "HSI"), key="data_dir")
            if st.button("\U0001F4C1 Browse\u2026", key="browse_data"):
                picked = _browse_folder()
                if picked:
                    ss["data_dir"] = picked
                    st.rerun()
        with c2:
            out_dir = st.text_input(
                "Results folder (where output is saved)",
                value=str(Path.home() / "Downloads" / "HSI_results"), key="out_dir")

        scans = discover_scan_ids(Path(data_dir)) if data_dir else []
        if data_dir and not scans:
            st.warning("No scans found here yet. The path should point at the folder "
                       "that *contains* your scan folders (e.g. the one holding 412, 413).")
        elif scans:
            st.success(f"Found {len(scans)} scan(s): {', '.join(scans)}")

            st.markdown("**Describe your experiment** (optional).")
            names_raw = st.text_input(
                "Your factor names, comma-separated (leave blank if none)",
                value="Water, Fertilizer", key="factor_names")
            factor_names = [n.strip() for n in names_raw.split(",") if n.strip()]

            design_df = None
            if factor_names:
                template = pd.DataFrame({"filename": scans})
                for n in factor_names:
                    template[n] = ""
                st.caption("Fill in each scan's treatment level:")
                design_df = st.data_editor(template, num_rows="fixed",
                                           use_container_width=True, key="design_editor")

            uploaded = st.file_uploader("\u2026or upload a ready-made design.csv instead",
                                        type=["csv"], key="design_upload")
            if uploaded is not None:
                design_df = pd.read_csv(uploaded)

            if st.button("\u25B6 Run analysis", type="primary", key="run_btn"):
                with st.spinner("Analysing scans\u2026 this can take a minute."):
                    try:
                        run_dir = run_pipeline(Path(data_dir), Path(out_dir), design_df,
                                               ndvi_threshold=ndvi_threshold,
                                               tile_size=tile_size)
                        ss["run_dir"] = str(run_dir)
                    except Exception as exc:
                        st.error(f"Something went wrong: {exc}")
                        run_dir = None
                if ss["run_dir"]:
                    st.success(f"Done. Results saved to: {ss['run_dir']}")
                    st.info("Open the **Explore dashboard** tab above to see your charts.")

    # -- TAB 2: EXPLORE --------------------------------------------------
    with tab_explore:
        run_dir = Path(ss["run_dir"]) if ss.get("run_dir") else latest_run(Path(out_dir))
        tidy = load_tidy(run_dir) if run_dir else None

        if tidy is None or tidy.empty:
            st.info("Run an analysis on the first tab, then come back here. "
                    "(Or point the Results folder at a previous run.)")
        else:
            st.caption(f"Showing results from: {run_dir.name}")
            traits = sorted(tidy["trait"].unique())
            default_ix = traits.index("NDVI") if "NDVI" in traits else 0
            trait = st.selectbox("Measurement to show", traits, index=default_ix,
                                 key="trait_pick")

            facs = factor_columns(tidy)
            filters: Dict[str, List[str]] = {}
            if facs:
                st.markdown("**Filter by treatment:**")
                fcols = st.columns(len(facs))
                for i, fc in enumerate(facs):
                    opts = sorted(tidy[fc].dropna().unique().tolist())
                    filters[fc] = fcols[i].multiselect(fc, opts, default=opts,
                                                       key=f"filter_{fc}")

            agg, filtered = compute_view(tidy, trait, filters)
            group = agg.columns[0] if not agg.empty else "filename"

            if agg.empty:
                st.warning("No data matches those filters - widen your selection.")
            else:
                m1, m2, m3 = st.columns(3)
                m1.metric(f"Average {trait}", f"{filtered['trait_value'].mean():.3f}")
                m2.metric("Groups shown", f"{len(agg)}")
                m3.metric("Scans included", f"{filtered['filename'].nunique()}")

                bars = alt.Chart(agg).mark_bar(color="#4E79A7").encode(
                    x=alt.X(f"{group}:N", sort="-y", title=group.replace("_", " ").title()),
                    y=alt.Y("mean:Q", title=f"Mean {trait}"),
                    tooltip=[group, "mean", "std", "n"])
                err = alt.Chart(agg).mark_rule(color="#333").encode(
                    x=alt.X(f"{group}:N", sort="-y"), y="ymin:Q", y2="ymax:Q")
                st.altair_chart((bars + err).properties(height=420),
                                use_container_width=True)

                st.markdown("**Summary table** (mean \u00b1 SD, n per group)")
                st.dataframe(agg, use_container_width=True, hide_index=True)

                d1, d2 = st.columns(2)
                d1.download_button("\u2B07 Download this view (CSV)",
                                   filtered.to_csv(index=False).encode(),
                                   file_name=f"{trait}_view.csv", mime="text/csv")
                excel = run_dir / "HSI_Factorial_Dashboard.xlsx"
                if excel.is_file():
                    d2.download_button("\u2B07 Download full Excel workbook",
                                       excel.read_bytes(), file_name=excel.name,
                                       mime="application/vnd.openxmlformats-officedocument"
                                            ".spreadsheetml.sheet")

            imgs = sorted((run_dir / "visuals").rglob("*.png")) if run_dir else []
            if imgs:
                with st.expander(f"Per-scan diagnostic images ({len(imgs)})"):
                    for p in imgs:
                        st.image(str(p), caption=p.parent.name, use_container_width=True)


def _browse_folder() -> Optional[str]:  # pragma: no cover
    """Open a native folder picker (local desktop only). Returns a path or None."""
    try:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        path = filedialog.askdirectory()
        root.destroy()
        return path or None
    except Exception:
        return None


if __name__ == "__main__":
    main()
