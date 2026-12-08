#!/usr/bin/env python3
"""Import college competitions from Ballroom Comp Express into the index dsco_crawl.py builds.

Ballroom Comp Express (https://ballroomcompexpress.com) shows each competition's
results at results.php?cid=<comp>, and each event's rounds, couples and every
judge's marks at results.php?cid=<comp>&eid=<event> (as JSON inside the page).
Its robots.txt allows these pages. This reads only college couple events in
Standard, Latin, Smooth and Rhythm: Amateur events in a Collegiate division, or,
at competitions with no Collegiate division, Amateur Adult events when the
competition is only adult amateur couples (no Pro/Am, no youth or senior ages),
as some college competitions label their events. It identifies itself (USER_AGENT), waits DELAY seconds between requests,
caches every page it reads in .bce_cache, and stops at the first 403 or 429.

The competition list (with dates) comes from BCE's home page, which lists about a
year of recent competitions; --backfill also reads archived copies of that page on
the Internet Archive to find older ones.

Output, alongside the DSCO data:
    site/data/bce<cid>.json            per-competition results (same format as DSCO's)
    site/data/judges/bce<cid>.json     every judge's marks, for the judges view
    site/data/comps.json               updated with source 'bce'

Usage:
    python bce_import.py                   # new comps, plus re-checks of recent ones (weekly job)
    python bce_import.py --backfill 2023   # also every older comp since 2023 (slow, run once)
    python bce_import.py 239 246           # just these comps (BCE cid numbers)
    python bce_import.py --cached          # rebuild from cached pages only; never fetch
"""

import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

from dsco_crawl import OUT, USER_AGENT, build_people, fold, judge_round, opt_outs, robots_allow, save_judges

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = 'https://ballroomcompexpress.com'
CACHE = os.path.join(HERE, '.bce_cache')
DELAY = 3.0          # seconds between requests to BCE
FRESH_DAYS = 30      # re-read comps this recent, in case results were corrected
SETTLED_DAYS = 7     # ...unless they were read at least this long after the comp

STYLES = {'international standard': 'Standard', 'international latin': 'Latin',
          'american smooth': 'Smooth', 'american rhythm': 'Rhythm'}
# level names vary: 'Silver', 'D-Class Silver', 'B Class Open (Pre-Champ)', 'Intermediate'...
LEVEL_WORDS = [(r'mixed|gold bar|beginner\b|intermediate/advanced', None),
               (r'pre-?champ', 'Prechamp'), (r'champ', 'Championship'), (r'novice', 'Novice'),
               (r'pre-?bronze|newcomer', 'Newcomer'), (r'bronze', 'Bronze'), (r'silver', 'Silver'),
               (r'gold', 'Gold'), (r'syllabus', 'Syllabus'), (r'^beginning$', 'Bronze'),
               (r'^intermediate$', 'Silver'), (r'^advanced$', 'Gold'), (r'\bopen\b', 'Open')]


def level_of(name):
    for pattern, level in LEVEL_WORDS:
        if re.search(pattern, name.lower().strip()):
            return level
    return None

DANCES = {'waltz': 'Waltz', 'tango': 'Tango', 'viennese waltz': 'Viennese Waltz', 'foxtrot': 'Foxtrot',
          'quickstep': 'Quickstep', 'cha cha': 'ChaCha', 'chacha': 'ChaCha', 'samba': 'Samba',
          'rumba': 'Rumba', 'paso doble': 'Paso Doble', 'jive': 'Jive', 'east coast swing': 'Swing',
          'swing': 'Swing', 'bolero': 'Bolero', 'mambo': 'Mambo', 'merengue': 'Merengue'}
LETTERS = {'Standard': {'W': 'Waltz', 'T': 'Tango', 'V': 'Viennese Waltz', 'F': 'Foxtrot', 'Q': 'Quickstep'},
           'Smooth': {'W': 'Waltz', 'T': 'Tango', 'F': 'Foxtrot', 'V': 'Viennese Waltz'},
           'Latin': {'C': 'ChaCha', 'S': 'Samba', 'R': 'Rumba', 'P': 'Paso Doble', 'J': 'Jive'},
           'Rhythm': {'C': 'ChaCha', 'R': 'Rumba', 'S': 'Swing', 'E': 'Swing', 'B': 'Bolero', 'M': 'Mambo'}}
for _style, _extra in (('Standard', {'VW': 'Viennese Waltz'}), ('Smooth', {'VW': 'Viennese Waltz'}),
                       ('Latin', {'CC': 'ChaCha', 'PD': 'Paso Doble'}),
                       ('Rhythm', {'CC': 'ChaCha', 'ECS': 'Swing', 'SW': 'Swing'})):
    LETTERS[_style].update(_extra)
# BCE numbers dances the same way on every competition (checked against ~2,000 single-dance events,
# whose names a few times disagree with the dance actually marked)
DANCE_IDS = {'1': 'Waltz', '2': 'Tango', '3': 'Foxtrot', '4': 'Quickstep', '5': 'Viennese Waltz', '6': 'Samba',
             '7': 'ChaCha', '8': 'Rumba', '9': 'Jive', '10': 'Paso Doble', '11': 'Swing', '12': 'Bolero',
             '13': 'Mambo', '14': 'Swing', '17': 'Swing', '29': 'Swing'}
MONTHS = {m: i for i, m in enumerate(['january', 'february', 'march', 'april', 'may', 'june', 'july', 'august',
                                      'september', 'october', 'november', 'december'], 1)}
ANONYMOUS = {'anonymous dancer', 'anonymous', 'tba', 'tbd'}
ADULT_AGES = {'adult', 'open', 'all ages'}
MIN_ADULT_EVENTS = 8

use_cache_only = False
last_fetch = 0.0


class Blocked(Exception):
    """BCE refused a request (403/429): stop everything and try again another day."""


def fetch(url, name, fresh=False, delay=DELAY):
    """GET one page, cached as .bce_cache/<name>.html; `fresh` re-reads it unless --cached."""
    global last_fetch
    path = os.path.join(CACHE, f'{name}.html')
    if os.path.exists(path) and (use_cache_only or not fresh):
        return open(path, encoding='utf-8', errors='replace').read()
    if use_cache_only:
        raise FileNotFoundError(path)
    if not robots_allow(url):
        raise Blocked(f'robots.txt disallows {url}')
    time.sleep(max(0.0, last_fetch + delay - time.time()))
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            text = r.read().decode('utf-8', errors='replace')
    except urllib.error.HTTPError as exc:
        last_fetch = time.time()
        if exc.code in (403, 429):
            raise Blocked(f'HTTP {exc.code} for {url}') from exc
        raise
    last_fetch = time.time()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)
    return text


def text_of(fragment):
    return ' '.join(html.unescape(re.sub(r'<[^>]+>', ' ', fragment)).split())


def clean(s):
    """BCE stores some names with runs of escaping backslashes (Leaders\\\\' Solo)."""
    return ' '.join(re.sub(r'\\+', '', s or '').split())


# ---------------------------------------------------------------- competition list

def parse_date(s):
    """'November 20-21, 2026', 'October 31 - November 1, 2026', 'Dec 30, 2025 - Jan 1, 2026' -> first day."""
    m = re.match(r'\s*([A-Za-z]+)\.?\s+(\d{1,2})\b(?:,\s*(\d{4}))?', s)
    years = re.findall(r'\b(20\d\d)\b', s)
    if not m or not years:
        return None
    month = next((v for k, v in MONTHS.items() if k.startswith(m.group(1).lower()[:3])), None)
    try:
        return dt.date(int(m.group(3) or years[-1]), month, int(m.group(2))) if month else None
    except ValueError:
        return None


def parse_listing(page):
    """BCE's home page (and results page) list competitions: cid -> (name, date, place)."""
    comps = {}
    for m in re.finditer(r"results\.php\?cid=(\d+)'?\"?[^>]*>(.*?)</div>\s*</div>", page, flags=re.S):
        cid, block = m.groups()
        label = re.search(r'<span class="label">(.*?)</span>(.*)', block, flags=re.S)
        if not label:
            continue
        name = clean(text_of(label.group(1)))
        rest = [x for x in (text_of(p) for p in re.split(r'<br\s*/?>', label.group(2))) if x]
        date = parse_date(rest[0]) if rest else None
        if date:
            comps[int(cid)] = (name, date, rest[1] if len(rest) > 1 else '')
    for m in re.finditer(r'<div id="cid(\d+)">(.*?)</div>\s*</div>', page, flags=re.S):
        cid, block = m.groups()
        label = re.search(r'<span class="label">(.*?)</span>(.*)', block, flags=re.S)
        if label:
            rest = [x for x in (text_of(p) for p in re.split(r'<br\s*/?>', label.group(2))) if x]
            date = parse_date(rest[0]) if rest else None
            if date:
                comps.setdefault(int(cid), (clean(text_of(label.group(1))), date, rest[1] if len(rest) > 1 else ''))
    return comps


def comp_list(backfill_year=None):
    """Competitions BCE lists now; with backfill_year, also those on archived copies of its home page."""
    comps = {}
    for url, name in ((f'{BASE}/', 'home'), (f'{BASE}/results.php', 'results')):
        try:
            comps.update(parse_listing(fetch(url, name, fresh=True)))
        except Blocked:
            raise
        except Exception as exc:
            print(f'{url}: unreadable ({exc})', file=sys.stderr)
    if backfill_year:
        for stamp in archived_snapshots(backfill_year):
            try:
                page = fetch(f'https://web.archive.org/web/{stamp}id_/{BASE}/', f'archive/{stamp}', delay=5.0)
            except Exception as exc:
                print(f'archive {stamp}: unreadable ({exc})', file=sys.stderr)
                continue
            for cid, info in parse_listing(page).items():
                comps.setdefault(cid, info)
    if not comps:
        sys.exit('Could not read the competition list from BCE')
    return comps


def archived_snapshots(year):
    """About two Internet Archive copies of BCE's home page a year since `year` (it lists a year of comps)."""
    url = (f'https://web.archive.org/cdx/search/cdx?url=ballroomcompexpress.com/&output=json'
           f'&filter=statuscode:200&fl=timestamp&from={year - 1}')
    rows = json.loads(fetch(url, f'archive/cdx-{year}', delay=5.0))[1:]
    picked, last = [], None
    for (stamp,) in rows:
        month = int(stamp[:4]) * 12 + int(stamp[4:6])
        if last is None or month - last >= 5:
            picked.append(stamp)
            last = month
    return picked


# ---------------------------------------------------------------- one competition

def comp_events(cid, fresh):
    """(title, [(eid, level, style, dance part)]) for a comp's Amateur Collegiate couple events."""
    page = fetch(f'{BASE}/results.php?cid={cid}', f'{cid}/comp', fresh=fresh)
    title = clean(text_of((re.search(r'<h1>Results for (.*?)</h1>', page, flags=re.S) or [None, ''])[1]))
    opts = {}
    for m in re.finditer(r'<select id="(\w+)-filter"[^>]*>(.*?)</select>', page, flags=re.S):
        opts[m.group(1)] = {v: clean(text_of(t)) for v, t in re.findall(r'<option value="(\d+)"[^>]*>(.*?)</option>', m.group(2), flags=re.S)}
    # College comps usually call their division Collegiate. Some (William & Mary's, Georgia Tech's,
    # Duke's...) call it Adult; count those when the comp is only adult amateur couples: no Pro/Am or
    # professional events and no youth or senior ages.
    ages = [a.lower() for a in opts.get('age', {}).values()]
    has_college = any('colleg' in a for a in ages)
    adult_only = not has_college and bool(ages) and all(a in ADULT_AGES for a in ages) and not any(
        re.search(r'\bpro\b|pro[/-]am|professional|teacher', c.lower()) for c in opts.get('category', {}).values())
    events = []
    for m in re.finditer(r'<div class="event-entry ([^"]*)"><a href="\./results\.php\?cid=\d+&(?:amp;)?eid=(\d+)">(.*?)</a>', page, flags=re.S):
        classes, eid, label = m.groups()
        cls = dict(re.findall(r'([a-z]+)(\d+)', classes))
        category = opts.get('category', {}).get(cls.get('category'), '')
        age = opts.get('age', {}).get(cls.get('age'), '').lower()
        style = STYLES.get(opts.get('style', {}).get(cls.get('style'), '').lower())
        level = level_of(opts.get('level', {}).get(cls.get('level'), ''))
        college = 'colleg' in age or (adult_only and age in ADULT_AGES)
        if not (style and level and college and category.lower() == 'amateur'):
            continue
        label = clean(text_of(label))
        if re.search(r'(?i)critique|showcase|exhibition|switch role|role swap', label):  # not regular placements
            continue
        part = re.split(r'(?i)international standard|international latin|american smooth|american rhythm', label)[-1].strip()
        events.append((int(eid), level, style, part))
    if adult_only and len(events) < MIN_ADULT_EVENTS:  # a social or swap night, not a college comp
        events = []
    return title, events


def page_vars(page):
    """The JSON objects BCE's event page embeds: var x = JSON.parse('...');"""
    def unescape(raw):  # a JavaScript single-quoted string literal
        simple = {'n': '\n', 't': '\t', 'r': '\r', 'b': '\b', 'f': '\f', '0': '\0'}
        return re.sub(r'\\(u[0-9a-fA-F]{4}|.)', lambda m: chr(int(m.group(1)[1:], 16)) if len(m.group(1)) == 5
                      else simple.get(m.group(1), m.group(1)), raw, flags=re.S)
    return {m.group(1): json.loads(unescape(m.group(2)))
            for m in re.finditer(r"var (\w+) = JSON\.parse\('(.*?)'\);", page, flags=re.S)}


def dance_names(part, style, n):
    """The event's dances, from its name: 'Waltz', 'Cha Cha', or 'W/T/V/F/Q' (notes in parentheses ignored)."""
    part = re.sub(r'(?i)\(.*?\)|\bqualifier\b', '', part).strip()
    key = part.lower()
    if key in DANCES and n == 1:
        return [DANCES[key]]
    letters = [x.strip().upper() for x in part.split('/')]
    if len(letters) == n and all(LETTERS[style].get(x) for x in letters):
        return [LETTERS[style][x] for x in letters]
    words = [DANCES.get(x.strip().lower()) for x in re.split(r'[/,&]|\band\b', part)]
    if len(words) == n and all(words):
        return words
    return None


def person(d, role):
    first, last = clean(d.get(f'{role}fname')), clean(d.get(f'{role}lname'))
    name = f'{first} {last}'.strip()
    return '' if fold(name) in ANONYMOUS else name


def school_of(d, role):
    return clean(d.get(f'{role}orgname') or d.get(f'{role}affiliation') or '')


def build_event(cid, eid, level, style, part, page):
    v = page_vars(page)
    res, dancers, judges = v.get('results') or {}, v.get('dancers') or {}, v.get('judges') or {}
    order = [str(r) for r in res.get('roundorder') or []]  # first round first
    rounds = [res[r] for r in order if isinstance(res.get(r), dict)]
    if not rounds or not rounds[-1].get('final'):
        return None, None
    dance_ids = [str(x) for x in rounds[-1].get('dances') or []]
    by_name = dance_names(part, style, len(dance_ids)) or []
    dances = [DANCE_IDS.get(d) or (by_name[i] if i < len(by_name) else f'Dance {i + 1}')
              for i, d in enumerate(dance_ids)]
    name_of = {str(k): f'{clean(j.get("fname"))} {clean(j.get("lname"))}'.strip() for k, j in judges.items()}

    def entrants(r):
        return [k for k in r if k.isdigit() and isinstance(r[k], dict)]

    everyone = {}
    for r in rounds:
        for k in entrants(r):
            everyone.setdefault(k, None)
    recalls = {k: [] for k in everyone}
    marks_out = []  # per round: judges, final?, {couple: [per dance: [mark per judge]]}
    for ri, r in enumerate(rounds):
        final = bool(r.get('final'))
        ids = [str(x) for x in r.get('dances') or dance_ids]
        panel = [str(j) for j in (r.get('judges') or {}).get(ids[0], [])] if ids else []
        m = {}
        for k in entrants(r):
            row = []
            for d in ids:
                per = r[k].get(d) or {}
                row.append([per.get(j) for j in panel])
            m[k] = row
        marks_out.append({'j': [name_of.get(j, j) for j in panel], 'f': int(final), 'm': m})
        for k in everyone:
            if final or k not in r:
                recalls[k].append(None)
            else:
                recalls[k].append([int((r[k].get(d) or {}).get('totalmarks') or 0) for d in ids])

    # places: finalists from the final; everyone else by total marks in the round they went out
    place, final_places = {}, {}
    last = rounds[-1]
    for k in entrants(last):
        p = last[k].get('place')
        if p is not None:
            place[k] = p
            final_places[k] = [(last[k].get(d) or {}).get('place') for d in dance_ids]
    for ri in range(len(rounds) - 2, -1, -1):
        r, nxt = rounds[ri], set(entrants(rounds[ri + 1]))
        scores = {k: sum(int((r[k].get(d) or {}).get('totalmarks') or 0) for d in (r.get('dances') or dance_ids))
                  for k in entrants(r)}
        for k, s in scores.items():
            if k not in nxt and k not in place:
                place[k] = max(1 + sum(t > s for t in scores.values()), len(nxt) + 1)

    couples = []
    for k in everyone:
        if k not in place:
            continue
        d = dancers.get(k) or {}
        lead, follow = person(d, 'leader'), person(d, 'follower')
        num = str(d.get('number') or k)
        couples.append([int(num) if num.isdigit() else num, lead, follow,
                        school_of(d, 'leader') or school_of(d, 'follower'),
                        place[k], recalls[k], final_places.get(k)])
    couples.sort(key=lambda c: c[4])
    # a results-entry slip (judges' marks left blank, a lone couple placed 2nd) leaves no winner: skip it
    places = [c[4] for c in couples]
    if places and min(places) != 1 and places.count(min(places)) != 2 * min(places) - 1:
        raise ValueError(f'no winner in the saved placements {sorted(places)[:5]}')
    number = {k: str((dancers.get(k) or {}).get('number') or k) for k in everyone}
    first = rounds[0]
    ev = {'n': f'{level} {style} {part}'.strip(), 'lv': level, 'st': style, 'd': dances,
          'r': [clean(r.get('designation')) or ('Final' if r.get('final') else f'Round {i + 1}') for i, r in enumerate(rounds)],
          'j': [len(x['j']) for x in marks_out], 'N': len(entrants(first)), 'c': couples,
          'u': f'{BASE}/results.php?cid={cid}&eid={eid}'}
    jm = [judge_round(x['j'], x['f'], {number[k]: row for k, row in x['m'].items()}) for x in marks_out]
    return ev, jm


def import_comp(cid, info, hidden, fresh):
    title, wanted = comp_events(cid, fresh)
    name, date, where = info if info else (title, None, '')
    if not wanted:
        return None
    out, judge_out = [], {}
    for i, (eid, level, style, part) in enumerate(wanted, 1):
        print(f'  {time.strftime("%H:%M")} [{i}/{len(wanted)}] {level} {style} {part}', flush=True)
        try:
            page = fetch(f'{BASE}/results.php?cid={cid}&eid={eid}', f'{cid}/{eid}', fresh=fresh)
            ev, jm = build_event(cid, eid, level, style, part, page)
        except Blocked:
            raise
        except Exception as exc:  # one odd event shouldn't sink the comp
            print(f'  ! {eid} {part}: {exc}', file=sys.stderr)
            continue
        if ev and ev['c']:
            for c in ev['c']:
                for j in (1, 2):
                    if fold(c[j]) in hidden:
                        c[j] = ''
            if ev['n'] in judge_out:  # two events with one name (rare): keep both
                ev['n'] += f' ({eid})'
            out.append(ev)
            judge_out[ev['n']] = jm
    return {'key': f'bce{cid}', 'name': name or title, 'date': date and date.isoformat(), 'place': where,
            'site': f'{BASE}/results.php?cid={cid}', 'source': 'bce',
            'events': sorted(out, key=lambda e: e['n'])}, judge_out


def save_index(index):
    comps_list = sorted(index.values(), key=lambda c: c['date'] or '')
    with open(os.path.join(OUT, 'comps.json'), 'w') as f:
        json.dump(comps_list, f, indent=1)
    return comps_list


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('cids', nargs='*', type=int, help='BCE competition numbers (cid)')
    ap.add_argument('--backfill', type=int, metavar='YEAR', help='also import every older comp since YEAR')
    ap.add_argument('--cached', action='store_true', help='use cached pages only; never fetch')
    args = ap.parse_args()
    global use_cache_only
    use_cache_only = args.cached

    index_path = os.path.join(OUT, 'comps.json')
    index = {c['key']: c for c in json.load(open(index_path))} if os.path.exists(index_path) else {}
    listed = comp_list(args.backfill)
    hidden = opt_outs()
    today = dt.date.today()

    todo = []
    for cid, (name, date, where) in sorted(listed.items(), key=lambda x: x[1][1], reverse=True):
        old = index.get(f'bce{cid}')
        if args.cids:
            if cid in args.cids:
                todo.append((cid, True))
        elif date > today:
            continue
        elif args.cached or args.backfill and date.year >= args.backfill and not old:
            todo.append((cid, False))
        elif (today - date).days <= FRESH_DAYS and \
                not (old and dt.date.fromisoformat(old['fetched']) >= date + dt.timedelta(days=SETTLED_DAYS)):
            todo.append((cid, True))
    for cid in args.cids:
        if cid not in listed:
            todo.append((cid, True))
    if args.cached and not args.cids:  # comps imported earlier but no longer listed (backfilled)
        for key, c in index.items():
            if c.get('source') == 'bce' and int(key[3:]) not in listed:
                listed[int(key[3:])] = (c['name'], dt.date.fromisoformat(c['date']), c.get('place', ''))
                todo.append((int(key[3:]), False))

    blocked = None
    for cid, fresh in todo:
        info = listed.get(cid)
        print(f'bce{cid}: {info[0] if info else "?"}', flush=True)
        try:
            got = import_comp(cid, info, hidden, fresh)
        except Blocked as exc:
            blocked = f'BCE refused a request ({exc}). Stopped; pages read so far are cached, so rerun later to resume.'
            print(blocked, flush=True)
            break
        except FileNotFoundError:
            continue  # --cached and never read
        if not got:
            print(f'bce{cid}: no collegiate couple events', flush=True)
            continue
        data, judges = got
        with open(os.path.join(OUT, f'{data["key"]}.json'), 'w') as f:
            json.dump(data, f, separators=(',', ':'))
        save_judges(data['key'], judges)
        index[data['key']] = {'key': data['key'], 'name': data['name'], 'date': data['date'], 'site': data['site'],
                              'source': 'bce', 'place': data['place'], 'events': len(data['events']),
                              'fetched': (index.get(data['key'], {}).get('fetched') if args.cached else None) or today.isoformat()}
        save_index(index)  # after every comp, so a long backfill can be stopped and resumed
        print(f'bce{cid}: {data["name"]} ({data["date"]}), {len(data["events"])} events', flush=True)

    build_people(save_index(index))
    if blocked:
        sys.exit(2)


if __name__ == '__main__':
    main()
