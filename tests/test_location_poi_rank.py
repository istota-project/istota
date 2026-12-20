"""Ranking OpenStreetMap candidates for a stop (`location.poi_rank`).

Made-up coordinates near 0.5N 0.5E and invented names throughout.
"""

from __future__ import annotations

import math

import pytest

from istota.location.osm_pois import Poi
from istota.location.poi_rank import (
    CATEGORY_DWELL_MINUTES,
    SCORE_FLOOR,
    SIGMA_M,
    dwell_range,
    rank_candidates,
)

LAT, LON = 0.5, 0.5
METRES_PER_DEG_LAT = 111_195.0  # haversine's earth radius, one degree of latitude


def _north(metres: float) -> float:
    return LAT + metres / METRES_PER_DEG_LAT


def _poi(name, metres=0.0, category="amenity=cafe", osm_id=None, osm_type="node", **kw):
    return Poi(
        osm_type=osm_type,
        osm_id=osm_id if osm_id is not None else abs(hash(name)) % 10_000_000,
        lat=_north(metres),
        lon=LON,
        name=name,
        category=category,
        brand=kw.get("brand"),
        cuisine=kw.get("cuisine"),
        address=kw.get("address"),
    )


def _stop(duration=30):
    return {"lat": LAT, "lon": LON, "duration_minutes": duration}


def _rank(pois, duration=30, radius=120):
    return rank_candidates(_stop(duration), pois, search_radius_m=radius)


class TestScore:
    def test_at_zero_metres_scores_one(self):
        candidates, _ = _rank([_poi("Corner Cafe", 0)])
        assert candidates[0]["score"] == 1.0
        assert candidates[0]["distance_m"] == 0

    def test_at_sigma_scores_exp_minus_half(self):
        candidates, _ = _rank([_poi("Corner Cafe", SIGMA_M)])
        assert candidates[0]["score"] == round(math.exp(-0.5), 2)
        assert candidates[0]["distance_m"] == 40

    def test_at_120_metres_falls_under_the_floor(self):
        assert math.exp(-0.5 * (120 / SIGMA_M) ** 2) < SCORE_FLOOR
        assert _rank([_poi("Far Cafe", 120)], radius=250) == ([], None)

    def test_just_above_the_floor_is_kept(self):
        # exp(-0.5 * (d/40)^2) = 0.15 at d ~= 77.9 m
        candidates, _ = _rank([_poi("Edge Cafe", 75)])
        assert [c["name"] for c in candidates] == ["Edge Cafe"]

    def test_beyond_the_search_radius_is_dropped(self):
        assert _rank([_poi("Corner Cafe", 50)], radius=40) == ([], None)

    def test_candidate_carries_every_field(self):
        poi = _poi("Corner Cafe", 10, brand="Invented Brand", cuisine="coffee_shop",
                   address="Sample Street 1", osm_id=42, osm_type="way")
        candidates, _ = _rank([poi])
        assert candidates == [{
            "osm_type": "way",
            "osm_id": 42,
            "name": "Corner Cafe",
            "category": "amenity=cafe",
            "brand": "Invented Brand",
            "cuisine": "coffee_shop",
            "address": "Sample Street 1",
            "lat": poi.lat,
            "lon": poi.lon,
            "distance_m": 10,
            "score": round(math.exp(-0.5 * (10 / SIGMA_M) ** 2), 2),
        }]


class TestDedupe:
    def test_same_feature_from_two_cells_is_one_candidate(self):
        a = _poi("Corner Cafe", 5, osm_id=7, osm_type="way")
        b = _poi("Corner Cafe", 5, osm_id=7, osm_type="way")
        candidates, confidence = _rank([a, b])
        assert len(candidates) == 1
        assert confidence == "likely"

    def test_same_id_different_type_are_two(self):
        a = _poi("Corner Cafe", 5, osm_id=7, osm_type="node")
        b = _poi("Corner Cafe Building", 5, osm_id=7, osm_type="way")
        candidates, _ = _rank([a, b])
        assert len(candidates) == 2


class TestDwell:
    def test_inside_the_range_is_not_halved(self):
        candidates, _ = _rank([_poi("Fuel Stop", 0, category="amenity=fuel")], duration=10)
        assert candidates[0]["score"] == 1.0

    def test_outside_the_range_is_halved(self):
        candidates, _ = _rank([_poi("Fuel Stop", 0, category="amenity=fuel")], duration=45)
        assert candidates[0]["score"] == 0.5

    def test_under_the_minimum_is_halved(self):
        candidates, _ = _rank([_poi("Main Bistro", 0, category="amenity=restaurant")], duration=12)
        assert candidates[0]["score"] == 0.5

    def test_open_maximum_has_no_upper_bound(self):
        candidates, _ = _rank([_poi("Some Office", 0, category="office=company")], duration=600)
        assert candidates[0]["score"] == 1.0

    def test_key_default_applies_to_an_unlisted_value(self):
        assert dwell_range("shop=bakery") == CATEGORY_DWELL_MINUTES["shop=*"]
        candidates, _ = _rank([_poi("Crumb Bakery", 0, category="shop=bakery")], duration=180)
        assert candidates[0]["score"] == 0.5

    def test_specific_value_beats_the_key_default(self):
        assert dwell_range("shop=supermarket") == (5, 120)
        candidates, _ = _rank([_poi("Big Grocer", 0, category="shop=supermarket")], duration=3)
        assert candidates[0]["score"] == 0.5
        candidates, _ = _rank([_poi("Little Shop", 0, category="shop=gift")], duration=3)
        assert candidates[0]["score"] == 1.0

    def test_unlisted_category_gets_no_adjustment(self):
        assert dwell_range("tourism=hotel") is None
        candidates, _ = _rank([_poi("Quiet Inn", 0, category="tourism=hotel")], duration=720)
        assert candidates[0]["score"] == 1.0

    def test_unknown_duration_gets_no_adjustment(self):
        candidates, _ = _rank([_poi("Fuel Stop", 0, category="amenity=fuel")], duration=None)
        assert candidates[0]["score"] == 1.0


class TestOrdering:
    def test_sorted_by_score_then_distance_then_name(self):
        pois = [
            _poi("Beta Cafe", 30, osm_id=1),
            _poi("Alpha Cafe", 30, osm_id=2),
            _poi("Near Cafe", 10, osm_id=3),
            # Halved at 0 m, so 0.5: nearest, and still last.
            _poi("Fuel Stop", 0, category="amenity=fuel", osm_id=4),
        ]
        candidates, _ = _rank(pois, duration=45)
        assert [c["name"] for c in candidates] == [
            "Near Cafe", "Alpha Cafe", "Beta Cafe", "Fuel Stop",
        ]

    def test_same_name_and_place_breaks_on_identity(self):
        pois = [
            _poi("Twin Cafe", 10, osm_id=9, osm_type="way"),
            _poi("Twin Cafe", 10, osm_id=3, osm_type="way"),
            _poi("Twin Cafe", 10, osm_id=5, osm_type="node"),
        ]
        candidates, _ = _rank(pois)
        assert [(c["osm_type"], c["osm_id"]) for c in candidates] == [
            ("node", 5), ("way", 3), ("way", 9),
        ]

    def test_at_most_five(self):
        pois = [_poi(f"Cafe {i}", i * 5, osm_id=i) for i in range(8)]
        candidates, _ = _rank(pois)
        assert [c["name"] for c in candidates] == [f"Cafe {i}" for i in range(5)]


class TestConfidence:
    def test_lone_candidate_above_threshold_is_likely(self):
        assert _rank([_poi("Corner Cafe", 20)])[1] == "likely"

    def test_lone_candidate_below_threshold_is_possible(self):
        # exp(-0.5 * (45/40)^2) ~= 0.53
        assert _rank([_poi("Corner Cafe", 45)])[1] == "possible"

    def test_threshold_is_inclusive_at_point_six(self):
        d = SIGMA_M * math.sqrt(-2 * math.log(0.6))
        candidates, confidence = _rank([_poi("Corner Cafe", d - 0.01)])
        assert candidates[0]["score"] == 0.6
        assert confidence == "likely"
        _, confidence = _rank([_poi("Corner Cafe", d + 0.5)])
        assert confidence == "possible"

    def test_twice_the_second_is_likely(self):
        # 1.0 against ~0.32 at 60 m
        pois = [_poi("Corner Cafe", 0, osm_id=1), _poi("Other Cafe", 60, osm_id=2)]
        assert _rank(pois)[1] == "likely"

    def test_less_than_twice_the_second_is_possible(self):
        # 1.0 against ~0.61 at 40 m
        pois = [_poi("Corner Cafe", 0, osm_id=1), _poi("Other Cafe", 40, osm_id=2)]
        assert _rank(pois)[1] == "possible"

    def test_the_twice_rule_boundary(self):
        d = SIGMA_M * math.sqrt(2 * math.log(2))  # score 0.5 against a top of 1.0
        pois = [_poi("Corner Cafe", 0, osm_id=1), _poi("Other Cafe", d - 0.01, osm_id=2)]
        # a hair nearer than exact, so the second is a hair above 0.5: not twice
        assert _rank(pois)[1] == "possible"
        pois = [_poi("Corner Cafe", 0, osm_id=1), _poi("Other Cafe", d + 0.01, osm_id=2)]
        assert _rank(pois)[1] == "likely"

    def test_no_candidates_has_no_confidence(self):
        assert _rank([]) == ([], None)


@pytest.mark.parametrize("category", ["amenity=cafe", "shop=*", "office=*", "amenity=fuel"])
def test_dwell_table_ranges_are_ordered(category):
    low, high = CATEGORY_DWELL_MINUTES[category]
    assert low is None or high is None or low <= high
