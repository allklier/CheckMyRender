"""Checks against the source plates (job input `sources`, D41): `source.colour`.
Importing this package imports no numpy: the colour code loads when the check runs."""
from . import check  # noqa: F401  (registers source.colour)
