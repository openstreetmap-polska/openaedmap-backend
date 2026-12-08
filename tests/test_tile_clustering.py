import numpy as np
import pytest
from sklearn.cluster import Birch


def _fit_grid():
    # Distinct centroids with exactly representable coordinates and midpoints.
    positions = np.array([(180 + x / 8, 50 + y / 8) for x in range(16) for y in range(8)])
    return Birch(threshold=0.01, n_clusters=None, compute_labels=False).fit(positions), positions


def test_dense_prediction_keeps_birch_labels_in_input_order(monkeypatch):
    from services.tile_service import _predict_clusters

    model, centers = _fit_grid()
    positions = np.tile(centers[::-1], (128, 1))
    positions[:, 0] += 1 / 64
    expected = model.predict(positions)

    def no_scan(_):
        pytest.fail('A well-separated dense tile should use the index')

    monkeypatch.setattr(model, 'predict', no_scan)
    np.testing.assert_array_equal(_predict_clusters(model, positions), expected)


@pytest.mark.parametrize('delta', [0, 1 / 2**35], ids=['tie', 'near-tie'])
def test_dense_prediction_preserves_birch_ties(delta, monkeypatch):
    from services.tile_service import _predict_clusters

    model, centers = _fit_grid()
    positions = np.tile(centers[::-1], (128, 1))
    positions[0] = [180.0625 + delta, 50]
    predict = model.predict
    expected = predict(positions)
    calls = []

    def scan(batch):
        calls.append(batch)
        return predict(batch)

    monkeypatch.setattr(model, 'predict', scan)
    np.testing.assert_array_equal(_predict_clusters(model, positions), expected)
    assert len(calls) == 1
    assert calls[0] is positions


def test_single_center_keeps_every_row_in_one_cluster():
    from services.tile_service import _predict_clusters

    positions = np.array([[180.0, 50.0], [180.01, 50.01]])
    model = Birch(n_clusters=None, compute_labels=False).fit(positions)
    assert len(model.subcluster_centers_) == 1
    np.testing.assert_array_equal(_predict_clusters(model, positions), model.predict(positions))
