"""Keyword search across the free text in the database.

One box, three kinds of answer:

* **reports** - what people have written about a place, ranked by how well it matches, with
  repeated wording collapsed into one row that says how many reports share it.
* **places** - counties and states whose name matches, with how many crashes are on record
  there, so a search doubles as a way into the crash browser.
* **conditions** - the weather and light descriptions, so "rain" or "dark" finds the filters.

Reports are searched with a MySQL FULLTEXT index (`ft_report_reason`) in BOOLEAN mode, which
gives a relevance score to rank by. Boolean mode is deliberate: natural-language mode drops any
word that appears in more than half the rows, and this table holds a small vocabulary repeated
across many reports, so the most useful words are exactly the ones it would throw away.

FULLTEXT alone is not enough, for two reasons that are properties of MySQL rather than of this
data: InnoDB does not index words shorter than `innodb_ft_min_token_size` (3 by default), and it
drops a built-in list of stopwords. So the query also runs a LIKE, and a row matches if either
does. The relevance score still orders the results; LIKE-only matches sort below them.
"""
from __future__ import annotations

import re

from flask import Blueprint, g, jsonify, request

from ..auth import optional_auth
from ..db import query
from ..errors import ApiError

bp = Blueprint("search", __name__)

#: Shortest query we accept. One letter matches most of the database and helps nobody.
MIN_QUERY = 2
#: InnoDB's default innodb_ft_min_token_size. Shorter words are not in the index, so putting
#: them in the boolean expression would make it match nothing; LIKE picks them up instead.
MIN_TOKEN = 3
#: Characters MySQL reads as boolean operators. User text must never reach the parser raw.
_WORD = re.compile(r"[0-9A-Za-z]+")


def boolean_query(text: str) -> str | None:
    """Turn what the user typed into a safe BOOLEAN MODE expression, or None if nothing is left.

    Every word becomes `+word*`: required, with a prefix match, so "ice bri" finds
    "Black ice on bridge". Operator characters are dropped rather than escaped - there is no
    escape for them in boolean mode, and a stray `+` or `(` is a syntax error, not a no-op.
    """
    words = [w for w in _WORD.findall(text) if len(w) >= MIN_TOKEN]
    return " ".join(f"+{w}*" for w in words) or None


def like_pattern(text: str) -> str:
    """A LIKE pattern matching `text` anywhere, with LIKE's own wildcards taken literally."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


# Ranked by FULLTEXT relevance, one row per distinct phrase.
#
# People report the same thing in the same words all over the map -- 1,500 reports in the demo
# database use 21 different phrases -- so a flat list is twenty copies of one sentence. The CTE
# scores and filters the matches, then two window functions over the same partition collapse
# them: COUNT says how many reports share the phrase, ROW_NUMBER picks the newest one to stand
# for the group. The outer query takes that representative, joins its author and cell, and
# aggregates its votes (LEFT JOIN ReportVote multiplies the row, so the tally needs GROUP BY).
_REPORTS_SQL = """
WITH matched AS (
  SELECT cr.report_id, cr.user_id, cr.latitude, cr.longitude, cr.reason, cr.status, cr.reported_at,
         MATCH (cr.reason) AGAINST (%s IN BOOLEAN MODE) AS relevance,
         COUNT(*)     OVER (PARTITION BY cr.reason) AS report_count,
         ROW_NUMBER() OVER (PARTITION BY cr.reason
                            ORDER BY cr.reported_at DESC, cr.report_id DESC) AS rn
  FROM CrashReport cr
  WHERE (MATCH (cr.reason) AGAINST (%s IN BOOLEAN MODE) OR cr.reason LIKE %s)
    AND (cr.status <> 'removed' OR cr.user_id = %s)
)
SELECT m.report_id, m.latitude, m.longitude, m.reason, m.status, m.reported_at,
       m.relevance, m.report_count, u.display_name AS author, rc.cell_id,
       COALESCE(SUM(v.vote = 1), 0)  AS confirms,
       COALESCE(SUM(v.vote = -1), 0) AS flags
FROM matched m
JOIN AppUser u ON u.user_id = m.user_id
LEFT JOIN ReportCell rc ON rc.report_id = m.report_id
LEFT JOIN ReportVote v  ON v.report_id = m.report_id
WHERE m.rn = 1
GROUP BY m.report_id, m.latitude, m.longitude, m.reason, m.status, m.reported_at,
         m.relevance, m.report_count, u.display_name, rc.cell_id
ORDER BY m.relevance DESC, m.report_count DESC, m.reported_at DESC, m.report_id DESC
LIMIT %s
"""

# Counties whose own name or whose state's name matches, with the crash record behind each one.
# An aggregation over a three-table join: County -> CrashSite -> Crash. The LEFT JOINs matter -
# a county with no crashes on record is still a real answer to "where is this?".
_PLACES_SQL = """
SELECT st.state_code, st.state_name, co.county_code, co.county_name,
       COUNT(c.st_case)                   AS crash_count,
       COALESCE(SUM(c.fatalities), 0)     AS fatality_count,
       MIN(s.cell_id)                     AS sample_cell
FROM County co
JOIN State st ON st.state_code = co.state_code
LEFT JOIN CrashSite s ON s.state_code = co.state_code AND s.county_code = co.county_code
LEFT JOIN Crash c ON c.latitude = s.latitude AND c.longitude = s.longitude
WHERE co.county_name LIKE %s OR st.state_name LIKE %s
GROUP BY st.state_code, st.state_name, co.county_code, co.county_name
ORDER BY crash_count DESC, st.state_name, co.county_name
LIMIT %s
"""

# The two condition vocabularies, with how many crashes carry each one.
_CONDITIONS_SQL = """
SELECT 'weather' AS kind, w.weather_code AS code, w.description, w.weather_group AS grp,
       COUNT(c.st_case) AS crash_count
FROM WeatherCondition w
LEFT JOIN Crash c ON c.weather_code = w.weather_code
WHERE w.description LIKE %s OR w.weather_group LIKE %s
GROUP BY w.weather_code, w.description, w.weather_group
UNION ALL
SELECT 'light' AS kind, l.light_code AS code, l.description, l.light_group AS grp,
       COUNT(c.st_case) AS crash_count
FROM LightCondition l
LEFT JOIN Crash c ON c.light_code = l.light_code
WHERE l.description LIKE %s OR l.light_group LIKE %s
GROUP BY l.light_code, l.description, l.light_group
ORDER BY crash_count DESC
LIMIT %s
"""


@bp.get("/search")
@optional_auth
def keyword_search():
    """Search reports, places and conditions for one phrase."""
    text = (request.args.get("q") or "").strip()
    if len(text) < MIN_QUERY:
        raise ApiError(400, f"Type at least {MIN_QUERY} characters to search")
    if len(text) > 100:
        raise ApiError(400, "Search text must be 100 characters or fewer")

    limit = request.args.get("limit", type=int) or 20
    limit = max(1, min(limit, 50))
    viewer = g.user["user_id"] if g.get("user") else -1
    boolean = boolean_query(text)
    like = like_pattern(text)

    # An expression matching nothing is what we want when every word was too short for the
    # index: the LIKE in the WHERE clause then decides on its own, and relevance comes out 0.
    expr = boolean or '+""'

    reports = query(_REPORTS_SQL, (expr, expr, like, viewer, limit))
    for r in reports:
        r["confirms"], r["flags"] = int(r["confirms"]), int(r["flags"])
        r["report_count"] = int(r["report_count"])
        r["relevance"] = round(float(r["relevance"]), 4)

    places = query(_PLACES_SQL, (like, like, limit))
    for p in places:
        p["crash_count"], p["fatality_count"] = int(p["crash_count"]), int(p["fatality_count"])

    conditions = query(_CONDITIONS_SQL, (like, like, like, like, limit))
    for c in conditions:
        c["crash_count"] = int(c["crash_count"])

    return jsonify({
        "query": text,
        "matched_words": boolean_query(text) or "",
        "reports": reports,
        "places": places,
        "conditions": conditions,
        "total": len(reports) + len(places) + len(conditions),
    })
