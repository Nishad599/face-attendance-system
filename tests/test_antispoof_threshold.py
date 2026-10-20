"""The threshold recommendation in test_antispoof.py --suggest.

Liveness has been off in production since it shipped, and the one number that
turns it back on comes out of this function. The first version weighted an
accepted spoof 3x, which pushes the threshold above the highest spoof whenever
the two score sets overlap: zero false accepts, so the old code printed "Add to
.env" while that number rejected 8 of 10 real faces. A student turned away by
the terminal stops trusting it, so these cases have to fail loudly instead.

These are synthetic score sets, not captures. They test the decision, not the
model -- the real scores still have to come off the VM's own camera.
"""

import importlib.util
import json
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "antispoof_cli", os.path.join(ROOT, "test_antispoof.py")
)
antispoof_cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(antispoof_cli)


def samples(scores, tag):
    return [{"source": f"{tag}{i}.jpg", "score": round(s, 4)}
            for i, s in enumerate(scores)]


@pytest.fixture
def suggest(tmp_path, monkeypatch):
    """Run --suggest over a given pair of labelled score sets."""
    path = tmp_path / "scores.json"
    monkeypatch.setattr(antispoof_cli, "SCORES_FILE", str(path))

    def run(real, spoof):
        path.write_text(json.dumps({"real": samples(real, "r"),
                                    "spoof": samples(spoof, "s")}),
                        encoding="utf-8")
        return antispoof_cli.suggest_threshold()

    return run


CLEAN_REAL = [0.82, 0.88, 0.91, 0.79, 0.95, 0.86, 0.90, 0.84, 0.93, 0.87]
CLEAN_SPOOF = [0.05, 0.11, 0.18, 0.07, 0.22, 0.09, 0.14, 0.03, 0.25, 0.12]


class TestRecommends:

    def test_well_separated_sets_get_a_threshold(self, suggest):
        out = suggest(CLEAN_REAL, CLEAN_SPOOF)
        assert out["threshold"] == pytest.approx(0.52, abs=0.01)
        assert out["problems"] == []
        assert out["false_reject"] == 0 and out["false_accept"] == 0

    def test_threshold_sits_between_the_two_sets(self, suggest):
        out = suggest(CLEAN_REAL, CLEAN_SPOOF)
        assert max(CLEAN_SPOOF) < out["threshold"] < min(CLEAN_REAL)
        assert out["margin"] >= antispoof_cli.MIN_MARGIN


class TestRefuses:

    def test_overlapping_sets_are_not_shippable(self, suggest):
        # Real and spoof interleave: no single number separates them.
        out = suggest([0.31, 0.45, 0.52, 0.60, 0.68, 0.72, 0.40, 0.55, 0.63, 0.49],
                      [0.20, 0.33, 0.41, 0.50, 0.58, 0.66, 0.28, 0.44, 0.36, 0.25])
        assert out["threshold"] is None
        assert out["contested"] == 8
        assert any("OVERLAP" in p for p in out["problems"])

    def test_locking_real_faces_out_is_reported_without_any_spoof_passing(
            self, suggest):
        # The regression: 3x weighting on false accepts hides this case, because
        # a threshold above every spoof always scores zero false accepts.
        out = suggest([0.31, 0.45, 0.52, 0.60, 0.68, 0.72, 0.40, 0.55, 0.63, 0.49],
                      [0.20, 0.33, 0.41, 0.50, 0.58, 0.66, 0.28, 0.44, 0.36, 0.25])
        assert out["false_accept"] == 0, "nothing in this set tempts a false accept"
        assert out["false_reject"] == 8
        assert any("real faces are rejected" in p for p in out["problems"])

    def test_thin_margin_is_refused_even_when_perfectly_separated(self, suggest):
        # Cleanly separable, 0 errors either way, but only 0.04 apart.
        out = suggest([0.54, 0.56, 0.58, 0.61, 0.55, 0.57, 0.60, 0.59, 0.62, 0.63],
                      [0.40, 0.44, 0.46, 0.48, 0.50, 0.42, 0.45, 0.47, 0.43, 0.49])
        assert out["false_reject"] == 0 and out["false_accept"] == 0
        assert out["contested"] == 0
        assert out["threshold"] is None
        assert any("margin is only" in p for p in out["problems"])

    def test_spoofs_getting_through_is_refused(self, suggest):
        # One spoof (a good screen) scores above every real face, so the
        # cheapest threshold admits it rather than rejecting all ten students.
        out = suggest(CLEAN_REAL,
                      [0.10, 0.12, 0.14, 0.11, 0.13, 0.15, 0.09, 0.16, 0.08, 0.97])
        assert out["false_accept"] == 1
        assert out["threshold"] is None
        assert any("spoofs still pass" in p for p in out["problems"])


class TestGuardsInput:

    @pytest.mark.parametrize("real,spoof", [
        ([], []),
        (CLEAN_REAL, [0.1, 0.2, 0.3]),
        ([0.8, 0.9], CLEAN_SPOOF),
    ])
    def test_too_few_samples_recommends_nothing(self, suggest, real, spoof):
        assert suggest(real, spoof) is None

    def test_missing_scores_file_is_not_a_crash(self, tmp_path, monkeypatch):
        monkeypatch.setattr(antispoof_cli, "SCORES_FILE",
                            str(tmp_path / "absent.json"))
        assert antispoof_cli.suggest_threshold() is None
