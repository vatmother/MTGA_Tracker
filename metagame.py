# -*- coding: utf-8 -*-
"""公開大会データからデッキ相性を集計する。

対戦データ : https://github.com/Jiliac/MTGODecklistCache （melee.gg / MTGO の大会）
分類ルール : https://github.com/Jiliac/MTGOFormatData
送信するのはファイルの取得要求だけで、自分の戦績は一切送らない。
"""
import collections
import concurrent.futures as cf
import io
import json
import math
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from datetime import date, datetime, timedelta

import mtgalog

REPO = 'Jiliac/MTGODecklistCache'
SOURCES = ('melee.gg', 'mtgo.com_limited_data')
FORMATS = ('Standard', 'Pioneer')
RULES_URL = 'https://codeload.github.com/Jiliac/MTGOFormatData/zip/refs/heads/main'
RULES_PATH = os.path.join(mtgalog.DATA_DIR, 'archetype_rules.zip')

COLOR_NAMES = {
    '': '無色', 'W': '白単', 'U': '青単', 'B': '黒単', 'R': '赤単', 'G': '緑単',
    'WU': 'アゾリウス', 'UB': 'ディミーア', 'BR': 'ラクドス', 'RG': 'グルール', 'WG': 'セレズニア',
    'WB': 'オルゾフ', 'UR': 'イゼット', 'BG': 'ゴルガリ', 'WR': 'ボロス', 'UG': 'シミック',
    'WUB': 'エスパー', 'UBR': 'グリクシス', 'BRG': 'ジャンド', 'WRG': 'ナヤ', 'WUG': 'バント',
    'WBG': 'アブザン', 'WUR': 'ジェスカイ', 'UBG': 'スゥルタイ', 'WBR': 'マルドゥ', 'URG': 'ティムール',
    'WUBRG': '5色'}
WORDS = {'Midrange': 'ミッドレンジ', 'Control': 'コントロール', 'Aggro': 'アグロ', 'Tempo': 'テンポ',
         'Ramp': 'ランプ', 'Reanimator': 'リアニメイト', 'Tokens': 'トークン', 'Burn': 'バーン',
         'Artifacts': 'アーティファクト', 'Enchantments': 'エンチャント', 'Combo': 'コンボ',
         'Elementals': 'エレメンタル', 'Dragons': 'ドラゴン', 'Humans': '人間', 'Bounce': 'バウンス',
         'Landfall': '上陸', 'Sacrifice': 'サクリファイス', 'Lifegain': 'ライフゲイン', 'Dwarves': 'ドワーフ',
         'Lizards': 'トカゲ', 'Ninjas': '忍者', 'Prowess': '果敢', 'Devotion': '信心',
         'Azorius': 'アゾリウス', 'Dimir': 'ディミーア', 'Rakdos': 'ラクドス', 'Gruul': 'グルール',
         'Selesnya': 'セレズニア', 'Orzhov': 'オルゾフ', 'Izzet': 'イゼット', 'Golgari': 'ゴルガリ',
         'Boros': 'ボロス', 'Simic': 'シミック', 'Esper': 'エスパー', 'Jeskai': 'ジェスカイ', 'Mardu': 'マルドゥ'}


def _http(url):
    req = urllib.request.Request(url, headers={'User-Agent': 'mtga-local-tracker'})
    with urllib.request.urlopen(req, timeout=40) as r:
        return r.read()


def norm(name):
    """分割カードは表面だけ、アルケミー調整版の A- は外して比べる。"""
    n = re.split(r'\s*/+\s*', name or '')[0].strip().lower()
    return n[2:] if n.startswith('a-') else n


# ---------------------------------------------------------------- 取得
def _months(days):
    d, out = date.today() - timedelta(days=days), []
    while (d.year, d.month) <= (date.today().year, date.today().month):
        out.append((d.year, d.month))
        d = (d.replace(day=1) + timedelta(days=32)).replace(day=1)
    return out


def _index(con, src, y, mo):
    """月ごとのファイル一覧。GitHub APIの回数を抑えるため、過去の月は1週間使い回す。"""
    key = 'idx:%s:%d-%02d' % (src, y, mo)
    old = mtgalog.get_setting(con, key)
    now = datetime.now().timestamp()
    current = (y, mo) == (date.today().year, date.today().month)
    if old and now - old['at'] < (3600 if current else 7 * 86400):
        return old['files']
    spec = urllib.parse.quote('master:Tournaments/%s/%d/%02d' % (src, y, mo), safe='')
    try:
        t = json.loads(_http('https://api.github.com/repos/%s/git/trees/%s?recursive=1' % (REPO, spec)).decode('utf-8'))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return []
        if e.code in (403, 429):
            if old:
                return old['files']
            raise RuntimeError('GitHubの利用回数の上限に達しました。1時間ほど待って、もう一度更新してください。')
        raise
    files = [[x['path'], x['sha']] for x in t['tree']
             if x['type'] == 'blob' and x['path'].endswith('.json')]
    mtgalog.set_setting(con, key, {'at': now, 'files': files})
    con.commit()
    return files


def _compact(raw):
    """プレイヤー名は番号に置き換え、保存しない。"""
    j = json.loads(raw.decode('utf-8-sig'))
    idx, decks = {}, []
    for d in j.get('Decks') or []:
        if d.get('Player') in idx:
            continue
        idx[d.get('Player')] = len(decks)
        decks.append([[[c['CardName'], c['Count']] for c in d.get(k) or []]
                      for k in ('Mainboard', 'Sideboard')])
    ms = []
    for r in j.get('Rounds') or []:
        for m in r.get('Matches') or []:
            a, b = idx.get(m.get('Player1')), idx.get(m.get('Player2'))
            s = re.match(r'(\d+)-(\d+)', m.get('Result') or '')
            if a is not None and b is not None and a != b and s:
                x, y = int(s.group(1)), int(s.group(2))
                ms.append([a, b, (x > y) - (x < y)])
    t = j['Tournament']
    return t, zlib.compress(json.dumps({'decks': decks, 'matches': ms}).encode('utf-8'))


def update(con, days, progress):
    progress('デッキ分類ルールを取得中')
    b = _http(RULES_URL)
    zipfile.ZipFile(io.BytesIO(b)).testzip()
    with open(RULES_PATH + '.tmp', 'wb') as f:
        f.write(b)
    os.replace(RULES_PATH + '.tmp', RULES_PATH)

    have = {r['path']: r['sha'] for r in con.execute('SELECT path,sha FROM tournaments')}
    todo = []
    for src in SOURCES:
        for y, mo in _months(days):
            progress('大会一覧を確認中 %s %d-%02d' % (src, y, mo))
            for p, sha in _index(con, src, y, mo):
                fmt = [f for f in FORMATS if f.lower() in p.lower()]
                path = 'Tournaments/%s/%d/%02d/%s' % (src, y, mo, p)
                if len(fmt) == 1 and 'league' not in p.lower().split('/')[-1][:16] and have.get(path) != sha:
                    todo.append((path, sha, fmt[0], src))

    def job(x):
        try:
            return x, _compact(_http('https://raw.githubusercontent.com/%s/master/%s'
                                     % (REPO, urllib.parse.quote(x[0])))), None
        except Exception as e:  # 1件の失敗で全体を止めず、件数を報告する
            return x, None, e
    failed = 0
    with cf.ThreadPoolExecutor(6) as ex:
        for i, (x, res, err) in enumerate(ex.map(job, todo)):
            progress('大会データを取得中 %d/%d' % (i + 1, len(todo)))
            if err:
                failed += 1
                continue
            t, blob = res
            con.execute('INSERT OR REPLACE INTO tournaments VALUES(?,?,?,?,?,?,?,?)', (
                x[0], x[1], x[2], x[3], (t.get('Date') or '')[:10], t.get('Name'), t.get('Uri'), blob))
    mtgalog.set_setting(con, 'meta_updated', datetime.now().strftime('%Y-%m-%d %H:%M'))
    mtgalog.set_setting(con, 'meta_export', True)  # ほかのPCへ渡す（share.sync_meta）
    con.commit()
    return len(todo) - failed, failed


# ---------------------------------------------------------------- 分類
class Rules(object):
    def __init__(self, fmt):
        z = zipfile.ZipFile(RULES_PATH)

        def load(n):  # 元データに末尾カンマが混ざっている
            return json.loads(re.sub(r',(\s*[}\]])', r'\1', z.read(n).decode('utf-8-sig')))
        self.arch, self.fall, self.land, self.spell = [], [], {}, {}
        for n in z.namelist():
            if not n.endswith('.json'):
                continue
            if n.endswith('Formats/card_colors.json') or n.endswith('/%s/color_overrides.json' % fmt):
                o = load(n)
                for k, d in (('Lands', self.land), ('NonLands', self.spell)):
                    for c in o.get(k) or []:
                        d[norm(c['Name'])] = c.get('Color') or ''
            elif '/%s/Archetypes/' % fmt in n:
                self.arch.append(self._prep(load(n)))
            elif '/%s/Fallbacks/' % fmt in n:
                o = load(n)
                o['set'] = {norm(c) for c in o['CommonCards']}
                self.fall.append(o)

    def _prep(self, a):
        a['conds'] = [(c['Type'].lower(), [norm(x) for x in c['Cards']]) for c in a.get('Conditions') or []]
        a['vars'] = [self._prep(v) for v in a.get('Variants') or []]
        return a

    @staticmethod
    def _match(conds, main, side):
        for t, cards in conds:
            zone = main if t.endswith('inmainboard') or t == 'doesnotcontainmainboard' else \
                side if t in ('insideboard', 'oneormoreinsideboard', 'twoormoreinsideboard',
                              'doesnotcontainsideboard') else main | side
            hit = sum(1 for c in cards if c in zone)
            if t.startswith('doesnotcontain'):
                ok = hit == 0
            elif t.startswith('oneormore'):
                ok = hit >= 1
            elif t.startswith('twoormore'):
                ok = hit >= 2
            else:
                ok = hit == len(cards)
            if not ok:
                return False
        return bool(conds)

    def colors(self, main, strict=True):
        land, spell = set(), set()
        for c in main:
            if c in self.land:
                land |= set(self.land[c])
            else:
                spell |= set(self.spell.get(c, ''))
        use = (land & spell) if strict and land else spell or land
        return ''.join(c for c in 'WUBRG' if c in use)

    def classify(self, main, side=(), partial=False):
        """main/side は [(カード名, 枚数)]。partial=True は相手が見せたカードだけの推定。"""
        cnt = collections.Counter()
        for n, q in main:
            cnt[norm(n)] += q
        ms, ss = set(cnt), {norm(n) for n, _ in side}
        col = self.colors(ms, strict=not partial)
        best = None
        for a in self.arch:
            if self._match(a['conds'], ms, ss):
                hit = ([v for v in a['vars'] if self._match(v['conds'], ms, ss)] or [a])[0]
                size = len(a['conds']) + (len(hit['conds']) if hit is not a else 0)
                if best is None or size < best[0]:  # 本家の PreferSimpler と同じ
                    best = (size, hit)
        if best:
            return self._name(best[1], col)
        total = sum(cnt.values()) or 1
        if not partial or len(ms) >= 6:
            sc = sorted(((sum(q for c, q in cnt.items() if c in f['set']) / float(total), f['Name'], f)
                         for f in self.fall), key=lambda x: (-x[0], x[1]))
            if sc and sc[0][0] > (0.25 if partial else 0.1):
                return self._name(sc[0][2], col)
        if partial:
            return '判別不可（%s）' % color_name(col) if ms else '判別不可'
        return 'その他（%s）' % color_name(col)

    @staticmethod
    def _name(a, col):
        n = ' '.join(WORDS.get(w, w) for w in a['Name'].split())
        return '%s %s' % (color_name(col), n) if a.get('IncludeColorInName') else n


def color_name(col):
    return COLOR_NAMES.get(col) or ('4色' if len(col) == 4 else col)


_rules = {}


def rules(fmt):
    if not os.path.exists(RULES_PATH) or fmt not in FORMATS:
        return None
    k = (fmt, os.path.getmtime(RULES_PATH))
    if k not in _rules:
        _rules[k] = Rules(fmt)
    return _rules[k]


# ---------------------------------------------------------------- 相手デッキの推定
BASICS = {'plains', 'island', 'swamp', 'mountain', 'forest'}


class Guesser(object):
    """大会デッキでのカード採用率をもとに、一部のカードからデッキを推定する（ナイーブベイズ）。"""

    def __init__(self, rule_set, decks, min_decks=4):
        self.rules, self.n, self.freq = rule_set, collections.Counter(), collections.defaultdict(collections.Counter)
        for name, main in decks:
            self.n[name] += 1
            self.freq[name].update({norm(c) for c, _ in main} - BASICS)
        for name in [k for k, v in self.n.items() if v < min_decks or k.startswith('その他')]:
            del self.n[name]
            self.freq.pop(name, None)

    def guess(self, cards):
        plain = self.rules.classify([(c, 1) for c in cards], partial=True)
        seen = {norm(c) for c in cards} - BASICS
        if len(seen) < 3 or not self.n:
            return plain
        total = float(sum(self.n.values()))
        sc = {}
        for a, n in self.n.items():
            f = self.freq[a]
            sc[a] = math.log(n / total) + sum(math.log((f[c] + 0.2) / (n + 1.0)) for c in seen)
        top = max(sc, key=sc.get)
        post = 1 / sum(math.exp(min(50, v - sc[top])) for v in sc.values())
        # 大会で見ないカードが多い相手（独自デッキなど）を無理に当てはめない
        known = sum(1 for c in seen if self.freq[top][c] >= max(1, 0.05 * self.n[top])) / float(len(seen))
        return top if post >= 0.6 and known >= 0.6 else plain


# 大会デッキ1,337個での試算では、この基準で名前を当てはめたときの正解率は約95%
SHARED, OVERLAP = 4, 0.6


def by_example(seen, examples):
    """手動で名前を付けた試合 [(名前, 見せたカード)] によく似ていれば、その名前を返す。"""
    best = {}
    for name, cards in examples:
        n = len(seen & cards)
        if n >= SHARED and n >= OVERLAP * min(len(seen), len(cards)):
            best[name] = max(best.get(name, (0, 0)), (n / float(min(len(seen), len(cards))), n))
    top = sorted(best.values(), reverse=True)
    if not top or (len(top) > 1 and top[0] == top[1]):  # 別の名前と同点なら決めない
        return ''
    return max(best, key=best.get)


_guess = {}
_guess_lock = threading.Lock()


def guesser(con, fmt):
    with _guess_lock:  # 起動時の準備と画面の表示が重なっても、計算は1回にする
        return _guesser(con, fmt)


def _guesser(con, fmt):
    r = rules(fmt)
    if not r:
        return None
    since = (date.today() - timedelta(days=90)).isoformat()
    n = con.execute('SELECT COUNT(*),MAX(rowid) FROM tournaments WHERE format=? AND date>=?', (fmt, since)).fetchone()
    key = (fmt, since, tuple(n), os.path.getmtime(RULES_PATH))
    if key not in _guess:
        decks = []
        for t in con.execute('SELECT data FROM tournaments WHERE format=? AND date>=?', (fmt, since)):
            for m, s in json.loads(zlib.decompress(t['data']).decode('utf-8'))['decks']:
                decks.append((r.classify(m, s), m))
        for k in [k for k in _guess if k[0] == fmt]:
            del _guess[k]
        _guess[key] = Guesser(r, decks)
    return _guess[key]


# ---------------------------------------------------------------- 集計
def wilson(w, n, z=1.96):
    if not n:
        return 0.0, 1.0
    p = w / float(n)
    c = p + z * z / (2 * n)
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4.0 * n * n))
    return (c - h) / (1 + z * z / n), (c + h) / (1 + z * z / n)


_cache = {}


def analyse(con, fmt, days):
    r = rules(fmt)
    since = (date.today() - timedelta(days=days)).isoformat()
    rows = con.execute('SELECT path,sha,date,name,source,data FROM tournaments WHERE format=? AND date>=? '
                       'ORDER BY date DESC', (fmt, since)).fetchall()
    out = {'format': fmt, 'days': days, 'updated': mtgalog.get_setting(con, 'meta_updated'),
           'tournaments': len(rows), 'decks': 0, 'matches': 0, 'arch': [], 'cells': {}, 'sources': {}}
    if not r or not rows:
        return out
    key = (fmt, days, since, os.path.getmtime(RULES_PATH), hash(tuple(x['sha'] for x in rows)))
    if key in _cache:
        return dict(_cache[key], updated=out['updated'])
    decks, win, tot = collections.Counter(), collections.Counter(), collections.Counter()
    srcs = collections.Counter()
    for t in rows:
        d = json.loads(zlib.decompress(t['data']).decode('utf-8'))
        names = [r.classify(m, s) for m, s in d['decks']]
        decks.update(names)
        for a, b, res in d['matches']:
            if res == 0:
                continue  # 引き分け（合意の引き分けを含む）は勝率に入れない
            srcs[t['source']] += 1
            x, y = (names[a], names[b]) if res > 0 else (names[b], names[a])
            win[(x, y)] += 1
            tot[(x, y)] += 1
            if x != y:
                tot[(y, x)] += 1
    nd = sum(decks.values())
    for n, c in decks.most_common():
        w = sum(v for (x, y), v in win.items() if x == n and y != n)
        g = sum(v for (x, y), v in tot.items() if x == n and y != n)
        lo, hi = wilson(w, g)
        out['arch'].append({'name': n, 'decks': c, 'share': c / float(nd), 'w': w, 'n': g, 'lo': lo, 'hi': hi})
    cells = collections.defaultdict(dict)
    for (x, y), n in tot.items():
        if x != y:
            lo, hi = wilson(win[(x, y)], n)
            cells[x][y] = [win[(x, y)], n, round(lo, 4), round(hi, 4)]
    out.update(decks=nd, matches=sum(win.values()), cells=cells, sources=dict(srcs))
    _cache.clear()
    _cache[key] = out
    return out


# ---------------------------------------------------------------- 似ているデッキの成績
LEVELS = (0.7, 0.6, 0.5, 0.4)   # これより低いと別のデッキが混ざる
ENOUGH = 100                    # 自動のとき、この試合数に届くまで基準をゆるめる
_bags = {}


def bag(cards, names):
    """土地を除いたカードの枚数表。土地は色が同じだけで一致してしまうため使わない。"""
    lands = names.get('__lands__') or set()
    b = collections.Counter()
    for n, q in cards:
        n = norm(n)
        if n not in lands and n not in BASICS:
            b[n] += q
    return b


def name_table(raw):
    """{英語名: (日本語名, 土地か)} を照合用の名前に直す。"""
    t = {norm(k): v[0] for k, v in raw.items()}
    t['__lands__'] = {norm(k) for k, v in raw.items() if v[1]}
    return t


def similarity(a, b):
    big = max(sum(a.values()), sum(b.values()))
    return sum((a & b).values()) / float(big) if big else 0.0


def similar(con, fmt, days, main, names, level=None):
    r = rules(fmt)
    since = (date.today() - timedelta(days=days)).isoformat()
    rows = con.execute('SELECT sha,date,name,uri,data FROM tournaments WHERE format=? AND date>=? ORDER BY date DESC',
                       (fmt, since)).fetchall()
    out = {'decks': 0, 'matches': 0, 'level': None, 'auto': level is None, 'all': None, 'cells': {}, 'examples': []}
    if not r or not rows or not main:
        return out
    key = (fmt, days, since, os.path.getmtime(RULES_PATH), hash(tuple(x['sha'] for x in rows)))
    if key not in _bags:
        ts = []
        for t in rows:
            d = json.loads(zlib.decompress(t['data']).decode('utf-8'))
            ts.append((t['date'], t['name'], t['uri'], [r.classify(m, s) for m, s in d['decks']],
                       [bag(m, names) for m, s in d['decks']], d['matches']))
        _bags.clear()
        _bags[key] = ts
    ts, me = _bags[key], bag(main, names)
    sims = [[similarity(me, b) for b in t[4]] for t in ts]

    def collect(lv):
        w, n = collections.Counter(), collections.Counter()
        for t, s in zip(ts, sims):
            for a, b, res in t[5]:
                # 似ているデッキ同士の対戦は同型とみなして除く
                if res == 0 or (s[a] >= lv) == (s[b] >= lv):
                    continue
                mine_a = s[a] >= lv
                opp = t[3][b if mine_a else a]
                n[opp] += 1
                w[opp] += (res > 0) == mine_a
        return w, n
    for lv in ([level] if level else LEVELS):
        w, n = collect(lv)
        if level or sum(n.values()) >= ENOUGH:
            break

    def cell(a, b):
        lo, hi = wilson(a, b)
        return [a, b, round(lo, 4), round(hi, 4)]
    tw, tn = sum(w.values()), sum(n.values())
    out.update(level=lv, decks=sum(1 for s in sims for x in s if x >= lv), matches=tn,
               cells={k: cell(w[k], n[k]) for k in n}, all=cell(tw, tn) if tn else None)
    best = sorted(((x, i, j) for i, s in enumerate(sims) for j, x in enumerate(s)), key=lambda x: (-x[0], x[1], x[2]))
    show = lambda c: ['%s %d' % (names.get(k, k), v) for k, v in sorted(c.items(), key=lambda x: (-x[1], x[0]))]
    used = []
    for x, i, j in best:
        if len(used) >= 5 or x < LEVELS[-1]:
            break
        b = ts[i][4][j]
        if b in used:  # 同じ構成の再掲を避ける
            continue
        used.append(b)
        out['examples'].append({'sim': x, 'date': ts[i][0], 'event': ts[i][1], 'uri': ts[i][2], 'arch': ts[i][3][j],
                                'add': show(b - me), 'cut': show(me - b)})
    return out
