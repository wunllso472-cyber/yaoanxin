#!/usr/bin/env python3
"""药安心 —— 板上常驻服务（纯标准库 + SQLite，systemd 开机自启）。

职责
  - 用药数据：药品（认药后待家属确认 → 生效 → 停用）、每日服药计划（早/中/晚/睡前四格）、服药记录与证据照片
  - 调度：按时段生成当天的服药任务；到点交给首页应用提醒；超时未吃判为漏服并通知家人；每晚推送日报
  - 子女看板：http://<板子IP>:8100/（手机同一 Wi-Fi 打开），确认新药、看证据、给老人留言、改设置
  - 推送：飞书 / 企业微信 / 钉钉群机器人、Server酱（个人微信）、通用 JSON webhook
  - 给 O5 Harness 的 HTTP 工具：POST /tools/<名字>（o5 开通后由前台 / 后台模型调用）

首页应用（app/main.py）通过 /api/device/* 读取到点任务、回写提醒和服药结果。

运行: python3 med_service.py [--host 0.0.0.0] [--port 8100] [--data /root/yaoanxin/data]
"""
import argparse
import base64
import json
import os
import re
import sqlite3
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
SLOTS = ('早', '中', '晚', '睡前')
SLOT_NAMES = {'早': '早上', '中': '中午', '晚': '晚上', '睡前': '睡前'}
TIMINGS = ('饭前', '饭后', '随餐', '空腹', '睡前', '不限')
MAX_TOOL_CHARS = 3500        # Harness 默认最多回填 4000 字符
MAX_BODY = 8 * 1024 * 1024   # 上传照片 / 参考音频的上限
PUSH_RETRY_S = 60            # 推送没发出去，隔多久再试一次
PUSH_KEEP_S = 24 * 3600      # 超过这么久还没发出去就不再补发（看板「记录」里仍能看到）
PUSH_BATCH = 5               # 每轮最多发几条：群机器人有每分钟条数限制，补发时别一下子全刷出去

DEFAULT_SETTINGS = {
    'elder_call': '爸',                       # 提醒语里怎么称呼老人
    'family_name': '女儿',                    # 提醒用谁的声音（只用于显示）
    'slot_times': {'早': '08:00', '中': '12:00', '晚': '18:00', '睡前': '21:30'},
    'remind_repeat_min': 10,                  # 没确认，隔多久再提醒一次
    'remind_max': 3,                          # 最多提醒几次
    'missed_after_min': 45,                   # 到点后多久还没吃算漏服，并通知家人
    'early_window_min': 90,                   # 到点前多久内吃药算这一顿
    'notify_taken': True,                     # 每次确认吃药也推送给家人
    'daily_report_time': '21:00',
    'webhooks': [],                           # [{"type": "feishu|wecom|dingtalk|serverchan|json", "url": "..."}]
    'voice_ref': '',                          # 家人声音参考 WAV（克隆音色用），板上路径
    'voice_ref_text': '',                     # 参考音频里说的话（可选，填了克隆更准）
    'voice_style': '温柔，语速稍慢',           # 没有参考音频时的声音描述
    'save_clips': True,                       # 保存服药确认的抽帧，用于复盘和评测
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS medicines (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL, brand TEXT, spec TEXT, dose TEXT, times_per_day INTEGER,
  timing TEXT, slots TEXT NOT NULL DEFAULT '[]', usage_text TEXT, warnings TEXT DEFAULT '[]',
  uncertain TEXT DEFAULT '[]', ocr_text TEXT, jev REAL, checks TEXT DEFAULT '[]', confidence TEXT,
  photo TEXT, source TEXT, status TEXT NOT NULL DEFAULT 'pending', note TEXT,
  created_ts REAL NOT NULL, confirmed_ts REAL
);
CREATE TABLE IF NOT EXISTS doses (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  day TEXT NOT NULL, slot TEXT NOT NULL, due_ts REAL NOT NULL, meds TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', remind_count INTEGER NOT NULL DEFAULT 0, last_remind_ts REAL,
  snooze_until REAL, taken_ts REAL, method TEXT, confidence REAL, verdict TEXT, evidence TEXT,
  missed_notified INTEGER NOT NULL DEFAULT 0,
  UNIQUE(day, slot)
);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL, data TEXT
);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL, text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', played_ts REAL
);
CREATE TABLE IF NOT EXISTS settings (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL, title TEXT NOT NULL, text TEXT NOT NULL, kind TEXT NOT NULL,
  hooks TEXT NOT NULL, tried INTEGER NOT NULL DEFAULT 0
);
"""


def now():
    return time.time()


def fmt_hm(ts):
    return datetime.fromtimestamp(ts).strftime('%H:%M') if ts else ''


def today_str(ts=None):
    return datetime.fromtimestamp(ts or now()).strftime('%Y-%m-%d')


def _s(v, n=300):
    return '' if v is None else str(v).strip()[:n]


class Store:
    def __init__(self, data_dir):
        self.dir = data_dir
        for sub in ('photos', 'evidence', 'voice', 'clips'):
            os.makedirs(os.path.join(data_dir, sub), exist_ok=True)
        self.path = os.path.join(data_dir, 'yaoanxin.db')
        self.lock = threading.RLock()
        with self._conn() as c:
            c.executescript(SCHEMA)

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=10)
        c.row_factory = sqlite3.Row
        return c

    def q(self, sql, args=(), one=False):
        with self.lock, self._conn() as c:
            rows = c.execute(sql, args).fetchall()
            return (rows[0] if rows else None) if one else rows

    def x(self, sql, args=()):
        with self.lock, self._conn() as c:
            cur = c.execute(sql, args)
            c.commit()
            return cur.lastrowid

    # 设置
    def settings(self):
        s = json.loads(json.dumps(DEFAULT_SETTINGS))
        for r in self.q('SELECT k, v FROM settings'):
            try:
                s[r['k']] = json.loads(r['v'])
            except ValueError:
                pass
        return s

    def set_setting(self, k, v):
        self.x('INSERT INTO settings(k, v) VALUES(?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v',
               (k, json.dumps(v, ensure_ascii=False)))

    def event(self, kind, text, data=None):
        self.x('INSERT INTO events(ts, kind, text, data) VALUES(?,?,?,?)',
               (now(), kind, text, json.dumps(data, ensure_ascii=False) if data is not None else None))
        print(f'[event] {kind} {text}', flush=True)


# ---------------------------------------------------------------- 推送

class Notifier:
    """推送给家人。先存进 outbox 再发，发成功才删：断网、对方服务器出错、服务中途重启都不会丢，联网后按原顺序补发。
    极少数情况（对方收到了但回执丢了）会重复一条，宁可重复也不漏。"""

    def __init__(self, store):
        self.store = store
        self.sending = threading.Lock()       # 同一时间只有一个线程在发，保证顺序、不重复
        self.hold = {}                        # {url: 单调时钟}，这个时刻之前不再重试（不用系统时间，联网校时会跳）

    def send(self, title, text, kind='notify'):
        hooks = [{'type': (h.get('type') or 'json').lower(), 'url': h.get('url') or ''}
                 for h in self.store.settings().get('webhooks') or []]
        hooks = [h for h in hooks if h['url'].startswith(('https://', 'http://'))]
        if not hooks:
            self.store.event('notify', f'（未配置推送）{title}：{text}', {'sent': False})
            return
        self.store.x('INSERT INTO outbox(ts, title, text, kind, hooks) VALUES(?,?,?,?,?)',
                     (now(), title, text, kind, json.dumps(hooks, ensure_ascii=False)))
        self.kick(force=True)

    def kick(self, force=False):
        """后台发送。force：有新消息时立刻试一次；否则（定时调用）按 PUSH_RETRY_S 的间隔重试。"""
        if force or not self.sending.locked():
            threading.Thread(target=self.flush, args=(force,), daemon=True).start()

    def flush(self, force=False):
        with self.sending:
            rows = self.store.q('SELECT * FROM outbox ORDER BY id')
            if not rows:
                return
            valid = {h.get('url') for h in self.store.settings().get('webhooks') or []}
            down = set() if force else {u for u, t in self.hold.items() if time.monotonic() < t}
            sent = {}
            for row in rows:
                if max(sent.values(), default=0) >= PUSH_BATCH:
                    break                                 # 剩下的下一轮（20 秒后）接着发
                self._send_row(row, valid, down, sent)

    def _send_row(self, row, valid, down, sent):
        expired = now() - row['ts'] > PUSH_KEEP_S
        left, results, refused = [], [], False
        for h in json.loads(row['hooks']):
            typ, url = h['type'], h['url']
            if url not in valid:
                results.append(f'{typ}:地址已删除')
            elif expired:
                results.append(f'{typ}:过期')
            elif url in down:                             # 前面的还没发出去，后面的排队，保持顺序
                left.append(h)
            else:
                state, info = self._deliver(typ, url, row)
                results.append(f'{typ}:{info}')
                if state == 'retry' and row['kind'] != 'test':
                    left.append(h)
                    down.add(url)
                    self.hold[url] = time.monotonic() + PUSH_RETRY_S
                else:
                    refused = refused or state != 'ok'
                    self.hold.pop(url, None)
                    sent[url] = sent.get(url, 0) + 1
        if left:
            self.store.x('UPDATE outbox SET hooks=?, tried=1 WHERE id=?', (json.dumps(left, ensure_ascii=False), row['id']))
        else:
            self.store.x('DELETE FROM outbox WHERE id=?', (row['id'],))
        # 记录：第一次尝试记一条；补发成功或放弃时再记一条；中间的重试不刷屏
        line = f'{row["title"]}：{row["text"]}'
        bad = '没发出去，请检查推送设置'
        if not row['tried']:
            tip = '（没发出去，联网后自动补发）' if left else f'（{bad}）' if refused else ''
            self.store.event('notify', tip + line, {'sent': not left and not refused, 'results': results})
        elif not left:
            what = '超过 24 小时没发出去，不再补发' if expired else bad if refused else '已补发'
            self.store.event('notify', f'（{what}）{fmt_hm(row["ts"])} 的消息：{row["title"]}',
                             {'sent': not expired and not refused, 'results': results})

    def _deliver(self, typ, url, row):
        """发一次。返回 (ok | retry | fail, 说明)：网络问题和对方服务器出错值得重试；地址错、被拒绝重试也没用。"""
        title, text = row['title'], row['text']
        if now() - row['ts'] > 120:                       # 补发的写清原来的时间，免得家人以为是刚发生的
            day = '' if today_str(row['ts']) == today_str() else today_str(row['ts'])[5:] + ' '
            text += f'\n（{day}{fmt_hm(row["ts"])} 的消息，当时没发出去，现在补发）'
        try:
            full = f'【药安心】{title}\n{text}'
            if typ == 'feishu':
                body, u = {'msg_type': 'text', 'content': {'text': full}}, url
            elif typ in ('wecom', 'dingtalk'):
                body, u = {'msgtype': 'text', 'text': {'content': full}}, url
            elif typ == 'serverchan':
                body, u = None, url + ('&' if '?' in url else '?') + urllib.parse.urlencode(
                    {'title': '药安心：' + title, 'desp': text})
            else:
                body, u = {'title': title, 'text': text, 'kind': row['kind'], 'ts': int(row['ts'])}, url
            data = json.dumps(body, ensure_ascii=False).encode('utf-8') if body is not None else None
            req = urllib.request.Request(u, data=data, method='POST' if data else 'GET',
                                         headers={'Content-Type': 'application/json'})
            with urllib.request.urlopen(req, timeout=10) as r:
                return 'ok', r.status
        except urllib.error.HTTPError as e:
            return ('retry' if e.code >= 500 or e.code in (408, 429) else 'fail'), f'失败 {e.code}'
        except ValueError as e:
            return 'fail', f'失败 {type(e).__name__}'
        except Exception as e:  # noqa: BLE001
            return 'retry', f'失败 {type(e).__name__}'


# ---------------------------------------------------------------- 业务

class Meds:
    def __init__(self, store, notifier):
        self.db = store
        self.notify = notifier

    # ---- 药品 ----
    def medicine_dict(self, r):
        d = dict(r)
        for k in ('slots', 'warnings', 'uncertain', 'checks'):
            try:
                d[k] = json.loads(d.get(k) or '[]')
            except ValueError:
                d[k] = []
        d['created'] = datetime.fromtimestamp(d['created_ts']).strftime('%m-%d %H:%M')
        return d

    def medicines(self, status=None):
        if status:
            rows = self.db.q('SELECT * FROM medicines WHERE status=? ORDER BY id', (status,))
        else:
            rows = self.db.q("SELECT * FROM medicines WHERE status!='deleted' ORDER BY "
                             "CASE status WHEN 'pending' THEN 0 WHEN 'active' THEN 1 ELSE 2 END, id")
        return [self.medicine_dict(r) for r in rows]

    def add_medicine(self, a):
        """认药结果入库：默认待家属确认（status=pending），确认后才会提醒。"""
        info = a.get('info') or a
        name = _s(info.get('name'), 60)
        if not name:
            raise ValueError('缺少药名')
        photo = ''
        if a.get('photo_b64'):
            photo = f'med_{int(now() * 1000)}.jpg'
            with open(os.path.join(self.db.dir, 'photos', photo), 'wb') as f:
                f.write(base64.b64decode(a['photo_b64']))
        slots = [s for s in (info.get('slots') or []) if s in SLOTS]
        timing = info.get('timing') if info.get('timing') in TIMINGS else '不限'
        status = 'active' if a.get('auto_confirm') else 'pending'
        # 同一种药重复拍：已在提醒的不再新增；还在待确认的用新照片覆盖那一张，不让家属看到一排重复卡片
        same = self.db.q("SELECT id, status FROM medicines WHERE name=? AND status IN ('pending','active')"
                         " ORDER BY status='active' DESC, id DESC LIMIT 1", (name,), one=True)
        if same and same['status'] == 'active' and status == 'pending':
            self.db.event('med_dup', f'又拍了一次「{name}」，已经在提醒列表里，没有重复添加', {'id': same['id']})
            return {'ok': True, 'id': same['id'], 'status': 'active', 'duplicate': True}
        if same and same['status'] == 'pending':
            self.db.x('UPDATE medicines SET brand=?, spec=?, dose=?, times_per_day=?, timing=?, slots=?, usage_text=?,'
                      ' warnings=?, uncertain=?, ocr_text=?, jev=?, checks=?, confidence=?, photo=?, created_ts=?'
                      ' WHERE id=?',
                      (_s(info.get('brand'), 60), _s(info.get('spec'), 60), _s(info.get('dose'), 40),
                       info.get('times_per_day'), timing, json.dumps(slots, ensure_ascii=False),
                       _s(info.get('usage_text'), 500), json.dumps(info.get('warnings') or [], ensure_ascii=False),
                       json.dumps(info.get('uncertain') or [], ensure_ascii=False), _s(a.get('ocr_text'), 4000),
                       a.get('jev'), json.dumps(a.get('checks') or [], ensure_ascii=False), _s(a.get('confidence'), 10),
                       photo, now(), same['id']))
            self.db.event('med_rescanned', f'重新拍了「{name}」，更新了待确认的那一张', {'id': same['id']})
            return {'ok': True, 'id': same['id'], 'status': 'pending', 'updated': True}
        mid = self.db.x(
            'INSERT INTO medicines(name, brand, spec, dose, times_per_day, timing, slots, usage_text, warnings, uncertain,'
            ' ocr_text, jev, checks, confidence, photo, source, status, created_ts, confirmed_ts)'
            ' VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (name, _s(info.get('brand'), 60), _s(info.get('spec'), 60), _s(info.get('dose'), 40),
             info.get('times_per_day'), timing, json.dumps(slots, ensure_ascii=False), _s(info.get('usage_text'), 500),
             json.dumps(info.get('warnings') or [], ensure_ascii=False),
             json.dumps(info.get('uncertain') or [], ensure_ascii=False), _s(a.get('ocr_text'), 4000),
             a.get('jev'), json.dumps(a.get('checks') or [], ensure_ascii=False), _s(a.get('confidence'), 10),
             photo, _s(a.get('source') or 'camera', 20), status, now(), now() if status == 'active' else None))
        fj = [f"{c['field']} {c['jev']:.2f}" for c in (a.get('checks') or [])
              if isinstance(c, dict) and isinstance(c.get('jev'), (int, float))]
        conf_s = f'，OCR-Jev 逐行校验：{"，".join(fj)}' if fj else ''
        self.db.event('med_added', f'认药：{name}（{info.get("dose") or "用量待定"}，'
                                   f'{"/".join(slots) or "时段待定"}）{conf_s}', {'id': mid})
        if status == 'pending':
            self.notify.send('有新药待确认', f'刚识别了「{name}」：每次{info.get("dose") or "?"}，'
                                             f'{"、".join(slots) or "时段未定"}。请打开看板核对后确认，确认后才会提醒。')
        self.refresh_today()
        return {'ok': True, 'id': mid, 'status': status}

    def update_medicine(self, mid, a, confirm=False):
        r = self.db.q('SELECT * FROM medicines WHERE id=?', (mid,), one=True)
        if not r:
            raise ValueError(f'没有第{mid}号药')
        fields = {}
        for k, n in (('name', 60), ('brand', 60), ('spec', 60), ('dose', 40), ('usage_text', 500), ('note', 200)):
            if k in a:
                fields[k] = _s(a[k], n)
        if 'timing' in a and a['timing'] in TIMINGS:
            fields['timing'] = a['timing']
        if 'slots' in a:
            fields['slots'] = json.dumps([s for s in a['slots'] if s in SLOTS], ensure_ascii=False)
        if 'warnings' in a:
            fields['warnings'] = json.dumps([_s(w, 40) for w in a['warnings'] if _s(w)], ensure_ascii=False)
        was_active = r['status'] == 'active'
        if confirm and not was_active:                 # 重复点"确认"不重复记录
            fields['status'] = 'active'
            fields['confirmed_ts'] = now()
        if 'status' in a and a['status'] in ('active', 'stopped', 'deleted'):
            fields['status'] = a['status']
        if fields:
            sets = ', '.join(f'{k}=?' for k in fields)
            self.db.x(f'UPDATE medicines SET {sets} WHERE id=?', (*fields.values(), mid))
        m = self.medicine_dict(self.db.q('SELECT * FROM medicines WHERE id=?', (mid,), one=True))
        if confirm and not was_active:
            self.db.event('med_confirmed', f'家属确认：{m["name"]} 每次{m["dose"]}，{"/".join(m["slots"])}', {'id': mid})
        elif fields.get('status') in ('stopped', 'deleted'):
            self.db.event('med_stopped', f'停用：{m["name"]}', {'id': mid})
        self.refresh_today()
        return {'ok': True, 'medicine': m}

    # ---- 每日服药任务 ----
    def slot_due(self, day, slot, st=None):
        st = st or self.db.settings()
        hm = (st.get('slot_times') or {}).get(slot) or DEFAULT_SETTINGS['slot_times'][slot]
        return datetime.strptime(f'{day} {hm}', '%Y-%m-%d %H:%M').timestamp()

    def refresh_today(self, day=None):
        """按生效药品生成 / 更新当天各时段的服药任务（已完成的任务不动）。"""
        day = day or today_str()
        st = self.db.settings()
        by_slot = {s: [] for s in SLOTS}
        for m in self.medicines('active'):
            for s in m['slots']:
                if s in by_slot:
                    by_slot[s].append({'id': m['id'], 'name': m['name'], 'dose': m['dose'], 'timing': m['timing']})
        with self.db.lock:
            for slot in SLOTS:
                meds = by_slot[slot]
                row = self.db.q('SELECT * FROM doses WHERE day=? AND slot=?', (day, slot), one=True)
                if row and row['status'] not in ('pending', 'reminding'):
                    continue
                if not meds:
                    if row:
                        self.db.x('DELETE FROM doses WHERE id=?', (row['id'],))
                    continue
                due = self.slot_due(day, slot, st)
                if not row and now() > due + int(st['missed_after_min']) * 60:
                    continue
                if row:
                    self.db.x('UPDATE doses SET meds=?, due_ts=? WHERE id=?',
                              (json.dumps(meds, ensure_ascii=False), due, row['id']))
                else:
                    self.db.x('INSERT INTO doses(day, slot, due_ts, meds) VALUES(?,?,?,?)',
                              (day, slot, due, json.dumps(meds, ensure_ascii=False)))

    def dose_dict(self, r):
        d = dict(r)
        d['meds'] = json.loads(d['meds'])
        d['verdict'] = json.loads(d['verdict']) if d.get('verdict') else None
        d['due'] = fmt_hm(d['due_ts'])
        d['taken'] = fmt_hm(d['taken_ts'])
        d['order'] = SLOTS.index(d['slot']) if d['slot'] in SLOTS else 9
        return d

    def doses(self, day=None):
        rows = self.db.q('SELECT * FROM doses WHERE day=? ORDER BY due_ts', (day or today_str(),))
        return [self.dose_dict(r) for r in rows]

    def due_now(self):
        """该由首页应用提醒的任务：到点、未完成、不在稍后提醒期内、间隔够了、次数没超。"""
        st = self.db.settings()
        t = now()
        out = []
        for d in self.doses():
            if d['status'] not in ('pending', 'reminding') or t < d['due_ts']:
                continue
            if d['snooze_until'] and t < d['snooze_until']:
                continue
            if d['remind_count'] >= int(st['remind_max']):
                continue
            if d['last_remind_ts'] and t - d['last_remind_ts'] < int(st['remind_repeat_min']) * 60:
                continue
            out.append(d)
        return out

    def find_dose(self, slot=None, dose_id=None):
        """找"现在这一顿"：指定 id / 时段；否则取离现在最近、未吃、在可吃窗口内的那顿。"""
        if dose_id:
            r = self.db.q('SELECT * FROM doses WHERE id=?', (dose_id,), one=True)
            return self.dose_dict(r) if r else None
        ds = self.doses()
        if slot:
            for d in ds:
                if d['slot'] == slot:
                    return d
            return None
        st = self.db.settings()
        t = now()
        early = int(st['early_window_min']) * 60
        cand = [d for d in ds if d['status'] in ('pending', 'reminding', 'missed')
                and d['due_ts'] - early <= t <= d['due_ts'] + 6 * 3600]
        if not cand:
            return None
        return min(cand, key=lambda d: abs(t - d['due_ts']))

    def mark_reminded(self, dose_id):
        self.db.x("UPDATE doses SET remind_count=remind_count+1, last_remind_ts=?, status='reminding' "
                  "WHERE id=? AND status IN ('pending','reminding')", (now(), dose_id))
        d = self.find_dose(dose_id=dose_id)
        if d:
            self.db.event('remind', f'{SLOT_NAMES[d["slot"]]}的药第{d["remind_count"]}次提醒：'
                                    + '、'.join(m['name'] for m in d['meds']), {'dose': dose_id})
        return {'ok': True}

    def snooze(self, dose_id, minutes):
        minutes = max(1, min(int(minutes or 10), 60))
        self.db.x('UPDATE doses SET snooze_until=? WHERE id=?', (now() + minutes * 60, dose_id))
        self.db.event('snooze', f'老人选择{minutes}分钟后再提醒', {'dose': dose_id})
        return {'ok': True, 'message': f'好的，{minutes}分钟后再提醒。'}

    def mark_taken(self, a):
        """记录吃药。防重复：这一顿已经吃过会如实告知，不重复记录。"""
        d = self.find_dose(slot=a.get('slot') if a.get('slot') in SLOTS else None, dose_id=a.get('dose_id'))
        if not d:
            return {'ok': False, 'message': '现在没有需要吃的药。下一顿：' + self.next_text()}
        if d['status'] == 'taken':
            return {'ok': True, 'already': True, 'dose_id': d['id'],
                    'message': f'{SLOT_NAMES[d["slot"]]}的药{d["taken"]}已经吃过了，不要重复吃。'}
        method = _s(a.get('method') or 'voice', 20)
        conf = a.get('confidence')
        evidence = ''
        if a.get('evidence_b64'):
            evidence = f'dose{d["id"]}_{int(now())}.jpg'
            with open(os.path.join(self.db.dir, 'evidence', evidence), 'wb') as f:
                f.write(base64.b64decode(a['evidence_b64']))
        verdict = a.get('verdict')
        self.db.x("UPDATE doses SET status='taken', taken_ts=?, method=?, confidence=?, verdict=?, evidence=? "
                  "WHERE id=?", (now(), method, conf, json.dumps(verdict, ensure_ascii=False) if verdict else None,
                                evidence, d['id']))
        names = '、'.join(m['name'] for m in d['meds'])
        how = {'vision': '摄像头确认', 'button': '老人按键确认', 'voice': '老人口头确认', 'family': '家属标记',
               'lid': '药盒开盖'}.get(method, method)
        late = int((now() - d['due_ts']) // 60)
        when = f'晚了{late}分钟' if late > 10 else '按时'
        reason = (verdict or {}).get('reason') if isinstance(verdict, dict) else ''
        self.db.event('taken', f'{SLOT_NAMES[d["slot"]]}的药已吃（{how}，{when}）：{names}' + (f'。依据：{reason}' if reason else ''),
                      {'dose': d['id'], 'method': method, 'confidence': conf})
        st = self.db.settings()
        if st.get('notify_taken'):
            self.notify.send(f'{SLOT_NAMES[d["slot"]]}的药吃了', f'{fmt_hm(now())} {how}，{when}：{names}'
                                                   + (f'\n依据：{reason}' if reason else ''), 'taken')
        return {'ok': True, 'dose_id': d['id'], 'message': f'记下了，{SLOT_NAMES[d["slot"]]}的药吃好了。'}

    def tick(self):
        """调度：每 20 秒一次。生成当天任务、判漏服、发日报。"""
        self.refresh_today()
        st = self.db.settings()
        t = now()
        for d in self.doses():
            if d['status'] in ('pending', 'reminding') and t > d['due_ts'] + int(st['missed_after_min']) * 60:
                self.db.x("UPDATE doses SET status='missed' WHERE id=?", (d['id'],))
                names = '、'.join(m['name'] for m in d['meds'])
                self.db.event('missed', f'{SLOT_NAMES[d["slot"]]}的药（{d["due"]}）超过{st["missed_after_min"]}分钟没确认：{names}',
                              {'dose': d['id']})
            if d['status'] == 'missed' and not d['missed_notified']:
                self.db.x('UPDATE doses SET missed_notified=1 WHERE id=?', (d['id'],))
                said = (f'已提醒{d["remind_count"]}次' if d['remind_count']
                        else '设备没有播出提醒（药安心界面可能没有打开）')
                self.notify.send('可能漏服', f'{SLOT_NAMES[d["slot"]]}的药（应在{d["due"]}吃）{said}，'
                                            f'还没有确认吃下：' + '、'.join(m['name'] for m in d['meds'])
                                 + '。建议打个电话问问。', 'missed')
        rt = st.get('daily_report_time') or '21:00'
        key = 'report_sent_' + today_str()
        if datetime.now().strftime('%H:%M') >= rt and not st.get(key):
            self.db.set_setting(key, True)
            rep = self.report(1)
            self.notify.send('今日服药小结', rep['message'], 'report')
        self.notify.kick()                                # 之前没发出去的推送，联网后补发

    # ---- 查询 / 报告 ----
    def next_text(self):
        t = now()
        for d in self.doses():
            if d['status'] in ('pending', 'reminding') and d['due_ts'] > t:
                return f'{d["slot"]} {d["due"]}：' + '、'.join(f'{m["name"]}{m["dose"]}' for m in d['meds'])
        meds = self.medicines('active')
        if not meds:
            return '还没有在吃的药'
        used = {x for m in meds for x in (m.get('slots') or [])}
        times = self.db.settings().get('slot_times') or {}
        for slot in SLOTS:
            if slot in used:
                return f'今天的药都安排完了，明天{SLOT_NAMES[slot]} {times.get(slot, "")}'.rstrip()
        return '今天的药都安排完了'

    def adherence(self, days=7):
        out = []
        for i in range(days - 1, -1, -1):
            day = today_str(now() - i * 86400)
            rows = self.db.q('SELECT status, due_ts, taken_ts FROM doses WHERE day=?', (day,))
            past = [r for r in rows if r['status'] in ('taken', 'missed') or (r['due_ts'] < now() - 3600)]
            taken = sum(1 for r in rows if r['status'] == 'taken')
            ontime = sum(1 for r in rows if r['status'] == 'taken' and r['taken_ts'] and r['taken_ts'] - r['due_ts'] <= 1800)
            out.append({'day': day[5:], 'planned': len(rows), 'due': len(past), 'taken': taken, 'ontime': ontime,
                        'missed': sum(1 for r in rows if r['status'] == 'missed')})
        due = sum(d['due'] for d in out)
        rate = round(100 * sum(d['taken'] for d in out) / due) if due else None
        return {'days': out, 'rate': rate}

    def report(self, days=1):
        ds = self.doses()
        taken = [d for d in ds if d['status'] == 'taken']
        missed = [d for d in ds if d['status'] == 'missed']
        parts = [f'今天计划{len(ds)}顿，已吃{len(taken)}顿']
        if missed:
            parts.append('漏了：' + '、'.join(f'{d["slot"]}（{d["due"]}）' for d in missed))
        late = [d for d in taken if d['taken_ts'] - d['due_ts'] > 1800]
        if late:
            parts.append('晚吃：' + '、'.join(f'{d["slot"]}晚{int((d["taken_ts"] - d["due_ts"]) // 60)}分钟' for d in late))
        sym = self.db.q("SELECT text FROM events WHERE kind='symptom' AND ts>=?", (now() - days * 86400,))
        if sym:
            parts.append('身体情况：' + '；'.join(r['text'] for r in sym[-3:]))
        a7 = self.adherence(7)
        if a7['rate'] is not None:
            parts.append(f'近7天服药率{a7["rate"]}%')
        return {'ok': True, 'message': '，'.join(parts) + '。', 'adherence': a7}

    def summary(self):
        st = self.db.settings()
        ev = [dict(r) for r in self.db.q('SELECT * FROM events ORDER BY id DESC LIMIT 60')]
        for e in ev:
            e['time'] = datetime.fromtimestamp(e['ts']).strftime('%m-%d %H:%M')
            e.pop('data', None)
        msgs = [dict(r) for r in self.db.q('SELECT * FROM messages ORDER BY id DESC LIMIT 10')]
        for m in msgs:
            m['time'] = datetime.fromtimestamp(m['ts']).strftime('%m-%d %H:%M')
        safe = {k: v for k, v in st.items() if not k.startswith('report_sent_')}
        safe['webhooks'] = [{'type': h.get('type'), 'url': mask_url(h.get('url', ''))} for h in st.get('webhooks') or []]
        safe['has_voice'] = bool(st.get('voice_ref') and os.path.exists(st['voice_ref']))
        return {'now': datetime.now().strftime('%Y-%m-%d %H:%M'), 'today': self.doses(),
                'medicines': self.medicines(), 'events': ev, 'messages': msgs, 'settings': safe,
                'adherence': self.adherence(7), 'next': self.next_text()}

    # ---- 留言 ----
    def add_message(self, text):
        text = _s(text, 200)
        if not text:
            raise ValueError('留言不能为空')
        mid = self.db.x('INSERT INTO messages(ts, text) VALUES(?,?)', (now(), text))
        self.db.event('message', f'家人留言：{text}', {'id': mid})
        return {'ok': True, 'id': mid}


def mask_url(u):
    return re.sub(r'([A-Za-z0-9_\-]{6})[A-Za-z0-9_\-]{6,}', r'\1***', u)


# ---------------------------------------------------------------- Harness 工具（o5 开通后用）

class Tools:
    """POST /tools/<name>：Harness 把模型生成的参数以 JSON POST 过来，响应正文回填给模型。"""

    def __init__(self, meds: Meds):
        self.m = meds

    def get_today_plan(self, a):
        ds = self.m.doses()
        if not ds:
            return {'ok': True, 'message': '今天没有安排吃药。'}
        st_map = {'taken': '已吃', 'missed': '漏服', 'pending': '未到点', 'reminding': '该吃了还没吃', 'skipped': '跳过'}
        items = [{'slot': d['slot'], 'time': d['due'], 'status': st_map.get(d['status'], d['status']),
                  'taken_at': d['taken'], 'meds': [f'{x["name"]} {x["dose"]}（{x["timing"]}）' for x in d['meds']]}
                 for d in ds]
        return {'ok': True, 'items': items, 'next': self.m.next_text(),
                'message': '回答时先说现在该不该吃药，已经吃过的要明确说"已经吃过了，不要重复吃"。'}

    def mark_taken(self, a):
        a = dict(a)
        a.setdefault('method', 'voice')
        return self.m.mark_taken(a)

    def get_medicine_info(self, a):
        name = _s(a.get('name'), 40)
        meds = self.m.medicines('active')
        if name:
            meds = [x for x in meds if name in x['name'] or (x['brand'] and name in x['brand'])] or meds
        items = [{'name': x['name'], 'dose': x['dose'], 'timing': x['timing'], 'slots': x['slots'],
                  'usage': x['usage_text'][:120], 'warnings': x['warnings']} for x in meds]
        return {'ok': True, 'items': items,
                'message': '只转述说明书内容；涉及加量、减量、停药、换药，一律请老人问医生或家人。'}

    def report_symptom(self, a):
        text = _s(a.get('text'), 200)
        if not text:
            return {'ok': False, 'message': '缺少 text'}
        sev = _s(a.get('severity'), 10) or '一般'
        self.m.db.event('symptom', f'{text}（{sev}）')
        if sev in ('严重', '紧急') or any(k in text for k in ('胸痛', '胸闷', '晕倒', '摔', '喘不上', '说不出话')):
            self.m.notify.send('身体不适（请尽快联系）', text, 'symptom')
            return {'ok': True, 'message': '已经通知家里人。如果很难受，请马上打 120。'}
        return {'ok': True, 'message': '记下了，晚上会告诉家里人。'}

    def notify_family(self, a):
        text = _s(a.get('message'), 200)
        if not text:
            return {'ok': False, 'message': '缺少 message'}
        self.m.notify.send('老人留言', text, 'elder_message')
        return {'ok': True, 'message': '已经发给家里人了。'}

    def snooze_reminder(self, a):
        d = self.m.find_dose(slot=a.get('slot') if a.get('slot') in SLOTS else None)
        if not d:
            return {'ok': False, 'message': '现在没有需要提醒的药。'}
        return self.m.snooze(d['id'], a.get('minutes') or 10)

    def get_adherence(self, a):
        try:
            days = max(1, min(int(a.get('days') or 7), 30))
        except (TypeError, ValueError):
            days = 7
        r = self.m.adherence(days)
        return {'ok': True, 'rate': r['rate'], 'days': r['days'], 'message': self.m.report(days)['message']}


TOOL_NAMES = ('get_today_plan', 'mark_taken', 'get_medicine_info', 'report_symptom', 'notify_family',
              'snooze_reminder', 'get_adherence')


# ---------------------------------------------------------------- HTTP

def make_handler(meds: Meds, tools: Tools):
    data_dir = meds.db.dir

    class H(BaseHTTPRequestHandler):
        server_version = 'YaoAnXin/0.1'

        def log_message(self, fmt, *args):
            if '/api/device/state' in (args[0] if args else ''):
                return                                    # 首页应用每几秒轮询一次，不刷屏
            print('[%s] %s' % (datetime.now().strftime('%H:%M:%S'), fmt % args), flush=True)

        def _send(self, code, body, ctype='application/json; charset=utf-8', cache=False):
            if not isinstance(body, (bytes, bytearray)):
                body = json.dumps(body, ensure_ascii=False).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            if not cache:
                self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(body)

        def _json(self):
            n = int(self.headers.get('Content-Length') or 0)
            if n > MAX_BODY:
                raise ValueError('请求太大')
            raw = self.rfile.read(n) if n else b'{}'
            a = json.loads(raw.decode('utf-8') or '{}')
            return a if isinstance(a, dict) else {}

        def _file(self, sub, name, ctype):
            name = os.path.basename(urllib.parse.unquote(name))
            path = os.path.join(data_dir, sub, name)
            if not name or not os.path.isfile(path):
                return self._send(404, {'ok': False})
            with open(path, 'rb') as f:
                self._send(200, f.read(), ctype, cache=True)

        def do_GET(self):
            p = urllib.parse.urlsplit(self.path).path
            if p in ('/', '/index.html'):
                with open(os.path.join(HERE, 'dashboard.html'), 'rb') as f:
                    return self._send(200, f.read(), 'text/html; charset=utf-8')
            if p == '/api/summary':
                return self._send(200, meds.summary())
            if p == '/api/device/state':
                st = meds.db.settings()
                msgs = [dict(r) for r in meds.db.q("SELECT id, text FROM messages WHERE status='pending' ORDER BY id")]
                return self._send(200, {
                    'now': now(), 'today': meds.doses(), 'due': meds.due_now(), 'next': meds.next_text(),
                    'messages': msgs, 'pending_meds': len(meds.medicines('pending')),
                    'active_meds': len(meds.medicines('active')),
                    'settings': {k: st.get(k) for k in ('elder_call', 'family_name', 'voice_ref', 'voice_ref_text',
                                                        'voice_style', 'slot_times', 'save_clips')}})
            if p == '/api/medicines':
                return self._send(200, {'ok': True, 'items': meds.medicines()})
            if p == '/api/report':
                return self._send(200, meds.report(7))
            if p.startswith('/photos/'):
                return self._file('photos', p[8:], 'image/jpeg')
            if p.startswith('/evidence/'):
                return self._file('evidence', p[10:], 'image/jpeg')
            if p == '/health':
                return self._send(200, {'ok': True})
            self._send(404, {'ok': False, 'message': 'not found'})

        def do_POST(self):
            p = urllib.parse.urlsplit(self.path).path
            try:
                a = self._json()
            except ValueError as e:
                return self._send(400, {'ok': False, 'message': f'参数不是合法 JSON：{e}'})
            try:
                res = self._route(p, a)
            except ValueError as e:
                res = {'ok': False, 'message': str(e)}
            except Exception as e:  # noqa: BLE001  出错要告诉调用方，不能让 Harness 等到超时
                traceback.print_exc()
                res = {'ok': False, 'message': f'服务出错：{e}'}
            if res is None:
                return self._send(404, {'ok': False, 'message': f'未知接口 {p}'})
            body = json.dumps(res, ensure_ascii=False)
            if p.startswith('/tools/') and len(body) > MAX_TOOL_CHARS:
                body = body[:MAX_TOOL_CHARS]
            self._send(200, body.encode('utf-8'))

        def _route(self, p, a):
            m = re.fullmatch(r'/tools/([a-z_]+)', p)
            if m:
                if m.group(1) not in TOOL_NAMES:
                    return None
                print(f'[tool] {m.group(1)} {json.dumps(a, ensure_ascii=False)[:300]}', flush=True)
                return getattr(tools, m.group(1))(a)
            if p == '/api/medicines':
                return meds.add_medicine(a)
            m = re.fullmatch(r'/api/medicines/(\d+)(/confirm)?', p)
            if m:
                return meds.update_medicine(int(m.group(1)), a, confirm=bool(m.group(2)))
            m = re.fullmatch(r'/api/dose/(\d+)/(reminded|taken|snooze|family_taken)', p)
            if m:
                did, op = int(m.group(1)), m.group(2)
                if op == 'reminded':
                    return meds.mark_reminded(did)
                if op == 'snooze':
                    return meds.snooze(did, a.get('minutes'))
                a = dict(a, dose_id=did)
                if op == 'family_taken':
                    a['method'] = 'family'
                return meds.mark_taken(a)
            if p == '/api/messages':
                return meds.add_message(a.get('text'))
            m = re.fullmatch(r'/api/messages/(\d+)/played', p)
            if m:
                meds.db.x("UPDATE messages SET status='played', played_ts=? WHERE id=?", (now(), int(m.group(1))))
                meds.db.event('message_played', '留言已在设备上播放', {'id': int(m.group(1))})
                return {'ok': True}
            if p == '/api/event':
                kind = _s(a.get('kind'), 20) or 'note'
                meds.db.event(kind, _s(a.get('text'), 500), a.get('data'))
                if a.get('notify'):
                    meds.notify.send(_s(a.get('title') or '设备消息', 40), _s(a.get('text'), 500), kind)
                return {'ok': True}
            if p == '/api/settings':
                return self._settings(a)
            if p == '/api/voice':
                return self._voice(a)
            if p == '/api/test_notify':
                meds.notify.send('测试推送', '这是一条测试消息，收到说明推送配置正确。', 'test')
                return {'ok': True, 'message': '已发送，看看群里有没有收到'}
            return None

        def _settings(self, a):
            st = meds.db.settings()
            for k in ('elder_call', 'family_name', 'voice_style', 'voice_ref_text', 'daily_report_time'):
                if k in a:
                    meds.db.set_setting(k, _s(a[k], 60))
            for k in ('remind_repeat_min', 'remind_max', 'missed_after_min', 'early_window_min'):
                if k in a:
                    meds.db.set_setting(k, max(1, min(int(a[k]), 600)))
            for k in ('notify_taken', 'save_clips'):
                if k in a:
                    meds.db.set_setting(k, bool(a[k]))
            if 'slot_times' in a:
                cur = dict(st['slot_times'])
                for s, v in (a['slot_times'] or {}).items():
                    if s in SLOTS and re.fullmatch(r'\d{2}:\d{2}', v or ''):
                        cur[s] = v
                meds.db.set_setting('slot_times', cur)
            if 'webhooks' in a:
                hooks = []
                for h in a['webhooks'] or []:
                    url = _s(h.get('url'), 500)
                    if '***' in url:                      # 看板回传的是打码后的地址：保留原值
                        old = [o for o in st.get('webhooks') or [] if mask_url(o.get('url', '')) == url]
                        url = old[0]['url'] if old else ''
                    if url.startswith(('https://', 'http://')):
                        hooks.append({'type': _s(h.get('type'), 20) or 'json', 'url': url})
                meds.db.set_setting('webhooks', hooks)
            meds.refresh_today()
            meds.db.event('settings', '修改了设置')
            return {'ok': True}

        def _voice(self, a):
            """上传家人声音参考 WAV（base64）。手机录音多是 m4a，需要先转成 wav；也可以在设备上直接录。"""
            raw = base64.b64decode(a.get('wav_b64') or '')
            if not raw.startswith(b'RIFF') or raw[8:12] != b'WAVE':
                raise ValueError('请上传 WAV 格式（手机录音一般是 m4a，可在设备上用「录家人声音」直接录）')
            path = os.path.join(data_dir, 'voice', 'family_ref.wav')
            with open(path, 'wb') as f:
                f.write(raw)
            meds.db.set_setting('voice_ref', path)
            if 'text' in a:
                meds.db.set_setting('voice_ref_text', _s(a['text'], 120))
            meds.db.event('voice', '更新了家人声音')
            return {'ok': True}

    return H


def scheduler(meds, stop):
    while not stop.is_set():
        try:
            meds.tick()
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        stop.wait(20)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--host', default='0.0.0.0')
    ap.add_argument('--port', type=int, default=8100)
    ap.add_argument('--data', default='/root/yaoanxin/data')
    a = ap.parse_args()
    store = Store(a.data)
    meds = Meds(store, Notifier(store))
    meds.refresh_today()
    stop = threading.Event()
    threading.Thread(target=scheduler, args=(meds, stop), daemon=True).start()
    srv = ThreadingHTTPServer((a.host, a.port), make_handler(meds, Tools(meds)))
    print(f'药安心服务已启动: http://{a.host}:{a.port}  数据目录 {a.data}', flush=True)
    try:
        srv.serve_forever()
    finally:
        stop.set()


if __name__ == '__main__':
    main()
