#!/usr/bin/env python3
"""Hyperspectral plant-health analysis pipeline (Specim IQ).

A memory-safe, configuration-driven command-line tool that discovers Specim IQ
capture folders, radiometrically calibrates each hyperspectral cube against its
dark/white references, segments plant tissue, extracts a mean canopy spectrum,
computes vegetation indices, and emits per-plant diagnostics, a master
dashboard, a Markdown report, and a multi-sheet Excel workbook.

Design goals
------------
* **Transferable** – no hard-coded paths; a ``pathlib``-based ``click`` CLI.
* **Memory-safe** – cubes are read in spatial tiles via ``spectral`` rather than
  materialised in RAM, so multi-gigabyte captures are processed with bounded
  memory.
* **Configurable** – every threshold lives in a :class:`PipelineConfig` that can
  be dumped to / loaded from YAML and overridden per-run on the CLI.
* **Robust** – structured logging, typed functions, and per-plant isolation so a
  single corrupt capture never aborts the batch.

The tool is deliberately kept in one file for portability; the section banners
map one-to-one onto the modular package layout described in the README
(``config.py`` / ``io.py`` / ``analysis.py`` / ``reporting.py`` / ``cli.py``).

Example
-------
    python hsi_pipeline.py --input ./data --output ./results
"""
from __future__ import annotations

import dataclasses
import gc
import logging
import sys
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
from numpy.typing import NDArray

__version__ = "2.0.0"

logger = logging.getLogger("hsi")

# Bands are read lazily; this bounds the working set to one spatial tile at a
# time. Third-party imports that are only needed at call time (spectral,
# matplotlib, openpyxl, scipy, yaml) are imported inside the functions that use
# them so ``--help`` and ``--init-config`` stay fast and dependency-light.


# =============================================================================
# Exceptions
# =============================================================================
class HSIError(Exception):
    """Base class for all pipeline-specific errors."""


class ConfigError(HSIError):
    """Raised when a configuration file is malformed or invalid."""


class CubeLoadError(HSIError):
    """Raised when an ENVI cube cannot be opened or lacks wavelength metadata."""


class ReferenceError(HSIError):
    """Raised when a dark/white calibration reference cannot be read."""


class SegmentationError(HSIError):
    """Raised when segmentation yields no usable plant pixels."""


# =============================================================================
# Configuration  (all tunable thresholds live here; serialisable to YAML)
# =============================================================================
@dataclass
class BandWindows:
    """Wavelength windows (nm, inclusive) averaged to synthesise broad bands.

    Each entry is ``(low_nm, high_nm)``. Averaging a window rather than picking a
    single band suppresses per-band sensor noise.
    """

    NIR: Tuple[float, float] = (795.0, 805.0)
    Red: Tuple[float, float] = (670.0, 680.0)
    Green: Tuple[float, float] = (545.0, 555.0)
    RedEdge: Tuple[float, float] = (715.0, 725.0)

    def as_dict(self) -> Dict[str, Tuple[float, float]]:
        return dataclasses.asdict(self)


@dataclass
class SegmentationConfig:
    """Thresholds controlling the vegetation-segmentation mask."""

    ndvi_threshold: float = 0.25          # min NDVI for live vegetation
    nir_brightness_thresh: float = 0.15   # min NIR reflectance for leaf tissue
    green_dominance_ratio: float = 1.1    # green must exceed red by this factor
    min_plant_area_px: int = 500          # smallest connected region kept
    morph_kernel_size: int = 5            # morphological-opening element (px)
    max_area_fraction: float = 0.95       # drop blobs larger than this * frame


@dataclass
class SmoothingConfig:
    """Spectral-smoothing parameters.

    ``method`` is ``"savgol"`` (Savitzky-Golay; requires SciPy) or
    ``"moving_average"``. Savitzky-Golay preserves peak shape better than a box
    filter, which matters for red-edge features.
    """

    method: str = "savgol"
    savgol_window: int = 15
    savgol_polyorder: int = 2
    moving_average_window: int = 11


@dataclass
class CalibrationConfig:
    """Radiometric-calibration parameters.

    Reflectance is ``(raw - dark) / (white - dark)``. The white reference is
    reduced with a high percentile (robust to hot pixels); the dark reference
    with the median. When references are absent, a bounded-sample percentile of
    the cube is used as a fallback normaliser.
    """

    white_percentile: float = 99.9
    fallback_percentile: float = 99.0
    fallback_max_samples: int = 1_000_000


@dataclass
class ProcessingConfig:
    """Memory / execution controls."""

    tile_size: int = 256   # spatial tile edge (px) for streaming cube reads
    working_dtype: str = "float32"


@dataclass
class PseudoRGBConfig:
    """Wavelengths (nm) mapped to the R/G/B channels of the preview image."""

    red_nm: float = 650.0
    green_nm: float = 550.0
    blue_nm: float = 450.0


@dataclass
class VisualizationConfig:
    """Figure-rendering options."""

    dpi: int = 200
    master_dpi: int = 300
    max_legend_entries: int = 20
    pseudo_rgb: PseudoRGBConfig = field(default_factory=PseudoRGBConfig)


@dataclass
class ReportingConfig:
    """Weights for the composite health score (must sum to 1.0)."""

    weight_ndvi: float = 0.35
    weight_gndvi: float = 0.25
    weight_gdvi: float = 0.20
    weight_red_edge: float = 0.20
    gdvi_normaliser: float = 0.60  # divides GDVI before clipping to [0, 1]


@dataclass
class FactorialConfig:
    """Controls the tidy-data export and the interactive Excel dashboard.

    Designed to be design-agnostic: 2-, 3-, or N-factorial layouts all work.
    Factors are resolved in this order — (1) an external metadata table joined
    on ``join_key``; (2) failing that, named groups pulled from each scan id by
    ``filename_pattern``; (3) failing that, no factors (the tidy sheet still
    carries filename/trait/value).
    """

    join_key: str = "filename"            # metadata column matched against each scan id
    factor_columns: List[str] = field(default_factory=list)  # empty -> auto-detect
    traits: List[str] = field(default_factory=list)          # empty -> all numeric metrics
    filename_pattern: Optional[str] = None                    # regex w/ named groups, e.g. r"(?P<Water>W\d)_(?P<Fert>F\d)"
    dashboard_filename: str = "HSI_Factorial_Dashboard.xlsx"
    table_style: str = "Table Style Medium 9"  # banded-row Excel Table style
    chart_trait: Optional[str] = None     # trait to chart in Summary_Stats (None -> first/NDVI)


@dataclass
class PipelineConfig:
    """Top-level configuration aggregating every tunable parameter."""

    band_windows: BandWindows = field(default_factory=BandWindows)
    segmentation: SegmentationConfig = field(default_factory=SegmentationConfig)
    smoothing: SmoothingConfig = field(default_factory=SmoothingConfig)
    calibration: CalibrationConfig = field(default_factory=CalibrationConfig)
    processing: ProcessingConfig = field(default_factory=ProcessingConfig)
    visualization: VisualizationConfig = field(default_factory=VisualizationConfig)
    reporting: ReportingConfig = field(default_factory=ReportingConfig)
    factorial: FactorialConfig = field(default_factory=FactorialConfig)
    capture_dir_token: str = "capture"  # folder-name substring identifying captures

    # -- (de)serialisation ---------------------------------------------------
    def to_dict(self) -> Dict[str, Any]:
        """Return a plain nested dict suitable for YAML/JSON dumping."""
        return dataclasses.asdict(self)

    def to_yaml(self, path: Path) -> None:
        """Write this configuration to ``path`` as YAML."""
        import yaml

        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as fh:
            yaml.safe_dump(self.to_dict(), fh, sort_keys=False, default_flow_style=False)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PipelineConfig":
        """Build a config from a nested dict, tolerating partial overrides.

        Unknown keys raise :class:`ConfigError`; omitted keys keep their
        defaults. This makes user YAML files forward-compatible and forgiving.
        """
        data = dict(data or {})
        nested = {
            "band_windows": BandWindows,
            "segmentation": SegmentationConfig,
            "smoothing": SmoothingConfig,
            "calibration": CalibrationConfig,
            "processing": ProcessingConfig,
            "reporting": ReportingConfig,
            "factorial": FactorialConfig,
        }
        kwargs: Dict[str, Any] = {}
        try:
            for key, klass in nested.items():
                if key in data:
                    kwargs[key] = klass(**data.pop(key))
            if "visualization" in data:
                viz = dict(data.pop("visualization"))
                prgb = viz.pop("pseudo_rgb", None)
                kwargs["visualization"] = VisualizationConfig(
                    pseudo_rgb=PseudoRGBConfig(**prgb) if prgb else PseudoRGBConfig(),
                    **viz,
                )
            if "capture_dir_token" in data:
                kwargs["capture_dir_token"] = data.pop("capture_dir_token")
        except TypeError as exc:  # unexpected key inside a section
            raise ConfigError(f"Invalid configuration field: {exc}") from exc
        if data:
            raise ConfigError(f"Unknown configuration keys: {sorted(data)}")
        return cls(**kwargs)

    @classmethod
    def from_yaml(cls, path: Path) -> "PipelineConfig":
        """Load configuration from a YAML file at ``path``."""
        import yaml

        path = Path(path)
        if not path.is_file():
            raise ConfigError(f"Config file not found: {path}")
        try:
            with path.open("r", encoding="utf-8") as fh:
                data = yaml.safe_load(fh)
        except yaml.YAMLError as exc:
            raise ConfigError(f"Could not parse YAML config {path}: {exc}") from exc
        return cls.from_dict(data or {})


# =============================================================================
# Logging
# =============================================================================
def configure_logging(log_file: Optional[Path], level: str = "INFO") -> None:
    """Configure the package logger with console and (optional) file handlers.

    Parameters
    ----------
    log_file : Path or None
        Destination for a plain-text run log. If ``None``, only console output
        is produced.
    level : str
        Root level for the ``hsi`` logger, e.g. ``"INFO"`` or ``"DEBUG"``.
    """
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.handlers.clear()
    logger.propagate = False

    fmt = logging.Formatter("%(asctime)s [%(levelname)-7s] %(message)s",
                            datefmt="%H:%M:%S")

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    logger.addHandler(console)

    if log_file is not None:
        file_handler = logging.FileHandler(log_file, mode="w", encoding="utf-8")
        file_handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)-7s] %(message)s")
        )
        logger.addHandler(file_handler)


# =============================================================================
# I/O layer: capture discovery
# =============================================================================
@dataclass(frozen=True)
class CaptureRecord:
    """A single Specim IQ capture resolved to its header files.

    Attributes
    ----------
    plant_id : str
        Stable identifier derived from the path relative to the input root.
    hdr_path : Path
        ENVI header of the reflectance/radiance cube.
    dark_hdr : Path or None
        ENVI header of the dark reference, if present.
    white_hdr : Path or None
        ENVI header of the white reference, if present.
    """

    plant_id: str
    hdr_path: Path
    dark_hdr: Optional[Path]
    white_hdr: Optional[Path]


def discover_captures(input_dir: Path, config: PipelineConfig) -> List[CaptureRecord]:
    """Recursively find Specim IQ captures under ``input_dir``.

    Two layouts are supported. **Primary:** a dedicated capture sub-folder whose
    name contains ``config.capture_dir_token`` (default ``"capture"``), e.g.
    ``Plant_A/capture/Plant_A.hdr`` -> plant id ``Plant_A`` (the capture's
    parent). **Fallback:** if *no* capture folder is found anywhere, any folder
    that directly holds a non-reference ``.hdr`` is treated as its own capture,
    keyed by that folder's own name, e.g. ``HSI/412/412.hdr`` -> plant id
    ``412``. This means the tool runs whether or not the Specim ``capture``
    folder is present.

    Dark/white references are matched by the ``DARKREF`` / ``WHITEREF`` tokens
    Specim writes into filenames. Plant ids derive from the folder path relative
    to ``input_dir`` (separators replaced by ``_``), so deep trees stay unique.

    Parameters
    ----------
    input_dir : Path
        Root directory to search.
    config : PipelineConfig
        Provides the capture-folder token.

    Returns
    -------
    list of CaptureRecord
        Deterministically sorted by ``(plant_id, hdr_path)``.
    """
    token = config.capture_dir_token.lower()

    def _plant_id_for(folder: Path) -> str:
        """Derive a unique plant id from a folder's path relative to input."""
        try:
            rel = folder.relative_to(input_dir)
            return "_".join(rel.parts) if rel.parts else folder.name
        except ValueError:
            return folder.name

    def _records_in(capture_dir: Path, plant_id: str) -> List[CaptureRecord]:
        """Build capture records for every non-reference .hdr in ``capture_dir``."""
        hdrs = [h for h in capture_dir.glob("*.hdr") if not h.name.startswith(".")]
        ref_hdrs = [h for h in hdrs
                    if "DARKREF" not in h.name.upper() and "WHITEREF" not in h.name.upper()]
        dark = next((h for h in hdrs if "DARKREF" in h.name.upper()), None)
        white = next((h for h in hdrs if "WHITEREF" in h.name.upper()), None)
        return [CaptureRecord(plant_id=plant_id, hdr_path=hdr,
                              dark_hdr=dark, white_hdr=white)
                for hdr in sorted(ref_hdrs)]

    records: List[CaptureRecord] = []

    # Primary layout: a dedicated "<token>" (e.g. "capture") sub-folder per plant.
    # The plant id is the capture folder's PARENT, so "Plant_A/capture/..." -> "Plant_A".
    for capture_dir in sorted(p for p in input_dir.rglob("*") if p.is_dir()):
        if token not in capture_dir.name.lower():
            continue
        records.extend(_records_in(capture_dir, _plant_id_for(capture_dir.parent)))

    # Fallback layout: no "capture" folder anywhere (e.g. cubes sit directly in
    # numbered folders like "HSI/412/412.hdr"). Treat any folder that directly
    # holds a non-reference .hdr as its own capture, keyed by that folder's name.
    if not records:
        candidates = [input_dir, *(p for p in input_dir.rglob("*") if p.is_dir())]
        for folder in sorted(set(candidates)):
            found = _records_in(folder, _plant_id_for(folder))
            # Skip folders whose only .hdr files are references.
            records.extend(found)

    records.sort(key=lambda r: (r.plant_id, str(r.hdr_path)))
    return records


# =============================================================================
# I/O layer: memory-safe cube access
# =============================================================================
def open_cube(hdr_path: Path) -> Tuple[Any, NDArray[np.float64]]:
    """Open an ENVI cube lazily and return its handle and wavelength axis.

    The returned object is a ``spectral`` image handle backing an on-disk
    memory map; **no pixel data is read here**. Wavelength centres are required
    downstream to locate spectral bands.

    Parameters
    ----------
    hdr_path : Path
        Path to the ``.hdr`` file.

    Returns
    -------
    img : spectral.SpyFile
        Lazy image handle of shape ``(lines, samples, bands)``.
    wavelengths : ndarray of float, shape (bands,)
        Band-centre wavelengths in nm.

    Raises
    ------
    CubeLoadError
        If the file cannot be opened or has no wavelength metadata.
    """
    from spectral.io import envi

    if not hdr_path.is_file():
        raise CubeLoadError(f"Header file missing: {hdr_path}")
    try:
        img = envi.open(str(hdr_path))
    except Exception as exc:  # spectral raises a variety of low-level errors
        raise CubeLoadError(f"Could not open ENVI cube '{hdr_path}': {exc}") from exc

    centers = getattr(img.bands, "centers", None)
    if not centers:
        raise CubeLoadError(
            f"Cube '{hdr_path}' has no wavelength centres; vegetation indices "
            "cannot be computed. Ensure the .hdr declares a 'wavelength' field."
        )
    return img, np.asarray(centers, dtype=np.float64)


def iter_tiles(n_rows: int, n_cols: int, tile: int) -> Iterator[Tuple[int, int, int, int]]:
    """Yield ``(r0, r1, c0, c1)`` spatial tile bounds covering the frame.

    Parameters
    ----------
    n_rows, n_cols : int
        Spatial dimensions (lines, samples).
    tile : int
        Tile edge length in pixels; clamped to at least 1.
    """
    tile = max(1, tile)
    for r0 in range(0, n_rows, tile):
        r1 = min(r0 + tile, n_rows)
        for c0 in range(0, n_cols, tile):
            c1 = min(c0 + tile, n_cols)
            yield r0, r1, c0, c1


def read_reference_spectrum(hdr_path: Optional[Path], *, is_white: bool,
                            config: PipelineConfig) -> Optional[NDArray[np.float64]]:
    """Reduce a dark/white reference cube to a per-band spectrum, band by band.

    Reading one band at a time keeps memory bounded even for full-frame
    references. The white reference is reduced with a high percentile (robust to
    saturated pixels); the dark reference with the per-band median.

    Parameters
    ----------
    hdr_path : Path or None
        Reference header; ``None`` returns ``None``.
    is_white : bool
        ``True`` for the white reference, ``False`` for dark.
    config : PipelineConfig
        Supplies ``calibration.white_percentile``.

    Returns
    -------
    ndarray of float, shape (bands,), or None
        The reduced reference spectrum, or ``None`` if unavailable.

    Raises
    ------
    ReferenceError
        If the reference exists but cannot be read.
    """
    if hdr_path is None:
        return None
    try:
        img, _ = open_cube(hdr_path)
    except CubeLoadError as exc:
        raise ReferenceError(str(exc)) from exc

    n_bands = img.shape[2]
    spectrum = np.empty(n_bands, dtype=np.float64)
    pct = config.calibration.white_percentile
    try:
        for b in range(n_bands):
            band = np.asarray(img.read_band(b), dtype=np.float64)
            spectrum[b] = np.percentile(band, pct) if is_white else np.median(band)
    except Exception as exc:
        raise ReferenceError(f"Failed reading reference '{hdr_path}': {exc}") from exc
    return spectrum


def calibrate_tile(tile: NDArray[np.float64], dark: Optional[NDArray[np.float64]],
                   white: Optional[NDArray[np.float64]],
                   fallback_scale: Optional[float]) -> NDArray[np.float64]:
    """Convert a raw-DN tile to reflectance in [0, 1].

    Applies ``(raw - dark) / (white - dark)`` when both references are present,
    broadcasting the per-band reference spectra over the tile's spatial axes.
    Otherwise divides by ``fallback_scale``, a single global constant.

    A *per-band* normaliser is deliberately **not** used in the fallback: with no
    white reference, dividing each band by its own maximum would flatten every
    band toward 1.0 and destroy the inter-band ratios that NDVI-family indices
    depend on. A single global scalar preserves spectral shape, so the degraded
    (reference-less) mode still yields meaningful indices.

    Parameters
    ----------
    tile : ndarray, shape (rows, cols, bands)
        Raw digital numbers.
    dark, white : ndarray of shape (bands,) or None
        Reduced reference spectra.
    fallback_scale : float or None
        Global normalisation constant used when references are missing.

    Returns
    -------
    ndarray, shape (rows, cols, bands)
        Reflectance clipped to [0, 1].
    """
    if dark is not None and white is not None:
        denom = white - dark
        denom = np.where(np.abs(denom) < 1e-6, 1e-6, denom)
        out = (tile - dark) / denom
    elif fallback_scale is not None:
        out = tile / (fallback_scale if abs(fallback_scale) > 1e-9 else 1e-9)
    else:
        out = tile
    return np.clip(out, 0.0, 1.0)


def estimate_fallback_scale(img: Any, config: PipelineConfig) -> float:
    """Estimate a single global normaliser from a bounded pixel sample.

    Used only when dark/white references are unavailable. A strided spatial
    sample (capped at ``calibration.fallback_max_samples`` pixels) is gathered
    tile by tile, and one ``calibration.fallback_percentile`` value is taken over
    the whole sample (a robust global maximum). Using one scalar rather than a
    per-band vector keeps spectral shape intact for index computation.

    Parameters
    ----------
    img : spectral.SpyFile
        Lazy cube handle of shape ``(lines, samples, bands)``.
    config : PipelineConfig
        Supplies sampling and percentile settings.

    Returns
    -------
    float
        Global normalisation constant.
    """
    n_rows, n_cols, _ = img.shape
    max_samples = config.calibration.fallback_max_samples
    stride = max(1, int(np.sqrt((n_rows * n_cols) / max(1, max_samples))))

    collected: List[NDArray[np.float64]] = []
    tile = config.processing.tile_size
    for r0, r1, c0, c1 in iter_tiles(n_rows, n_cols, tile):
        block = np.asarray(img.read_subregion((r0, r1), (c0, c1)), dtype=np.float64)
        collected.append(block[::stride, ::stride, :].reshape(-1))
    sample = np.concatenate(collected) if collected else np.ones(1)
    return float(np.percentile(sample, config.calibration.fallback_percentile))


# =============================================================================
# Analysis layer: band math
# =============================================================================
def nearest_band_index(wavelengths: NDArray[np.float64], target_nm: float) -> int:
    """Return the index of the band whose centre is closest to ``target_nm``."""
    return int(np.argmin(np.abs(wavelengths - target_nm)))


def window_band_indices(wavelengths: NDArray[np.float64],
                        low_nm: float, high_nm: float) -> NDArray[np.intp]:
    """Return indices of bands within ``[low_nm, high_nm]``.

    Falls back to the single nearest band to the window centre when no band
    falls inside the range, so narrow windows never yield an empty selection.
    """
    mask = (wavelengths >= low_nm) & (wavelengths <= high_nm)
    if not np.any(mask):
        return np.array([nearest_band_index(wavelengths, (low_nm + high_nm) / 2.0)])
    return np.flatnonzero(mask)


def read_window_image(img: Any, wavelengths: NDArray[np.float64],
                      window: Tuple[float, float],
                      dark: Optional[NDArray[np.float64]],
                      white: Optional[NDArray[np.float64]],
                      fallback_scale: Optional[float]) -> NDArray[np.float64]:
    """Read and calibrate a broad band, returned as a 2-D reflectance image.

    Only the bands inside ``window`` are pulled from disk, so this is cheap even
    for large frames. The selected bands are calibrated then averaged.

    Parameters
    ----------
    img : spectral.SpyFile
        Lazy cube handle of shape ``(lines, samples, bands)``.
    wavelengths : ndarray, shape (bands,)
        Band-centre wavelengths (nm).
    window : tuple of float
        ``(low_nm, high_nm)`` window bounds.
    dark, white, fallback_scale : ndarray or None
        Calibration inputs (see :func:`calibrate_tile`).

    Returns
    -------
    ndarray, shape (lines, samples)
        Mean calibrated reflectance across the window.
    """
    idx = window_band_indices(wavelengths, *window)
    raw = np.asarray(img.read_bands(list(idx)), dtype=np.float64)  # (rows, cols, k)
    sub_dark = dark[idx] if dark is not None else None
    sub_white = white[idx] if white is not None else None
    sub_scale = fallback_scale  # global scalar; not band-sliced
    cal = calibrate_tile(raw, sub_dark, sub_white, sub_scale)
    return cal.mean(axis=2)


# =============================================================================
# Analysis layer: segmentation
# =============================================================================
def segment_plant(img: Any, wavelengths: NDArray[np.float64],
                  dark: Optional[NDArray[np.float64]],
                  white: Optional[NDArray[np.float64]],
                  fallback_scale: Optional[float],
                  config: PipelineConfig) -> NDArray[np.bool_]:
    """Segment live plant tissue and return a boolean mask.

    Combines three cues, all computed from calibrated broad bands read directly
    from disk (never the full cube):

    * **Greenness** – green reflectance exceeds red by ``green_dominance_ratio``
      (rejects black reference cloth and soil).
    * **NIR brightness** – NIR reflectance exceeds ``nir_brightness_thresh``
      (rejects dark background).
    * **Vegetation** – ``NDVI = (NIR - Red) / (NIR + Red)`` exceeds
      ``ndvi_threshold``.

    The intersection is cleaned with connected-component area filtering
    (``[min_plant_area_px, max_area_fraction * frame]``) followed by
    morphological opening. Morphology uses ``scipy.ndimage`` so the tool has no
    OpenCV dependency, easing installation across platforms.

    Parameters
    ----------
    img : spectral.SpyFile
        Lazy cube handle of shape ``(lines, samples, bands)``.
    wavelengths : ndarray, shape (bands,)
        Band-centre wavelengths (nm).
    dark, white, fallback_scale : ndarray or None
        Calibration inputs.
    config : PipelineConfig
        Supplies segmentation thresholds and band windows.

    Returns
    -------
    ndarray of bool, shape (lines, samples)
        ``True`` where plant tissue is detected.
    """
    from scipy import ndimage as ndi

    win = config.band_windows
    seg = config.segmentation

    red = read_window_image(img, wavelengths, win.Red, dark, white, fallback_scale)
    green = read_window_image(img, wavelengths, win.Green, dark, white, fallback_scale)
    nir = read_window_image(img, wavelengths, win.NIR, dark, white, fallback_scale)

    is_green = green > (red * seg.green_dominance_ratio)
    is_bright = nir > seg.nir_brightness_thresh
    denom = np.where((nir + red) == 0, 1e-9, nir + red)
    is_veg = ((nir - red) / denom) > seg.ndvi_threshold

    raw_mask = is_green & is_bright & is_veg
    if not raw_mask.any():
        return np.zeros_like(raw_mask, dtype=bool)

    # Area-based connected-component filtering.
    labels, n = ndi.label(raw_mask)
    if n == 0:
        return np.zeros_like(raw_mask, dtype=bool)
    sizes = np.bincount(labels.ravel())
    frame_area = raw_mask.shape[0] * raw_mask.shape[1]
    upper = seg.max_area_fraction * frame_area
    keep = {lab for lab in range(1, n + 1)
            if seg.min_plant_area_px <= sizes[lab] <= upper}
    if not keep:
        return np.zeros_like(raw_mask, dtype=bool)
    filtered = np.isin(labels, list(keep))

    # Morphological opening (erosion then dilation) removes speckle.
    k = max(1, seg.morph_kernel_size)
    structure = np.ones((k, k), dtype=bool)
    return ndi.binary_opening(filtered, structure=structure)


# =============================================================================
# Analysis layer: streaming spectrum accumulation
# =============================================================================
def accumulate_masked_spectrum(img: Any, mask: NDArray[np.bool_],
                               dark: Optional[NDArray[np.float64]],
                               white: Optional[NDArray[np.float64]],
                               fallback_scale: Optional[float],
                               config: PipelineConfig
                               ) -> Tuple[NDArray[np.float64], NDArray[np.float64], int]:
    """Compute the mean and std spectrum over masked pixels, tile by tile.

    Streams the cube in ``processing.tile_size`` spatial tiles, calibrating each
    tile and accumulating per-band sums and sums-of-squares over the masked
    pixels only. Mean and standard deviation are recovered from those running
    moments, so peak memory scales with one tile — not the whole cube.

    Standard deviation uses ``sqrt(E[x^2] - E[x]^2)`` in float64 for numerical
    stability across the (bounded, [0, 1]) reflectance range.

    Parameters
    ----------
    img : spectral.SpyFile
        Lazy cube handle of shape ``(lines, samples, bands)``.
    mask : ndarray of bool, shape (lines, samples)
        Plant-tissue mask.
    dark, white, fallback_scale : ndarray or None
        Calibration inputs.
    config : PipelineConfig
        Supplies the tile size.

    Returns
    -------
    mean_spec : ndarray, shape (bands,)
        Mean reflectance per band over masked pixels.
    std_spec : ndarray, shape (bands,)
        Population standard deviation per band over masked pixels.
    n_pixels : int
        Number of masked pixels contributing to the statistics.

    Raises
    ------
    SegmentationError
        If the mask selects no pixels.
    """
    n_rows, n_cols, n_bands = img.shape
    n_pixels = int(mask.sum())
    if n_pixels == 0:
        raise SegmentationError("Mask selects no pixels; cannot extract spectrum.")

    sum_b = np.zeros(n_bands, dtype=np.float64)
    sumsq_b = np.zeros(n_bands, dtype=np.float64)

    for r0, r1, c0, c1 in iter_tiles(n_rows, n_cols, config.processing.tile_size):
        tile_mask = mask[r0:r1, c0:c1]
        if not tile_mask.any():
            continue
        block = np.asarray(img.read_subregion((r0, r1), (c0, c1)), dtype=np.float64)
        block = calibrate_tile(block, dark, white, fallback_scale)
        pixels = block[tile_mask]           # (n_tile_pixels, bands)
        sum_b += pixels.sum(axis=0)
        sumsq_b += np.square(pixels).sum(axis=0)

    mean_spec = sum_b / n_pixels
    var = np.maximum(sumsq_b / n_pixels - np.square(mean_spec), 0.0)
    std_spec = np.sqrt(var)
    return mean_spec, std_spec, n_pixels


def smooth_spectrum(spectrum: NDArray[np.float64],
                    config: PipelineConfig) -> NDArray[np.float64]:
    """Smooth a 1-D spectrum, guarding degenerate window sizes.

    Uses Savitzky-Golay when configured and SciPy is available, automatically
    shrinking the (odd) window to fit short spectra and keeping it above the
    polynomial order; otherwise applies a moving average. Non-negativity is
    enforced afterwards.

    Parameters
    ----------
    spectrum : ndarray, shape (bands,)
        Spectrum to smooth.
    config : PipelineConfig
        Supplies smoothing method and parameters.

    Returns
    -------
    ndarray, shape (bands,)
        Smoothed, non-negative spectrum.
    """
    n = spectrum.shape[0]
    sm = config.smoothing

    if sm.method == "savgol":
        try:
            from scipy.signal import savgol_filter
        except ImportError:
            logger.warning("SciPy unavailable; falling back to moving-average smoothing.")
        else:
            window = min(sm.savgol_window, n if n % 2 == 1 else n - 1)
            if window >= 3 and window > sm.savgol_polyorder:
                if window % 2 == 0:
                    window -= 1
                out = savgol_filter(spectrum, window_length=window,
                                    polyorder=sm.savgol_polyorder)
                return np.clip(out, 0.0, None)
            logger.debug("Spectrum too short (%d bands) for Savitzky-Golay; skipping.", n)
            return np.clip(spectrum, 0.0, None)

    window = max(1, min(sm.moving_average_window, n))
    kernel = np.ones(window) / window
    out = np.convolve(spectrum, kernel, mode="same")
    return np.clip(out, 0.0, None)


def sample_window_value(spectrum: NDArray[np.float64], wavelengths: NDArray[np.float64],
                        window: Tuple[float, float]) -> float:
    """Return the mean of a 1-D spectrum over a wavelength window (nm)."""
    idx = window_band_indices(wavelengths, *window)
    return float(np.mean(spectrum[idx]))


def compute_indices(mean_spec: NDArray[np.float64], wavelengths: NDArray[np.float64],
                    config: PipelineConfig) -> Dict[str, float]:
    """Compute vegetation indices from a mean canopy spectrum.

    All indices are dimensionless ratios of broad-band reflectances:

    * ``NDVI  = (NIR - Red)   / (NIR + Red)``   – canopy greenness / biomass.
    * ``GDVI  =  NIR - Green``                  – difference vegetation index.
    * ``GNDVI = (NIR - Green) / (NIR + Green)`` – chlorophyll / nitrogen proxy.
    * ``Red_Edge_NDVI = (NIR - RedEdge) / (NIR + RedEdge)`` – stress-sensitive.

    Parameters
    ----------
    mean_spec : ndarray, shape (bands,)
        Mean reflectance spectrum.
    wavelengths : ndarray, shape (bands,)
        Band-centre wavelengths (nm).
    config : PipelineConfig
        Supplies the band windows.

    Returns
    -------
    dict of str to float
        Keys ``NDVI``, ``GDVI``, ``GNDVI``, ``Red_Edge_NDVI`` (rounded to 4 dp).
    """
    win = config.band_windows

    def norm_diff(a: float, b: float) -> float:
        if np.isnan(a) or np.isnan(b):
            return float("nan")
        return float((a - b) / (a + b + 1e-9))

    nir = sample_window_value(mean_spec, wavelengths, win.NIR)
    red = sample_window_value(mean_spec, wavelengths, win.Red)
    green = sample_window_value(mean_spec, wavelengths, win.Green)
    red_edge = sample_window_value(mean_spec, wavelengths, win.RedEdge)

    return {
        "NDVI": round(norm_diff(nir, red), 4),
        "GDVI": round(nir - green, 4),
        "GNDVI": round(norm_diff(nir, green), 4),
        "Red_Edge_NDVI": round(norm_diff(nir, red_edge), 4),
    }


def health_score(indices: Dict[str, float], config: ReportingConfig) -> float:
    """Blend indices into a 0-100 composite health score.

    Each index is clipped to [0, 1] (GDVI first divided by ``gdvi_normaliser``)
    and combined with the configured weights, then scaled to a percentage.
    """
    def clip01(x: float, scale: float = 1.0) -> float:
        v = 0.0 if (x is None or np.isnan(x)) else x / scale
        return float(np.clip(v, 0.0, 1.0))

    score = (config.weight_ndvi * clip01(indices.get("NDVI", 0.0))
             + config.weight_gndvi * clip01(indices.get("GNDVI", 0.0))
             + config.weight_gdvi * clip01(indices.get("GDVI", 0.0), config.gdvi_normaliser)
             + config.weight_red_edge * clip01(indices.get("Red_Edge_NDVI", 0.0)))
    return round(score * 100.0, 1)


def categorize_health(score: float) -> str:
    """Map a 0-100 health score to a categorical label."""
    if score >= 85:
        return "Excellent"
    if score >= 70:
        return "Healthy"
    if score >= 50:
        return "Moderate Stress"
    return "Severe Stress"


# =============================================================================
# Reporting layer: interpretation helpers
# =============================================================================
def _label_from_bands(value: float, bands: Sequence[Tuple[float, str]]) -> str:
    """Return the label for the first threshold ``value`` exceeds.

    ``bands`` is an iterable of ``(lower_bound, label)`` ordered high-to-low.
    """
    if np.isnan(value):
        return "-- (no data)"
    for lower, label in bands:
        if value > lower:
            return label
    return bands[-1][1]


NDVI_LABELS = [(0.70, "[GREEN] Vigorous"), (0.50, "[GREEN] Healthy"),
               (0.30, "[YELLOW] Moderate - monitor for stress"),
               (0.10, "[ORANGE] Stressed"),
               (-np.inf, "[RED] Severely stressed / senescent")]
GDVI_LABELS = [(0.40, "[GREEN] High chlorophyll content"),
               (0.20, "[GREEN] Adequate chlorophyll"),
               (0.10, "[YELLOW] Reduced chlorophyll - possible nutrient stress"),
               (-np.inf, "[RED] Low chlorophyll - stress or senescence")]
GNDVI_LABELS = [(0.65, "[GREEN] Very high chlorophyll"), (0.45, "[GREEN] Healthy"),
                (0.25, "[YELLOW] Moderate - possible N or water stress"),
                (-np.inf, "[RED] Likely stressed or sparse")]
REDEDGE_LABELS = [(0.45, "[GREEN] Excellent canopy structure"), (0.25, "[GREEN] Healthy"),
                  (0.10, "[YELLOW] Early stress signal - monitor closely"),
                  (-np.inf, "[RED] Strong stress signal - investigate")]


# =============================================================================
# Reporting layer: per-plant and master figures
# =============================================================================
def pseudo_rgb(img: Any, wavelengths: NDArray[np.float64],
               dark: Optional[NDArray[np.float64]], white: Optional[NDArray[np.float64]],
               fallback_scale: Optional[float],
               config: PipelineConfig) -> NDArray[np.float64]:
    """Build a min-max-stretched pseudo-RGB image from three bands.

    Reads only the R/G/B bands nearest the configured wavelengths, calibrates
    them, and stretches to [0, 1] for display.

    Returns
    -------
    ndarray, shape (lines, samples, 3)
        Display-ready RGB in [0, 1].
    """
    prgb = config.visualization.pseudo_rgb
    idx = [nearest_band_index(wavelengths, prgb.red_nm),
           nearest_band_index(wavelengths, prgb.green_nm),
           nearest_band_index(wavelengths, prgb.blue_nm)]
    raw = np.asarray(img.read_bands(idx), dtype=np.float64)
    sub_dark = dark[idx] if dark is not None else None
    sub_white = white[idx] if white is not None else None
    sub_scale = fallback_scale  # global scalar; not band-sliced
    rgb = calibrate_tile(raw, sub_dark, sub_white, sub_scale)
    lo, hi = float(rgb.min()), float(rgb.max())
    return (rgb - lo) / (hi - lo + 1e-8)


def save_plant_diagnostic(rgb: NDArray[np.float64], mask: NDArray[np.bool_],
                          gdvi_map: NDArray[np.float64], wavelengths: NDArray[np.float64],
                          mean_spec: NDArray[np.float64], std_spec: NDArray[np.float64],
                          plant_id: str, out_path: Path, config: PipelineConfig) -> None:
    """Render the four-panel per-plant diagnostic dashboard to ``out_path``.

    Panels: pseudo-RGB, segmentation mask, GDVI spatial overlay, and the mean
    reflectance spectrum with a +/-1-sigma band.
    """
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(1, 4, figsize=(20, 5))
    fig.suptitle(f"Plant {plant_id} - Diagnostic Overview", fontsize=16, fontweight="bold")

    axes[0].imshow(rgb)
    axes[0].set_title("Pseudo-RGB")
    axes[0].axis("off")

    axes[1].imshow(mask, cmap="gray", vmin=0, vmax=1)
    axes[1].set_title(f"Segmentation Mask ({int(mask.sum()):,} px)")
    axes[1].axis("off")

    axes[2].imshow(rgb)
    im = axes[2].imshow(gdvi_map, cmap="RdYlGn", alpha=0.6)
    axes[2].set_title("GDVI Spatial Overlay")
    axes[2].axis("off")
    fig.colorbar(im, ax=axes[2], fraction=0.046, pad=0.04)

    axes[3].plot(wavelengths, mean_spec, color="green", lw=2, label="Mean")
    axes[3].fill_between(wavelengths, np.clip(mean_spec - std_spec, 0, None),
                        mean_spec + std_spec, alpha=0.2, color="green", label="+/-1 sigma")
    axes[3].set_xlabel("Wavelength (nm)")
    axes[3].set_ylabel("Reflectance")
    axes[3].set_title("Reflectance Spectrum +/- 1 sigma")
    axes[3].legend(fontsize=8)
    axes[3].grid(True, alpha=0.35)

    fig.tight_layout()
    fig.savefig(out_path, dpi=config.visualization.dpi, bbox_inches="tight")
    plt.close(fig)


def generate_master_dashboard(summary_df: pd.DataFrame,
                              spectral_data: Dict[str, NDArray[np.float64]],
                              wavelengths: NDArray[np.float64], out_path: Path,
                              config: PipelineConfig) -> None:
    """Render the batch-level master dashboard (signatures + NDVI + GDVI bars)."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(1, 3, figsize=(15, 5))
    show_legend = len(spectral_data) <= config.visualization.max_legend_entries
    for pid, spec in spectral_data.items():
        axes[0].plot(wavelengths, spec, lw=1.5, label=f"Plant {pid}" if show_legend else None)
    axes[0].set_xlabel("Wavelength (nm)")
    axes[0].set_ylabel("Mean Calibrated Reflectance")
    axes[0].grid(True, linestyle="--", alpha=0.6)
    if show_legend:
        axes[0].legend(fontsize=7, loc="best")
    axes[0].set_title("Hyperspectral Signatures")

    ids = summary_df["Plant_ID"].astype(str)
    axes[1].bar(ids, summary_df["NDVI"], color="skyblue", edgecolor="black")
    axes[1].set_title("NDVI (Overall Health)")
    axes[1].set_ylim(0, 1.0)
    axes[1].tick_params(axis="x", rotation=45)

    axes[2].bar(ids, summary_df["GDVI"], color="lightgreen", edgecolor="black")
    axes[2].set_title("GDVI (Greenness)")
    axes[2].tick_params(axis="x", rotation=45)

    fig.tight_layout()
    fig.savefig(out_path, dpi=config.visualization.master_dpi)
    plt.close(fig)


def generate_markdown_report(summary_df: pd.DataFrame, out_path: Path, input_dir: Path,
                             run_label: str, n_failed: int, config: PipelineConfig) -> None:
    """Write a human-readable Markdown interpretation report."""
    total = len(summary_df) + n_failed
    smoothing_desc = (f"Savitzky-Golay (window={config.smoothing.savgol_window}, "
                      f"poly={config.smoothing.savgol_polyorder})"
                      if config.smoothing.method == "savgol"
                      else f"Moving average (window={config.smoothing.moving_average_window})")

    lines: List[str] = [
        "# HSI Pipeline - Interpretation Report", "",
        "| Field | Value |", "| ----- | ----- |",
        f"| Run label | `{run_label}` |",
        f"| Generated | {datetime.now():%Y-%m-%d %H:%M:%S} |",
        f"| Input directory | `{input_dir}` |",
        f"| Plants successfully processed | {len(summary_df)} / {total} |",
        f"| Plants failed | {n_failed} |",
        f"| NDVI segmentation threshold | {config.segmentation.ndvi_threshold} |",
        f"| Smoothing | {smoothing_desc} |",
        "", "---", "", "## Run Statistics", "",
    ]

    numeric_cols = [c for c in ("NDVI", "GDVI", "GNDVI", "Red_Edge_NDVI")
                    if c in summary_df.columns]
    if numeric_cols:
        stats = summary_df[numeric_cols].describe().round(4)
        lines.extend(["```", stats.to_string(), "```", ""])

    lines.extend(["## Per-Plant Results", ""])
    for _, row in summary_df.iterrows():
        ndvi = float(row.get("NDVI", np.nan))
        gdvi = float(row.get("GDVI", np.nan))
        gndvi = float(row.get("GNDVI", np.nan))
        rend = float(row.get("Red_Edge_NDVI", np.nan))
        lines.extend([
            f"### `{row['Plant_ID']}`", "",
            "| Index | Value | Interpretation |", "| ----- | ----- | -------------- |",
            f"| NDVI | `{ndvi:.4f}` | {_label_from_bands(ndvi, NDVI_LABELS)} |",
            f"| GDVI | `{gdvi:.4f}` | {_label_from_bands(gdvi, GDVI_LABELS)} |",
            f"| GNDVI | `{gndvi:.4f}` | {_label_from_bands(gndvi, GNDVI_LABELS)} |",
            f"| Red-Edge NDVI | `{rend:.4f}` | {_label_from_bands(rend, REDEDGE_LABELS)} |", "",
        ])

    out_path.write_text("\n".join(lines), encoding="utf-8")
    logger.info("Interpretation report saved -> %s", out_path.name)


# =============================================================================
# Reporting layer: Excel workbook
# =============================================================================
class ExcelReportBuilder:
    """Assemble a multi-sheet, publication-ready Excel workbook.

    Sheets: executive summary (with conditional formatting and dashboard
    hyperlinks), automated scientific conclusions, spectral statistics, charts,
    run metadata, and an image-interpretation guide. Advanced metrics
    (composite health score and categorical interpretations) are derived on
    construction.

    Parameters
    ----------
    summary_df : pandas.DataFrame
        One row per plant with at least ``Plant_ID`` and the vegetation indices.
    spectral_data : dict of str to ndarray
        Mean spectrum per plant, shape ``(bands,)`` each.
    wavelengths : ndarray, shape (bands,)
        Shared band-centre wavelengths (nm).
    output_dir : Path
        Run output directory (used to resolve dashboard hyperlinks).
    metadata : dict
        Free-form run metadata rendered on the metadata sheet.
    config : PipelineConfig
        Supplies health-score weights.
    """

    def __init__(self, summary_df: pd.DataFrame,
                 spectral_data: Dict[str, NDArray[np.float64]],
                 wavelengths: NDArray[np.float64], output_dir: Path,
                 metadata: Dict[str, Any], config: PipelineConfig) -> None:
        from openpyxl import Workbook

        self.df = summary_df.copy()
        self.spectral_data = spectral_data
        self.wl = wavelengths
        self.output_dir = Path(output_dir)
        self.metadata = metadata
        self.config = config
        self.wb = Workbook()
        if "Sheet" in self.wb.sheetnames:
            self.wb.remove(self.wb["Sheet"])
        self._derive_metrics()

    # -- styling helpers -----------------------------------------------------
    @staticmethod
    def _styles() -> Dict[str, Any]:
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

        thin = Side(style="thin")
        return {
            "header_fill": PatternFill("solid", fgColor="1F4E78"),
            "header_font": Font(color="FFFFFF", bold=True),
            "center": Alignment(horizontal="center", vertical="center"),
            "border": Border(left=thin, right=thin, top=thin, bottom=thin),
            "green": PatternFill("solid", fgColor="C6EFCE"),
            "yellow": PatternFill("solid", fgColor="FFEB9C"),
            "red": PatternFill("solid", fgColor="FF9999"),
            "link_font": Font(color="0000FF", underline="single"),
        }

    def _derive_metrics(self) -> None:
        """Add health score, category, and index interpretation columns."""
        self.df["Overall_Score"] = self.df.apply(
            lambda r: health_score(r.to_dict(), self.config.reporting), axis=1)
        self.df["Health_Category"] = self.df["Overall_Score"].apply(categorize_health)
        self.df["NDVI_Interpretation"] = pd.cut(
            self.df["NDVI"], bins=[-np.inf, 0.3, 0.5, 0.7, np.inf],
            labels=["Severe stress", "Moderate stress", "Healthy vegetation",
                    "Excellent photosynthetic activity"])
        self.df["GNDVI_Interpretation"] = pd.cut(
            self.df["GNDVI"], bins=[-np.inf, 0.25, 0.45, 0.65, np.inf],
            labels=["Sparse/Stressed", "Moderate - check N/Water", "Healthy",
                    "Very high chlorophyll"])

    def _format_sheet(self, ws: Any, freeze: str = "A2") -> None:
        """Apply header styling, freeze panes, and auto-fit column widths."""
        styles = self._styles()
        for cell in ws[1]:
            cell.fill = styles["header_fill"]
            cell.font = styles["header_font"]
            cell.alignment = styles["center"]
            cell.border = styles["border"]
        ws.freeze_panes = freeze
        for col in ws.columns:
            letter = col[0].column_letter
            longest = max((len(str(c.value)) for c in col if c.value is not None),
                          default=0)
            ws.column_dimensions[letter].width = min(longest + 4, 50)

    # -- individual sheets ---------------------------------------------------
    def _write_executive_summary(self) -> None:
        from openpyxl.formatting.rule import CellIsRule

        styles = self._styles()
        ws = self.wb.create_sheet("1 - Executive Summary")
        ws.append(["Plant ID", "NDVI", "GDVI", "GNDVI", "Red Edge NDVI",
                   "Overall Health Score", "Health Category", "NDVI Status",
                   "GNDVI Status", "Dashboard Link"])
        for offset, (_, row) in enumerate(self.df.iterrows()):
            pid = row["Plant_ID"]
            ws.append([pid, row.get("NDVI"), row.get("GDVI"), row.get("GNDVI"),
                       row.get("Red_Edge_NDVI"), row.get("Overall_Score"),
                       row.get("Health_Category"), str(row.get("NDVI_Interpretation")),
                       str(row.get("GNDVI_Interpretation")), "View Dashboard"])
            cell = ws.cell(row=offset + 2, column=10)
            cell.hyperlink = f"visuals/{pid}/{pid}_diagnostic_dashboard.png"
            cell.font = styles["link_font"]
            cell.alignment = styles["center"]
        self._format_sheet(ws)

        last = len(self.df) + 1
        ws.conditional_formatting.add(
            f"F2:F{last}", CellIsRule(operator="greaterThanOrEqual",
                                      formula=["85"], fill=styles["green"]))
        ws.conditional_formatting.add(
            f"F2:F{last}", CellIsRule(operator="between",
                                      formula=["70", "84.9"], fill=styles["yellow"]))
        ws.conditional_formatting.add(
            f"F2:F{last}", CellIsRule(operator="lessThan",
                                      formula=["50"], fill=styles["red"]))

    def _write_conclusions(self) -> None:
        from openpyxl.styles import Alignment

        ws = self.wb.create_sheet("2 - Scientific Conclusions")
        ws.append(["Plant ID", "Automated Scientific Summary"])
        for _, row in self.df.iterrows():
            pid, score, ndvi = row["Plant_ID"], row["Overall_Score"], row["NDVI"]
            if score >= 85:
                summary = (f"Plant {pid} exhibits excellent canopy vigor with an NDVI of "
                           f"{ndvi:.2f}. High index values indicate abundant chlorophyll and "
                           "likely adequate nitrogen nutrition. No detectable early stress.")
            elif score >= 70:
                summary = (f"Plant {pid} appears generally healthy (NDVI: {ndvi:.2f}). Canopy "
                           "structure is sound, though not at peak potential. Routine "
                           "monitoring recommended.")
            elif score >= 50:
                summary = (f"Plant {pid} exhibits moderate stress. Lower chlorophyll-sensitive "
                           "indices indicate possible nitrogen deficiency or mild drought "
                           "stress. Field inspection is recommended.")
            else:
                summary = (f"Plant {pid} shows severe stress signatures across all indices "
                           f"(NDVI: {ndvi:.2f}). Significant physiological impairment detected. "
                           "Immediate agronomic intervention is advised.")
            ws.append([pid, summary])
            ws.cell(row=ws.max_row, column=2).alignment = Alignment(wrap_text=True)
        self._format_sheet(ws)
        ws.column_dimensions["B"].width = 100

    def _write_spectral_statistics(self) -> None:
        ws = self.wb.create_sheet("3 - Spectral Statistics")
        ws.append(["Plant ID", "Mean Refl", "Max Refl", "Wavelength at Max (nm)", "Est. SNR"])
        for pid, spec in self.spectral_data.items():
            mean_r = float(np.mean(spec))
            snr = mean_r / (float(np.std(spec)) + 1e-9)
            ws.append([pid, round(mean_r, 4), round(float(np.max(spec)), 4),
                       round(float(self.wl[int(np.argmax(spec))]), 1), round(snr, 2)])
        self._format_sheet(ws)

    def _write_charts(self) -> None:
        from openpyxl.chart import BarChart, PieChart, Reference

        ws = self.wb.create_sheet("4 - Charts & Distributions")
        summary = self.wb["1 - Executive Summary"]
        n = len(self.df)

        bar = BarChart()
        bar.title = "NDVI Comparison across Sample"
        bar.y_axis.title, bar.x_axis.title = "NDVI", "Plant ID"
        bar.add_data(Reference(summary, min_col=2, min_row=1, max_row=n + 1),
                     titles_from_data=True)
        bar.set_categories(Reference(summary, min_col=1, min_row=2, max_row=n + 1))
        bar.width = 20
        ws.add_chart(bar, "A2")

        counts = self.df["Health_Category"].value_counts()
        ws.cell(row=20, column=1, value="Category")
        ws.cell(row=20, column=2, value="Count")
        for i, (cat, count) in enumerate(counts.items(), start=21):
            ws.cell(row=i, column=1, value=cat)
            ws.cell(row=i, column=2, value=int(count))
        pie = PieChart()
        pie.title = "Distribution of Health Categories"
        pie.add_data(Reference(ws, min_col=2, min_row=20, max_row=20 + len(counts)),
                     titles_from_data=True)
        pie.set_categories(Reference(ws, min_col=1, min_row=21, max_row=20 + len(counts)))
        ws.add_chart(pie, "L2")

    def _write_metadata(self) -> None:
        ws = self.wb.create_sheet("5 - Run Metadata")
        ws.append(["Parameter", "Value"])
        for key, value in self.metadata.items():
            ws.append([key, str(value)])
        self._format_sheet(ws)

    def _write_reference_guide(self) -> None:
        ws = self.wb.create_sheet("6 - Image Interpretation Guide")
        ws.append(["Image Element", "Description", "Interpretation"])
        ws.append(["Diagnostic Dashboard", "4-panel RGB, mask, GDVI, and spectra.",
                   "Use for quick overall triage."])
        ws.append(["Segmentation Mask", "Binary white/black image.",
                   "White = kept pixels. Check for missing leaves or background noise."])
        ws.append(["GDVI Overlay", "Heatmap over the plant.",
                   "Red/Yellow = localized stress/chlorosis; Green = healthy."])
        self._format_sheet(ws)

    def build(self, out_path: Path) -> Path:
        """Write all sheets and save the workbook to ``out_path``."""
        self._write_executive_summary()
        self._write_conclusions()
        self._write_spectral_statistics()
        self._write_charts()
        self._write_metadata()
        self._write_reference_guide()
        self.wb.save(out_path)
        return out_path


# =============================================================================
# Factorial layer: tidy data + interactive Excel dashboard engine
# =============================================================================
def load_factor_metadata(metadata_path: Optional[Path],
                         config: PipelineConfig) -> Optional["pd.DataFrame"]:
    """Load an experiment-design metadata table (CSV or Excel), if provided.

    The table carries the experimental factor levels for each scan (e.g. columns
    ``filename, Water, Fertilizer, Light``). It is joined to the computed metrics
    on ``factorial.join_key``. Any read problem is logged and downgraded to
    ``None`` so the run still completes (just without factors).

    Parameters
    ----------
    metadata_path : Path or None
        Path to a ``.csv``/``.tsv``/``.xlsx`` design file, or ``None``.
    config : PipelineConfig
        Unused today beyond symmetry; kept for API consistency.

    Returns
    -------
    pandas.DataFrame or None
        The design table with stripped column names, or ``None``.
    """
    if metadata_path is None:
        return None
    metadata_path = Path(metadata_path)
    if not metadata_path.is_file():
        logger.warning("Metadata file not found: %s - continuing without factors.", metadata_path)
        return None
    try:
        if metadata_path.suffix.lower() in {".xlsx", ".xlsm", ".xls"}:
            df = pd.read_excel(metadata_path)
        elif metadata_path.suffix.lower() in {".tsv", ".tab"}:
            df = pd.read_csv(metadata_path, sep="\t")
        else:
            df = pd.read_csv(metadata_path)
    except Exception as exc:  # malformed file - stay alive, warn loudly
        logger.error("Could not read metadata '%s': %s - continuing without factors.",
                     metadata_path, exc)
        return None
    df.columns = [str(c).strip() for c in df.columns]
    logger.info("Loaded design metadata: %d row(s), columns=%s",
                len(df), list(df.columns))
    return df


def resolve_traits(summary_df: "pd.DataFrame", config: PipelineConfig) -> List[str]:
    """Decide which numeric metric columns become 'traits' in the tidy output.

    Uses ``factorial.traits`` if set (filtered to those actually present),
    otherwise every numeric column except the id. Computed from the *pre-merge*
    summary so numeric metadata columns (e.g. a Rep number) are never mistaken
    for a trait.

    Parameters
    ----------
    summary_df : pandas.DataFrame
        Wide per-plant metrics including ``Plant_ID``.
    config : PipelineConfig
        Supplies the optional explicit trait list.

    Returns
    -------
    list of str
        Ordered trait column names.
    """
    numeric = [c for c in summary_df.columns
               if c != "Plant_ID" and pd.api.types.is_numeric_dtype(summary_df[c])]
    wanted = config.factorial.traits
    if wanted:
        traits = [t for t in wanted if t in numeric]
        if not traits:
            logger.warning("Configured traits %s not found; using all numeric metrics.", wanted)
            return numeric
        return traits
    return numeric


def resolve_factors(summary_df: "pd.DataFrame", metadata_df: Optional["pd.DataFrame"],
                    config: PipelineConfig) -> Tuple["pd.DataFrame", List[str]]:
    """Attach experimental factor columns to the per-scan metrics.

    Resolution order (design-agnostic, supports N factors):

    1. **Metadata join** - left-join ``metadata_df`` on ``factorial.join_key``
       (with sensible fallbacks like ``filename``/``plant_id``). Factor columns
       are those named in ``factorial.factor_columns`` or, if empty, every
       metadata column except the key.
    2. **Filename pattern** - if no factors yet and ``factorial.filename_pattern``
       is set, its regex *named groups* are extracted from each scan id.
    3. **None** - the tidy sheet still carries filename/trait/value.

    Parameters
    ----------
    summary_df : pandas.DataFrame
        Wide per-plant metrics with a ``Plant_ID`` column.
    metadata_df : pandas.DataFrame or None
        Design table from :func:`load_factor_metadata`.
    config : PipelineConfig
        Supplies join key, factor list, and filename pattern.

    Returns
    -------
    df : pandas.DataFrame
        ``summary_df`` with ``Plant_ID`` renamed to ``filename`` plus any
        resolved factor columns (levels coerced to strings, NaNs filled).
    factor_cols : list of str
        Names of the factor columns that were added (possibly empty).
    """
    import re

    fac = config.factorial
    df = summary_df.rename(columns={"Plant_ID": "filename"}).copy()
    df["filename"] = df["filename"].astype(str)
    factor_cols: List[str] = []

    # 1) metadata join -------------------------------------------------------
    if metadata_df is not None and len(metadata_df):
        key = fac.join_key if fac.join_key in metadata_df.columns else None
        if key is None:
            for alt in ("filename", "plant_id", "Plant_ID", "scan", "id", "sample"):
                if alt in metadata_df.columns:
                    key = alt
                    break
        if key is None:
            logger.warning("No join key found in metadata (looked for '%s'); "
                           "columns are %s. Skipping factor join.",
                           fac.join_key, list(metadata_df.columns))
        else:
            meta = metadata_df.copy()
            meta[key] = meta[key].astype(str)
            merged = df.merge(meta, how="left", left_on="filename", right_on=key)
            if key != "filename" and key in merged.columns:
                merged = merged.drop(columns=[key])
            if fac.factor_columns:
                factor_cols = [c for c in fac.factor_columns if c in merged.columns]
                missing = [c for c in fac.factor_columns if c not in merged.columns]
                if missing:
                    logger.warning("Configured factor columns not in metadata: %s", missing)
            else:
                exclude = set(df.columns) | {key}
                factor_cols = [c for c in meta.columns if c not in exclude]
            if factor_cols:
                unmatched = int(merged[factor_cols].isna().all(axis=1).sum())
                if unmatched:
                    logger.warning("%d scan(s) had no metadata match on '%s'.", unmatched, key)
            df = merged

    # 2) filename pattern ----------------------------------------------------
    if not factor_cols and fac.filename_pattern:
        try:
            rx = re.compile(fac.filename_pattern)
        except re.error as exc:
            logger.error("Invalid filename_pattern regex: %s", exc)
            rx = None
        if rx is not None and rx.groupindex:
            names = list(rx.groupindex.keys())
            extracted = df["filename"].str.extract(rx)
            for n in names:
                df[n] = extracted[n]
            factor_cols = names
            miss = int(df[names].isna().any(axis=1).sum())
            if miss:
                logger.warning("%d scan id(s) did not match filename_pattern.", miss)
        elif rx is not None:
            logger.warning("filename_pattern has no named groups; no factors extracted.")

    # 3) tidy up factor levels ----------------------------------------------
    for c in factor_cols:
        df[c] = df[c].astype("object").where(df[c].notna(), "Unspecified").astype(str)

    if not factor_cols:
        logger.info("No experimental factors resolved; exporting filename/trait/value only.")
    else:
        logger.info("Resolved %d factor(s): %s", len(factor_cols), factor_cols)
    return df, factor_cols


def build_tidy_long(wide_df: "pd.DataFrame", factor_cols: List[str],
                    trait_cols: List[str]) -> "pd.DataFrame":
    """Melt wide per-scan metrics into tidy long format for PivotTables.

    One row per (scan x trait). A convenience ``factor_combo`` column joins the
    factor levels into a single label ("W1 | F2 | L0"), which makes a one-click
    PivotTable row/slicer.

    Parameters
    ----------
    wide_df : pandas.DataFrame
        Output of :func:`resolve_factors` (``filename`` + factors + trait cols).
    factor_cols : list of str
        Factor column names (may be empty).
    trait_cols : list of str
        Trait/metric column names to unpivot.

    Returns
    -------
    pandas.DataFrame
        Columns: ``filename``, ``*factor_cols``, [``factor_combo``],
        ``trait``, ``trait_value``.
    """
    w = wide_df.copy()
    if factor_cols:
        w["factor_combo"] = w[factor_cols].astype(str).agg(" | ".join, axis=1)
    id_vars = ["filename"] + factor_cols + (["factor_combo"] if factor_cols else [])
    tidy = w.melt(id_vars=id_vars, value_vars=trait_cols,
                  var_name="trait", value_name="trait_value")
    ordered = ["filename"] + factor_cols + (["factor_combo"] if factor_cols else []) \
        + ["trait", "trait_value"]
    tidy = tidy[ordered].sort_values(["trait"] + factor_cols + ["filename"]).reset_index(drop=True)
    return tidy


def build_summary_stats(tidy_df: "pd.DataFrame", factor_cols: List[str]) -> "pd.DataFrame":
    """Aggregate mean/SD/n/SEM per factor combination and trait.

    Parameters
    ----------
    tidy_df : pandas.DataFrame
        Tidy long table from :func:`build_tidy_long`.
    factor_cols : list of str
        Grouping factors (may be empty -> group by trait only).

    Returns
    -------
    pandas.DataFrame
        Columns: ``*factor_cols``, ``trait``, ``mean``, ``std``, ``n``, ``sem``.
    """
    group_cols = (factor_cols + ["trait"]) if factor_cols else ["trait"]
    grouped = tidy_df.groupby(group_cols, dropna=False)["trait_value"]
    stats = grouped.agg(mean="mean", std="std", n="count").reset_index()
    stats["std"] = stats["std"].fillna(0.0)
    stats["sem"] = (stats["std"] / stats["n"].clip(lower=1).pow(0.5)).fillna(0.0)
    for col in ("mean", "std", "sem"):
        stats[col] = stats[col].round(4)
    return stats.sort_values(group_cols).reset_index(drop=True)


def _add_summary_chart(workbook: Any, worksheet: Any, writer: Any,
                       stats_df: "pd.DataFrame", factor_cols: List[str],
                       trait_cols: List[str], config: PipelineConfig) -> None:
    """Add a native column chart (mean +- SD by factor combo) to the stats sheet.

    A small contiguous helper block is written to a hidden ``Chart_Data`` sheet
    so the chart can reference clean cell ranges (xlsxwriter cannot build native
    PivotCharts; this gives an immediate visual without one).
    """
    if not trait_cols:
        return
    trait = config.factorial.chart_trait
    if trait not in trait_cols:
        trait = "NDVI" if "NDVI" in trait_cols else trait_cols[0]

    sub = stats_df[stats_df["trait"] == trait].copy()
    if sub.empty:
        return
    if factor_cols:
        sub["label"] = sub[factor_cols].astype(str).agg(" | ".join, axis=1)
    else:
        sub["label"] = trait
    chart_tbl = sub[["label", "mean", "std"]].reset_index(drop=True)

    chart_tbl.to_excel(writer, sheet_name="Chart_Data", index=False)
    cd = writer.sheets["Chart_Data"]
    cd.hide()
    n = len(chart_tbl)

    chart = workbook.add_chart({"type": "column"})
    chart.add_series({
        "name": f"Mean {trait}",
        "categories": ["Chart_Data", 1, 0, n, 0],
        "values": ["Chart_Data", 1, 1, n, 1],
        "y_error_bars": {
            "type": "custom",
            "plus_values": f"=Chart_Data!$C$2:$C${n + 1}",
            "minus_values": f"=Chart_Data!$C$2:$C${n + 1}",
        },
        "data_labels": {"value": True, "num_format": "0.00"},
        "fill": {"color": "#4E79A7"},
    })
    chart.set_title({"name": f"Mean {trait} by factor combination (\u00b1 SD)"})
    chart.set_x_axis({"name": " \u00d7 ".join(factor_cols) if factor_cols else "Group",
                      "num_font": {"rotation": -45}})
    chart.set_y_axis({"name": trait, "major_gridlines": {"visible": True}})
    chart.set_legend({"none": True})
    chart.set_size({"width": 720, "height": 440})
    anchor_col = chr(ord("A") + stats_df.shape[1] + 1)
    worksheet.insert_chart(f"{anchor_col}2", chart)


def _write_guide_sheet(workbook: Any, name: str, dashboard_name: str,
                       factor_cols: List[str], trait_cols: List[str]) -> None:
    """Write a human-readable 'how to finish your dashboard' sheet into the book."""
    ws = workbook.add_worksheet(name)
    ws.set_column(0, 0, 112)
    ws.hide_gridlines(2)
    title = workbook.add_format({"bold": True, "font_size": 16, "font_color": "#1F4E78"})
    hdr = workbook.add_format({"bold": True, "font_size": 12, "font_color": "#1F4E78"})
    body = workbook.add_format({"text_wrap": True, "valign": "top", "font_size": 11})
    mono = workbook.add_format({"text_wrap": True, "valign": "top", "font_size": 11,
                                "font_name": "Consolas", "font_color": "#444444"})

    factors_txt = ", ".join(factor_cols) if factor_cols else "(none detected)"
    traits_txt = ", ".join(trait_cols) if trait_cols else "(none)"

    r = 0
    ws.write(r, 0, "HSI Factorial Dashboard - Quick Start", title); r += 2
    ws.write(r, 0, f"Detected factors: {factors_txt}", body); r += 1
    ws.write(r, 0, f"Traits available: {traits_txt}", body); r += 2

    ws.write(r, 0, "The data is already an Excel Table named 'HSI_Data' (sheet 'Tidy_Data').", body); r += 1
    ws.write(r, 0, "Because it is a Table, any PivotTable you build on it will pick up new "
                   "rows automatically after you refresh - so next experiment, just paste "
                   "rows under the table and refresh.", body); r += 2

    ws.write(r, 0, "Step 1 - Insert a PivotTable", hdr); r += 1
    ws.write(r, 0, "Click any cell inside the table, then Insert > PivotTable. In the dialog "
                   "the source shows as 'HSI_Data'. Choose 'New Worksheet' and click OK.", body); r += 2

    ws.write(r, 0, "Step 2 - Build the PivotChart", hdr); r += 1
    ws.write(r, 0, "In the PivotTable Fields pane: drag 'trait_value' to Values (it will read "
                   "'Sum of trait_value' - click it > Value Field Settings > Average for mean). "
                   "Drag a factor (e.g. the first one) to Rows and 'trait' to Filter. Then "
                   "PivotTable Analyze > PivotChart > Clustered Column > OK.", body); r += 2

    ws.write(r, 0, "Step 3 - Add Slicers (the dropdown-style filters)", hdr); r += 1
    ws.write(r, 0, "Select the PivotChart (or PivotTable), then PivotTable Analyze > Insert "
                   "Slicer. Tick every factor plus 'trait' and click OK. Arrange the slicer "
                   "tiles beside the chart - clicking a tile instantly filters the whole "
                   "dashboard. (Insert > Timeline works too if you add a date column later.)", body); r += 2

    ws.write(r, 0, "Tip - add more experiments later", hdr); r += 1
    ws.write(r, 0, "Paste new rows directly beneath the last row of the 'HSI_Data' table "
                   "(the table border auto-expands to include them), then right-click the "
                   "PivotChart > Refresh. Everything updates - no formulas to fix.", mono); r += 2

    ws.write(r, 0, f"This workbook: {dashboard_name}", body)


def build_factorial_dashboard(tidy_df: "pd.DataFrame", stats_df: "pd.DataFrame",
                              factor_cols: List[str], trait_cols: List[str],
                              out_path: Path, config: PipelineConfig) -> Path:
    """Write the interactive dashboard workbook with the ``xlsxwriter`` engine.

    Produces three visible sheets plus one hidden helper:

    * ``Tidy_Data`` - the long-format data as an official **Excel Table**
      (ListObject ``HSI_Data``) with banded rows, frozen header, autosized
      columns and a colour scale on ``trait_value``. Appended rows flow into any
      PivotTable built on it.
    * ``Summary_Stats`` - mean/SD/n/SEM per factor combination as a second Table
      (``HSI_Summary``), beside a native column chart with SD error bars.
    * ``Dashboard_Guide`` - in-workbook instructions for adding a PivotChart and
      slicers.

    Parameters
    ----------
    tidy_df : pandas.DataFrame
        Tidy long data from :func:`build_tidy_long`.
    stats_df : pandas.DataFrame
        Aggregated stats from :func:`build_summary_stats`.
    factor_cols, trait_cols : list of str
        Resolved factor and trait column names.
    out_path : Path
        Destination ``.xlsx`` path.
    config : PipelineConfig
        Supplies table style and chart-trait choice.

    Returns
    -------
    Path
        The written workbook path.
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fac = config.factorial

    with pd.ExcelWriter(out_path, engine="xlsxwriter") as writer:
        workbook = writer.book

        # -- Sheet 1: Tidy_Data as an Excel Table --------------------------
        tidy_df.to_excel(writer, sheet_name="Tidy_Data", index=False)
        ws = writer.sheets["Tidy_Data"]
        n_rows, n_cols = tidy_df.shape
        ws.add_table(0, 0, max(n_rows, 1), n_cols - 1, {
            "name": "HSI_Data",
            "style": fac.table_style,
            "columns": [{"header": str(c)} for c in tidy_df.columns],
        })
        for i, col in enumerate(tidy_df.columns):
            longest = int(tidy_df[col].astype(str).str.len().max()) if n_rows else 0
            ws.set_column(i, i, min(30, max(12, longest + 2, len(str(col)) + 2)))
        ws.freeze_panes(1, 0)
        if n_rows:
            v = list(tidy_df.columns).index("trait_value")
            ws.conditional_format(1, v, n_rows, v, {
                "type": "3_color_scale",
                "min_color": "#F8696B", "mid_color": "#FFEB84", "max_color": "#63BE7B",
            })

        # -- Sheet 2: Summary_Stats as a Table + chart ---------------------
        stats_df.to_excel(writer, sheet_name="Summary_Stats", index=False)
        sws = writer.sheets["Summary_Stats"]
        s_rows, s_cols = stats_df.shape
        sws.add_table(0, 0, max(s_rows, 1), s_cols - 1, {
            "name": "HSI_Summary",
            "style": fac.table_style,
            "columns": [{"header": str(c)} for c in stats_df.columns],
        })
        for i, col in enumerate(stats_df.columns):
            sws.set_column(i, i, min(26, max(12, len(str(col)) + 2)))
        sws.freeze_panes(1, 0)
        try:
            _add_summary_chart(workbook, sws, writer, stats_df, factor_cols,
                               trait_cols, config)
        except Exception as exc:  # a chart failure must not lose the data
            logger.warning("Skipped summary chart: %s", exc)

        # -- Sheet 3: Dashboard_Guide --------------------------------------
        _write_guide_sheet(workbook, "Dashboard_Guide", out_path.name,
                           factor_cols, trait_cols)

    return out_path


# =============================================================================
# Orchestration
# =============================================================================
@dataclass
class PlantResult:
    """Per-plant outputs threaded through the pipeline."""

    plant_id: str
    indices: Dict[str, float]
    mean_spectrum: NDArray[np.float64]
    wavelengths: NDArray[np.float64]
    n_pixels: int


class HSIPipeline:
    """Orchestrates discovery, per-plant analysis, and batch reporting.

    The class owns configuration and wiring only; all numerical work is
    delegated to the pure functions above, keeping I/O and analysis decoupled
    and unit-testable.

    Parameters
    ----------
    config : PipelineConfig
        Fully resolved run configuration.
    """

    def __init__(self, config: PipelineConfig) -> None:
        self.config = config
        self._metadata_path: Optional[Path] = None

    # -- per-plant -----------------------------------------------------------
    def process_capture(self, record: CaptureRecord, run_dir: Path) -> PlantResult:
        """Process one capture end-to-end and write its per-plant artifacts.

        Steps: open the cube lazily, read/reduce references (or estimate a
        fallback scale), segment plant tissue, stream the masked mean/std
        spectrum, smooth it, compute indices, and render the diagnostic
        dashboard and spectral-profile CSV.

        Parameters
        ----------
        record : CaptureRecord
            The capture to process.
        run_dir : Path
            Output directory for this run.

        Returns
        -------
        PlantResult
            Indices and the mean spectrum for downstream batch reporting.

        Raises
        ------
        HSIError
            Any pipeline-specific failure (propagated to the batch handler,
            which isolates it so other plants still run).
        """
        img, wavelengths = open_cube(record.hdr_path)

        dark = read_reference_spectrum(record.dark_hdr, is_white=False, config=self.config)
        white = read_reference_spectrum(record.white_hdr, is_white=True, config=self.config)
        fallback_scale: Optional[float] = None
        if dark is None or white is None:
            logger.warning("  Dark/White references missing - using fallback normalisation.")
            fallback_scale = estimate_fallback_scale(img, self.config)
        else:
            logger.info("  Radiometric calibration applied (Dark/White references).")

        mask = segment_plant(img, wavelengths, dark, white, fallback_scale, self.config)
        if int(mask.sum()) < self.config.segmentation.min_plant_area_px:
            raise SegmentationError("No valid plant pixels found after segmentation.")

        mean_spec, std_spec, n_px = accumulate_masked_spectrum(
            img, mask, dark, white, fallback_scale, self.config)
        mean_spec = smooth_spectrum(mean_spec, self.config)
        std_spec = smooth_spectrum(std_spec, self.config)

        # Per-plant spectral profile CSV.
        pd.DataFrame({"Wavelength": wavelengths, "Mean_Reflectance": mean_spec,
                      "Std_Deviation": std_spec}).to_csv(
            run_dir / f"{record.plant_id}_spectral_profile.csv", index=False)

        # Diagnostic dashboard.
        rgb = pseudo_rgb(img, wavelengths, dark, white, fallback_scale, self.config)
        g_idx = nearest_band_index(wavelengths, sum(self.config.band_windows.Green) / 2)
        nir_idx = nearest_band_index(wavelengths, sum(self.config.band_windows.NIR) / 2)
        gdvi_map = (read_window_image(img, wavelengths, self.config.band_windows.NIR,
                                      dark, white, fallback_scale)
                    - read_window_image(img, wavelengths, self.config.band_windows.Green,
                                        dark, white, fallback_scale))
        visuals_dir = run_dir / "visuals" / record.plant_id
        visuals_dir.mkdir(parents=True, exist_ok=True)
        save_plant_diagnostic(rgb, mask, gdvi_map, wavelengths, mean_spec, std_spec,
                              record.plant_id, visuals_dir / f"{record.plant_id}_diagnostic_dashboard.png",
                              self.config)

        indices = compute_indices(mean_spec, wavelengths, self.config)
        logger.info("  OK: processed (%s px). NDVI=%.3f", f"{n_px:,}", indices["NDVI"])
        return PlantResult(record.plant_id, indices, mean_spec, wavelengths, n_px)

    # -- batch ---------------------------------------------------------------
    def run(self, input_dir: Path, output_dir: Path,
            metadata_path: Optional[Path] = None) -> Path:
        """Discover, process, and report on every capture under ``input_dir``.

        Creates a sequentially numbered, timestamped run directory, processes
        each capture in isolation (failures are logged and collected without
        aborting the batch), and writes the master summary CSV, master
        dashboard, Markdown report, Excel workbook, and (if metrics were
        produced) the tidy long-format data and interactive factorial dashboard.

        Parameters
        ----------
        input_dir : Path
            Root of the Specim IQ dataset.
        output_dir : Path
            Parent directory for run outputs.
        metadata_path : Path or None
            Optional experiment-design table (CSV/Excel) mapping each scan id to
            its factor levels; joined into the tidy dashboard export.

        Returns
        -------
        Path
            The created run directory.
        """
        self._metadata_path = metadata_path
        output_dir.mkdir(parents=True, exist_ok=True)
        run_num = _next_run_number(output_dir)
        run_label = f"Run_{run_num:03d}_{datetime.now():%Y%m%d_%H%M%S}"
        run_dir = output_dir / run_label
        run_dir.mkdir(parents=True, exist_ok=True)

        configure_logging(run_dir / "pipeline_log.txt", level=logging.getLevelName(logger.level))
        _archive_context(run_dir, output_dir, run_label)

        logger.info("=== HSI Pipeline v%s | %s ===", __version__, run_label)
        logger.info("Input : %s", input_dir)
        logger.info("Output: %s", run_dir)

        records = discover_captures(input_dir, self.config)
        if not records:
            logger.error("No captures found under '%s'. Expected folders containing '%s' "
                         "with .hdr files.", input_dir, self.config.capture_dir_token)
            return run_dir
        logger.info("Discovered %d capture(s).", len(records))

        results: List[PlantResult] = []
        failures: List[Tuple[str, str]] = []
        for i, record in enumerate(records, start=1):
            logger.info("[%*d/%d] %s", len(str(len(records))), i, len(records), record.plant_id)
            try:
                results.append(self.process_capture(record, run_dir))
            except HSIError as exc:
                logger.error("  FAILED: %s", exc)
                failures.append((record.plant_id, traceback.format_exc()))
            except Exception as exc:  # unexpected - keep the batch alive, record it
                logger.exception("  FAILED (unexpected): %s", exc)
                failures.append((record.plant_id, traceback.format_exc()))
            finally:
                gc.collect()

        self._write_batch_outputs(results, failures, run_dir, input_dir, run_label)
        logger.info("Run complete: %d/%d processed successfully.",
                    len(results), len(results) + len(failures))
        return run_dir

    def _write_batch_outputs(self, results: List[PlantResult],
                             failures: List[Tuple[str, str]], run_dir: Path,
                             input_dir: Path, run_label: str) -> None:
        """Write master CSV, dashboard, Markdown, Excel, and failure log."""
        if results:
            summary_df = pd.DataFrame(
                [{"Plant_ID": r.plant_id, **r.indices} for r in results])
            summary_df.to_csv(run_dir / "Master_Plant_Summary.csv", index=False)
            logger.info("Master summary CSV saved.")

            spectral_data = {r.plant_id: r.mean_spectrum for r in results}
            wavelengths = results[0].wavelengths
            if any(r.wavelengths.shape != wavelengths.shape for r in results):
                logger.warning("Plants have differing band counts; master dashboard uses "
                               "the first plant's wavelength axis.")

            logger.info("Generating master dashboard...")
            generate_master_dashboard(summary_df, spectral_data, wavelengths,
                                      run_dir / "Final_Visualizations.png", self.config)

            logger.info("Generating Markdown report...")
            generate_markdown_report(summary_df, run_dir / "Run_Interpretation_Report.md",
                                     input_dir, run_label, len(failures), self.config)

            logger.info("Generating Excel workbook...")
            try:
                metadata = self._run_metadata(input_dir, len(summary_df))
                path = ExcelReportBuilder(summary_df, spectral_data, wavelengths,
                                          run_dir, metadata, self.config).build(
                    run_dir / "HSI_Complete_Analysis.xlsx")
                logger.info("Excel report saved -> %s", path.name)
            except Exception as exc:  # workbook generation is non-critical
                logger.error("Failed to generate Excel workbook: %s", exc)

            # -- Tidy long data + interactive factorial dashboard ----------
            logger.info("Building tidy data + factorial dashboard...")
            try:
                metadata_df = load_factor_metadata(self._metadata_path, self.config)
                trait_cols = resolve_traits(summary_df, self.config)
                wide, factor_cols = resolve_factors(summary_df, metadata_df, self.config)
                tidy_df = build_tidy_long(wide, factor_cols, trait_cols)
                stats_df = build_summary_stats(tidy_df, factor_cols)

                tidy_df.to_csv(run_dir / "Tidy_Long_Data.csv", index=False)
                dash_path = build_factorial_dashboard(
                    tidy_df, stats_df, factor_cols, trait_cols,
                    run_dir / self.config.factorial.dashboard_filename, self.config)
                logger.info("Factorial dashboard saved -> %s (%d rows, %d factor(s), %d trait(s))",
                            dash_path.name, len(tidy_df), len(factor_cols), len(trait_cols))
            except Exception as exc:  # dashboard is an add-on; never fail the run
                logger.error("Failed to build factorial dashboard: %s", exc)
        else:
            logger.warning("No plants processed successfully; skipping batch reports.")

        if failures:
            pd.DataFrame(failures, columns=["Plant_ID", "Error_Traceback"]).to_csv(
                run_dir / "failed_plants.csv", index=False)
            logger.warning("%d plant(s) failed - see failed_plants.csv", len(failures))

    def _run_metadata(self, input_dir: Path, n_plants: int) -> Dict[str, Any]:
        """Assemble the metadata dict rendered on the Excel metadata sheet."""
        import platform

        seg = self.config.segmentation
        return {
            "Pipeline Version": __version__,
            "Execution Time": f"{datetime.now():%Y-%m-%d %H:%M:%S}",
            "Computer Name": platform.node(),
            "Python Version": sys.version.split()[0],
            "Total Plants Processed": n_plants,
            "Input Directory": str(input_dir),
            "NDVI Threshold": seg.ndvi_threshold,
            "NIR Brightness Threshold": seg.nir_brightness_thresh,
            "Min Plant Area (px)": seg.min_plant_area_px,
            "Tile Size (px)": self.config.processing.tile_size,
        }


# =============================================================================
# Run-directory helpers
# =============================================================================
def _next_run_number(output_dir: Path) -> int:
    """Return the next ``Run_NNN`` sequence number under ``output_dir``."""
    if not output_dir.is_dir():
        return 1
    highest = 0
    for child in output_dir.iterdir():
        if child.is_dir() and child.name.startswith("Run_"):
            parts = child.name.split("_")
            if len(parts) >= 2 and parts[1].isdigit():
                highest = max(highest, int(parts[1]))
    return highest + 1


def _archive_context(run_dir: Path, output_dir: Path, run_label: str) -> None:
    """Record a pointer to the latest run and archive the executing script.

    Best-effort: ``__file__`` may be undefined (e.g. in a REPL), so failures are
    logged at debug level rather than raised.
    """
    try:
        (output_dir / "latest_run.txt").write_text(
            f"{run_label}\n{run_dir}\n", encoding="utf-8")
    except OSError as exc:
        logger.debug("Could not write latest_run pointer: %s", exc)

    script = globals().get("__file__")
    if script:
        try:
            import shutil

            shutil.copy(Path(script).resolve(), run_dir / "executed_script.py")
        except OSError as exc:
            logger.debug("Could not archive script: %s", exc)


# =============================================================================
# CLI
# =============================================================================
def _build_config(config_path: Optional[Path], overrides: Dict[str, Any]) -> PipelineConfig:
    """Load base config (YAML or defaults) and apply non-None CLI overrides."""
    config = PipelineConfig.from_yaml(config_path) if config_path else PipelineConfig()
    seg_map = {"ndvi_threshold": "ndvi_threshold",
               "min_plant_area_px": "min_plant_area_px"}
    for cli_key, attr in seg_map.items():
        if overrides.get(cli_key) is not None:
            setattr(config.segmentation, attr, overrides[cli_key])
    if overrides.get("tile_size") is not None:
        config.processing.tile_size = overrides["tile_size"]
    return config


def main() -> None:
    """Command-line entry point (thin ``click`` wrapper around :class:`HSIPipeline`)."""
    import click

    @click.command(context_settings={"help_option_names": ["-h", "--help"]})
    @click.option("--input", "-i", "input_dir", type=click.Path(file_okay=False, path_type=Path),
                  help="Root folder containing Specim IQ plant captures.")
    @click.option("--output", "-o", "output_dir", default=Path("./results"), show_default=True,
                  type=click.Path(file_okay=False, path_type=Path),
                  help="Destination directory for run outputs.")
    @click.option("--config", "-c", "config_path", default=None,
                  type=click.Path(exists=True, dir_okay=False, path_type=Path),
                  help="YAML configuration file (CLI options override its values).")
    @click.option("--metadata", "-m", "metadata_path", default=None,
                  type=click.Path(exists=True, dir_okay=False, path_type=Path),
                  help="Experiment-design table (CSV/Excel) of factor levels per scan; "
                       "joined into the tidy dashboard export.")
    @click.option("--tile-size", type=int, default=None,
                  help="Spatial tile edge in px for streaming reads (memory/speed trade-off).")
    @click.option("--ndvi-threshold", type=float, default=None,
                  help="Override the NDVI segmentation threshold.")
    @click.option("--min-plant-area-px", type=int, default=None,
                  help="Override the minimum plant area (px).")
    @click.option("--log-level", type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR"]),
                  default="INFO", show_default=True, help="Console/file logging verbosity.")
    @click.option("--init-config", "init_config", default=None,
                  type=click.Path(dir_okay=False, path_type=Path),
                  help="Write a default config.yaml to this path and exit.")
    @click.version_option(__version__, "--version", "-V")
    def cli(input_dir: Optional[Path], output_dir: Path, config_path: Optional[Path],
            metadata_path: Optional[Path],
            tile_size: Optional[int], ndvi_threshold: Optional[float],
            min_plant_area_px: Optional[int], log_level: str,
            init_config: Optional[Path]) -> None:
        """Analyse hyperspectral plant captures and emit reports.

        \b
        Examples:
          python hsi_pipeline.py --input ./data --output ./results
          python hsi_pipeline.py -i ./data -o ./out -c configs/config.yaml
          python hsi_pipeline.py -i ./data -o ./out -m design.csv
          python hsi_pipeline.py --init-config configs/config.yaml
        """
        configure_logging(None, level=log_level)

        if init_config is not None:
            PipelineConfig().to_yaml(init_config)
            click.echo(f"Wrote default configuration to {init_config}")
            return

        if input_dir is None:
            raise click.UsageError("Missing option '--input' / '-i' (dataset root).")
        if not input_dir.is_dir():
            raise click.BadParameter(f"Input directory does not exist: {input_dir}",
                                     param_hint="'--input'")

        try:
            config = _build_config(config_path, {
                "tile_size": tile_size, "ndvi_threshold": ndvi_threshold,
                "min_plant_area_px": min_plant_area_px})
        except ConfigError as exc:
            raise click.ClickException(f"Configuration error: {exc}") from exc

        HSIPipeline(config).run(input_dir, output_dir, metadata_path=metadata_path)

    cli()


if __name__ == "__main__":
    main()
