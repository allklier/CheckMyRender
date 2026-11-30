"""Colour spaces for the offline colour check (D36): names, primaries, transfer functions and the
transform of the final into the offline's space. numpy only (imported when the check runs).

Vocabulary (`inputs.offline.colour`, spec `video.working_space`, check param `final_colour`):
an alias from ALIASES, or the generic form `TRANSFER.PRIMARIES` with names from TRANSFERS and
PRIMARIES (e.g. `slog3.sgamut3cine`, `linear.ap1`, `bt1886.bt709`). Display-referred spaces
(transfer `bt1886`) are compared through the simple tone map below; scene-referred spaces are
compared in scene-linear light.

Sources (every constant below; values cross-checked against colour-science 0.4.7, see
offline/CLAUDE.md "Verification of constants"):
- BT.709 primaries / D65: ITU-R BT.709-6 (2015), Part 1 items 1.3, 1.4.
- BT.2020 primaries: ITU-R BT.2020-2 (2015), Table 3.
- BT.1886 EOTF: ITU-R BT.1886 (2011), Annex 1, L = a * max(V + b, 0)^2.4; with Lw = 1, Lb = 0:
  a = 1, b = 0, so L = V^2.4 (relative display light).
- ACES AP0 (ACES2065-1): SMPTE ST 2065-1:2012, section 4.1; ACES white point (0.32168, 0.33767).
- ACES AP1 (ACEScg, ACEScct): Academy S-2014-004 (ACEScg), section 4.1; S-2016-001 (ACEScct)
  section 4.4 for the ACEScct curve (constants 10.5402377416545, 0.0729055341958355, 9.72,
  17.52, break 0.0078125 / 0.155251141552511).
- S-Gamut3.Cine, S-Gamut3 primaries and S-Log3: Sony, "Technical Summary for S-Gamut3.Cine/S-Log3
  and S-Gamut3/S-Log3" (2014): S-Log3 out = (420 + log10((in + 0.01) / 0.19) * 261.5) / 1023 for
  in >= 0.01125, else (in * (171.2102946929 - 95) / 0.01125 + 95) / 1023 (in = scene reflectance,
  0.18 = grey).
- ARRI Wide Gamut 3: ARRI, "ALEXA Log C Curve - Usage in VFX" (2017), section 3.
- ARRI Wide Gamut 4: ARRI, "ARRI LogC4 Logarithmic Color Space Specification" (2022), table 1.
- REDWideGamutRGB and Log3G10 (v3 = with the 0.01 offset): RED, "White Paper on REDWideGamutRGB
  and Log3G10" (2017): y = 0.224282 * log10((x + 0.01) * 155.975327 + 1) for x >= -0.01, else
  (x + 0.01) * 15.1927.
- P3-D65: SMPTE EG 432-1:2010 (P3 primaries), D65 white.
- Normalised primary matrix: SMPTE RP 177-1993, section 3.3.
- Chromatic adaptation between ACES white and D65: von Kries in CAT02 cone space, CIE 159:2004
  (CIECAM02) M_CAT02, full adaptation (the default of colour-science's matrix_RGB_to_RGB).
- CIELAB: CIE 15:2004, section 8.2.1 (reference white = the space's white, Y_n = 1).
- Tone map (display-referred spaces only): Reinhard et al. 2002, "Photographic Tone Reproduction
  for Digital Images", eq. 3, L_d = L / (1 + L), per channel. NOT a real display transform: only
  the RELATIVE change between shots is judged, so any fixed monotonic curve serves (D36).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import numpy as np

D65 = (0.3127, 0.3290)
ACES_WHITE = (0.32168, 0.33767)

# name -> ((red xy), (green xy), (blue xy)), white xy, label
PRIMARIES = {
    "bt709": (((0.640, 0.330), (0.300, 0.600), (0.150, 0.060)), D65, "Rec.709"),
    "bt2020": (((0.708, 0.292), (0.170, 0.797), (0.131, 0.046)), D65, "Rec.2020"),
    "p3d65": (((0.680, 0.320), (0.265, 0.690), (0.150, 0.060)), D65, "P3-D65"),
    "ap0": (((0.7347, 0.2653), (0.0000, 1.0000), (0.0001, -0.0770)), ACES_WHITE, "ACES AP0"),
    "ap1": (((0.713, 0.293), (0.165, 0.830), (0.128, 0.044)), ACES_WHITE, "ACES AP1"),
    "sgamut3cine": (((0.766, 0.275), (0.225, 0.800), (0.089, -0.087)), D65, "S-Gamut3.Cine"),
    "sgamut3": (((0.730, 0.280), (0.140, 0.855), (0.100, -0.050)), D65, "S-Gamut3"),
    "awg3": (((0.6840, 0.3130), (0.2210, 0.8480), (0.0861, -0.1020)), D65, "ARRI Wide Gamut 3"),
    "awg4": (((0.7347, 0.2653), (0.1424, 0.8576), (0.0991, -0.0308)), D65, "ARRI Wide Gamut 4"),
    "rwg": (((0.780308, 0.304253), (0.121595, 1.493994), (0.095612, -0.084589)), D65,
            "REDWideGamutRGB"),
}
TRANSFERS = ("linear", "bt1886", "slog3", "acescct", "log3g10")
DISPLAY_TRANSFERS = ("bt1886",)

# alias -> (transfer, primaries)
ALIASES = {
    "rec709": ("bt1886", "bt709"),            # display-referred Rec.709 / BT.1886 (D36 default)
    "acescg": ("linear", "ap1"),
    "aces": ("linear", "ap0"), "aces2065-1": ("linear", "ap0"),
    "acescct": ("acescct", "ap1"),
    "slog3_sgamut3cine": ("slog3", "sgamut3cine"), "slog3_sgamut3": ("slog3", "sgamut3"),
    "lin_sgamut3cine": ("linear", "sgamut3cine"), "lin_sgamut3": ("linear", "sgamut3"),
    "lin_rec709": ("linear", "bt709"), "lin_rec2020": ("linear", "bt2020"),
    "lin_p3d65": ("linear", "p3d65"), "lin_awg3": ("linear", "awg3"), "lin_awg4": ("linear", "awg4"),
    "log3g10_rwg": ("log3g10", "rwg"), "lin_rwg": ("linear", "rwg"),
}
_GENERIC = re.compile(r"^([a-z0-9]+)\.([a-z0-9]+)$")


class ColourSpaceError(ValueError):
    """A colour space name the check does not understand."""


@dataclass(frozen=True)
class Space:
    name: str          # as given
    transfer: str
    primaries: str

    @property
    def display(self) -> bool:
        return self.transfer in DISPLAY_TRANSFERS

    @property
    def label(self) -> str:
        return f"{self.transfer}/{PRIMARIES[self.primaries][2]}"


def known_names() -> list[str]:
    return sorted(ALIASES) + ["TRANSFER.PRIMARIES"]


def parse(name: str) -> Space:
    """A Space from an alias or `TRANSFER.PRIMARIES` (case-insensitive); ColourSpaceError else."""
    key = (name or "").strip().lower()
    if key in ALIASES:
        return Space(name, *ALIASES[key])
    m = _GENERIC.match(key)
    if m and m.group(1) in TRANSFERS and m.group(2) in PRIMARIES:
        return Space(name, m.group(1), m.group(2))
    raise ColourSpaceError(
        f"unknown colour space '{name}': use one of {', '.join(sorted(ALIASES))}, or "
        f"TRANSFER.PRIMARIES with TRANSFER in {', '.join(TRANSFERS)} and PRIMARIES in "
        f"{', '.join(PRIMARIES)}")


# --- primaries ---------------------------------------------------------------------------
def _xyz(xy):
    x, y = xy
    return np.array([x / y, 1.0, (1.0 - x - y) / y])


def npm(primaries: str) -> np.ndarray:
    """RGB -> XYZ normalised primary matrix (SMPTE RP 177-1993, 3.3): white RGB 1,1,1 -> Y 1."""
    prim, white, _ = PRIMARIES[primaries]
    P = np.stack([_xyz(p) for p in prim], axis=1)
    S = np.linalg.solve(P, _xyz(white))
    return P * S[None, :]


M_CAT02 = np.array([[0.7328, 0.4296, -0.1624],      # CIE 159:2004
                    [-0.7036, 1.6975, 0.0061],
                    [0.0030, 0.0136, 0.9834]])


def cat02(src_white, dst_white) -> np.ndarray:
    """XYZ -> XYZ von Kries adaptation in CAT02 space (complete adaptation)."""
    if tuple(src_white) == tuple(dst_white):
        return np.eye(3)
    s, d = M_CAT02 @ _xyz(src_white), M_CAT02 @ _xyz(dst_white)
    return np.linalg.inv(M_CAT02) @ np.diag(d / s) @ M_CAT02


def rgb_to_rgb(src: str, dst: str) -> np.ndarray:
    """Linear RGB matrix src primaries -> dst primaries (CAT02 between differing whites)."""
    if src == dst:
        return np.eye(3)
    a = cat02(PRIMARIES[src][1], PRIMARIES[dst][1])
    return np.linalg.inv(npm(dst)) @ a @ npm(src)


# --- transfer functions (code value <-> linear) ------------------------------------------
_SL3_CUT_LIN, _SL3_CUT_CODE = 0.01125000, 171.2102946929 / 1023.0
_CCT_A, _CCT_B = 10.5402377416545, 0.0729055341958355
_CCT_CUT_LIN, _CCT_CUT_CODE = 0.0078125, 0.155251141552511
_L3G_A, _L3G_B, _L3G_C, _L3G_G = 0.224282, 155.975327, 0.01, 15.1927


def to_linear(code, transfer: str) -> np.ndarray:
    """Code values -> linear light (scene-linear; for bt1886 relative display light)."""
    v = np.asarray(code, dtype=np.float64)
    if transfer == "linear":
        return v.copy()
    if transfer == "bt1886":
        return np.maximum(v, 0.0) ** 2.4
    if transfer == "slog3":
        hi = 10.0 ** ((v * 1023.0 - 420.0) / 261.5) * 0.19 - 0.01
        lo = (v * 1023.0 - 95.0) * _SL3_CUT_LIN / (171.2102946929 - 95.0)
        return np.where(v >= _SL3_CUT_CODE, hi, lo)
    if transfer == "acescct":
        return np.where(v <= _CCT_CUT_CODE, (v - _CCT_B) / _CCT_A,
                        2.0 ** (np.minimum(v, 1.5) * 17.52 - 9.72))
    if transfer == "log3g10":
        return np.where(v < 0.0, v / _L3G_G - _L3G_C,
                        (10.0 ** (v / _L3G_A) - 1.0) / _L3G_B - _L3G_C)
    raise ColourSpaceError(f"unknown transfer {transfer}")


def from_linear(lin, transfer: str) -> np.ndarray:
    """Linear light -> code values (inverse of to_linear)."""
    x = np.asarray(lin, dtype=np.float64)
    if transfer == "linear":
        return x.copy()
    if transfer == "bt1886":
        return np.maximum(x, 0.0) ** (1.0 / 2.4)
    if transfer == "slog3":
        hi = (420.0 + np.log10((np.maximum(x, _SL3_CUT_LIN) + 0.01) / 0.19) * 261.5) / 1023.0
        lo = (x * (171.2102946929 - 95.0) / _SL3_CUT_LIN + 95.0) / 1023.0
        return np.where(x >= _SL3_CUT_LIN, hi, lo)
    if transfer == "acescct":
        return np.where(x <= _CCT_CUT_LIN, _CCT_A * x + _CCT_B,
                        (np.log2(np.maximum(x, 1e-10)) + 9.72) / 17.52)
    if transfer == "log3g10":
        y = x + _L3G_C
        return np.where(y < 0.0, y * _L3G_G,
                        _L3G_A * np.log10(np.maximum(y, 0.0) * _L3G_B + 1.0))
    raise ColourSpaceError(f"unknown transfer {transfer}")


# --- tone map and perceptual space -------------------------------------------------------
DISPLAY_MAX = 0.95      # display light above this is not inverted (Reinhard inverse blows up)


def tone(x) -> np.ndarray:
    """Scene-linear -> relative display light, Reinhard L / (1 + L) per channel (negatives 0)."""
    x = np.maximum(np.asarray(x, dtype=np.float64), 0.0)
    return x / (1.0 + x)


def untone(d) -> np.ndarray:
    """Inverse of tone() for display light in [0, DISPLAY_MAX]."""
    d = np.clip(np.asarray(d, dtype=np.float64), 0.0, DISPLAY_MAX)
    return d / (1.0 - d)


def lab(lin_rgb, primaries: str) -> np.ndarray:
    """CIELAB (CIE 15:2004) of linear RGB [..., 3] in `primaries`, white = that space's white."""
    xyz = np.asarray(lin_rgb, dtype=np.float64) @ npm(primaries).T      # white -> (Xn, 1, Zn)
    w = _xyz(PRIMARIES[primaries][1])
    t = xyz / w
    e = (6.0 / 29.0) ** 3
    f = np.where(t > e, np.cbrt(np.maximum(t, e)), t / (3 * (6.0 / 29.0) ** 2) + 4.0 / 29.0)
    return np.stack([116.0 * f[..., 1] - 16.0, 500.0 * (f[..., 0] - f[..., 1]),
                     200.0 * (f[..., 1] - f[..., 2])], axis=-1)


# --- final -> offline ---------------------------------------------------------------------
@dataclass(frozen=True)
class Transform:
    """How the final's values are compared with the offline's.

    `final_to_ref(final_code)` -> linear light in the offline's primaries (scene-linear);
    `offline_to_ref(offline_code)` -> the same domain from the offline's code values (for a
    display offline: BT.1886 EOTF then the inverse tone map); `ref_to_view(lin)` -> display
    light used for the perceptual comparison (tone map, for every offline kind, so distances
    are comparable); `valid_offline(code)` -> samples that can be inverted (not clipped)."""
    final: Space
    offline: Space

    @property
    def matrix(self) -> np.ndarray:
        return rgb_to_rgb(self.final.primaries, self.offline.primaries)

    def final_to_ref(self, code) -> np.ndarray:
        lin = to_linear(code, self.final.transfer)
        if self.final.display:
            lin = untone(lin)
        return lin @ self.matrix.T

    def offline_to_ref(self, code) -> np.ndarray:
        lin = to_linear(code, self.offline.transfer)
        return untone(lin) if self.offline.display else lin

    @staticmethod
    def ref_to_view(lin) -> np.ndarray:
        return tone(lin)

    def view_lab(self, lin) -> np.ndarray:
        return lab(tone(lin), self.offline.primaries)

    def valid_offline(self, code, lo: float = 0.02, hi: float = 0.97) -> np.ndarray:
        """Per sample: every channel inside (lo, hi) of the code range (no clip, no crush)."""
        c = np.asarray(code)
        return np.all((c > lo) & (c < hi), axis=-1)

    def ref_to_offline_code(self, lin) -> np.ndarray:
        """Reference-domain linear light -> the offline's code values (for surrogates/tests)."""
        x = tone(lin) if self.offline.display else np.asarray(lin, dtype=np.float64)
        return from_linear(x, self.offline.transfer)
