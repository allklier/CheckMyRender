"""offline.* with a job edit and no offline edit: the offline's shots come from the job edit's
cuts (render frame number = offline frame number + offset), not from its own picture cuts."""
import pytest

from cmr import analysis

pytestmark = pytest.mark.skipif(analysis.missing_modules(("numpy",)), reason="no numpy")


@pytest.mark.smoke
def test_offline_shots_follow_the_job_edit():
    from cmr.checks.offline.pipeline import offline_shots_from_job_edit
    shots = offline_shots_from_job_edit([77, 150, 300], 400, 0, 0, 0, [[10, 12]])
    assert [(s["rec_in"], s["rec_out"]) for s in shots] == [(0, 77), (77, 150), (150, 300),
                                                            (300, 400)]
    assert all(s["exclude"] == [[10, 12]] for s in shots)
    # EXR render numbered from 1000 with a slate, offline JPEGs from 1001, offset +8:
    # render index c <-> number 1000 + c <-> offline number 992 + c <-> copy index c - 9
    shots = offline_shots_from_job_edit([20, 60, 500], 100, 1001, 1000, 8, [])
    assert [(s["rec_in"], s["rec_out"]) for s in shots] == [(0, 11), (11, 51), (51, 100)]
