"""`comp.spill` (D37): a colour shift toward green, blue or magenta confined to an edge band
(screen spill not suppressed, or over-suppressed: magenta). From the final alone: thin ridges
of the chroma-excess maps (top-hat, line-averaged, z against the frame per luminance level)
that lie on a luminance edge; with the job's mattes also the model (band chroma vs the mix of
the two sides) and the distance-to-band factor. Detail: CLAUDE.md in this folder."""
from __future__ import annotations

from ...engine import register
from .base import CompCheck, comp_params
from .core import SPILL_HUES


@register
class Spill(CompCheck):
    id = "comp.spill"
    kind = "spill"
    what = "edge spill"
    params_schema = comp_params(hues={"type": "array", "minItems": 1, "uniqueItems": True,
                                      "items": {"enum": list(SPILL_HUES)}},
                                z={"type": "number", "minimum": 0})
    defaults = {"threshold": 25.0, "budget": 10, "hues": ["green", "blue", "magenta"]}

    def prepare(self, ctx, frames, p):
        from . import core
        cfg = core.SpillCfg()
        if "z" in p:
            cfg.z = p["z"]
        return {"cfg": cfg}

    def frame_regions(self, i, rgb_linear, alphas, state, p):
        from . import core
        return core.spill_regions(i, rgb_linear, state["cfg"], tuple(p["hues"]), alphas=alphas)

    def group(self, region):
        return region.features.get("hue")

    def kind_of(self, region):
        return f"spill_{region.features.get('hue')}"

    def label(self, ev):
        return f"{ev['features'].get('hue')} edge spill"
