"""Small synthetic comps for the smoke gates of the comp.* checks (no stock plates needed):
textured, grainy linear background and element, a soft disc matte moving 3 px per frame, a
correct premultiplied over or a planted defect. Deterministic per seed."""
from __future__ import annotations

import numpy as np


def field(rng, size, level, contrast=0.2, grain=0.02):
    import cv2
    f = cv2.GaussianBlur(rng.normal(0, 1, (size, size)).astype(np.float32), (0, 0), 6)
    f = f / (f.std() + 1e-6) * contrast
    rgb = level * np.exp2(f)[..., None] * np.array([1.0, 0.95, 0.85], np.float32)
    return (rgb * (1 + rng.normal(0, grain, rgb.shape))).astype(np.float32)


def disc_alpha(size, cx, cy, r, soft, ss=4):
    import cv2
    big = np.zeros((size * ss, size * ss), np.uint8)
    cv2.circle(big, (int(round(cx * ss * 16)), int(round(cy * ss * 16))), int(round(r * ss * 16)),
               255, -1, lineType=cv2.LINE_8, shift=4)
    a = big.reshape(size, ss, size, ss).mean(axis=(1, 3)).astype(np.float32) / 255.0
    return cv2.GaussianBlur(a, (0, 0), soft) if soft > 0 else a


def comp(defect="clean", size=256, n=1, seed=0, bg_level=0.18, fg_level=0.25, soft=1.0):
    """[(final linear RGB, alpha, truth)] for n frames."""
    rng = np.random.default_rng(seed)
    out = []
    for i in range(n):
        B = field(rng, size, bg_level)
        F = field(rng, size, fg_level)
        a = disc_alpha(size, size / 2 + 3 * i, size / 2, size * 0.27, soft)
        A = a[..., None]
        C = A * F + (1 - A) * B
        truth = (a > 0.05) & (a < 0.95)
        if defect == "double_premult":
            C = A * A * F + (1 - A) * B
        elif defect == "missing_premult":
            C = F * (a > 0.01)[..., None] + (1 - A) * B
            truth = (a > 0.01) & (a < 0.95)
        elif defect == "sharpened":
            import cv2
            d = np.clip(C, 0, None) ** (1 / 2.4)
            d = d + 0.8 * (d - cv2.GaussianBlur(d, (0, 0), 1.0))
            C = np.clip(d, 0, None) ** 2.4
        elif defect != "clean":
            raise ValueError(defect)
        out.append((C.astype(np.float32), a, truth))
    return out
