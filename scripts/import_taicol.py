"""Import TaiCOL accepted taxa (accepted names only — no synonyms) into data/species123.sqlite.

    python scripts/import_taicol.py fetch     # page api.taicol.tw/v2/taxon into data/raw/ (resumable)
    python scripts/import_taicol.py wikidata  # refresh data/raw/wikidata.json (GBIF / iNaturalist / eBird / xeno-canto ids)
    python scripts/import_taicol.py ebird     # refresh data/raw/ebird_taxonomy.csv (eBird codes for birds Wikidata lacks)
    python scripts/import_taicol.py build     # build data/species123.sqlite from data/raw/ (+ data/raw/wcvp.json, see import_wcvp.py,
                                              #   and data/nc/nc_plant_checklist.csv, the Nature Campus plant index)
    python scripts/import_taicol.py           # fetch + build

The API caps pages at 300 rows, so a full fetch is ~460 requests. Pages already
on disk are skipped; delete data/raw/ to force a fresh download. fetch also gets
the Wikidata cross-references and the eBird taxonomy when they are missing.
"""
import csv
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

API = 'https://api.taicol.tw/v2/taxon'
PAGE = 300
DATA = Path(os.environ.get('SPECIES123_DATA', Path(__file__).resolve().parent.parent / 'data'))
RAW = DATA / 'raw'
WDQS = 'https://query.wikidata.org/sparql'
# Wikidata property -> xref source. GBIF re-keyed its taxa in 2026 (P14607); most items still carry only P846.
WD_PROPS = {'P14607': 'gbif', 'P846': 'gbif_legacy', 'P3151': 'inaturalist', 'P3444': 'ebird', 'P2426': 'xenocanto'}
UA = 'Species123 importer (+https://species123.naturedb.org)'
# TaiCOL rank -> Wikidata taxon rank (P105), for items found by scientific name
WD_RANKS = {'Genus': 'Q34740', 'Species': 'Q7432', 'Subspecies': 'Q68947', 'Variety': 'Q767728', 'Form': 'Q279749'}
WD_BATCH = 200
DB = DATA / 'species123.sqlite'
# 自然攝影中心 (Nature Campus) plant index: one photo post per name, now served by the read-only archive
NC_CHECKLIST = DATA / 'nc' / 'nc_plant_checklist.csv'
NC_BBS = re.compile(r'^https?://nc\.(?:naturedb\.org|biodiv\.tw)/bbs/')
# eBird/Clements taxonomy (no API key needed): species and subspecies-group codes, matched by name in build
EBIRD_TAXONOMY = 'https://api.ebird.org/v2/ref/taxonomy/ebird?fmt=csv'
# TaiCOL rank -> eBird category; issf = identifiable subspecies (group). Both have an ebird.org/species page.
EBIRD_CATEGORIES = {'Species': 'species', 'Subspecies': 'issf'}

# Ranks counted in taxon_rank_count (node stat tiles) and used for sorting.
MAJOR_RANKS = ['Kingdom', 'Phylum', 'Class', 'Order', 'Family', 'Genus', 'Species']
INFRA_RANKS = {'Subspecies', 'Variety', 'Form', 'Subvariety', 'Subform', 'Special Form', 'Race', 'Stirps', 'Morph', 'Aberration', 'Hybrid Formula'}

SCHEMA = """
CREATE TABLE taxon (
  taxon_id TEXT PRIMARY KEY,
  name_id INTEGER,
  rank TEXT,
  simple_name TEXT,
  name_author TEXT,
  formatted_name TEXT,
  common_name_c TEXT,
  alternative_name_c TEXT,
  kingdom TEXT,
  parent_id TEXT,
  depth INTEGER,
  path TEXT,
  is_hybrid INTEGER,
  is_endemic INTEGER,
  is_in_taiwan INTEGER,
  alien_type TEXT,
  alien_status_note TEXT,
  is_fossil INTEGER,
  is_terrestrial INTEGER,
  is_freshwater INTEGER,
  is_brackish INTEGER,
  is_marine INTEGER,
  cites TEXT,
  iucn TEXT,
  redlist TEXT,
  protected TEXT,
  sensitive TEXT,
  created_at TEXT,
  updated_at TEXT,
  n_children INTEGER DEFAULT 0,
  n_species INTEGER DEFAULT 0,
  family TEXT,
  family_c TEXT,
  genus TEXT,
  search_text TEXT
);
CREATE TABLE taxon_rank_count (taxon_id TEXT, rank TEXT, n INTEGER, PRIMARY KEY (taxon_id, rank));
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE xref (taxon_id TEXT, source TEXT, ext_id TEXT, via TEXT, PRIMARY KEY (taxon_id, source, ext_id));
CREATE TABLE wcvp (taxon_id TEXT PRIMARY KEY, plant_name_id TEXT, match_type TEXT, name TEXT, authors TEXT,
                   powo_id TEXT, ipni_id TEXT, lifeform TEXT, climate TEXT, range TEXT);
CREATE TABLE wcvp_dist (taxon_id TEXT, area_code TEXT, status TEXT, PRIMARY KEY (taxon_id, area_code)) WITHOUT ROWID;
CREATE TABLE wgsrpd_area (area_code TEXT PRIMARY KEY, name TEXT);
"""

INDEXES = """
CREATE INDEX ix_taxon_parent ON taxon(parent_id, simple_name);
CREATE INDEX ix_taxon_rank ON taxon(rank);
CREATE INDEX ix_taxon_kingdom ON taxon(kingdom);
CREATE INDEX ix_taxon_updated ON taxon(updated_at);
CREATE INDEX ix_taxon_name ON taxon(simple_name);
CREATE INDEX ix_taxon_genus ON taxon(genus);
"""

COLUMNS = ['taxon_id', 'name_id', 'rank', 'simple_name', 'name_author', 'formatted_name', 'common_name_c',
           'alternative_name_c', 'kingdom',
           'is_hybrid', 'is_endemic', 'is_in_taiwan', 'alien_type', 'alien_status_note', 'is_fossil', 'is_terrestrial',
           'is_freshwater', 'is_brackish', 'is_marine', 'cites', 'iucn', 'redlist', 'protected', 'sensitive',
           'created_at', 'updated_at']


def get_json(url, tries=5):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = json.load(resp)
            if data.get('status', {}).get('code') == 200:
                return data
            raise RuntimeError(data.get('status'))
        except Exception as e:  # network hiccups / 5xx: back off and retry
            if i == tries - 1:
                raise
            wait = 5 * (i + 1)
            print(f'  retry in {wait}s ({e})', flush=True)
            time.sleep(wait)


def fetch_range(offset, limit):
    """Rows [offset, offset+limit). Some records make the API return 500 for every page that
    contains them, so a failing page is split in halves down to single rows, which are skipped."""
    try:
        return get_json(f'{API}?limit={limit}&offset={offset}', tries=3 if limit > 1 else 2)['data']
    except Exception as e:
        if limit == 1:
            print(f'  SKIP offset {offset}: {e}', flush=True)
            with open(RAW / 'skipped.txt', 'a') as f:
                f.write(f'{offset}\t{e}\n')
            return []
        half = limit // 2
        print(f'  splitting offset {offset} limit {limit}', flush=True)
        return fetch_range(offset, half) + fetch_range(offset + half, limit - half)


def fetch():
    RAW.mkdir(parents=True, exist_ok=True)
    total = get_json(f'{API}?limit=1&offset=0')['info']['total']
    print(f'TaiCOL reports {total} taxa', flush=True)
    for offset in range(0, total, PAGE):
        out = RAW / f'taxon-{offset:07d}.json'
        if out.exists():
            continue
        page = fetch_range(offset, min(PAGE, total - offset))
        tmp = out.with_suffix('.part')
        tmp.write_text(json.dumps(page, ensure_ascii=False))
        tmp.replace(out)
        print(f'  {offset + PAGE}/{total}', flush=True)
    (RAW / 'fetched_at.txt').write_text(datetime.now(timezone.utc).isoformat(timespec='seconds'))
    if not (RAW / 'wikidata.json').exists():
        fetch_wikidata()
    if not (RAW / 'ebird_taxonomy.csv').exists():
        fetch_ebird()


def fetch_ebird():
    req = urllib.request.Request(EBIRD_TAXONOMY, headers={'User-Agent': UA})
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = resp.read()
    if not data.startswith(b'SCIENTIFIC_NAME,'):
        raise RuntimeError(f'unexpected eBird taxonomy: {data[:80]!r}')
    tmp = RAW / 'ebird_taxonomy.part'
    tmp.write_bytes(data)
    tmp.replace(RAW / 'ebird_taxonomy.csv')
    print(f'ebird: {data.count(b"\n") - 1} taxonomy rows', flush=True)


def sparql(query, tries=5):
    for i in range(tries):
        try:
            req = urllib.request.Request(WDQS, data=urllib.parse.urlencode({'query': query}).encode(),
                                         headers={'User-Agent': UA, 'Accept': 'application/sparql-results+json'})
            with urllib.request.urlopen(req, timeout=300) as resp:
                return json.load(resp)['results']['bindings']
        except Exception as e:  # 429 / 5xx / timeouts: back off and retry
            if i == tries - 1:
                raise
            wait = 10 * (i + 1)
            print(f'  retry in {wait}s ({e})', flush=True)
            time.sleep(wait)


def qid(b, k):
    return b[k]['value'].rsplit('/', 1)[-1]


def fetch_wikidata():
    """Wikidata cross-references, as [taicol_id, source, ext_id, via] rows.

    via 'taicol_id': items carrying the TaiCOL id (P12218), all in one query.
    via 'name': for genus-and-below taxa no item claims, the one item with the same scientific name (P225),
    the same rank (P105), a family ancestor with the TaiCOL family name, and no TaiCOL id of its own.
    """
    props = ' '.join(f'wdt:{p}' for p in WD_PROPS)
    rows = set()
    for b in sparql(f"""SELECT ?t ?item ?p ?v WHERE {{
      ?item wdt:P12218 ?t .
      OPTIONAL {{ VALUES ?p {{ {props} }} ?item ?p ?v }}
    }}"""):
        tid = b['t']['value']
        rows.add((tid, 'wikidata', qid(b, 'item'), 'taicol_id'))
        if 'v' in b:
            rows.add((tid, WD_PROPS[qid(b, 'p')], b['v']['value'], 'taicol_id'))
    covered = {r[0] for r in rows}
    print(f'wikidata: {len(covered)} TaiCOL ids on Wikidata', flush=True)

    # taxa left: match by name, rank and family
    want = defaultdict(list)  # name -> [(tid, rank qid, family)]
    for p in sorted(RAW.glob('taxon-*.json')):
        for t in json.loads(p.read_text()):
            fam = next((h['simple_name'] for h in t.get('higher_taxa') or [] if h['rank'] == 'Family'), None)
            if t.get('taxon_status') == 'accepted' and t['rank'] in WD_RANKS and fam and t['taxon_id'] not in covered:
                want[t['simple_name'].strip()].append((t['taxon_id'], WD_RANKS[t['rank']], fam))
    names = sorted(want)
    found = defaultdict(lambda: {'ranks': set(), 'fams': set(), 'tc': False, 'name': None})
    for i in range(0, len(names), WD_BATCH):
        vals = ' '.join(json.dumps(n) for n in names[i:i + WD_BATCH])
        for b in sparql(f"""SELECT ?name ?item ?rank ?tc ?fam WHERE {{
          VALUES ?name {{ {vals} }} ?item wdt:P225 ?name .
          OPTIONAL {{ ?item wdt:P105 ?rank }} OPTIONAL {{ ?item wdt:P12218 ?tc }}
          OPTIONAL {{ ?item wdt:P171+ ?f . ?f wdt:P105 wd:Q35409 ; wdt:P225 ?fam }}
        }}"""):
            it = found[qid(b, 'item')]
            it['name'] = b['name']['value']
            it['tc'] |= 'tc' in b
            if 'rank' in b:
                it['ranks'].add(qid(b, 'rank'))
            if 'fam' in b:
                it['fams'].add(b['fam']['value'])
        print(f'  names {min(i + WD_BATCH, len(names))}/{len(names)}', flush=True)
    by_name = defaultdict(list)
    for q, it in found.items():
        if not it['tc']:
            by_name[it['name']].append(q)
    match = {}
    for name, taxa in want.items():
        for tid, rank, fam in taxa:
            hits = [q for q in by_name[name] if rank in found[q]['ranks'] and fam in found[q]['fams']]
            if len(hits) == 1:
                match[tid] = hits[0]
    claimed = defaultdict(list)
    for tid, q in match.items():
        claimed[q].append(tid)
    match = {tid: q for tid, q in match.items() if len(claimed[q]) == 1}  # one item, one taxon
    items = {q: tid for tid, q in match.items()}
    for tid, q in match.items():
        rows.add((tid, 'wikidata', q, 'name'))
    qs = sorted(items)
    for i in range(0, len(qs), WD_BATCH):
        vals = ' '.join(f'wd:{q}' for q in qs[i:i + WD_BATCH])
        for b in sparql(f"SELECT ?item ?p ?v WHERE {{ VALUES ?item {{ {vals} }} VALUES ?p {{ {props} }} ?item ?p ?v }}"):
            rows.add((items[qid(b, 'item')], WD_PROPS[qid(b, 'p')], b['v']['value'], 'name'))
    print(f'wikidata: {len(match)} more taxa by name', flush=True)

    RAW.mkdir(parents=True, exist_ok=True)
    out = {'fetched_at': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'rows': sorted(rows)}
    (RAW / 'wikidata.json').write_text(json.dumps(out, ensure_ascii=False))
    print(f'wikidata: {len(rows)} cross-references for {len({r[0] for r in rows})} TaiCOL ids', flush=True)


def flag(v):
    return None if v is None else int(bool(v))


def nc_xrefs(rows):
    """(taxon_id, 'nc', bbs path, via) for the Nature Campus plant index: the name is a TaiCOL plant's accepted
    name ('name'), or else one of its synonyms ('synonym'). TaiCOL has some duplicate accepted names; all get the link."""
    if not NC_CHECKLIST.exists():
        return []
    accepted, synonym = defaultdict(list), defaultdict(list)
    for tid, t in rows.items():
        if t['kingdom'] == 'Plantae':
            accepted[t['simple_name']].append(tid)
            for s in (t.get('synonyms') or '').split(','):
                if s.strip():
                    synonym[s.strip()].append(tid)
    out = set()
    with open(NC_CHECKLIST, encoding='utf-8-sig') as f:
        for r in csv.DictReader(f):
            path = NC_BBS.sub('', r['url'])
            if path == r['url']:
                continue
            name = r['species']
            for tid in accepted[name]:
                out.add((tid, 'nc', path, 'name'))
            for tid in [] if accepted[name] else synonym[name]:
                out.add((tid, 'nc', path, 'synonym'))
    print(f'nature campus: {len(out)} links for {len({x[0] for x in out})} taxa', flush=True)
    return sorted(out)


def ebird_xrefs(rows, have):
    """(taxon_id, 'ebird', species code, via) for TaiCOL birds (Aves) Wikidata gave no eBird code ('have'):
    an eBird species / subspecies group with the TaiCOL accepted name ('ebird_name'), or else, for species,
    an eBird species named by one of its synonyms ('ebird_synonym'; TaiCOL subspecies list binomial synonyms,
    so these are left out). A name matching more than one eBird code is skipped."""
    path = RAW / 'ebird_taxonomy.csv'
    if not path.exists():
        return []
    codes = defaultdict(set)  # (category, name) -> codes
    with open(path, encoding='utf-8-sig') as f:
        for r in csv.DictReader(f):
            codes[r['CATEGORY'], r['SCIENTIFIC_NAME']].add(r['SPECIES_CODE'])
    out = []
    for tid, t in rows.items():
        cat = EBIRD_CATEGORIES.get(t['rank'])
        if not cat or tid in have or not any(h['simple_name'] == 'Aves' for h in t.get('higher_taxa') or []):
            continue
        found, via = codes.get((cat, t['simple_name'])), 'ebird_name'
        if not found and cat == 'species':
            found = {c for s in (t.get('synonyms') or '').split(',') if s.strip() for c in codes.get((cat, s.strip()), ())}
            via = 'ebird_synonym'
        if found and len(found) == 1:
            out.append((tid, 'ebird', next(iter(found)), via))
    print(f'ebird: {len(out)} more taxa from the eBird taxonomy', flush=True)
    return out


def build():
    pages = sorted(RAW.glob('taxon-*.json'))
    if not pages:
        sys.exit('no pages in data/raw — run "fetch" first')
    rows = {}
    for p in pages:
        for t in json.loads(p.read_text()):
            if t.get('taxon_status') == 'accepted':
                rows[t['taxon_id']] = t
    print(f'{len(rows)} accepted taxa from {len(pages)} pages', flush=True)

    # Tree: parent_taxon_id, falling back to the nearest higher_taxa entry we actually have.
    parent = {}
    for tid, t in rows.items():
        p = t.get('parent_taxon_id')
        if p not in rows:
            p = next((h['taxon_id'] for h in (t.get('higher_taxa') or [])[1:] if h['taxon_id'] in rows and h['taxon_id'] != tid), None)
        parent[tid] = p

    path = {}

    def path_of(tid):
        # iterative walk; guards against cycles in upstream data
        chain, seen, cur = [], set(), tid
        while cur and cur not in path and cur not in seen:
            seen.add(cur)
            chain.append(cur)
            cur = parent.get(cur)
        base = path[cur] if cur in path else []
        for node in reversed(chain):
            base = base + [node]
            path[node] = base
        return path[tid]

    n_children = defaultdict(int)
    n_species = defaultdict(int)
    rank_count = defaultdict(int)
    for tid, t in rows.items():
        pth = path_of(tid)
        if parent[tid]:
            n_children[parent[tid]] += 1
        for anc in pth[:-1]:
            if t['rank'] in MAJOR_RANKS:
                rank_count[(anc, t['rank'])] += 1
        if t['rank'] == 'Species':
            for anc in pth:
                n_species[anc] += 1

    tmp = DB.with_suffix('.sqlite.tmp')
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(tmp)
    con.executescript(SCHEMA)
    cols = COLUMNS + ['parent_id', 'depth', 'path', 'n_children', 'n_species', 'family', 'family_c', 'genus', 'search_text']
    sql = f'INSERT INTO taxon ({",".join(cols)}) VALUES ({",".join("?" * len(cols))})'
    bools = {'is_hybrid', 'is_endemic', 'is_in_taiwan', 'is_fossil', 'is_terrestrial', 'is_freshwater', 'is_brackish', 'is_marine'}

    def nearest(tid, rank):
        return next((rows[a] for a in reversed(path[tid]) if rows[a]['rank'] == rank), None)

    def values(tid, t):
        v = [flag(t.get(c)) if c in bools else t.get(c) for c in COLUMNS]
        fam, gen = nearest(tid, 'Family'), nearest(tid, 'Genus')
        # accepted scientific name + Chinese names only; synonyms / misapplied names are not searchable
        search = ' '.join(x for x in [t['simple_name'], t.get('common_name_c'), t.get('alternative_name_c')] if x)
        return v + [parent[tid], len(path[tid]) - 1, ','.join(path[tid]), n_children[tid], n_species[tid],
                    fam and fam['simple_name'], fam and fam.get('common_name_c'), gen and gen['simple_name'], search.lower()]

    con.executemany(sql, (values(tid, t) for tid, t in rows.items()))
    con.executemany('INSERT INTO taxon_rank_count VALUES (?,?,?)', ((a, r, n) for (a, r), n in rank_count.items()))
    wd = json.loads((RAW / 'wikidata.json').read_text()) if (RAW / 'wikidata.json').exists() else {'rows': []}
    # rows from before name matching have no via: they all came from the TaiCOL id
    con.executemany('INSERT INTO xref VALUES (?,?,?,?)', ((*r[:3], r[3] if len(r) > 3 else 'taicol_id') for r in wd['rows'] if r[0] in rows))
    con.executemany('INSERT OR IGNORE INTO xref VALUES (?,?,?,?)', nc_xrefs(rows))
    have = {r[0] for r in con.execute("SELECT DISTINCT taxon_id FROM xref WHERE source = 'ebird'")}
    con.executemany('INSERT OR IGNORE INTO xref VALUES (?,?,?,?)', ebird_xrefs(rows, have))
    wcvp = json.loads((RAW / 'wcvp.json').read_text()) if (RAW / 'wcvp.json').exists() else {'rows': []}
    wcvp_rows = [w for w in wcvp['rows'] if w['taxon_id'] in rows]
    con.executemany('INSERT INTO wcvp VALUES (?,?,?,?,?,?,?,?,?,?)', (
        (w['taxon_id'], w['plant_name_id'], w['match_type'], w['name'], w['authors'], w['powo_id'] or None,
         w['ipni_id'] or None, w['lifeform'] or None, w['climate'] or None, w['range'] or None) for w in wcvp_rows))
    con.executemany('INSERT INTO wcvp_dist VALUES (?,?,?)', ((w['taxon_id'], code, st) for w in wcvp_rows for code, _, st in w['dist']))
    con.executemany('INSERT INTO wgsrpd_area VALUES (?,?)', {(code, name) for w in wcvp_rows for code, name, _ in w['dist']})
    fetched = (RAW / 'fetched_at.txt').read_text().strip() if (RAW / 'fetched_at.txt').exists() else ''
    con.executemany('INSERT INTO meta VALUES (?,?)', [
        ('source', API), ('fetched_at', fetched), ('built_at', datetime.now(timezone.utc).isoformat(timespec='seconds')),
        ('taxa', str(len(rows))), ('wikidata_fetched_at', wd.get('fetched_at', '')),
        ('wcvp_built_at', wcvp.get('built_at', '')),
    ])
    con.executescript(INDEXES)
    con.commit()
    con.execute('VACUUM')
    con.close()
    tmp.replace(DB)
    print(f'wrote {DB}', flush=True)


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'all'
    if cmd in ('fetch', 'all'):
        fetch()
    if cmd == 'wikidata':
        fetch_wikidata()
    if cmd == 'ebird':
        fetch_ebird()
    if cmd in ('build', 'all'):
        build()
