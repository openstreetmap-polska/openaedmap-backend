from asyncio import Semaphore
from collections.abc import Iterable, Sequence
from math import asinh, floor, pi, radians, tan
from pathlib import Path
from typing import NamedTuple

import gometry as gm
import numpy as np
from gres import raw_sql, scalar
from sentry_sdk import trace
from sklearn.cluster import Birch
from sklearn.neighbors import KDTree

from config import TILE_COUNTRIES_MAX_Z, TILE_MAX_Z, TILE_MIN_Z
from db import connection
from models.map_change import MapChange
from models.payload import CountryNamesKey, Payload, TileKey
from services.byte_cache import byte_cache
from utils import run_blocking

_SQL = Path(__file__).parent.parent / 'sql'
_AEDS = raw_sql((_SQL / 'tile_aeds.sql').read_text())
_COUNTRIES = raw_sql((_SQL / 'tile_countries.sql').read_text())
_EMPTY_AEDS = bytes.fromhex('1a150a0e646566696272696c6c61746f72732880207802')
_EMPTY_COUNTRIES = bytes.fromhex('1a100a09636f756e74726965732880207802')
_EMPTY_COUNTRY_TILE = _EMPTY_COUNTRIES + _EMPTY_AEDS
EMPTY_AEDS_PAYLOAD = Payload.constant(_EMPTY_AEDS, 'application/vnd.mapbox-vector-tile')
EMPTY_COUNTRY_TILE_PAYLOAD = Payload.constant(_EMPTY_COUNTRY_TILE, 'application/vnd.mapbox-vector-tile')
_cluster_slot = Semaphore(1)
_ACCESS_TIERS = {'yes': 0, 'permissive': 1, 'customers': 2, '': 3, 'unknown': 3, 'private': 4, 'no': 5}
_WGS84 = gm.Space(crs=4326)
_PREDICT_COORDINATE_LIMIT = 1024  # Degrees; includes wrapped longitude from tile_locations.
_PREDICT_SQUARED_GAP = 256 * np.finfo(np.float64).eps * _PREDICT_COORDINATE_LIMIT**2


class _Location(NamedTuple):
    id: int
    access: str
    lon: float
    lat: float


class _Cluster(NamedTuple):
    point_count: int
    access: str
    lon: float
    lat: float


class TileService:
    @staticmethod
    def invalidate_all() -> None:
        byte_cache.invalidate(lambda key: isinstance(key, (TileKey, CountryNamesKey)), stale=True)

    @staticmethod
    def invalidate(changes: Iterable[MapChange]) -> None:
        affected: set[TileKey] = set()
        counts_changed = False
        for change in changes:
            counts_changed |= change.counts_changed
            if not change.render_changed:
                continue
            for position in (change.before, change.after):
                if position is None:
                    continue
                lon, lat = position
                lat = max(-85.0511287798066, min(85.0511287798066, lat))
                for z in range(TILE_COUNTRIES_MAX_Z + 1, TILE_MAX_Z + 1):
                    n = 1 << z
                    x = floor((lon + 180) / 360 * n) % n
                    y = max(0, min(n - 1, floor((1 - asinh(tan(radians(lat))) / pi) / 2 * n)))
                    affected.update(
                        TileKey(z, (x + dx) % n, y + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1) if 0 <= y + dy < n
                    )
        if affected or counts_changed:
            byte_cache.invalidate(
                lambda key: (
                    (
                        isinstance(key, TileKey)
                        and (key in affected or (counts_changed and key.z <= TILE_COUNTRIES_MAX_Z))
                    )
                    or (counts_changed and isinstance(key, CountryNamesKey))
                ),
                stale=True,
            )

    @staticmethod
    @trace
    async def get_tile_payload(z: int, x: int, y: int) -> Payload:
        content = await TileService.get_tile(z, x, y)
        if content == _EMPTY_AEDS:
            return EMPTY_AEDS_PAYLOAD
        if content == _EMPTY_COUNTRY_TILE:
            return EMPTY_COUNTRY_TILE_PAYLOAD
        return await Payload.create_async(content, 'application/vnd.mapbox-vector-tile')

    @staticmethod
    @trace
    async def get_tile(z: int, x: int, y: int) -> bytes:
        if not TILE_MIN_Z <= z <= TILE_MAX_Z or not 0 <= x < 2**z or not 0 <= y < 2**z:
            raise ValueError('Tile coordinates are outside the map')
        if z <= TILE_COUNTRIES_MAX_Z:
            async with connection() as conn:
                countries, labels = await conn.fetch_one(_COUNTRIES, (z, x, y), row=tuple)
            return (countries or _EMPTY_COUNTRIES) + (labels or _EMPTY_AEDS)
        if z == TILE_MAX_Z:
            async with connection() as conn:
                content = await conn.fetch_one(_AEDS, (z, x, y, None, None, None, None, None), row=scalar(bytes | None))
            return content or _EMPTY_AEDS
        async with _cluster_slot:
            async with connection() as conn:
                rows = await conn.fetch_all('SELECT * FROM tile_locations($1, $2, $3)', (z, x, y), row=_Location)
            return await run_blocking(_clustered_tile, rows, z, x, y)


def _clustered_tile(locations: Sequence[_Location], z: int, x: int, y: int) -> bytes:
    features = _cluster_locations(locations, z)
    if not features:
        return _EMPTY_AEDS
    points = gm.points([f.lon for f in features], [f.lat for f in features], space=_WGS84)
    properties = [
        {'node_id': f.id, 'access': f.access}
        if isinstance(f, _Location)
        else {
            'point_count': f.point_count,
            'point_count_abbreviated': abbreviate_count(f.point_count),
            'access': f.access,
        }
        for f in features
    ]
    return gm.to_mvt(
        gm.Features(points, properties=properties),
        layer='defibrillators',
        tile=gm.Tile(x=x, y=y, zoom=z),
        buffer=2048,
        clip=False,  # Keep the features already selected in the geographic buffer.
    )


def abbreviate_count(n: int) -> str:
    """Format a cluster size as 999, 1.0k or 1.2m, matching the abbreviate_count SQL function."""
    if n < 1000:
        return str(n)
    if n < 1_000_000:
        return f'{n / 1000:.1f}k'
    return f'{n / 1_000_000:.1f}m'


def _predict_clusters(model: Birch, positions: np.ndarray) -> np.ndarray:
    """Assign 2D points to the fitted BIRCH leaves, preserving BIRCH's ties."""
    centers = model.subcluster_centers_
    if len(centers) == 1:
        return np.zeros(len(positions), dtype=np.intp)

    # Keep the original kernel for small scans, where building a tree and
    # finding two neighbors can cost more than scanning all the centers.
    if len(centers) < 64 or len(positions) * len(centers) < 2_000_000:
        return model.predict(positions)
    if (
        positions.dtype != np.float64
        or centers.dtype != np.float64
        or not all(
            -_PREDICT_COORDINATE_LIMIT <= coords.min() <= coords.max() <= _PREDICT_COORDINATE_LIMIT
            for coords in (positions, centers)
        )
    ):
        return model.predict(positions)

    distances, neighbors = KDTree(centers).query(positions, k=2)
    # The tree uses coordinate differences but BIRCH uses squared norms and a
    # dot product. Their binary64 errors (including box bounds and the sqrt
    # round trip) are each well below 128 eps * max_coordinate**2 in 2D.
    # Keep the original batch and tie behavior if the gap is not decisive.
    nearest, runner_up = distances.T
    if np.min(runner_up**2 - nearest**2) <= _PREDICT_SQUARED_GAP:
        return model.predict(positions)
    # n_clusters=None gives one label, in order, per fitted center.
    return neighbors[:, 0]


def _cluster_locations(locations: Sequence[_Location], z: int) -> list[_Location | _Cluster]:
    if not locations:
        return []
    if len(locations) == 1:
        return [locations[0]]

    positions = np.asarray([(item.lon, item.lat) for item in locations])
    fit_positions = positions
    if len(positions) > 7000:
        fit_positions = positions[np.linspace(0, len(positions), 7000, endpoint=False, dtype=int)]
    # Fixed cells visibly grid the map; cluster centers must follow the AED distribution.
    model = Birch(threshold=9.6 / 2**z, n_clusters=None, compute_labels=False)
    model.fit(fit_positions)
    groups: list[list[int]] = [[] for _ in model.subcluster_centers_]
    for index, cluster in enumerate(_predict_clusters(model, positions)):
        groups[cluster].append(index)

    result: list[_Location | _Cluster] = []
    for group, center in zip(groups, model.subcluster_centers_, strict=True):
        if not group:
            continue
        if len(group) == 1:
            result.append(locations[group[0]])
        else:
            access = ''
            tier = float('inf')
            for index in group:
                candidate = locations[index].access
                candidate_tier = _ACCESS_TIERS.get(candidate)
                if candidate_tier is not None and candidate_tier < tier:
                    access, tier = candidate, candidate_tier
                    if tier == 0:
                        break
            result.append(_Cluster(len(group), access, float(center[0]), float(center[1])))
    return result
