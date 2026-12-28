# -*- coding: utf-8 -*-
"""大会のデッキリストから、手持ちのワイルドカードで作りやすいデッキを探す。

MTGAのログには所持カードの一覧がないため、デッキの中身から推定する。
  確実: 実際に対戦で使ったデッキのカード
  推定: 保存しているだけのデッキのカード（持っていないカードが混ざることがある）
必要なワイルドカードは「推定まで含めた最小」と「確実な分だけの最大」の幅で示す。
"""
import collections
import json
import os
import re
import zlib
from datetime import date, timedelta

import metagame
import mtgalog

RARITY = ('コモン', 'アンコモン', 'レア', '神話レア')
# カードを貸し出すイベントや、一時的なカードで遊ぶイベントは所持の証拠にしない
NOT_OWNED = re.compile(r'MWM|Draft|Sealed|Jump|Precon|Starter|Momir|Cube', re.I)
MIN_DECKS = 3  # これより少ない種類は、たまたまの構成として除く
_catalog, _pool = {}, {}


def catalog(cards):
    """{照合用の名前: {en, ja, r（0〜3）, ids}}。何度も収録されたカードは一番低いレアリティで数える。"""
    if not _catalog:
        out = {}
        for g, c in cards.all().items():
            k = metagame.norm(c['en'])
            if not k:
                continue
            r = min(3, max(0, c['rarity'] - 2))  # 1は土地枠で、コモンと同じ扱い
            e = out.setdefault(k, {'en': c['en'], 'ja': c['ja'], 'r': r, 'ids': []})
            e['r'] = min(e['r'], r)
            e['ids'].append(g)
        _catalog.update(out)
    return _catalog


def owned(con, cards):
    """(確実な枚数, 推定を含む枚数, 手動で指定した枚数)"""
    sure, maybe = collections.Counter(), collections.Counter()

    def add(ids, *to):
        n = collections.Counter()
        for g, q in ids.items():
            c = cards.cache.get(int(g))
            if c:
                n[metagame.norm(c['en'])] += q
        for t in to:
            for k, q in n.items():
                t[k] = max(t[k], min(4, q))
    for r in con.execute('SELECT DISTINCT event,deck_main,deck_side FROM matches'):
        if not NOT_OWNED.search(r['event'] or ''):
            add(collections.Counter(json.loads(r['deck_main']) + json.loads(r['deck_side'])), sure, maybe)
    for played, ids in (mtgalog.get_setting(con, 'assets', {}).get('decks') or ['', []])[1]:
        add(ids, *((sure, maybe) if played else (maybe,)))
    manual = {k: int(v) for k, v in mtgalog.get_setting(con, 'owned', {}).items() if v.isdigit()}
    sure.update({k: v - sure[k] for k, v in manual.items()})
    maybe.update({k: v - maybe[k] for k, v in manual.items()})
    return sure, maybe, manual


def _decks(con, fmt, days, rules):
    since = (date.today() - timedelta(days=days)).isoformat()
    rows = con.execute('SELECT sha,date,name,uri,data FROM tournaments WHERE format=? AND date>=? ORDER BY date DESC',
                       (fmt, since)).fetchall()
    key = (fmt, days, since, os.path.getmtime(metagame.RULES_PATH), hash(tuple(r['sha'] for r in rows)))
    if key not in _pool:
        out = []
        for t in rows:
            for m, s in json.loads(zlib.decompress(t['data']).decode('utf-8'))['decks']:
                if sum(q for _, q in m) >= 60:
                    zones = [collections.Counter(), collections.Counter()]
                    for z, src in zip(zones, (m, s)):
                        for n, q in src:
                            z[metagame.norm(n)] += q
                    out.append((rules.classify(m, s), t['date'], t['name'], t['uri'], zones[0], zones[1]))
        _pool.clear()
        _pool[key] = out
    return _pool[key]


def suggest(con, cards, fmt, days, side=False, limit=40):
    assets = mtgalog.get_setting(con, 'assets', {})
    wc_at, wc = assets.get('wc') or ['', None]
    out = {'wc': wc, 'wc_at': wc_at, 'decks': [], 'known': 0, 'tournaments': bool(metagame.rules(fmt)), 'catalog': True}
    cat = catalog(cards)
    sure, maybe, manual = owned(con, cards)
    out['known'] = sum(1 for v in sure.values() if v)
    if not cat or not out['tournaments']:
        out['catalog'] = bool(cat)
        return out
    wc = wc or [0, 0, 0, 0]
    locked = set((assets.get('nocraft') or ['', []])[1])
    free = metagame.BASICS
    count, best = collections.Counter(), {}
    for d in _decks(con, fmt, days, metagame.rules(fmt)):
        arch, need = d[0], d[4] + d[5] if side else d[4]
        count[arch] += 1
        lo, hi, ok = [0] * 4, [0] * 4, True
        for n, q in need.items():
            if n in free:
                continue
            c = cat.get(n)
            if not c:
                ok = False  # MTGAにないカード
                break
            a, b = max(0, q - maybe[n]), max(0, q - sure[n])
            if a and all(i in locked for i in c['ids']):
                ok = False  # ワイルドカードでは作れないカード
                break
            lo[c['r']] += a
            hi[c['r']] += b
        if not ok:
            continue
        short = [max(0, a - w) for a, w in zip(lo, wc)]
        status = 0 if not any(hi) else 1 if all(b <= w for b, w in zip(hi, wc)) else 2 if not any(short) else 3
        # 貴重な神話レアとレアが少ないものを優先する
        cost = (status, short[3] + short[2], sum(short), hi[3] + hi[2], sum(hi), sum(lo))
        if arch not in best or cost < best[arch][0]:
            best[arch] = (cost, d, need, lo, hi, short)
    meta = {a['name']: a for a in metagame.analyse(con, fmt, days)['arch']}
    for arch, (cost, d, need, lo, hi, short) in sorted(best.items(), key=lambda x: (x[1][0], x[0])):
        if arch.startswith('その他') or count[arch] < MIN_DECKS:
            continue
        m = meta.get(arch) or {}
        name = lambda n: cat[n]['en'] if n in cat else n.title()
        lines = lambda z: ['%d %s' % (q, name(n)) for n, q in z.items()]
        out['decks'].append({
            'arch': arch, 'status': cost[0], 'lo': lo, 'hi': hi, 'short': short, 'count': count[arch],
            'date': d[1], 'event': d[2], 'uri': d[3], 'w': m.get('w', 0), 'n': m.get('n', 0),
            'ci': [m.get('lo', 0), m.get('hi', 1)], 'share': m.get('share', 0),
            'text': '\n'.join(['Deck'] + lines(d[4]) + (['', 'Sideboard'] + lines(d[5]) if d[5] else [])),
            'cards': sorted(({'key': n, 'en': cat[n]['en'], 'ja': cat[n]['ja'], 'r': cat[n]['r'], 'need': q,
                              'sure': sure[n], 'maybe': maybe[n], 'manual': n in manual}
                             for n, q in need.items() if n not in free),
                            key=lambda c: (c['sure'] >= c['need'], -c['r'], c['ja']))})
        if len(out['decks']) >= limit:
            break
    return out
