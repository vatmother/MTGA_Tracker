# -*- coding: utf-8 -*-
"""MTGA戦績トラッカー本体。このPCの中だけで動く画面用サーバーを起動し、ブラウザで開く。"""
import os
import sys

sys.dont_write_bytecode = True  # 共有フォルダーに実行用の一時ファイルを作らない

# Anacondaを直接起動すると、sqlite3/sslのDLLが見つからないことがある
_lib = os.path.join(sys.prefix, 'Library', 'bin')
if os.path.isdir(_lib):
    os.environ['PATH'] = _lib + os.pathsep + os.environ.get('PATH', '')
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import json
import mimetypes
import secrets
import threading
import time
import traceback
import urllib.parse
import urllib.request
import webbrowser

# http.server は読み込み時にWindowsのレジストリを全件調べ、数秒から十数秒かかる。使わないので省く
mimetypes.inited = True
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

import analysis
import craft
import metagame
import mtgalog
import share

PORT = int(os.environ.get('MTGA_TRACKER_PORT') or 47321)
URL = 'http://127.0.0.1:%d/' % PORT
TOKEN = secrets.token_urlsafe(24)
CARDS = mtgalog.Cards()
IDLE_LIMIT = 600      # 画面が閉じられてから自動終了するまでの秒数
SYNC_INTERVAL = 60    # 起動中にログを確認する間隔

status = {'busy': False, 'text': '', 'error': '', 'kind': ''}
last_seen = [time.time()]
job_lock = threading.Lock()


def opp_archs(con, rows, gs):
    """試合ごとの相手デッキ名 {ID: (名前, 決め方, 自動の推定)}。手動、似た試合の手動、自動の順に使う。"""
    manual = mtgalog.get_setting(con, 'opp_arch', {})
    cards = {r['match_id']: [CARDS.get(i) for i in json.loads(r['opp_cards'])] for r in rows}
    seen = {k: {metagame.norm(c['en']) for c in v if not c['land']} for k, v in cards.items()}
    ex = {}
    for r in rows:
        if r['match_id'] in manual:
            ex.setdefault(r['format'], []).append((manual[r['match_id']], seen[r['match_id']]))
    out = {}
    for r in rows:
        k, g = r['match_id'], gs.get(fmt_of(r))
        auto = g.guess([c['en'] for c in cards[k]]) if g else ''
        like = metagame.by_example(seen[k], ex.get(r['format'], ()))
        out[k] = (manual[k], 'manual', auto) if k in manual else (like, 'like', auto) if like else (auto, 'auto', auto)
    return out


def fmt_of(r):
    return r['format'] if r['format'] in metagame.FORMATS else None


def matches(con):
    rows = con.execute('SELECT * FROM matches ORDER BY started DESC').fetchall()
    CARDS.load([i for r in rows for i in json.loads(r['opp_cards'])])
    gs = {f: metagame.guesser(con, f) for f in {fmt_of(r) for r in rows} if f}
    opp = opp_archs(con, rows, gs)
    return [{
        'id': r['match_id'], 'started': r['started'], 'ended': r['ended'], 'event': r['event'],
        'format': r['format'], 'best_of': r['best_of'], 'deck': r['deck_name'] or '(不明)',
        'opponent': r['opponent'], 'result': r['result'], 'games_won': r['games_won'],
        'games_lost': r['games_lost'], 'reason': r['reason'], 'on_play': r['on_play'],
        'turns': r['turns'], 'mulligans': r['mulligans'], 'pc': share.pc_of(r['source']) or mtgalog.PC,
        'opp_arch': opp[r['match_id']][0], 'opp_how': opp[r['match_id']][1], 'opp_auto': opp[r['match_id']][2],
        'opp_cards': [CARDS.get(i)['ja'] for i in sorted(
            json.loads(r['opp_cards']), key=lambda i: (CARDS.get(i)['land'], CARDS.get(i)['ja']))],
    } for r in rows]


def arch_names(con):
    """相手デッキ名の入力候補。大会で多い順。"""
    out = {}
    for r in con.execute('SELECT DISTINCT format FROM matches').fetchall():
        g = metagame.guesser(con, fmt_of(r)) if fmt_of(r) else None
        out[r['format'] or ''] = [n for n, _ in g.n.most_common()] if g else []
    return out


def similar_decks(con, name, fmt, days, level):
    r = con.execute('SELECT deck_main FROM matches WHERE deck_name=? AND format=? ORDER BY started DESC LIMIT 1',
                    (name, fmt)).fetchone()
    main = json.loads(r['deck_main']) if r else []
    CARDS.load(main)
    return metagame.similar(con, fmt, days, [(CARDS.get(i)['en'], 1) for i in main],
                            metagame.name_table(CARDS.names()), level)


def my_decks(con):
    """デッキ名ごとに最後に使った構成を分類する。手動指定があればそれを優先する。"""
    manual = mtgalog.get_setting(con, 'deck_arch', {})
    out = {}
    for r in con.execute('SELECT * FROM matches ORDER BY started DESC'):
        name = r['deck_name'] or '(不明)'
        if name in out:
            continue
        rs, main, side = metagame.rules(fmt_of(r)), json.loads(r['deck_main']), json.loads(r['deck_side'])
        auto = ''
        if rs and main:
            CARDS.load(main + side)
            auto = rs.classify([(CARDS.get(i)['en'], 1) for i in main], [(CARDS.get(i)['en'], 1) for i in side])
        out[name] = {'name': name, 'format': r['format'], 'auto': auto, 'arch': manual.get(name) or auto,
                     'manual': bool(manual.get(name))}
    return list(out.values())


def sync(con):
    """新しいログがあれば退避・解析してCSVを更新する。"""
    share.scan(con)
    n = mtgalog.archive_logs(con) + share.sync_decks(con) + share.sync_meta(con)
    n += mtgalog.parse_archives(con, lambda t: status.update(text=t))
    if n or not os.path.exists(mtgalog.CSV_PATH):
        ok = mtgalog.write_csv(matches(con))
        mtgalog.set_setting(con, 'csv_pending', not ok)
    elif mtgalog.get_setting(con, 'csv_pending'):
        mtgalog.set_setting(con, 'csv_pending', not mtgalog.write_csv(matches(con)))
    if n:  # 新しい記録があったときだけ画面を描き直させる
        mtgalog.set_setting(con, 'synced', time.time())
    con.commit()


def run_job(kind, fn):
    """重い処理は一度に1つだけ、画面を止めずに裏で動かす。"""
    if not job_lock.acquire(False):
        return False
    status.update(busy=True, text='処理中', error='', kind=kind)

    def work():
        try:
            con = mtgalog.connect()
            try:
                fn(con)
            finally:
                con.close()
        except Exception as e:
            traceback.print_exc()
            status['error'] = str(e) if isinstance(e, RuntimeError) else '%s: %s' % (type(e).__name__, e)
        finally:
            status.update(busy=False, text='' if status['error'] else status['text'])
            job_lock.release()
    threading.Thread(target=work, daemon=True).start()
    return True


def meta_job(days):
    def fn(con):
        share.sync_meta(con)  # ほかのPCが取得済みの分は、ダウンロードし直さない
        got, failed = metagame.update(con, days, lambda t: status.update(text=t))
        share.sync_meta(con)
        status['text'] = '大会データを%d件追加しました%s' % (got, '（%d件は取得失敗）' % failed if failed else '')
        mtgalog.write_csv(matches(con))
    return fn


def sync_job(con):
    sync(con)
    status['text'] = 'ログを確認しました'


class Handler(BaseHTTPRequestHandler):
    server_version = 'MTGATracker'

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype='application/json; charset=utf-8'):
        b = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(b)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.end_headers()
        self.wfile.write(b)

    def _allowed(self, need_token=True):
        # 他のWebサイトからこのPC内のサーバーを呼ばれないようにする
        if self.headers.get('Host') not in ('127.0.0.1:%d' % PORT, 'localhost:%d' % PORT):
            return False
        return not need_token or secrets.compare_digest(self.headers.get('X-Token') or '', TOKEN)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        if not self._allowed(u.path.startswith('/api/') and u.path != '/api/ping'):
            return self._send(403, {'error': 'forbidden'})
        if u.path == '/api/ping':
            return self._send(200, {'app': 'mtga-tracker'})
        if u.path == '/':
            with open(os.path.join(HERE, 'index.html'), encoding='utf-8') as f:
                return self._send(200, f.read().replace('__TOKEN__', TOKEN).encode('utf-8'),
                                  'text/html; charset=utf-8')
        last_seen[0] = time.time()
        if u.path == '/api/status':
            con = mtgalog.connect()
            try:
                return self._send(200, dict(status, synced=mtgalog.get_setting(con, 'synced')))
            finally:
                con.close()
        con = mtgalog.connect()
        try:
            if u.path == '/api/state':
                n, size = con.execute('SELECT COUNT(*),TOTAL(size) FROM files').fetchone()
                return self._send(200, {
                    'matches': matches(con), 'archs': arch_names(con), 'decks': my_decks(con), 'files': n, 'bytes': size,
                    'warnings': mtgalog.warnings(con), 'share': share.info(con), 'dir': mtgalog.DATA_DIR,
                    'csv_pending': bool(mtgalog.get_setting(con, 'csv_pending')),
                    'synced': mtgalog.get_setting(con, 'synced')})
            if u.path == '/api/meta':
                fmt = q.get('format') if q.get('format') in metagame.FORMATS else 'Standard'
                days = max(7, min(180, int(q.get('days') or 60)))
                return self._send(200, metagame.analyse(con, fmt, days))
            if u.path == '/api/analysis':
                gs = analysis.load_games(con, int(float(q.get('since') or 0)), q.get('deck') or '', q.get('event') or '')
                return self._send(200, analysis.analyse(gs, CARDS))
            if u.path == '/api/craft':
                fmt = q.get('format') if q.get('format') in metagame.FORMATS else 'Standard'
                return self._send(200, craft.suggest(con, CARDS, fmt, max(7, min(180, int(q.get('days') or 60))), q.get('side') == '1'))
            if u.path == '/api/similar':
                fmt = q.get('format') if q.get('format') in metagame.FORMATS else 'Standard'
                level = float(q.get('level') or 0)
                return self._send(200, similar_decks(con, q.get('deck') or '', fmt, max(7, min(180, int(q.get('days') or 60))),
                                                     level if level in metagame.LEVELS else None))
            return self._send(404, {'error': 'not found'})
        except Exception as e:
            traceback.print_exc()
            return self._send(500, {'error': '%s: %s' % (type(e).__name__, e)})
        finally:
            con.close()

    def do_POST(self):
        if not self._allowed():
            return self._send(403, {'error': 'forbidden'})
        last_seen[0] = time.time()
        n = min(int(self.headers.get('Content-Length') or 0), 100000)
        try:
            body = json.loads(self.rfile.read(n).decode('utf-8') or '{}')
        except ValueError:
            return self._send(400, {'error': 'bad json'})
        if self.path == '/api/sync':
            return self._send(200, {'started': run_job('sync', sync_job)})
        if self.path == '/api/meta/update':
            days = max(7, min(180, int(body.get('days') or 60)))
            return self._send(200, {'started': run_job('meta', meta_job(days))})
        if self.path == '/api/deck':
            con = mtgalog.connect()
            try:
                share.set_manual(con, 'deck_arch', str(body.get('name')), str(body.get('arch') or ''))
                con.commit()
                return self._send(200, {'ok': True})
            finally:
                con.close()
        if self.path == '/api/owned':
            name, n = str(body.get('name') or ''), str(body.get('n') or '')
            if n not in ('', '0', '1', '2', '3', '4') or name not in craft.catalog(CARDS):
                return self._send(400, {'error': 'カードか枚数が正しくありません'})
            con = mtgalog.connect()
            try:
                share.set_manual(con, 'owned', name, n)
                con.commit()
                return self._send(200, {'ok': True})
            finally:
                con.close()
        if self.path == '/api/opp':
            con = mtgalog.connect()
            try:
                mid, name = str(body.get('id')), ' '.join(str(body.get('arch') or '').split())[:60]
                if not con.execute('SELECT 1 FROM matches WHERE match_id=?', (mid,)).fetchone():
                    return self._send(400, {'error': '試合が見つかりません'})
                share.set_manual(con, 'opp_arch', mid, name)
                mtgalog.set_setting(con, 'csv_pending', True)  # 次の確認のときにCSVへ反映する
                con.commit()
                return self._send(200, {'ok': True})
            finally:
                con.close()
        if self.path == '/api/folder':
            os.startfile(mtgalog.DATA_DIR)
            return self._send(200, {'ok': True})
        if self.path == '/api/quit':
            self._send(200, {'ok': True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return None
        return self._send(404, {'error': 'not found'})


class Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = False


def warm():
    """画面が開くまでの間に、相手デッキの判別の準備を済ませておく。"""
    con = mtgalog.connect()
    try:
        for f in metagame.FORMATS:
            if con.execute('SELECT 1 FROM matches WHERE format=? LIMIT 1', (f,)).fetchone():
                metagame.guesser(con, f)
    except Exception:
        traceback.print_exc()  # 失敗しても、画面の表示時にもう一度準備する
    finally:
        con.close()


def background(server):
    while True:
        run_job('auto', sync)
        time.sleep(SYNC_INTERVAL)
        if time.time() - last_seen[0] > IDLE_LIMIT and not status['busy']:
            server.shutdown()
            return


def main():
    show = '--no-browser' not in sys.argv
    if sys.stdout is None:  # pythonw では標準出力がない
        os.makedirs(mtgalog.DATA_DIR, exist_ok=True)
        sys.stdout = sys.stderr = open(os.path.join(mtgalog.DATA_DIR, 'app.log'), 'w', encoding='utf-8', buffering=1)
    try:
        server = Server(('127.0.0.1', PORT), Handler)
    except OSError:
        # 起動済みなら、その画面を開くだけにする
        with urllib.request.urlopen(URL + 'api/ping', timeout=5) as r:
            if json.loads(r.read().decode())['app'] == 'mtga-tracker' and show:
                webbrowser.open(URL)
        return
    share.migrate()
    mtgalog.connect().close()
    threading.Thread(target=warm, daemon=True).start()
    threading.Thread(target=background, args=(server,), daemon=True).start()
    if show:
        webbrowser.open(URL)
    server.serve_forever()


if __name__ == '__main__':
    main()
