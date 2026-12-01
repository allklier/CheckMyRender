"""offline.content (D42) numeric core: the share of the offline's structure the render reproduces,
on one aligned frame pair. numpy + OpenCV; no media.

Both pictures are compared as luma code values on the offline's raster (the render warped onto
it and converted to the offline's code values, offline/pipeline.py). Structure = the offline's
gradient magnitude (Sobel on a lightly blurred luma); "edge pixels" = the strongest
`EDGE_TOP` share of the usable pixels, never weaker than `EDGE_MIN` (a flat offline has none).
Per tile, zero-mean normalised cross-correlation (ZNCC) of the two lumas' detail (luma minus
its Gaussian blur, sigma `HIGHPASS`): invariant to the offline's grade (gain and offset per
tile; a tone curve is close to affine inside a tile), high where the render shows the same
structure, low where an element is missing (blurred or painted away: the low frequencies that
remain do not count), replaced or another take. Reproduced share = edge energy (sum of the offline's gradient magnitude on edge pixels) in
tiles with ZNCC >= `NCC_MIN`, over the edge energy of every judged tile. Tiles with less than
half their pixels usable (matte, burn-ins, outside the render's footprint) are not judged.
"""
from __future__ import annotations

import numpy as np

TILE = 16             # px at the analysis width (640: 40 x 22 tiles in a 16:9 offline)
NCC_MIN = 0.5         # tile correlation for "the render reproduces this structure"
EDGE_TOP = 0.2        # strongest 20 % of the usable pixels are edge pixels ...
EDGE_MIN = 0.01       # ... with a gradient magnitude of at least this (code values / px)
Y709 = np.array([0.2126, 0.7152, 0.0722], np.float32)


HIGHPASS = 3.0         # px: the correlation is taken on luma minus its Gaussian blur of this
                       # sigma (detail only: a blurred-away element keeps its low frequencies)


def _luma(rgb):
    import cv2
    y = np.nan_to_num(rgb[..., :3]).astype(np.float32) @ Y709
    return cv2.GaussianBlur(y, (0, 0), 1.0)


def _highpass(y):
    import cv2
    return y - cv2.GaussianBlur(y, (0, 0), HIGHPASS)


def _grad(y):
    import cv2
    gx = cv2.Sobel(y, cv2.CV_32F, 1, 0, ksize=3) / 8.0
    gy = cv2.Sobel(y, cv2.CV_32F, 0, 1, ksize=3) / 8.0
    return np.sqrt(gx * gx + gy * gy)


def _tiles(x, t):
    h, w = x.shape[:2]
    th, tw = h // t, w // t
    return x[:th * t, :tw * t].reshape(th, t, tw, t).swapaxes(1, 2).reshape(th, tw, t * t)


def edge_match(offline_rgb, render_rgb, usable, tile=TILE, ncc_min=NCC_MIN, edge_top=EDGE_TOP,
               edge_min=EDGE_MIN) -> dict:
    """offline_rgb, render_rgb [h, w, 3] code values on the same raster; usable bool [h, w].
    -> {energy (offline edge energy judged), reproduced (part of it in matching tiles), share
    (reproduced / energy, None without edges), tiles_judged, tiles_matching, ncc [th, tw]
    (NaN = not judged)}."""
    yo, yr = _luma(offline_rgb), _luma(render_rgb)
    g = _grad(yo)
    ok = usable & np.isfinite(yr)
    if ok.sum() < 64:
        return {"energy": 0.0, "reproduced": 0.0, "share": None, "tiles_judged": 0,
                "tiles_matching": 0, "ncc": None}
    thr = max(edge_min, float(np.percentile(g[ok], 100 * (1 - edge_top))))
    edge = ok & (g >= thr)
    O, R, U, E, G = (_tiles(a, tile) for a in (_highpass(yo), _highpass(np.nan_to_num(yr)),
                                                ok.astype(np.float32), edge.astype(np.float32), g))
    n = U.sum(-1)
    judged = n >= 0.5 * tile * tile
    mo = (O * U).sum(-1) / np.maximum(n, 1)
    mr = (R * U).sum(-1) / np.maximum(n, 1)
    do, dr = (O - mo[..., None]) * U, (R - mr[..., None]) * U
    soo, srr, sor = (do * do).sum(-1), (dr * dr).sum(-1), (do * dr).sum(-1)
    ncc = np.where((soo > 1e-8) & (srr > 1e-8), sor / np.sqrt(np.maximum(soo * srr, 1e-16)), 0.0)
    energy_t = (G * E).sum(-1)
    match = judged & (ncc >= ncc_min)
    energy = float(energy_t[judged].sum())
    rep = float(energy_t[match].sum())
    return {"energy": energy, "reproduced": rep, "share": (rep / energy) if energy > 0 else None,
            "tiles_judged": int((judged & (energy_t > 0)).sum()),
            "tiles_matching": int((match & (energy_t > 0)).sum()),
            "ncc": np.where(judged, ncc, np.nan)}


def shot_share(per_frame: list[dict]) -> float | None:
    """Edge-energy weighted share over a shot's frames (None without offline edges)."""
    e = sum(x["energy"] for x in per_frame)
    return (sum(x["reproduced"] for x in per_frame) / e) if e > 0 else None
