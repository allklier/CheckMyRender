"""Comp edge defect detectors (D37): `comp.*` analysis-tier checks (numpy + OpenCV), off in
the stock profiles, enabled per job. Importing this package registers the checks; numpy and
OpenCV are imported only when a check runs. Detail: CLAUDE.md in this folder."""
from . import fringe, spill, surface, temporal  # noqa: F401
