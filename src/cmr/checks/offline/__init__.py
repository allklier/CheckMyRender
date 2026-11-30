"""Checks against the editorial offline (job input `offline`, D38): `offline.colour` (D36).
Importing this package imports no numpy: the colour code loads when the check runs."""
from . import check  # noqa: F401  (registers offline.colour)
