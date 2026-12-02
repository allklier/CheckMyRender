"""Grade checks against the edit reference (job input `offline`): `grade.flicker`.
Importing this package imports no numpy: the array code loads when the check runs."""
from . import check  # noqa: F401  (registers grade.flicker)
