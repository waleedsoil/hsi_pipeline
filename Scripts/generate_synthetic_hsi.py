#!/usr/bin/env python3
"""Generate a synthetic Specim IQ-style hyperspectral dataset for testing.

This lets anyone exercise the pipeline without proprietary field data. It
writes ENVI cubes (``.hdr`` + ``.raw``) laid out in the folder structure the
pipeline discovers::

    <out>/<PlantID>/capture/<PlantID>.hdr
                            <PlantID>.raw
                            DARKREF_<PlantID>.hdr / .raw
                            WHITEREF_<PlantID>.hdr / .raw

Each cube contains a central "leaf" region with a plausible vegetation
reflectance signature over a dark background, plus dark/white calibration
references, so calibration, segmentation, and index computation all have
something meaningful to act on.

Usage
-----
    python scripts/generate_synthetic_hsi.py --out ./data --plants 4
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
from spectral.io import envi

# Specim IQ records 204 bands spanning roughly 397-1004 nm.
N_BANDS = 204
WL_MIN, WL_MAX = 397.0, 1004.0
DARK_DN = 60.0
WHITE_DN = 4050.0


def _vegetation_reflectance(wl: np.ndarray, vigor: float) -> np.ndarray:
    """Return a stylised leaf reflectance curve in [0, 1] for wavelengths ``wl``.

    ``vigor`` in [0, 1] scales the NIR plateau and red-edge slope so different
    plants segment out with different NDVI/health scores.
    """
    green_bump = 0.16 * np.exp(-((wl - 550.0) ** 2) / (2 * 25.0 ** 2))
    red_trough = 0.06 + 0.02 * np.exp(-((wl - 675.0) ** 2) / (2 * 20.0 ** 2)) * -1
    nir_plateau = (0.25 + 0.45 * vigor) / (1.0 + np.exp(-(wl - 730.0) / 12.0))
    refl = 0.05 + green_bump + np.clip(red_trough, 0, None) + nir_plateau
    return np.clip(refl, 0.0, 0.95)


def _make_cube(rows: int, cols: int, wl: np.ndarray, vigor: float,
               rng: np.random.Generator) -> np.ndarray:
    """Build a raw-DN cube of shape ``(rows, cols, bands)`` (float32)."""
    leaf = _vegetation_reflectance(wl, vigor)
    background = np.full_like(wl, 0.02)

    # Elliptical leaf mask centred in the frame.
    yy, xx = np.mgrid[0:rows, 0:cols]
    cy, cx = rows / 2.0, cols / 2.0
    ellipse = ((yy - cy) / (rows * 0.3)) ** 2 + ((xx - cx) / (cols * 0.3)) ** 2
    is_leaf = ellipse <= 1.0

    refl = np.where(is_leaf[..., None], leaf[None, None, :], background[None, None, :])
    refl = refl + rng.normal(0.0, 0.01, size=refl.shape)
    refl = np.clip(refl, 0.0, 1.0)

    # Convert reflectance back to raw digital numbers: DN = R*(white-dark)+dark.
    dn = refl * (WHITE_DN - DARK_DN) + DARK_DN
    return dn.astype(np.float32)


def _save(path: Path, cube: np.ndarray, wl: np.ndarray) -> None:
    metadata = {
        "wavelength": [f"{w:.3f}" for w in wl],
        "wavelength units": "nm",
        "interleave": "bil",
    }
    envi.save_image(str(path), cube, metadata=metadata, dtype=np.float32,
                    interleave="bil", ext=".raw", force=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate synthetic Specim IQ HSI data.")
    parser.add_argument("--out", type=Path, default=Path("./data"))
    parser.add_argument("--plants", type=int, default=4)
    parser.add_argument("--rows", type=int, default=40)
    parser.add_argument("--cols", type=int, default=48)
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args()

    rng = np.random.default_rng(args.seed)
    wl = np.linspace(WL_MIN, WL_MAX, N_BANDS)
    vigors = np.linspace(0.35, 0.95, args.plants)

    for i, vigor in enumerate(vigors):
        pid = f"Plant_{chr(ord('A') + i)}"
        cap = args.out / pid / "capture"
        cap.mkdir(parents=True, exist_ok=True)

        cube = _make_cube(args.rows, args.cols, wl, float(vigor), rng)
        dark = np.full((4, args.cols, N_BANDS), DARK_DN, np.float32)
        dark += rng.normal(0, 2, dark.shape).astype(np.float32)
        white = np.full((4, args.cols, N_BANDS), WHITE_DN, np.float32)
        white += rng.normal(0, 20, white.shape).astype(np.float32)

        _save(cap / f"{pid}.hdr", cube, wl)
        _save(cap / f"DARKREF_{pid}.hdr", dark, wl)
        _save(cap / f"WHITEREF_{pid}.hdr", white, wl)
        print(f"  wrote {pid}  (vigor={vigor:.2f})  -> {cap}")

    print(f"Done. {args.plants} plant(s) under {args.out.resolve()}")


if __name__ == "__main__":
    main()
