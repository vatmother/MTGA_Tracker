# -*- coding: utf-8 -*-
"""自分の対戦から、先手後手・初手・マリガン・土地・カードごとの成績を集計する。"""
import collections
import json
from math import exp, lgamma

from metagame import wilson

LAND_TURN = 4   # 土地の伸びを見る自分のターン
MIN_CARD = 8    # カードの差を判定するのに必要な、引いた／引かないそれぞれの試合数


def fisher(a, b, c, d):
    """2x2表の両側フィッシャー検定。a勝b敗 と c勝d敗 の差が偶然で起きる確率。"""
    n, r, k = a + b + c + d, a + b, a + c
    if not r or r == n or not k or k == n:
        return 1.0
    ln = lambda x, y: lgamma(x + 1) - lgamma(y + 1) - lgamma(x - y + 1)
    p = lambda x: exp(ln(r, x) + ln(n - r, k - x) - ln(n, k))
    p0 = p(a)
    return min(1.0, sum(q for q in (p(x) for x in range(max(0, k - (n - r)), min(r, k) + 1)) if q <= p0 * (1 + 1e-7)))


def load_games(con, since=0, deck='', event=''):
    rows = con.execute('SELECT m.deck_name,m.event,m.deck_main,g.data FROM matches m JOIN games g ON g.match_id=m.match_id '
                       'WHERE m.started>=? AND (?="" OR m.deck_name=?) AND (?="" OR m.event=?) ORDER BY m.started',
                       (since, deck, deck, event, event)).fetchall()
    out = []
    for r in rows:
        for g in json.loads(r['data']):
            if g['win'] is not None:
                out.append(dict(g, deck=r['deck_name'] or '(不明)', main=json.loads(r['deck_main'])))
    return out


def rec(gs):
    w, n = sum(1 for g in gs if g['win']), len(gs)
    lo, hi = wilson(w, n)
    return {'w': w, 'n': n, 'lo': round(lo, 4), 'hi': round(hi, 4)}


def mean(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / float(len(xs)), 2) if xs else None


def analyse(games, cards):
    cards.load([i for g in games for k in ('main', 'opening', 'drawn', 'played') for i in g[k]])
    land = lambda i: cards.get(i)['land']
    for g in games:
        g['ol'] = sum(1 for i in g['opening'] if land(i)) if g['opening'] else None
        g['t4'] = g['lands'][LAND_TURN - 1] if len(g['lands']) >= LAND_TURN else None
        # 全体のターン数を、自分が迎えたターン数に直す
        g['mine'] = None if g['on_play'] is None else (g['turns'] + (1 if g['on_play'] else 0)) // 2
    play, draw = [g for g in games if g['on_play'] == 1], [g for g in games if g['on_play'] == 0]

    def side(gs):
        t4 = [g['t4'] for g in gs if g['t4'] is not None]
        return {'rec': rec(gs), 'opening_lands': mean(g['ol'] for g in gs),
                'mull': [sum(1 for g in gs if g['mull']), len(gs)],
                't4': mean(t4), 't4_short': [sum(1 for x in t4 if x < LAND_TURN), len(t4)],
                'win_turn': mean(g['mine'] for g in gs if g['win']),
                'loss_turn': mean(g['mine'] for g in gs if not g['win'])}

    def rows(groups):
        return [{'k': k, 'all': rec(gs), 'play': rec([g for g in gs if g['on_play'] == 1]),
                 'draw': rec([g for g in gs if g['on_play'] == 0])} for k, gs in groups if gs]
    kept = [g for g in games if g['ol'] is not None]
    by_land = rows([('%d枚' % n, [g for g in kept if g['ol'] == n]) for n in range(8)])
    by_mull = rows([('マリガンなし', [g for g in kept if not g['mull']]), ('1回', [g for g in kept if g['mull'] == 1]),
                    ('2回以上', [g for g in kept if g['mull'] >= 2])])
    t4 = [g for g in games if g['t4'] is not None]
    by_t4 = rows([('2枚以下', [g for g in t4 if g['t4'] <= 2]), ('3枚', [g for g in t4 if g['t4'] == 3]),
                  ('4枚', [g for g in t4 if g['t4'] == 4]), ('5枚以上', [g for g in t4 if g['t4'] >= 5])])
    decks = collections.OrderedDict()
    for g in games:
        decks.setdefault(g['deck'], []).append(g)
    by_deck = sorted(rows(decks.items()), key=lambda r: -r['all']['n'])

    # はっきりした差があるかを、決めておいた4つの比較だけで調べる
    checks = []

    def check(label, a_name, a, b_name, b):
        a, b = rec(a), rec(b)
        if a['n'] and b['n']:
            checks.append({'label': label, 'a': a_name, 'ra': a, 'b': b_name, 'rb': b,
                           'p': round(fisher(a['w'], a['n'] - a['w'], b['w'], b['n'] - b['w']), 4)})
    check('先手と後手', '先手', play, '後手', draw)
    check('初手の土地', '2〜4枚', [g for g in kept if 2 <= g['ol'] <= 4], 'それ以外', [g for g in kept if not 2 <= g['ol'] <= 4])
    check('マリガン', 'なし', [g for g in kept if not g['mull']], 'あり', [g for g in kept if g['mull']])
    check('自分の%dターン目の土地' % LAND_TURN, '%d枚以上' % LAND_TURN, [g for g in t4 if g['t4'] >= LAND_TURN],
          '%d枚以下' % (LAND_TURN - 1), [g for g in t4 if g['t4'] < LAND_TURN])

    # 同じカードの別イラストは名前でまとめる
    stat = {}
    for g in kept:
        name = lambda ids: {cards.get(i)['ja'] for i in ids if not land(i)}
        op, dr, pl = name(g['opening']), name(g['opening'] + g['drawn']), name(g['played'])
        for c in name(g['main']):
            s = stat.setdefault(c, {'drawn': [], 'not': [], 'open': [], 'played': []})
            s['drawn' if c in dr else 'not'].append(g)
            if c in op:
                s['open'].append(g)
            if c in pl:
                s['played'].append(g)
    out = []
    for c, s in stat.items():
        d, n = rec(s['drawn']), rec(s['not'])
        ok = d['n'] >= MIN_CARD and n['n'] >= MIN_CARD
        out.append({'name': c, 'drawn': d, 'not': n, 'open': rec(s['open']), 'played': rec(s['played']), 'enough': ok,
                    'diff': round(d['w'] / float(d['n']) - n['w'] / float(n['n']), 4) if d['n'] and n['n'] else None,
                    'p': round(fisher(d['w'], d['n'] - d['w'], n['w'], n['n'] - n['w']), 4) if ok else None})
    out.sort(key=lambda x: (not x['enough'], -(x['diff'] if x['diff'] is not None else -9), x['name']))
    return {'games': len(games), 'kept': len(kept), 'play': side(play), 'draw': side(draw), 'land_turn': LAND_TURN,
            'by_land': by_land, 'by_mull': by_mull, 'by_t4': by_t4, 'by_deck': by_deck, 'checks': checks, 'cards': out}
