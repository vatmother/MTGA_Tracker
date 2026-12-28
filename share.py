# -*- coding: utf-8 -*-
"""アプリのフォルダーをDropboxなどに置いて、複数のPCの記録をまとめる。

Log/PC名/   ログ（UTC_Log….log.gz）。全PCが読み、書くのは自分のフォルダーだけ
Data/PC名/  そのPCのデータベース、戦績.csv、設定（settings.json）、取得した大会データ（meta.zip）
PCごとに書き込む場所を分けているので、同時に使っても互いのファイルを壊さない。
"""
import glob
import gzip
import json
import os
import shutil
import sqlite3
import struct
import time
import zipfile
import zlib

import mtgalog

MANUAL = '手動コピー'  # Log の直下に置かれたログ


def pc_of(source):
    """記録元のPC名。このPCなら空文字。"""
    p = (source or '').split('/')
    return p[1] if len(p) == 3 and p[0] == mtgalog.REMOTE else ''


# ---------------------------------------------------------------- 旧フォルダーからの移行
def migrate():
    """以前の保存先（ユーザーフォルダーの MTGA_Tracker_Data）から引き継ぐ。元のファイルは消さない。"""
    old = mtgalog.OLD_DIR
    if not old or os.path.exists(mtgalog.DB_PATH) or not os.path.exists(os.path.join(old, 'tracker.sqlite')):
        return False
    base = os.path.join(old, 'logs')
    for d, _, files in os.walk(base):
        rel = os.path.relpath(d, base).split(os.sep)
        dst_dir = mtgalog.ARCHIVE_DIR if rel == ['.'] else \
            os.path.join(mtgalog.LOG_ROOT, rel[1]) if len(rel) == 2 and rel[0] == mtgalog.REMOTE else None
        for f in files:
            if dst_dir and f.endswith('.log.gz'):
                src, dst = os.path.join(d, f), os.path.join(dst_dir, f)
                if not os.path.exists(dst) or (rel == ['.'] and raw_size(dst) < raw_size(src)):
                    os.makedirs(dst_dir, exist_ok=True)
                    shutil.copy2(src, dst + '.tmp')
                    mtgalog.replace(dst + '.tmp', dst)
    os.makedirs(mtgalog.DATA_DIR, exist_ok=True)
    rules = os.path.join(old, 'archetype_rules.zip')
    if os.path.exists(rules):
        shutil.copy2(rules, os.path.join(mtgalog.DATA_DIR, 'archetype_rules.zip'))
    tmp = mtgalog.DB_PATH + '.tmp'
    a, b = sqlite3.connect(os.path.join(old, 'tracker.sqlite'), timeout=30), sqlite3.connect(tmp)
    try:
        a.backup(b)
        b.execute("DELETE FROM settings WHERE key LIKE 'share_%'")
        b.commit()
    finally:
        a.close()
        b.close()
    mtgalog.replace(tmp, mtgalog.DB_PATH)  # 最後に置くので、途中で止まっても次回やり直せる
    return True


# ---------------------------------------------------------------- ログ
def raw_size(path):
    if not path.endswith('.gz'):
        return os.path.getsize(path)
    with open(path, 'rb') as f:  # gzipの末尾4バイトに元のサイズが入っている
        f.seek(-4, 2)
        return struct.unpack('<I', f.read(4))[0]


def scan(con):
    """Log にある新しいログや増えたログを登録する。中身はコピーせず、その場で読む。"""
    seen = mtgalog.get_setting(con, 'log_seen', {})
    have = {r['name']: (r['size'], r['parsed']) for r in con.execute('SELECT name,size,parsed FROM files')}
    best = {}
    os.makedirs(mtgalog.ARCHIVE_DIR, exist_ok=True)
    dirs = [(MANUAL, mtgalog.LOG_ROOT)] + [(d, os.path.join(mtgalog.LOG_ROOT, d)) for d in sorted(os.listdir(mtgalog.LOG_ROOT))
                                           if os.path.isdir(os.path.join(mtgalog.LOG_ROOT, d))]
    for pc, d in dirs:
        for path in glob.glob(os.path.join(glob.escape(d), 'UTC_Log*')):
            f = os.path.basename(path)
            name = f[:-3] if f.endswith('.log.gz') else f
            if not name.endswith('.log') or not os.path.isfile(path) or (pc == MANUAL and name in have):
                continue
            # このPCの分は archive_logs が登録するので、データベースにないものだけ戻す
            if pc == mtgalog.PC and name in have:
                continue
            key = name if pc == mtgalog.PC else '%s/%s/%s' % (mtgalog.REMOTE, pc, name)
            st = os.stat(path)
            rank = (int(st.st_mtime), path.endswith('.gz'))
            if key not in best or rank > best[key][0]:
                best[key] = (rank, path, st)
    for key, (_, path, st) in best.items():
        rel, mark = os.path.relpath(path, mtgalog.LOG_ROOT), [st.st_size, int(st.st_mtime)]
        if seen.get(key) == [rel] + mark and key in have:
            continue  # 毎回開くと、クラウド上だけのファイルを何度もダウンロードさせてしまう
        try:
            size = raw_size(path)
        except (OSError, struct.error):
            continue
        if key not in have or have[key][0] != size or not have[key][1]:
            con.execute('INSERT OR REPLACE INTO files VALUES(?,?,?,0)', (key, size, st.st_mtime))
        seen[key] = [rel] + mark
    mtgalog.set_setting(con, 'log_seen', seen)
    con.commit()


# ---------------------------------------------------------------- 手動指定の共有
# 自分のデッキの分類 {デッキ名: 分類}、相手のデッキ名 {試合ID: 名前}、カードの所持枚数 {カード名: '0'〜'4'}
KINDS = ('deck_arch', 'opp_arch', 'owned')


def set_manual(con, kind, key, value):
    """手動の指定を時刻つきで記録する。空文字なら自動に戻す（ほかのPCにも伝わるよう記録は残す）。"""
    log = mtgalog.get_setting(con, kind + '_log', {})
    log[key] = [value, time.time()]
    _apply(con, kind, log)


def _apply(con, kind, log):
    mtgalog.set_setting(con, kind + '_log', log)
    d = mtgalog.get_setting(con, kind, {})
    for key, (value, _) in log.items():
        if value:
            d[key] = value
        else:
            d.pop(key, None)
    mtgalog.set_setting(con, kind, d)


def sync_decks(con):
    """新しい指定を優先して、全PCの手動指定をそろえる。変わったら1を返す。"""
    logs = {k: mtgalog.get_setting(con, k + '_log', {}) for k in KINDS}
    before = {k: json.dumps(v, sort_keys=True) for k, v in logs.items()}
    for p in glob.glob(os.path.join(glob.escape(os.path.dirname(mtgalog.DATA_DIR)), '*', 'settings.json')):
        for kind, log in logs.items():
            try:
                with open(p, encoding='utf-8') as f:
                    other = json.load(f).get(kind) or {}
                for key, (value, at) in other.items():
                    if isinstance(value, str) and isinstance(at, (int, float)) and at > log.get(key, ['', 0])[1]:
                        log[key] = [value, at]
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue  # 同期途中のファイルは次回に読む
    changed = [k for k in KINDS if json.dumps(logs[k], sort_keys=True) != before[k]]
    for k in changed:
        _apply(con, k, logs[k])
    if any(logs.values()):
        data = json.dumps(logs, ensure_ascii=False, indent=1, sort_keys=True).encode('utf-8')
        path = os.path.join(mtgalog.DATA_DIR, 'settings.json')
        try:
            with open(path, 'rb') as f:
                same = f.read() == data
        except OSError:
            same = False
        if not same:
            with open(path + '.tmp', 'wb') as f:
                f.write(data)
            mtgalog.replace(path + '.tmp', path)
    con.commit()
    return int(bool(changed))


# ---------------------------------------------------------------- 大会データの共有
META = 'meta.zip'  # index.json（更新日時と大会の一覧）、rules.zip（分類ルール）、0,1,2…（大会ごとのデータ）
COLS = 'path,sha,format,source,date,name,uri'


def sync_meta(con):
    """ほかのPCが取得した大会データを取り込み、このPCで取得した分を書き出す。取り込んだら1を返す。"""
    n = _import_meta(con)
    # 共有に対応する前から持っていたデータも、一度だけ書き出す
    if mtgalog.get_setting(con, 'meta_export', bool(mtgalog.get_setting(con, 'meta_updated'))):
        try:
            _export_meta(con)
            mtgalog.set_setting(con, 'meta_export', False)
        except OSError:
            pass  # 同期中で書けないときは次回に回す
    con.commit()
    return n


def _export_meta(con):
    rows = con.execute('SELECT %s,data FROM tournaments ORDER BY path' % COLS).fetchall()
    path = os.path.join(mtgalog.DATA_DIR, META)
    with zipfile.ZipFile(path + '.tmp', 'w') as z:
        z.writestr('index.json', json.dumps({'updated': mtgalog.get_setting(con, 'meta_updated'),
                                             'rows': [list(r)[:-1] for r in rows]}, ensure_ascii=False))
        z.write(os.path.join(mtgalog.DATA_DIR, 'archetype_rules.zip'), 'rules.zip')
        for i, r in enumerate(rows):
            z.writestr(str(i), r['data'])
    mtgalog.replace(path + '.tmp', path)


def _import_meta(con):
    seen, got = mtgalog.get_setting(con, 'meta_seen', {}), 0
    for path in sorted(glob.glob(os.path.join(glob.escape(os.path.dirname(mtgalog.DATA_DIR)), '*', META))):
        pc = os.path.basename(os.path.dirname(path))
        if os.path.normcase(os.path.dirname(path)) == os.path.normcase(mtgalog.DATA_DIR):
            continue
        try:
            st = os.stat(path)
            mark = [st.st_size, int(st.st_mtime)]
            if seen.get(pc) == mark:
                continue
            mine = mtgalog.get_setting(con, 'meta_updated') or ''
            have = {r['path']: r['sha'] for r in con.execute('SELECT path,sha FROM tournaments')}
            with zipfile.ZipFile(path) as z:
                idx = json.loads(z.read('index.json').decode('utf-8'))
                newer = idx['updated'] > mine  # 'YYYY-MM-DD HH:MM'
                add = [(r, z.read(str(i))) for i, r in enumerate(idx['rows'])
                       if r[0] not in have or (newer and have[r[0]] != r[1])]
                rules = z.read('rules.zip') if newer else None
            for r, data in add:
                json.loads(zlib.decompress(data).decode('utf-8'))['decks']
            if newer:
                dst = os.path.join(mtgalog.DATA_DIR, 'archetype_rules.zip')
                with open(dst + '.tmp', 'wb') as f:
                    f.write(rules)
                mtgalog.replace(dst + '.tmp', dst)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, zipfile.BadZipFile, zlib.error):
            continue  # 同期途中のファイルは次回に読む
        con.executemany('INSERT OR REPLACE INTO tournaments VALUES(?,?,?,?,?,?,?,?)', [tuple(r) + (d,) for r, d in add])
        if newer:
            if not mine:
                mtgalog.set_setting(con, 'meta_export', False)  # もらっただけのデータは書き出さない
            mtgalog.set_setting(con, 'meta_updated', idx['updated'])
        seen[pc] = mark
        mtgalog.set_setting(con, 'meta_seen', seen)
        con.commit()
        got = got or int(bool(add) or newer)
    return got


def info(con):
    pcs, ms = {}, {}
    for r in con.execute('SELECT name,mtime FROM files'):
        p = pcs.setdefault(pc_of(r['name']), [0, 0])
        p[0], p[1] = p[0] + 1, max(p[1], r['mtime'])
    for r in con.execute('SELECT source FROM matches'):
        ms[pc_of(r['source'])] = ms.get(pc_of(r['source']), 0) + 1
    return {'pc': mtgalog.PC, 'app': mtgalog.HERE, 'broken': mtgalog.get_setting(con, 'log_broken', 0),
            'pcs': [{'pc': k or mtgalog.PC, 'me': not k, 'files': v[0], 'last': v[1] * 1000, 'matches': ms.get(k, 0)}
                    for k, v in sorted(pcs.items())]}
