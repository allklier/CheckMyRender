"""`comp.dark_fringe` / `comp.bright_fringe` (D37): premultiply errors on matte edges.

Dark = doubled premultiply (C = a^2 F + (1 - a) B): a thin dip below BOTH sides at the
partial-alpha band, without the bright overshoot a sharpening filter puts next to it. Bright =
missing premultiply / extra unpremultiply (C = F + (1 - a) B): a thin bump above both sides
without the matching undershoot. From the final alone (black/white top-hat in log2 stops over
a per-level noise sigma, physical depth limit from the two side levels, clutter penalty), and
with the job's mattes also the premultiply model (`core.premult_k`: k ~ -1 doubled, >= +1
missing) and the distance-to-band factor. Method and measurements: CLAUDE.md in this folder."""
from __future__ import annotations

from ...engine import register
from .base import CompCheck, comp_params


class _Fringe(CompCheck):
    sign = -1
    params_schema = comp_params(z={"type": "number", "minimum": 0},
                                kernel={"type": "integer", "minimum": 3, "maximum": 31},
                                min_px={"type": "integer", "minimum": 1})
    defaults = {"threshold": 25.0, "budget": 10}

    def prepare(self, ctx, frames, p):
        from . import core
        cfg = core.FringeCfg()
        for k in ("z", "kernel", "min_px"):
            if k in p:
                setattr(cfg, k, p[k])
        return {"cfg": cfg, "mcfg": core.ModelCfg()}

    def frame_regions(self, i, rgb_linear, alphas, state, p):
        from . import core
        return core.fringe_frame(i, rgb_linear, self.sign, state["cfg"], state["mcfg"],
                                 alphas=alphas)


@register
class DarkFringe(_Fringe):
    id = "comp.dark_fringe"
    kind = "dark_fringe"
    what = "dark fringe (doubled premultiply)"
    sign = -1


@register
class BrightFringe(_Fringe):
    id = "comp.bright_fringe"
    kind = "bright_fringe"
    what = "bright fringe (missing premultiply)"
    sign = 1
