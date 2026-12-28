# -*- coding: utf-8 -*-
"""MTGAのログの退避・解析。ゲーム側のファイルは読むだけで、変更しない。"""
import csv
import glob
import gzip
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import zlib
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
PC = re.sub(r'[^\w\-]', '_', os.environ.get('MTGA_TRACKER_PC') or os.environ.get('COMPUTERNAME') or 'PC')
# データベースを複数のPCで同時に書くと壊れるので、PCごとにフォルダーを分ける
DATA_DIR = os.environ.get('MTGA_TRACKER_DATA') or os.path.join(HERE, 'Data', PC)
LOG_ROOT = os.environ.get('MTGA_TRACKER_LOG') or os.path.join(HERE, 'Log')
ARCHIVE_DIR = os.path.join(LOG_ROOT, PC)
OLD_DIR = None if os.environ.get('MTGA_TRACKER_DATA') else os.path.join(os.path.expanduser('~'), 'MTGA_Tracker_Data')
REMOTE = 'remote'   # 他のPCのログの名前は remote/PC名/ファイル名
DB_PATH = os.path.join(DATA_DIR, 'tracker.sqlite')
CSV_PATH = os.path.join(DATA_DIR, '戦績.csv')
PARSER_VERSION = 4

INSTALL_DIRS = [p for p in (
    os.environ.get('MTGA_DIR'),
    r'C:\Program Files\Wizards of the Coast\MTGA',
    r'C:\Program Files (x86)\Wizards of the Coast\MTGA',
    r'C:\Program Files (x86)\Steam\steamapps\common\MTGA',
    r'C:\Program Files\Epic Games\MagicTheGathering',
) if p]

LOCK = threading.RLock()


def install_dir():
    for p in INSTALL_DIRS:
        if os.path.isdir(os.path.join(p, 'MTGA_Data')):
            return p
    return None


def replace(tmp, dst):
    """Dropboxなどが同期のためにファイルを開いている間は、少し待って置き換える。"""
    for i in range(12):
        try:
            return os.replace(tmp, dst)
        except PermissionError:
            if i == 11:
                raise
            time.sleep(0.25)


def archive_path(name):
    """登録名から、実際のログの場所を返す。圧縮版と未圧縮版の両方があれば新しい方。"""
    p = name.split('/')
    d = ARCHIVE_DIR if len(p) == 1 else os.path.join(LOG_ROOT, p[1])
    if len(p) > 1 and not os.path.isdir(d):
        d = LOG_ROOT  # 手作業で Log の直下に置かれたもの
    found = [q for q in (os.path.join(d, p[-1] + '.gz'), os.path.join(d, p[-1])) if os.path.isfile(q)]
    return max(found, key=lambda q: (int(os.path.getmtime(q)), q.endswith('.gz'))) if found else None


def connect():
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.executescript('''
    CREATE TABLE IF NOT EXISTS files(name TEXT PRIMARY KEY, size INT, mtime REAL, parsed INT DEFAULT 0);
    CREATE TABLE IF NOT EXISTS matches(
      match_id TEXT PRIMARY KEY, started INT, ended INT, event TEXT, format TEXT, best_of INT,
      deck_id TEXT, deck_name TEXT, deck_main TEXT, deck_side TEXT, opponent TEXT, result TEXT,
      games_won INT, games_lost INT, reason TEXT, on_play INT, turns INT, mulligans INT,
      opp_cards TEXT, rank TEXT, source TEXT);
    CREATE TABLE IF NOT EXISTS games(match_id TEXT PRIMARY KEY, data TEXT);
    CREATE TABLE IF NOT EXISTS health(name TEXT PRIMARY KEY, info TEXT);
    CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS tournaments(
      path TEXT PRIMARY KEY, sha TEXT, format TEXT, source TEXT, date TEXT, name TEXT, uri TEXT, data BLOB);
    ''')
    return con


def get_setting(con, key, default=None):
    r = con.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return json.loads(r[0]) if r else default


def set_setting(con, key, value):
    v = json.dumps(value, ensure_ascii=False)
    r = con.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    if not r or r[0] != v:  # 同じ値で書き直すと、そのたびに同期が走ってしまう
        con.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', (key, v))


# ---------------------------------------------------------------- 退避
def archive_logs(con):
    """UTC_Logをgzipで退避する。退避済みより小さくなったファイルでは上書きしない。"""
    root = install_dir()
    if not root:
        return 0
    copied = 0
    for src in glob.glob(os.path.join(root, 'MTGA_Data', 'Logs', 'Logs', 'UTC_Log*.log')):
        name = os.path.basename(src)
        st = os.stat(src)
        row = con.execute('SELECT size,mtime FROM files WHERE name=?', (name,)).fetchone()
        dst = os.path.join(ARCHIVE_DIR, name + '.gz')
        if row and os.path.exists(dst) and (row['size'] == st.st_size or st.st_size < row['size']):
            continue
        tmp = dst + '.tmp'
        with open(src, 'rb') as i, gzip.open(tmp, 'wb', compresslevel=5) as o:
            shutil.copyfileobj(i, o, 1 << 20)
            size = i.tell()
        os.utime(tmp, (st.st_mtime, st.st_mtime))
        try:
            replace(tmp, dst)
        except PermissionError:
            continue  # 同期中で置き換えられないときは次回に回す
        con.execute('INSERT OR REPLACE INTO files VALUES(?,?,?,0)', (name, size, st.st_mtime))
        con.commit()
        copied += 1
    return copied


# ---------------------------------------------------------------- 解析
def _json_at(line):
    i = line.find('{')
    if i < 0:
        return None
    try:
        return json.loads(line[i:])
    except ValueError:
        return None


def _attrs(summary):
    return {a.get('name'): a.get('value') for a in summary.get('Attributes') or []}


def _expand(cards):
    out = []
    for c in cards or []:
        out += [c.get('cardId')] * int(c.get('quantity') or 0)
    return out


class GameTracker(object):
    """1ゲーム中の自分の手札・盤面を追い、初手、引いたカード、土地の伸びを記録する。"""

    def __init__(self, number, seat):
        self.number, self.seat = number, seat
        self.zones, self.objs = {}, {}
        self.turn, self.on_play, self.mull = 0, None, 0
        self.opening, self.drawn, self.played, self.lands = None, {}, set(), []
        self.opening_ids = set()
        self.over = False

    def _ids(self, kind, owner=None):
        return [i for z in self.zones.values() if z.get('type') == kind and (owner is None or z.get('ownerSeatId') == owner)
                for i in z.get('objectInstanceIds') or []]

    def _my_lands(self):
        return sum(1 for i in self._ids('ZoneType_Battlefield') if self.objs.get(i, {}).get('controllerSeatId') == self.seat
                   and 'CardType_Land' in (self.objs[i].get('cardTypes') or []))

    def feed(self, gs):
        if (gs.get('gameInfo') or {}).get('stage') == 'GameStage_GameOver':
            self.over = True  # 終了時は非公開カードの公開などで手札の中身が変わる
        if self.over:
            return
        ti = gs.get('turnInfo') or {}
        t = ti.get('turnNumber') or 0
        if t > self.turn:
            # 次のターンに入った時点の盤面が、直前のターン終了時の土地枚数
            if self.turn and self.on_play is not None and (self.turn % 2 == 1) == bool(self.on_play):
                self.lands.append(self._my_lands())
            if self.turn == 0 and ti.get('activePlayer'):
                first = ti['activePlayer'] if t % 2 == 1 else 3 - ti['activePlayer']
                self.on_play = int(first == self.seat)
        if gs.get('type') == 'GameStateType_Full':
            self.zones, self.objs = {}, {}
        for z in gs.get('zones') or []:
            self.zones[z['zoneId']] = z
        for o in gs.get('gameObjects') or []:
            self.objs[o['instanceId']] = o
        for p in gs.get('players') or []:
            if p.get('systemSeatNumber') == self.seat and p.get('mulliganCount'):
                self.mull = p['mulliganCount']
        self.turn = max(self.turn, t)
        if not self.turn:
            return
        hand = [i for i in self._ids('ZoneType_Hand', self.seat) if i in self.objs]
        if self.opening is None:
            self.opening = [self.objs[i]['grpId'] for i in hand]
            self.opening_ids = set(hand)
        for i in hand:
            if i not in self.opening_ids:
                self.drawn[i] = self.objs[i]['grpId']
        for i in self._ids('ZoneType_Battlefield') + self._ids('ZoneType_Stack'):
            o = self.objs.get(i) or {}
            if o.get('ownerSeatId') == self.seat and o.get('type') == 'GameObjectType_Card' and not o.get('isCopy'):
                self.played.add(o['grpId'])

    def result(self, win):
        return {'game': self.number, 'win': win, 'on_play': self.on_play, 'mull': self.mull, 'turns': self.turn,
                'opening': self.opening or [], 'drawn': sorted(self.drawn.values()), 'played': sorted(self.played),
                'lands': self.lands}


class LogParser(object):
    """1起動分のログを先頭から読み、試合ごとの辞書を作る。"""

    def __init__(self):
        self.matches = {}
        self.cur = None
        self.decks = {}
        self.rank = None
        self.user_id = None
        self.seen = {'gre': 0, 'room': 0, 'pairing': 0, 'errors': 0, 'detailed': None}
        self.last_bad = False
        self.assets = {}

    def feed(self, line):
        """1行の失敗で全体を止めない。失敗数は形式変更の検知に使う。"""
        if self.last_bad:
            self.seen['errors'] += 1
            self.last_bad = False
        low = line.lower()
        # 形式が変わっても拾えるよう、大文字小文字や引用符に頼らず対戦の痕跡を数える
        if 'gretoclient' in low:
            self.seen['gre'] += 1
        if 'gameroom' in low:
            self.seen['room'] += 1
        if '==>' in line and 'pairing' in low:
            self.seen['pairing'] += 1
        if 'detailed logs' in low:
            self.seen['detailed'] = 'enabled' in low
        try:
            self._feed(line)
        except Exception:
            # 書き込み途中の最終行は異常ではないので、次の行が来てから数える
            self.last_bad = True

    def _assets(self, line):
        """ワイルドカードの枚数と、保存しているデッキの中身。所持カードの推定に使う。"""
        try:
            o = json.JSONDecoder().raw_decode(line[line.find('{'):])[0]
            i = o['InventoryInfo']
            self.assets['wc'] = [int(i[k]) for k in ('WildCardCommons', 'WildCardUnCommons', 'WildCardRares', 'WildCardMythics')]
            if o.get('DecksInternal'):
                at = {s.get('DeckIdInternal'): _attrs(s) for s in o.get('DeckSummaries') or []}
                decks = []
                for k, d in o['DecksInternal'].items():
                    n = {}
                    for z in ('MainDeck', 'Sideboard', 'CommandZone', 'Companions'):
                        for c in d.get(z) or []:
                            n[str(c['cardId'])] = n.get(str(c['cardId']), 0) + int(c.get('quantity') or 0)
                    a = at.get(k) or {}
                    # 使ったあとに編集したデッキは、持っていないカードを足した可能性がある
                    played = bool(a.get('LastPlayed')) and a['LastPlayed'] >= (a.get('LastUpdated') or '')
                    decks.append([int(played), n])
                self.assets['decks'] = decks
            if o.get('CardMetadataInfo'):
                self.assets['nocraft'] = o['CardMetadataInfo'].get('NonCraftableCardList') or []
        except (ValueError, KeyError, TypeError, AttributeError):
            pass  # 戦績の記録とは別なので、読めなくても異常として数えない

    def _feed(self, line):
        if '"InventoryInfo"' in line:
            self._assets(line)
        if 'Match to ' in line:
            m = re.search(r'Match to (\w{10,}):', line)
            if m:
                self.user_id = m.group(1)
        if '==> EventSetDeck' in line:
            self._set_deck(line)
        elif '"Courses"' in line:
            o = _json_at(line) or {}
            for c in o.get('Courses') or []:
                self._course(c)
        elif '"CourseDeckSummary"' in line:
            self._course(_json_at(line) or {})
        elif '"constructedSeasonOrdinal"' in line:
            o = _json_at(line) or {}
            if o.get('constructedClass'):
                self.rank = '%s %s' % (o['constructedClass'], o.get('constructedLevel', ''))
        elif '"matchGameRoomStateChangedEvent"' in line:
            self._room(json.loads(line[line.find('{'):]))
        elif '"greToClientEvent"' in line:
            for msg in json.loads(line[line.find('{'):])['greToClientEvent'].get('greToClientMessages') or []:
                self._gre(msg)

    def _set_deck(self, line):
        o = _json_at(line) or {}
        try:
            r = json.loads(o.get('request') or '{}')
        except ValueError:
            return
        s = r.get('Summary') or {}
        d = r.get('Deck') or {}
        self.decks[r.get('EventName')] = {
            'id': s.get('DeckId'), 'name': s.get('Name'), 'format': _attrs(s).get('Format'),
            'main': _expand(d.get('MainDeck'))}

    def _course(self, c):
        s = c.get('CourseDeckSummary') or {}
        if c.get('InternalEventName') and s.get('Name'):
            self.decks[c['InternalEventName']] = {
                'id': s.get('DeckId'), 'name': s.get('Name'), 'format': _attrs(s).get('Format'),
                'main': _expand((c.get('CourseDeck') or {}).get('MainDeck'))}

    def _room(self, o):
        info = o['matchGameRoomStateChangedEvent'].get('gameRoomInfo') or {}
        cfg = info.get('gameRoomConfig') or {}
        final = info.get('finalMatchResult')
        mid = cfg.get('matchId') or (final or {}).get('matchId')
        if not mid:
            return
        ts = int(o.get('timestamp') or 0)
        m = self.matches.get(mid)
        if not m:
            m = self.matches[mid] = {
                'match_id': mid, 'started': ts, 'ended': None, 'event': None, 'format': None,
                'best_of': None, 'deck_id': None, 'deck_name': None, 'main': [], 'side': [],
                'opponent': None, 'result': '未完了', 'games_won': 0, 'games_lost': 0,
                'reason': None, 'on_play': None, 'turns': {}, 'mull': {}, 'opp': set(),
                'rank': self.rank, 'seat': None, 'team': None,
                'track': {}, 'games': [], 'opening': False, 'land_log': False}
        self.cur = m
        players = cfg.get('reservedPlayers') or info.get('players') or []
        me = [p for p in players if p.get('userId') == self.user_id]
        if me:
            m['seat'], m['team'] = me[0].get('systemSeatId'), me[0].get('teamId')
        for p in players:
            if me and p.get('userId') != self.user_id:
                m['opponent'] = p.get('playerName')
            if p.get('eventId') and (not me or p is me[0]):
                m['event'] = p['eventId']
        d = self.decks.get(m['event'])
        if d and not m['deck_name']:
            m['deck_id'], m['deck_name'], m['format'] = d['id'], d['name'], d['format']
            m['main'] = m['main'] or list(d['main'])
        if final:
            self._finish(m, final, ts)

    def _finish(self, m, final, ts):
        m['ended'] = ts
        res = final.get('resultList') or []
        whole = [r for r in res if r.get('scope') == 'MatchScope_Match'] or res[-1:]
        games = [r for r in res if r.get('scope') == 'MatchScope_Game']
        if m['team'] is None or not whole:
            m['result'] = '不明'
            return
        r = whole[0]
        if 'Draw' in (r.get('result') or '') or not r.get('winningTeamId'):
            m['result'] = '引き分け'
        else:
            m['result'] = '勝ち' if r['winningTeamId'] == m['team'] else '負け'
        m['games_won'] = sum(1 for g in games if g.get('winningTeamId') == m['team'])
        m['games_lost'] = sum(1 for g in games if g.get('winningTeamId') not in (None, 0, m['team']))
        reason = (r.get('reason') or '').replace('ResultReason_', '')
        m['reason'] = {'Concede': '投了', 'Game': '決着', 'Timeout': '時間切れ', 'Force': '強制終了'}.get(reason, reason)
        for i, k in enumerate(sorted(m['track'])):
            win = None
            if len(games) == len(m['track']) and games[i].get('winningTeamId'):
                win = games[i]['winningTeamId'] == m['team']
            m['games'].append(m['track'][k].result(win))
        m['opening'] = any(g['opening'] for g in m['games'])
        m['land_log'] = any(any(g['lands']) for g in m['games'])
        self.cur = None

    def _gre(self, msg):
        m = self.cur
        t = msg.get('type')
        if t == 'GREMessageType_ConnectResp' and m:
            dm = (msg.get('connectResp') or {}).get('deckMessage') or {}
            if dm.get('deckCards'):
                m['main'] = dm['deckCards']
                m['side'] = dm.get('sideboardCards') or []
            seats = msg.get('systemSeatIds') or []
            if m['seat'] is None and len(seats) == 1:
                m['seat'] = seats[0]
            return
        gs = msg.get('gameStateMessage')
        if not gs or not m:
            return
        gi = gs.get('gameInfo') or {}
        if gi.get('gameNumber'):
            m['game'] = gi['gameNumber']
        if gi.get('matchWinCondition'):
            m['best_of'] = {'MatchWinCondition_SingleElimination': 1,
                            'MatchWinCondition_Best2of3': 3,
                            'MatchWinCondition_Best3of5': 5}.get(gi['matchWinCondition'])
        g = m.get('game', 1)
        ti = gs.get('turnInfo') or {}
        if ti.get('turnNumber'):
            m['turns'][g] = max(m['turns'].get(g, 0), ti['turnNumber'])
            if ti['turnNumber'] == 1 and ti.get('activePlayer') and g == 1 and m['seat']:
                m['on_play'] = int(ti['activePlayer'] == m['seat'])
        for p in gs.get('players') or []:
            if p.get('systemSeatNumber') == m['seat'] and p.get('mulliganCount'):
                m['mull'][g] = p['mulliganCount']
        if m['seat']:
            if g not in m['track']:
                m['track'][g] = GameTracker(g, m['seat'])
            m['track'][g].feed(gs)
            for ob in gs.get('gameObjects') or []:
                if (ob.get('ownerSeatId') not in (None, m['seat']) and ob.get('grpId')
                        and ob.get('type') in ('GameObjectType_Card', 'GameObjectType_SplitCard',
                                               'GameObjectType_MDFCBack')
                        and not ob.get('isCopy')):
                    m['opp'].add(ob['grpId'])


def parse_archives(con, progress=None):
    names = [r['name'] for r in con.execute(
        'SELECT name FROM files WHERE parsed<>? ORDER BY mtime', (PARSER_VERSION,))]
    done = broken = 0
    for i, name in enumerate(names):
        if progress:
            progress('ログを解析中 %d/%d' % (i + 1, len(names)))
        path = archive_path(name)
        if not path:
            continue
        p = LogParser()
        try:
            with (gzip.open if path.endswith('.gz') else open)(path, 'rt', encoding='utf-8', errors='replace') as f:
                for line in f:
                    p.feed(line)
        except (OSError, EOFError, zlib.error):
            broken += 1  # 同期途中のファイル。次回もう一度読む
            continue
        for m in p.matches.values():
            _save(con, m, name)
        _save_assets(con, p.assets, name)
        con.execute('INSERT OR REPLACE INTO health VALUES(?,?)', (name, json.dumps(file_health(p))))
        con.execute('UPDATE files SET parsed=? WHERE name=?', (PARSER_VERSION, name))
        con.commit()
        done += 1
    set_setting(con, 'log_broken', broken)
    con.commit()
    return done


# ---------------------------------------------------------------- 異常の検知
FIELDS = (('result', '勝敗'), ('opponent', '相手の名前'), ('deck_name', '自分のデッキ名'), ('main', '自分のデッキの中身'),
          ('opp', '相手のカード'), ('on_play', '先手・後手'), ('turns', 'ターン数'),
          ('opening', '初手'), ('land_log', '土地の枚数'))


def file_health(p):
    done = [m for m in p.matches.values() if m['result'] != '未完了']
    empty = {k: sum(1 for m in done if m[k] in (None, '', '不明') or (k in ('main', 'opp', 'turns', 'opening', 'land_log') and not m[k]))
             for k, _ in FIELDS}
    return dict(p.seen, matches=len(p.matches), done=len(done), empty=empty)


def warnings(con, days=14):
    """最近のログから「記録が取れていないおそれ」を文章で返す。正常なら空。"""
    root = install_dir()
    if not root:
        return ['MTGAのインストール先が見つかりません。新しい戦績を記録できません。']
    out = []
    utc = glob.glob(os.path.join(root, 'MTGA_Data', 'Logs', 'Logs', 'UTC_Log*.log'))
    player = os.path.join(os.path.expanduser('~'), 'AppData', 'LocalLow', 'Wizards Of The Coast', 'MTGA', 'Player.log')
    newest = max([os.path.getmtime(f) for f in utc] or [0])
    if not utc:
        out.append('MTGAのログが見つかりません。保存場所が変わったか、まだ一度も起動していない可能性があります。')
    elif os.path.exists(player) and os.path.getmtime(player) - newest > 6 * 3600:
        out.append('MTGAは動いているのに、新しいログが増えていません。ログの保存場所が変わった可能性があります。')
    rows = con.execute('SELECT f.name,f.size,h.info FROM files f JOIN health h ON h.name=f.name '
                       'WHERE f.mtime>? ORDER BY f.mtime', (datetime.now().timestamp() - days * 86400,)).fetchall()
    pcs = {}
    for r in rows:  # 他のPCのログは remote/PC名/ファイル名
        p = r['name'].split('/')
        pcs.setdefault(p[1] if len(p) == 3 else '', []).append((r['name'], r['size'], json.loads(r['info'])))
    for pc in sorted(pcs):
        out += [('%s: ' % pc if pc else '') + w for w in _content_warnings(pcs[pc])]
    if any('読み取れ' in w for w in out):
        out.append('MTGAの更新でログの形式が変わった可能性があります。元のログは退避してあるので、アプリの修正後に読み直せます。')
    return out


def _content_warnings(hs):
    out = []
    if hs and hs[-1][2]['detailed'] is False:
        out.append('MTGAの詳細ログが無効です。MTGAの設定で「詳細ログ」を有効にして、再起動してください。無効の間の対戦は記録できません。')
        hs = [h for h in hs if h[2]['detailed'] is not False]
    lost = [n for n, size, h in hs if h['detailed'] is not False and not h['matches'] and (
        h['gre'] or h['room'] or h['pairing'] >= 3 or size > 8 * 1024 * 1024)]
    if lost:
        out.append('対戦した形跡があるのに、試合を読み取れないログが%d個あります。' % len(lost))
    if any(h['matches'] >= 2 and not h['done'] for _, _, h in hs):
        out.append('試合の開始は読み取れますが、結果を読み取れていません。')
    bad = sum(h['errors'] for _, _, h in hs)
    if bad:
        out.append('対戦データのうち%d行を読み取れませんでした。' % bad)
    for k, label in FIELDS:
        # 全体では正常な期間があっても気づけるよう、直近のログから順に3試合以上たまるまで見る
        n = e = 0
        for _, _, h in reversed(hs):
            n, e = n + h['done'], e + h['empty'].get(k, 0)  # 旧版の記録にはない項目がある
            if n >= 3:
                break
        if n >= 3 and e == n:
            out.append('最近の試合で「%s」を読み取れていません。' % label)
    return out


def _save_assets(con, new, name):
    """所持に関する情報を、ログの開始時刻（UTC）が新しいものだけ残す。{項目: [時刻, 値]}"""
    t = re.search(r'(\d\d)-(\d\d)-(\d{4}) (\d\d)\.(\d\d)\.(\d\d)', name)
    at = '%s-%s-%sT%s:%s:%sZ' % (t.group(3), t.group(1), t.group(2), t.group(4), t.group(5), t.group(6)) if t else ''
    old = get_setting(con, 'assets', {})
    for k, v in new.items():
        if k not in old or at >= old[k][0]:
            old[k] = [at, v]
    set_setting(con, 'assets', old)


def _save(con, m, source):
    old = con.execute('SELECT result FROM matches WHERE match_id=?', (m['match_id'],)).fetchone()
    if old and old['result'] != '未完了' and m['result'] in ('未完了', '不明'):
        return
    con.execute('INSERT OR REPLACE INTO matches VALUES(%s)' % ','.join('?' * 21), (
        m['match_id'], m['started'], m['ended'], m['event'], m['format'], m['best_of'],
        m['deck_id'], m['deck_name'], json.dumps(m['main']), json.dumps(m['side']),
        m['opponent'], m['result'], m['games_won'], m['games_lost'], m['reason'], m['on_play'],
        sum(m['turns'].values()) or None, sum(m['mull'].values()),
        json.dumps(sorted(m['opp'])), m['rank'], source))
    con.execute('INSERT OR REPLACE INTO games VALUES(?,?)', (m['match_id'], json.dumps(m['games'])))


# ---------------------------------------------------------------- カード名
class Cards(object):
    """ゲーム内カードDB（読み取り専用）からカード名を引く。結果はメモリに保持。"""

    def __init__(self):
        self.cache, self._names, self._want = {}, None, []

    @staticmethod
    def _db():
        root = install_dir()
        if not root:
            return None
        dbs = glob.glob(os.path.join(root, 'MTGA_Data', 'Downloads', 'Raw', 'Raw_CardDatabase_*.mtga'))
        if not dbs:
            return None
        path = max(dbs, key=os.path.getmtime).replace('\\', '/').replace(' ', '%20')
        return sqlite3.connect('file:%s?mode=ro&immutable=1' % path, uri=True)

    def load(self, ids):
        need = [i for i in set(ids) if i not in self.cache]
        con = self._db() if need else None
        if not con:
            return
        try:
            for k in range(0, len(need), 400):
                part = need[k:k + 400]
                q = ('SELECT c.GrpId, c.Types, c.Colors, c.Rarity, '
                     '(SELECT Loc FROM Localizations_enUS WHERE LocId=c.TitleId ORDER BY Formatted LIMIT 1), '
                     '(SELECT Loc FROM Localizations_jaJP WHERE LocId=c.TitleId ORDER BY Formatted LIMIT 1) '
                     'FROM Cards c WHERE c.GrpId IN (%s)' % ','.join('?' * len(part)))
                for g, types, colors, rarity, en, ja in con.execute(q, part):
                    clean = lambda s: re.sub(r'<[^>]+>', '', s or '')
                    en, ja = clean(en), re.sub('（[ぁ-ゖァ-ヺー]+）', '', clean(ja))  # ふりがな除去
                    if not ja or ja.startswith('#'):
                        ja = en
                    self.cache[g] = {'en': en, 'ja': ja, 'colors': colors or '', 'rarity': rarity or 0,
                                     'land': '5' in (types or '').split(',')}
        finally:
            con.close()

    def all(self):
        """トークンを除く全カードの {ID: カード}。別イラスト版も含む。"""
        db = self._db()
        if not db:
            return {}
        try:
            ids = [g for g, in db.execute('SELECT GrpId FROM Cards WHERE IsToken=0').fetchall()]
        finally:
            db.close()
        self.load(ids)
        return {g: self.cache[g] for g in ids if g in self.cache}

    def names(self):
        """全カードの {英語名: (日本語名, 土地か)}。初回だけ読み込む。"""
        if self._names is None:
            self._names = {}
            db = self._db()
            if db:
                try:
                    for g, in db.execute('SELECT GrpId FROM Cards WHERE IsToken=0 AND IsPrimaryCard=1').fetchall():
                        self._want.append(g)
                finally:
                    db.close()
                self.load(self._want)
                self._names = {self.cache[g]['en']: (self.cache[g]['ja'], self.cache[g]['land'])
                               for g in self._want if g in self.cache}
        return self._names

    def get(self, i):
        return self.cache.get(i) or {'en': '#%s' % i, 'ja': '#%s' % i, 'colors': '', 'rarity': 0, 'land': False}


def write_csv(rows):
    """Excelで直接開けるBOM付きUTF-8。Excelで開いていて書けない場合は次回に回す。"""
    head = ['開始日時', '結果', '自分のデッキ', 'フォーマット', 'イベント', 'BO', '先後', '相手',
            '相手のデッキ(推定)', 'ゲーム勝', 'ゲーム負', '終了理由', 'ターン数', 'マリガン', '対戦ID']

    def safe(v):
        # 相手の名前などが数式として実行されないようにする
        return "'" + v if isinstance(v, str) and v[:1] in ('=', '+', '-', '@') else v
    tmp = CSV_PATH + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8-sig', newline='') as f:
            w = csv.writer(f)
            w.writerow(head)
            for r in rows:
                w.writerow([safe(v) for v in (
                    datetime.fromtimestamp(r['started'] / 1000).strftime('%Y-%m-%d %H:%M:%S'),
                    r['result'], r['deck'], r['format'], r['event'], r['best_of'],
                    {1: '先手', 0: '後手'}.get(r['on_play'], ''), r['opponent'], r['opp_arch'],
                    r['games_won'], r['games_lost'], r['reason'], r['turns'], r['mulligans'], r['id'])])
        replace(tmp, CSV_PATH)
        return True
    except OSError:
        return False
