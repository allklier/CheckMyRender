"""`comp.matte_chatter` and `comp.matte_holes` (D37): temporal defects, judged on each frame
against its two motion-compensated neighbours (OpenCV DIS flow on the final's log luminance;
never across a cut; the first and last frame of a shot have no verdict).
Chatter = an edge whose position in this frame is in neither neighbour (edge displacement in
px along the edge); holes = a compact blob whose value is in neither neighbour. With mattes:
the matte's own displacement / drop (direct measures). Detail: CLAUDE.md in this folder."""
from __future__ import annotations

from ...engine import register
from .base import CompCheck, comp_params


class _Temporal(CompCheck):
    temporal = True
    params_schema = comp_params(z={"type": "number", "minimum": 0})

    def prepare(self, ctx, frames, p):
        cfg = self.cfg_class()
        if "z" in p:
            cfg.z = p["z"]
        return {"cfg": cfg}

    def frame_regions(self, i, rgb_linear, alphas, state, p):
        return self.fn(i, state["prev"], (i, rgb_linear, alphas), state["next"], state["cfg"])


@register
class MatteChatter(_Temporal):
    id = "comp.matte_chatter"
    kind = "matte_chatter"
    what = "matte chatter (edge jitter)"
    defaults = {"threshold": 25.0, "budget": 10}

    @property
    def cfg_class(self):
        from .core import ChatterCfg
        return ChatterCfg

    @staticmethod
    def fn(*a):
        from .core import chatter_regions
        return chatter_regions(*a)


@register
class MatteHoles(_Temporal):
    id = "comp.matte_holes"
    kind = "matte_holes"
    what = "matte hole (brief local flicker)"
    defaults = {"threshold": 32.0, "budget": 10}

    @property
    def cfg_class(self):
        from .core import HolesCfg
        return HolesCfg

    @staticmethod
    def fn(*a):
        from .core import holes_regions
        return holes_regions(*a)
