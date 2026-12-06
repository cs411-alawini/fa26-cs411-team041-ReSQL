"""Keyword search: GET /api/search over report text, place names and the condition vocabularies."""
from __future__ import annotations

import pytest

from app.api.search import boolean_query, like_pattern


def _report(api, user, reason, lat=40.1106, lon=-88.2073):
    r = api.call("POST", "/api/reports", user, json={"lat": lat, "lon": lon, "reason": reason})
    assert r.status_code == 201, r.get_json()
    return r.get_json()["report"]


def _search(api, q, user=None, **params):
    r = api.call("GET", "/api/search", user, query_string={"q": q, **params})
    assert r.status_code == 200, r.get_json()
    return r.get_json()


# --- the query builder, on its own ------------------------------------------------------------
@pytest.mark.parametrize("text, expected", [
    ("black ice", "+black* +ice*"),
    ("Flooded Underpass", "+Flooded* +Underpass*"),
    ("i-74 overpass", "+overpass*"),               # "i" and "74" are below the index's minimum token size
    ("   ice   ", "+ice*"),
    ("+ice -snow (bridge)", "+ice* +snow* +bridge*"),  # operator characters are dropped, not escaped
    ("ic", None),                                   # nothing long enough to be in the index
    ("", None),
])
def test_boolean_query_is_safe_and_prefix_matching(text, expected):
    assert boolean_query(text) == expected


def test_like_pattern_takes_wildcards_literally():
    assert like_pattern("100%") == "%100\\%%"
    assert like_pattern("a_b") == "%a\\_b%"


# --- reports ----------------------------------------------------------------------------------
def test_search_ranks_reports_by_relevance(api):
    user = api.register()
    both = _report(api, user, "Black ice on the bridge deck")
    one = _report(api, user, "Bridge joint is loose")
    _report(api, user, "Deer crossing near the park")

    hits = _search(api, "ice bridge")["reports"]
    ids = [h["report_id"] for h in hits]
    assert both["report_id"] in ids
    # Both words are required, so the report with only "bridge" must not come back.
    assert one["report_id"] not in ids
    assert hits[0]["relevance"] > 0


def test_search_matches_a_prefix(api):
    user = api.register()
    report = _report(api, user, "Hydroplaning in heavy rain")
    assert report["report_id"] in [h["report_id"] for h in _search(api, "hydro")["reports"]]


def test_short_words_fall_back_to_like(api):
    """InnoDB will not index a two-letter word, so the LIKE in the WHERE clause has to find it."""
    user = api.register()
    report = _report(api, user, "Ox on the carriageway")
    hits = _search(api, "ox")
    assert hits["matched_words"] == ""
    found = [h for h in hits["reports"] if h["report_id"] == report["report_id"]]
    assert found and found[0]["relevance"] == 0


def test_repeated_wording_collapses_into_one_row(api):
    """People report the same thing in the same words; the search says so instead of repeating it."""
    author = api.register()
    for lon in (-88.21, -88.22, -88.23):
        _report(api, author, "Flooded underpass", lon=lon)
    _report(api, author, "Flooded ramp on the east side")

    hits = _search(api, "flooded")["reports"]
    assert len(hits) == 2, [h["reason"] for h in hits]
    underpass = next(h for h in hits if h["reason"] == "Flooded underpass")
    assert underpass["report_count"] == 3
    # The row that stands for the group is the newest of them.
    assert float(underpass["longitude"]) == -88.23
    assert next(h for h in hits if h["reason"].endswith("east side"))["report_count"] == 1


def test_search_carries_the_vote_tally(api):
    author, voter = api.register(), api.register("voter@example.com")
    report = _report(api, author, "Signal out at the junction")
    api.call("POST", f"/api/reports/{report['report_id']}/vote", voter, json={"vote": 1})
    hit = next(h for h in _search(api, "signal")["reports"] if h["report_id"] == report["report_id"])
    assert hit["confirms"] == 1 and hit["flags"] == 0 and hit["author"]


def test_removed_reports_are_hidden_from_everyone_but_their_author(api, db):
    author = api.register()
    admin = api.register("admin@example.com", admin=True)
    report = _report(api, author, "Gritter blocking the lane")
    api.call("PATCH", f"/api/reports/{report['report_id']}/moderate", admin, json={"status": "removed"})

    assert [h for h in _search(api, "gritter", author)["reports"] if h["report_id"] == report["report_id"]]
    assert not _search(api, "gritter")["reports"]
    other = api.register("other@example.com")
    assert not _search(api, "gritter", other)["reports"]


# --- places and conditions ----------------------------------------------------------------------
def test_search_finds_a_county_with_its_crash_count(api):
    places = _search(api, "champaign")["places"]
    assert places, "the fixture loads Champaign County, Illinois"
    champaign = places[0]
    assert champaign["county_name"] == "Champaign" and champaign["state_name"] == "Illinois"
    assert champaign["crash_count"] > 0 and champaign["fatality_count"] >= 0


def test_a_state_name_finds_its_counties(api):
    names = {p["county_name"] for p in _search(api, "illinois")["places"]}
    assert {"Champaign", "Cook"} <= names


def test_search_finds_conditions_by_description_and_by_group(api):
    rain = _search(api, "rain")["conditions"]
    assert any(c["kind"] == "weather" and "Rain" in c["description"] for c in rain)
    dark = _search(api, "dark")["conditions"]
    assert any(c["kind"] == "light" and c["grp"] == "dark" for c in dark)


# --- validation -----------------------------------------------------------------------------------
def test_search_needs_something_to_search_for(api):
    assert api.call("GET", "/api/search", query_string={"q": "a"}).status_code == 400
    assert api.call("GET", "/api/search").status_code == 400
    assert api.call("GET", "/api/search", query_string={"q": "x" * 101}).status_code == 400


def test_search_survives_boolean_operators_in_the_query(api):
    """A raw '+' or '(' is a syntax error to MySQL's boolean parser, so they must never reach it."""
    for q in ("+++", "ice +(bridge", 'black "ice', "*>~ice", "ice -bridge"):
        assert api.call("GET", "/api/search", query_string={"q": q}).status_code == 200
