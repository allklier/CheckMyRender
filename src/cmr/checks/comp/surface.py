"""`comp.edge_sharpness` and `comp.grain_mismatch` (D37): an element whose edges are much
harder/softer than the picture's edges around it, and an element with much less grain than
the plate at the same level. Detail: CLAUDE.md in this folder."""
from __future__ import annotations

from ...engine import register
from .base import CompCheck, comp_params


@register
class EdgeSharpness(CompCheck):
    id = "comp.edge_sharpness"
    kind = "edge_sharpness"
    what = "edge sharpness mismatch"
    # final-only edge widths did not separate planted hard/soft edges from plate edges (0/16
    # on the surrogates): the check needs the element's matte (SKIPPED without it)
    requires_inputs = ("mattes",)
    params_schema = comp_params(r_min={"type": "number", "minimum": 0})
    defaults = {"threshold": 40.0, "budget": 10}

    def prepare(self, ctx, frames, p):
        from .core import SharpCfg
        cfg = SharpCfg()
        if "r_min" in p:
            cfg.r_min = p["r_min"]
        return {"cfg": cfg}

    def frame_regions(self, i, rgb_linear, alphas, state, p):
        from .core import sharpness_regions
        return sharpness_regions(i, rgb_linear, state["cfg"], alphas=alphas)

    def group(self, region):
        return region.features.get("edge")

    def kind_of(self, region):
        return f"edge_{region.features.get('edge')}"

    def label(self, ev):
        return f"{'too hard' if ev['features'].get('edge') == 'hard' else 'too soft'} edge"


@register
class GrainMismatch(CompCheck):
    id = "comp.grain_mismatch"
    kind = "grain_mismatch"
    what = "grain mismatch"
    params_schema = comp_params(r_min={"type": "number", "minimum": 0})
    defaults = {"threshold": 34.0, "budget": 10}
    link_pad = 48

    def prepare(self, ctx, frames, p):
        from .core import GrainCfg
        cfg = GrainCfg()
        if "r_min" in p:
            cfg.r_min = p["r_min"]
        return {"cfg": cfg}

    def frame_regions(self, i, rgb_linear, alphas, state, p):
        from .core import grain_regions
        return grain_regions(i, rgb_linear, state["cfg"], alphas=alphas)

    def group(self, region):
        return region.features.get("direction")

    def kind_of(self, region):
        return f"grain_{region.features.get('direction')}"

    def label(self, ev):
        return f"{ev['features'].get('direction')} grain than the plate"
