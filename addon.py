"""Statische Nuvio-add-on: aanbevelingen per profiel op basis van de Nuvio-kijkgeschiedenis."""
import json, os, datetime as dt, requests
from collections import Counter

NUVIO = "https://api.nuvio.tv"
NUVIO_KEY = "sb_publishable_1Clq8rlTVACkdcZuqr6_AD__xUUC_EN"   # publieke app-sleutel
KINDS = {"movie": "movie", "series": "tv"}
CACHE = {}

def nuvio(path, body, token=None):
    h = {"apikey": NUVIO_KEY}
    if token:
        h["Authorization"] = "Bearer " + token
    r = requests.post(NUVIO + path, json=body, headers=h, timeout=30)
    r.raise_for_status()
    return r.json()

def tmdb(path, **p):
    key = (path, tuple(sorted(p.items())))
    if key not in CACHE:
        r = requests.get("https://api.themoviedb.org/3" + path, timeout=30,
                         params={"api_key": os.environ["TMDB_API_KEY"], "language": "nl-NL", **p})
        r.raise_for_status()
        CACHE[key] = r.json()
    return CACHE[key]

def to_tmdb(content_id, kind):
    """'tt123' of 'tmdb:123' -> TMDB-id."""
    parts = content_id.split(":")
    if parts[0] == "tmdb" and len(parts) > 1:
        return int(parts[1])
    if parts[0].startswith("tt"):
        hits = tmdb(f"/find/{parts[0]}", external_source="imdb_id")[kind + "_results"]
        return hits[0]["id"] if hits else None

def history(token, profile):
    """Recent gekeken titels, nieuwste eerst, plus alles wat al gestart is."""
    watched = nuvio("/rest/v1/rpc/sync_pull_watched_items",
                    {"p_profile_id": profile, "p_page": 1, "p_page_size": 1000}, token)
    progress = nuvio("/rest/v1/rpc/sync_pull_watch_progress",
                     {"p_profile_id": profile, "p_limit": 500}, token)
    rows = [(r, r.get("watched_at"), True) for r in watched]
    rows += [(r, r.get("last_watched"),
              int(r.get("position") or 0) >= 0.8 * int(r.get("duration") or 10**12)) for r in progress]
    rows.sort(key=lambda x: -int(x[1] or 0))
    finished, started = {}, set()
    for row, _, done in rows:
        cid, kind = str(row.get("content_id") or ""), KINDS.get(row.get("content_type"))
        if cid and kind:
            started.add((kind, cid))
            if done:
                finished.setdefault((kind, cid), None)
    seen, recent = set(), []
    for kind, cid in started:
        ident = to_tmdb(cid, kind)
        if ident:
            seen.add((kind, ident))
    for kind, cid in list(finished)[:40]:
        ident = to_tmdb(cid, kind)
        if ident:
            recent.append((kind, ident))
    return recent, seen

def recs(kind, ident):
    return [x for page in (1, 2) for x in tmdb(f"/{kind}/{ident}/recommendations", page=page)["results"]]

def good(x):
    return x.get("poster_path") and x.get("vote_count", 0) >= 50 and x.get("vote_average", 0) >= 6

def metas(kind, items, seen, limit=30):
    out, done = [], set()
    for x in items:
        if len(out) >= limit:
            break
        if (kind, x["id"]) in seen or x["id"] in done or not good(x):
            continue
        done.add(x["id"])
        imdb = tmdb(f"/{kind}/{x['id']}/external_ids").get("imdb_id")
        if imdb:
            out.append({"id": imdb, "type": "movie" if kind == "movie" else "series",
                        "name": x.get("title") or x.get("name"),
                        "poster": "https://image.tmdb.org/t/p/w500" + x["poster_path"],
                        "description": x.get("overview", "")})
    return out

def build(kind, recent, seen):
    """Geeft (catalogus-id, naam, titels) voor films of series."""
    mine = [i for k, i in recent if k == kind]
    if not mine:
        return []
    word = "films" if kind == "movie" else "series"
    last = tmdb(f"/{kind}/{mine[0]}")
    because = metas(kind, recs(kind, mine[0]), seen)
    score, items, genres = Counter(), {}, Counter()
    for n, ident in enumerate(mine[:20]):
        weight = 0.92 ** n                      # recent gekeken telt zwaarder
        for g in tmdb(f"/{kind}/{ident}").get("genres", []):
            genres[g["id"]] += weight
        for pos, x in enumerate(recs(kind, ident)):
            score[x["id"]] += weight * (1 - pos / 60)
            items[x["id"]] = x
    ranked = sorted(items.values(), key=lambda x: -score[x["id"]] * x.get("vote_average", 0))
    top = metas(kind, ranked, seen)
    shown = {m["id"] for m in top + because}
    gems = []
    for g, _ in genres.most_common(3):
        gems += tmdb(f"/discover/{kind}", with_genres=g, sort_by="vote_average.desc",
                     **{"vote_count.gte": 200, "vote_count.lte": 3000, "vote_average.gte": 7.2})["results"]
    offset = dt.date.today().toordinal() % max(len(gems), 1)     # dagelijks andere volgorde
    gems = metas(kind, gems[offset:] + gems[:offset], seen, 60)
    gems = [m for m in gems if m["id"] not in shown][:30]
    title = last.get("title") or last.get("name")
    return [(f"because-{kind}", f"Omdat je {title} keek", because),
            (f"top-{kind}", f"Topkeuzes voor jou: {word}", top),
            (f"gems-{kind}", f"Verborgen parels: {word}", gems)]

def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)

def main():
    session = nuvio("/auth/v1/token?grant_type=password",
                    {"email": os.environ["NUVIO_EMAIL"], "password": os.environ["NUVIO_PASSWORD"]})
    token = session["access_token"]
    profiles = nuvio("/rest/v1/rpc/sync_pull_profiles", {}, token) or [{"profile_index": 1}]
    for p in profiles:
        n = int(p.get("profile_index") or 1)
        recent, seen = history(token, n)
        catalogs = []
        for stype, kind in KINDS.items():
            for cid, name, found in build(kind, recent, seen):
                if found:
                    write(f"p{n}/catalog/{stype}/{cid}.json", {"metas": found})
                    catalogs.append({"type": stype, "id": cid, "name": name})
        if catalogs:
            write(f"p{n}/manifest.json", {
                "id": f"nl.aanbevelingen.p{n}", "version": "1.0.0",
                "name": f"Voor jou (profiel {n})", "description": "Persoonlijke aanbevelingen",
                "resources": ["catalog"], "types": ["movie", "series"],
                "idPrefixes": ["tt"], "catalogs": catalogs})
        print(f"profiel {n}: {len(catalogs)} catalogi")   # geen titels in het openbare log

if __name__ == "__main__":
    main()
