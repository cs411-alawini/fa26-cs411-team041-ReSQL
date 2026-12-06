# Keyword search

One box on the **Search crashes** page searches the free text in the database and answers with
three kinds of thing, because "what is at this place?" and "what happened in this weather?" are
the same question asked two ways:

| Group | Source | What a match gives you |
|---|---|---|
| **Places** | `County.county_name`, `State.state_name` | the county, with how many crashes and deaths are on record there; clicking it sets the crash filters |
| **Conditions** | `WeatherCondition.description` / `weather_group`, `LightCondition.description` / `light_group` | the condition, with its crash count; clicking it sets that filter |
| **Community reports** | `CrashReport.reason` | what people wrote, ranked by relevance, repeated wording collapsed into one row |

Code: [`backend/app/api/search.py`](../backend/app/api/search.py) ·
UI: [`frontend/src/pages/SearchPage.tsx`](../frontend/src/pages/SearchPage.tsx) ·
Tests: [`backend/tests/test_api_keyword_search.py`](../backend/tests/test_api_keyword_search.py)

```
GET /api/search?q=<text>&limit=<1-50>
→ { "query", "matched_words", "reports": [...], "places": [...], "conditions": [...], "total" }
```

---

## Ranking report text with FULLTEXT

`CrashReport.reason` carries a FULLTEXT index:

```sql
CREATE TABLE CrashReport (
  ...
  FULLTEXT KEY ft_report_reason (reason)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

The search uses **BOOLEAN mode**, not natural-language mode. That is a decision about this data:
natural-language mode discards any word that appears in more than half the rows, and the demo
database holds 1,500 reports written with 21 different phrases, so the words worth searching for
are exactly the ones it would throw away.

### Turning what the user typed into a boolean expression

Boolean mode gives `+ - > < ( ) ~ * " @` meaning to the parser, and there is no escape for them:
a stray `+` is a syntax error, not a harmless character. So the user's text is never passed
through — it is taken apart and rebuilt:

```python
MIN_TOKEN = 3
_WORD = re.compile(r"[0-9A-Za-z]+")

def boolean_query(text: str) -> str | None:
    """Turn what the user typed into a safe BOOLEAN MODE expression, or None if nothing is left."""
    words = [w for w in _WORD.findall(text) if len(w) >= MIN_TOKEN]
    return " ".join(f"+{w}*" for w in words) or None
```

Every word becomes `+word*`: required, with a prefix match. So "ice bri" finds "Black ice on
bridge", and "ice bridge" does not return a report that only says "bridge".

### Why there is a LIKE as well

Two MySQL behaviours would otherwise leave holes a user would notice:

- InnoDB does not index words shorter than `innodb_ft_min_token_size`, which is 3 by default.
  `+ox*` would match nothing at all.
- InnoDB drops a built-in stopword list, so a search for a common short word finds nothing.

The query therefore matches on either, and the relevance score still does the ordering —
LIKE-only matches score 0 and sort below the ranked ones:

```sql
WHERE (MATCH (cr.reason) AGAINST (%s IN BOOLEAN MODE) OR cr.reason LIKE %s)
```

When every word was too short, the boolean expression would be empty, which is itself a syntax
error, so the code substitutes `+""` — an expression that matches nothing — and lets the LIKE
decide alone. The response reports what actually went to the index in `matched_words`, so this
is visible rather than mysterious:

```
GET /api/search?q=ic  →  "matched_words": "",  reports all with "relevance": 0
```

### Collapsing repeated wording

A flat list was unusable on real data: searching "rain" returned twenty copies of
*"Hydroplaning cars in heavy rain"*. The query now groups by the text itself, using two window
functions over one partition — `COUNT` for how many reports share the phrase, `ROW_NUMBER` to
pick the newest one to stand for the group:

```sql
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
```

The outer `GROUP BY` is a separate matter from the window functions: `LEFT JOIN ReportVote`
multiplies the representative row, so the confirm/flag tally has to be an aggregate over that
join. The UI shows the group size as a chip — *"Hydroplaning cars in heavy rain ×106"*.

Removed reports stay out of everyone's results except their own author's, the same rule the
reports list uses.

## Places

An aggregation over a three-table join, matching a county's own name **or** its state's, so
"champaign" finds the county and "illinois" finds all of them:

```sql
SELECT st.state_code, st.state_name, co.county_code, co.county_name,
       COUNT(c.st_case)               AS crash_count,
       COALESCE(SUM(c.fatalities), 0) AS fatality_count,
       MIN(s.cell_id)                 AS sample_cell
FROM County co
JOIN State st ON st.state_code = co.state_code
LEFT JOIN CrashSite s ON s.state_code = co.state_code AND s.county_code = co.county_code
LEFT JOIN Crash c ON c.latitude = s.latitude AND c.longitude = s.longitude
WHERE co.county_name LIKE %s OR st.state_name LIKE %s
GROUP BY st.state_code, st.state_name, co.county_code, co.county_name
ORDER BY crash_count DESC, st.state_name, co.county_name
LIMIT %s
```

The `LEFT JOIN`s are deliberate: a county with no fatal crash on record is still a correct
answer to "where is this?", and an inner join would silently hide it.

LIKE's own wildcards are escaped so a search for `100%` looks for the text and not for
everything:

```python
def like_pattern(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"
```

## Conditions

A `UNION ALL` over the two condition vocabularies, each counting the crashes that carry it, so
"rain" finds *Rain* and *Freezing Rain or Drizzle*, and "dark" finds the light conditions by
their group name rather than their description.

## Performance

The broadest searches on the full database (113k crashes, 1,500 reports, 3,142 counties) come
back in well under a tenth of a second:

| Query | Round trip |
|---|---|
| `q=ic` (LIKE-only, matches most counties) | 32 ms |
| `q=an` | 65 ms |
| `q=on` | 52 ms |

## A database restored from the Cloud SQL export

The export was dumped before the index existed, so it does not contain it. Add it with

```
mysql -u root resql < database/search_index.sql
```

which checks first and does nothing if the index is already there. A database built from
`schema.sql` needs nothing.
