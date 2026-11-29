"""Search the user's location records in their existing module database.

Places match through ``location.logic.place_search_tier``, the rule the
location page and the skill CLI use, so a query is case- and accent-blind
and a name match ranks above a category or notes match. Every place is read
and ranked in Python, then paged; at a few hundred rows that costs less
than opening the connection.
"""

from istota.lib.date_parse import iso_utc
from istota.lib.text_match import fold_text, make_snippet, terms_to_plain
from istota.location.logic import place_search_tier
from istota.modules import module_loader
from istota.search.core import Provider, ProviderResult, SearchHit, open_with_deadline, resolve_module_user
from istota.search.links import route

_COLUMNS = ("name", "category", "notes")


def search(ctx, terms, mode, limit, offset):
    _, resolve, connect, not_found = module_loader("location")
    try:
        user = resolve_module_user(ctx, resolve)
        if not user.db_path.is_file():
            return ProviderResult([], False)
        with open_with_deadline(lambda **options: connect(user.db_path, **options), ctx.deadline) as conn:
            rows = [dict(row) for row in conn.execute("SELECT * FROM places").fetchall()]
    except (not_found, FileNotFoundError):
        return ProviderResult([], False)
    folded_query = fold_text(terms_to_plain(terms))
    ranked = []
    for row in rows:
        tier = place_search_tier(row, terms, folded_query, mode)
        if tier is not None:
            ranked.append(((tier, fold_text(row["name"]), row["id"]), row))
    ranked.sort(key=lambda item: item[0])
    matched = [row for _, row in ranked]
    hits = []
    for row in matched[offset:offset + limit]:
        snippet, highlights = make_snippet(" ".join(row[c] or "" for c in _COLUMNS), terms, fold=True)
        hits.append(SearchHit(
            id=f"location:{row['id']}", kind="place",
            title=" ".join((row["name"]).split()),
            subtitle=" ".join((row["category"] or "").split()) or None,
            snippet=snippet, highlights=highlights, date=iso_utc(row["created_at"]),
            link=route("/location/", place=row["id"]), badges=[],
        ))
    return ProviderResult(hits, len(matched) > offset + limit)


PROVIDER = Provider("location", "Location", 80, "location", 1.5, False, search)
