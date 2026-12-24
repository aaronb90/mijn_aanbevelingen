"""Statische Nuvio-add-on: aanbevelingen per profiel op basis van de Nuvio-kijkgeschiedenis."""
import csv, gzip, io, json, os, datetime as dt, requests
from collections import Counter

NUVIO = "https://api.nuvio.tv"
NUVIO_KEY = "sb_publishable_1Clq8rlTVACkdcZuqr6_AD__xUUC_EN"   # publieke app-sleutel
KINDS = {"movie": "movie", "series": "tv", "tv": "tv"}

# ---- instellingen: pas ze hier aan ----
FILM_MIN = 0.85          # film moet minimaal zo ver gekeken zijn
EPISODE_MIN = 0.85       # wanneer een aflevering als gekeken telt
MIN_EPISODES = 2         # aantal afleveringen voordat een serie meetelt
BECAUSE_ROWS = 3         # "Omdat je ... keek"-rijen voor films en voor series
PICKS_FROM = 20          # "Picks for you" op basis van zoveel recente titels
ROW_SIZE = 30            # titels per rij
MIN_IMDB = 6.0           # laagste IMDb-score
MIN_VOTES = 1000         # minimaal aantal IMDb-stemmen
# ---------------------------------------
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
                         params={"api_key": os.environ["TMDB_API_KEY"], "language": "en-US", **p})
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

def watched_rows(token, profile):
    rows = []
    for page in range(1, 21):
        part = nuvio("/rest/v1/rpc/sync_pull_watched_items",
                     {"p_profile_id": profile, "p_page": page, "p_page_size": 1000}, token)
        rows += part
        if len(part) < 1000:
            break
    return rows

def history(token, profile):
    """Titels die meetellen (nieuwste eerst), plus alles wat al gestart is."""
    progress = nuvio("/rest/v1/rpc/sync_pull_watch_progress",
                     {"p_profile_id": profile, "p_limit": 500}, token)
    partial, rows = set(), []
    for r in progress:
        ratio = int(r.get("position") or 0) / (int(r.get("duration") or 0) or 10**12)
        rows.append((r, int(r.get("last_watched") or 0), ratio))
    for r in watched_rows(token, profile):
        rows.append((r, int(r.get("watched_at") or 0), None))       # als gezien gemarkeerd
    for r, _, ratio in rows:
        if ratio is not None and ratio < FILM_MIN and r.get("content_type") == "movie":
            partial.add(str(r.get("content_id")))
    started, done, last = set(), {}, {}
    for r, when, ratio in rows:
        cid, kind = str(r.get("content_id") or ""), KINDS.get(r.get("content_type"))
        if not cid or not kind:
            continue
        key = (kind, cid)
        started.add(key)
        if kind == "movie":
            # voortgang onder de grens telt niet, ook niet als Nuvio hem al afvinkte
            ok = ratio >= FILM_MIN if ratio is not None else cid not in partial
            episode = "film"
        else:
            ok = ratio is None or ratio >= EPISODE_MIN
            episode = (r.get("season"), r.get("episode"))
            if None in episode:
                ok = False
        if ok:
            done.setdefault(key, set()).add(episode)
            last[key] = max(last.get(key, 0), when)
    qualified = [k for k in done if k[0] == "movie" or len(done[k]) >= MIN_EPISODES]
    qualified.sort(key=lambda k: -last[k])
    ids = {k: to_tmdb(k[1], k[0]) for k in started}
    seen = {(k[0], i) for k, i in ids.items() if i}
    recent = list(dict.fromkeys((k[0], ids[k]) for k in qualified if ids[k]))
    return recent, seen

def recs(kind, ident):
    return [x for page in (1, 2) for x in tmdb(f"/{kind}/{ident}/recommendations", page=page)["results"]]

RATINGS = {}

def load_ratings():
    """Officiele IMDb-dataset (dagelijks bijgewerkt, voor persoonlijk gebruik)."""
    r = requests.get("https://datasets.imdbws.com/title.ratings.tsv.gz", timeout=120)
    r.raise_for_status()
    with gzip.open(io.BytesIO(r.content), "rt", encoding="utf-8") as f:
        for row in csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE):
            if float(row["averageRating"]) >= MIN_IMDB and int(row["numVotes"]) >= MIN_VOTES:
                RATINGS[row["tconst"]] = row["averageRating"]

def metas(kind, items, seen, limit=30):
    out, done = [], set()
    for x in items:
        if len(out) >= limit:
            break
        if (kind, x["id"]) in seen or x["id"] in done or not x.get("poster_path"):
            continue
        done.add(x["id"])
        imdb = tmdb(f"/{kind}/{x['id']}/external_ids").get("imdb_id")
        if imdb in RATINGS:
            out.append({"imdbRating": RATINGS[imdb], "id": imdb, "type": "movie" if kind == "movie" else "series",
                        "name": x.get("title") or x.get("name"),
                        "poster": "https://image.tmdb.org/t/p/w500" + x["poster_path"],
                        "description": x.get("overview", "")})
    return out

def build(kind, recent, seen):
    """Geeft (catalogus-id, naam, titels) voor films of series."""
    mine = [i for k, i in recent if k == kind]
    rows = []
    for ident in mine:                       # de 3 nieuwste met genoeg aanbevelingen
        if len(rows) == BECAUSE_ROWS:
            break
        found = metas(kind, recs(kind, ident), seen, ROW_SIZE)
        if len(found) >= 5:
            info = tmdb(f"/{kind}/{ident}")
            title = info.get("title") or info.get("name")
            rows.append((f"because-{kind}-{len(rows) + 1}", f"Because you watched: {title}", found))
    score, items = Counter(), {}
    for n, ident in enumerate(mine[:PICKS_FROM]):
        for pos, x in enumerate(recs(kind, ident)):
            score[x["id"]] += 0.92 ** n * (1 - pos / 60)     # recent telt zwaarder
            items[x["id"]] = x
    ranked = sorted(items.values(), key=lambda x: -score[x["id"]] * x.get("vote_average", 0))
    picks = metas(kind, ranked, seen, ROW_SIZE)
    return rows + [(f"picks-{kind}", "Picks for You", picks)]

def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)

def main():
    load_ratings()
    session = nuvio("/auth/v1/token?grant_type=password",
                    {"email": os.environ["NUVIO_EMAIL"], "password": os.environ["NUVIO_PASSWORD"]})
    token = session["access_token"]
    profiles = nuvio("/rest/v1/rpc/sync_pull_profiles", {}, token) or [{"profile_index": 1}]
    for p in profiles:
        n = int(p.get("profile_index") or 1)
        recent, seen = history(token, n)
        catalogs = []
        for stype, kind in (("movie", "movie"), ("series", "tv")):
            for cid, name, found in build(kind, recent, seen):
                if found:
                    write(f"p{n}/catalog/{stype}/{cid}.json", {"metas": found})
                    catalogs.append({"type": stype, "id": cid, "name": name})
        if catalogs:
            write(f"p{n}/manifest.json", {
                "id": f"nl.aanbevelingen.p{n}", "version": f"2.0.{dt.date.today().toordinal()}",
                "name": f"For You (profile {n})", "description": "Personal recommendations",
                "resources": ["catalog"], "types": ["movie", "series"],
                "idPrefixes": ["tt"], "catalogs": catalogs})
        print(f"profiel {n}: {len(catalogs)} catalogi")   # geen titels in het openbare log

if __name__ == "__main__":
    main()
