"""药安心 —— 松果CAM 首页应用（老人那一端）。

首页：今天四顿药的完成情况、下一顿吃什么，四个大按钮：认新药 / 我吃药了 / 聊一聊 / 录家人声音。
后台每 3 秒问一次板上服务（127.0.0.1:8100）：到点了就进入提醒流程，有家人留言就用家人的声音念出来。

  到点提醒：药盒对应格 LED 闪烁 + VoxCPM2 用家人克隆的声音提醒
           → 摄像头 + NPU 手部检测看着老人吃药，动作结束自动截取关键帧
           → MiniCPM-V-4.7 判断"取药 → 入口 → 喝水"，确认后记录并推送给家人（附证据照片）
  认新药：  1280×960 拍药盒 → MiniCPM-OCR 读字 → OCR-Jev 校验 → MiniCPM5-15B 整理 → 规则核对
           → 念给老人听，发给家人在手机上确认（确认后才提醒）
  我吃药了：先查这顿是不是已经吃过（防重复服药），没吃过就同样看着确认
  聊一聊：  MiniCPM-o 4.5 实时音视频，带今天的用药情况；结束后 MiniCPM5-15B 用 Function Call 补记吃药 / 不适 / 带话
"""
import asyncio
import base64
import hashlib
import json
import logging
import os
import sys
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from maix import app, audio, display, image, touchscreen  # noqa: E402

from device.cam2_audio import PUT_BYTES, ContinuousRecorder, DrainingSpeaker, float24_to_cam2, pcm16_to_float16k, wav_pcm24  # noqa: E402,E501
from device.ota_integration import busy_guard, mark_started  # noqa: E402
from device.o5_vendor import camera_feed  # noqa: E402
from device.o5_vendor.audio_io import AudioIO  # noqa: E402
from device.o5_vendor.camera_feed import CameraFeed  # noqa: E402
from map_demos.config import credentials, has_credentials  # noqa: E402
from map_demos.realtime import RealtimeSession, open_realtime  # noqa: E402

import companion  # noqa: E402
import mapclient as mc  # noqa: E402
import npu_ocr  # noqa: E402
import pipeline  # noqa: E402
from gpio_box import PillBox  # noqa: E402
from watcher import Watcher  # noqa: E402

FONT = '/maixapp/share/font/SourceHanSansCN-Regular.otf'
DATA = Path('/root/yaoanxin/data')
SERVICE = 'http://127.0.0.1:8100'
VOLUME = 85
POLL_S = 3
SCAN_SIZE = (1280, 960)          # 认药拍照：RGB888 最大不能到 1920×1080，1280×960 实测小字清楚
CHAT_SIZE = (416, 312)           # 实时会话输入预算约 448²（官方 camera_feed 说明）
CHAT_MAX_S = 600
JUDGE_WAIT_S = 20                # 等 MiniCPM-V 判断的上限（平时约 1.4 秒）；断网时底层会重试好几分钟，不能让老人干等
SPEAK_WAIT_S = 10                # 等语音合成的上限（平时约 0.5 秒，到点提醒一般已提前合成好）
SLOT_NAMES = {'早': '早上', '中': '中午', '晚': '晚上', '睡前': '睡前'}
SLOTS = ('早', '中', '晚', '睡前')
DEV_FLAG = DATA / '.dev'          # 开发用：存在时每秒存一张屏幕截图到 /tmp/yaoanxin_screen.jpg，并执行 .cmd 里的指令
DEV_CMD = DATA / '.cmd'           # 一行："tap x,y" 或按钮名（scan / took / chat / record / done / snooze / shoot / rec / ok / back）
SNAP = Path('/tmp/yaoanxin_screen.jpg')
COLLECT_FLAG = DATA / '.collect'    # 采集模式：存在时，没到点按「我吃药了」也会录一段并判断（做评测样本），不记服药
log = logging.getLogger('yaoanxin')


def C(r, g, b):
    return image.Color.from_rgb(r, g, b)


BG, CARD, FG, MUTED = C(16, 22, 30), C(36, 46, 60), C(250, 250, 246), C(150, 160, 170)
OK, WARN, BAD, ACCENT, DIM = C(46, 160, 110), C(226, 150, 40), C(206, 74, 68), C(31, 128, 138), C(60, 70, 82)


# ---------------------------------------------------------------- 板上服务

def svc(path, body=None, timeout=6):
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(SERVICE + path, data=data, method='POST' if data is not None else 'GET',
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode('utf-8'))
    except Exception as e:  # noqa: BLE001
        log.warning('板上服务 %s 不可用: %s', path, e)
        return None


def meds_line(d):
    return '、'.join(m['name'] for m in d['meds'])


def remind_text(d, call):
    parts = []
    for m in d['meds']:
        s = f'{m["name"]}{m["dose"]}'
        if m.get('timing') in ('饭前', '饭后', '空腹'):
            s += '，' + m['timing'] + '吃'
        parts.append(s)
    return (f'{call}，{SLOT_NAMES[d["slot"]]}该吃药了。这次吃' + '；'.join(parts)
            + '。吃完记得喝口水，我在这儿看着呢。')


def current_dose(state, early_min=90):
    """"现在这一顿"：离现在最近、在可吃窗口内的那顿（含已吃的，用来防重复服药）。"""
    t = time.time()
    ds = [d for d in (state or {}).get('today') or [] if d['due_ts'] - early_min * 60 <= t <= d['due_ts'] + 6 * 3600]
    if not ds:
        return None
    open_ = [d for d in ds if d['status'] != 'taken']
    pool = open_ or ds
    return min(pool, key=lambda d: abs(t - d['due_ts']))


def wrap(text, width_px, size):
    """按字宽粗略折行：中文约 1 个字号宽，ASCII 约半个。"""
    lines, cur, w = [], '', 0
    for ch in text:
        if ch == '\n':
            lines.append(cur)
            cur, w = '', 0
            continue
        cw = size if ord(ch) > 0x2000 else size * 0.55
        if w + cw > width_px and cur:
            lines.append(cur)
            cur, w = '', 0
        cur += ch
        w += cw
    if cur:
        lines.append(cur)
    return lines


class YaoAnXin:
    def __init__(self):
        logging.basicConfig(level=logging.INFO, stream=sys.stdout, force=True,
                            format='%(asctime)s %(name)s %(levelname)s %(message)s')
        DATA.mkdir(parents=True, exist_ok=True)
        try:                              # 应用的标准输出只在退出后才进 last_run.log，另存一份方便排障
            logf = DATA / 'app.log'
            if logf.exists() and logf.stat().st_size > 2 << 20:
                logf.replace(DATA / 'app.log.1')
            fh = logging.FileHandler(logf, encoding='utf-8')
            fh.setFormatter(logging.Formatter('%(asctime)s %(name)s %(levelname)s %(message)s'))
            logging.getLogger().addHandler(fh)
        except OSError:
            pass
        image.load_font('zh', FONT, size=22)
        image.load_font('zh30', FONT, size=30)
        image.load_font('zh40', FONT, size=40)
        image.load_font('zh56', FONT, size=56)
        image.set_default_font('zh')
        self.screen = display.Display()
        self.touch = touchscreen.TouchScreen()
        self.w, self.h = self.screen.width(), self.screen.height()
        self.canvas = image.Image(self.w, self.h, bg=BG)
        self.box = PillBox()
        self.cli = None
        self.state = None                 # 服务端最新状态
        self.page = 'home'                # home | remind | scan | chat | record | message | nobind
        self.status, self.detail = '', ''
        self.lines = []                   # 页面正文（结果卡片 / 留言内容）
        self.steps = []                   # 认药进度 [(文字, 颜色)]
        self.cur_dose = None
        self.preview = None
        self.preview_n = 0
        self.hands = 0
        self.task = None
        self.cancel = threading.Event()   # 退出 / 返回：中止当前流程
        self.halt = threading.Event()     # 打断正在播放的语音和正在进行的观察（返回、"等一会儿"）
        self.done = threading.Event()     # 老人点了"吃好了" / "拍照" / "录好了" / "结束聊天"
        self.snoozed = threading.Event()
        self.buttons = []
        self.pressed = False
        self.exit_requested = False
        self.last_view = None
        self.last_poll = 0.0
        self.tts_lock = threading.Lock()
        self.snap_t = 0.0
        self.flow_end = 0.0

    # ------------------------------------------------------------ 画面
    def text(self, x, y, s, color=FG, font='zh'):
        self.canvas.draw_string(int(x), int(y), s, color, font=font)

    def centered(self, y, s, color=FG, font='zh', size=22, x0=0, w=None):
        w = w or self.w
        try:
            tw = image.string_size(s, font=font).width()
        except Exception:  # noqa: BLE001
            tw = int(len(s) * size)
        self.text(x0 + max(4, (w - tw) // 2), y, s, color, font)

    def button(self, x, y, w, h, label, key, color=ACCENT, font='zh40', size=40):
        self.canvas.draw_rect(int(x), int(y), int(w), int(h), color, thickness=-1)
        self.centered(y + (h - size) // 2 - 2, label, FG, font, size, x0=x, w=w)
        self.buttons.append((x, y, w, h, key))

    def band(self, y, h, color=BG):
        self.canvas.draw_rect(0, int(y), self.w, int(h), color, thickness=-1)

    def paint(self):
        c = self.canvas
        self.buttons = []
        if self.preview is not None and self.page in ('remind', 'scan', 'chat'):
            c.draw_image(0, 0, self.preview)
        else:
            c.draw_rect(0, 0, self.w, self.h, BG, thickness=-1)
        getattr(self, 'paint_' + self.page)()
        # 标题栏
        if self.page in ('home', 'nobind'):
            self.text(14, 6, '药安心', FG, 'zh30')
            self.text(130, 12, time.strftime('%m月%d日 %H:%M'), MUTED)
            if COLLECT_FLAG.exists():
                self.text(330, 12, '采集模式', WARN)
        if self.page != 'remind':
            c.draw_rect(self.w - 76, 0, 76, 46, BAD, thickness=-1)
            self.text(self.w - 66, 8, '退出' if self.page in ('home', 'nobind') else '返回', FG, 'zh30')
            self.buttons.append((self.w - 76, 0, 76, 46, 'exit' if self.page in ('home', 'nobind') else 'back'))
        self.screen.show(c)
        if DEV_FLAG.exists() and time.monotonic() - self.snap_t > 0.8:
            self.snap_t = time.monotonic()
            try:
                c.save(str(SNAP), quality=80)
            except Exception:  # noqa: BLE001
                pass

    def paint_nobind(self):
        for i, s in enumerate(['还没有绑定 MAP 账号', '请先打开首页的「MiniCPM-V」', '应用，按提示扫码绑定，', '然后再打开药安心。']):
            self.text(30, 100 + i * 50, s, FG, 'zh30')

    def paint_home(self):
        st = self.state or {}
        doses = {d['slot']: d for d in st.get('today') or []}
        gap = 10
        bw = (self.w - gap * 5) // 4
        for i, s in enumerate(SLOTS):
            x, y = gap + i * (bw + gap), 54
            d = doses.get(s)
            if not d:
                color, line2, line3 = DIM, '', '不用吃'
            else:
                line2 = d['due']
                color, line3 = {'taken': (OK, '已吃 ' + d['taken']), 'missed': (BAD, '漏服'),
                                'reminding': (WARN, '该吃了'), 'pending': (CARD, '待吃')}.get(d['status'], (CARD, ''))
            self.canvas.draw_rect(x, y, bw, 104, color, thickness=-1)
            self.centered(y + 4, SLOT_NAMES[s], FG, 'zh30', 30, x0=x, w=bw)
            self.centered(y + 40, line2, FG, 'zh', 22, x0=x, w=bw)
            self.centered(y + 70, line3, FG, 'zh', 22, x0=x, w=bw)
        y = 168
        self.canvas.draw_rect(gap, y, self.w - 2 * gap, 78, CARD, thickness=-1)
        if self.state is None:
            self.text(24, y + 10, '正在连接药安心服务…', MUTED, 'zh30')
        else:
            self.text(24, y + 8, '下一顿', MUTED)
            nxt = st.get('next') or ''
            if not st.get('active_meds'):
                nxt = '还没有药。点「认新药」拍药盒' if not st.get('pending_meds') else '等家人在手机上确认'
            nxt = nxt.replace('今天的药都安排完了，', '今天吃完了 · ')
            room = 1 if st.get('pending_meds') else 2          # 下面还要写"有几个新药等确认"时只留一行
            lines = wrap(nxt, self.w - 140, 30)
            if len(lines) <= room:
                for i, line in enumerate(lines):
                    self.text(100, y + 4 + i * 38, line, FG, 'zh30')
            else:                                              # 放不下就换小一号字
                for i, line in enumerate(wrap(nxt, self.w - 140, 22)[:room]):
                    self.text(100, y + 10 + i * 30, line, FG)
            if st.get('pending_meds'):
                self.text(24, y + 52, f'有{st["pending_meds"]}个新药等家人确认', WARN)
        if self.status:
            self.text(16, 249, self.status[:28], WARN)
        bw2, bh = (self.w - 3 * gap) // 2, 92
        y0 = self.h - 2 * bh - 2 * gap
        self.button(gap, y0, bw2, bh, '认新药', 'scan', ACCENT)
        self.button(2 * gap + bw2, y0, bw2, bh, '我吃药了', 'took', OK)
        self.button(gap, y0 + bh + gap, bw2, bh, '聊一聊', 'chat', C(70, 98, 160))
        self.button(2 * gap + bw2, y0 + bh + gap, bw2, bh, '录家人声音', 'record', DIM, 'zh30', 30)

    def paint_remind(self):
        d = self.cur_dose or {'slot': '早', 'meds': []}
        if d.get('collect'):
            return self.paint_collect(d)
        self.band(0, 92, WARN)
        self.text(18, 14, '该吃药了', FG, 'zh56')
        self.text(270, 30, f'{SLOT_NAMES[d["slot"]]} {d.get("due", "")}', FG, 'zh40')
        self.band(92, 40 + 42 * min(3, len(d['meds'])), C(20, 26, 34))
        for i, m in enumerate(d['meds'][:3]):
            self.text(18, 100 + i * 42, f'{m["name"]}  {m["dose"]}  {m.get("timing", "")}'[:24], FG, 'zh30')
        hint = f'打开药盒「{d["slot"]}」格' if not self.box.enabled else f'药盒「{d["slot"]}」格在闪'
        self.text(18, 104 + 42 * min(3, len(d['meds'])), hint, WARN)
        self.band(self.h - 168, 60, C(20, 26, 34))
        self.text(16, self.h - 162, self.status[:26], FG, 'zh30')
        if self.preview is not None:
            self.text(16, self.h - 128, ('看到手了 ' if self.hands else '') + self.detail[:24], OK if self.hands else MUTED)
        gap, bh = 12, 92
        bw = (self.w - 3 * gap) // 2
        self.button(gap, self.h - bh - gap, bw, bh, '吃好了', 'done', OK, 'zh56', 56)
        self.button(2 * gap + bw, self.h - bh - gap, bw, bh, '等一会儿', 'snooze', DIM)

    def paint_collect(self, d):
        self.band(0, 64, C(70, 98, 160))
        self.text(16, 10, '采集样本', FG, 'zh40')
        self.text(230, 20, f'{d.get("due", "")} · 不记服药', FG)
        self.band(self.h - 168, 60, C(20, 26, 34))
        self.text(16, self.h - 162, self.status[:26], FG, 'zh30')
        if self.detail:
            self.text(16, self.h - 128, ('看到手了 ' if self.hands else '') + self.detail[:24], OK if self.hands else MUTED)
        gap, bh = 12, 92
        bw = (self.w - 3 * gap) // 2
        self.button(gap, self.h - bh - gap, bw, bh, '录好了', 'done', OK, 'zh56', 56)
        self.button(2 * gap + bw, self.h - bh - gap, bw, bh, '不录了', 'back', DIM)

    def paint_scan(self):
        self.band(0, 48, C(20, 26, 34))
        self.text(14, 8, '认新药', FG, 'zh30')
        if self.preview is not None:
            self.band(self.h - 150, 150, C(20, 26, 34))
            self.text(16, self.h - 144, self.status[:26], FG, 'zh30')
            self.button(self.w // 2 - 130, self.h - 100, 260, 88, '拍  照', 'shoot', ACCENT, 'zh56', 56)
            return
        y = 60
        for s, color in self.steps:
            self.text(20, y, s, color, 'zh30')
            y += 42
        for line in self.lines:
            for part in wrap(line, self.w - 40, 30):
                self.text(20, y, part, FG, 'zh30')
                y += 40
        if self.status:
            self.text(20, self.h - 140, self.status[:26], WARN, 'zh30')
        if self.task is None or self.task.done() or self.done_wait:
            self.button(self.w // 2 - 120, self.h - 100, 240, 88, '好  的', 'ok', OK, 'zh56', 56)

    def paint_chat(self):
        self.band(0, 48, C(20, 26, 34))
        self.text(14, 8, '聊一聊', FG, 'zh30')
        self.band(self.h - 160, 160, C(20, 26, 34))
        self.text(16, self.h - 154, self.status[:26], FG, 'zh30')
        self.text(16, self.h - 118, self.detail[-26:], MUTED)
        self.button(self.w // 2 - 140, self.h - 96, 280, 86, '结束聊天', 'done', BAD, 'zh40', 40)

    def paint_record(self):
        y = 60
        for line in self.lines:
            for part in wrap(line, self.w - 40, 30):
                self.text(20, y, part, FG, 'zh30')
                y += 40
        self.text(20, self.h - 150, self.status[:26], WARN, 'zh30')
        label = {'idle': '开始录音', 'recording': '录好了', 'busy': '请稍等'}.get(self.rec_state, '开始录音')
        self.button(self.w // 2 - 140, self.h - 100, 280, 88, label, 'rec', BAD if self.rec_state == 'recording' else ACCENT)

    def paint_message(self):
        self.text(20, 60, self.status, WARN, 'zh30')
        y = 110
        for part in wrap(' '.join(self.lines), self.w - 40, 40)[:6]:
            self.text(20, y, part, FG, 'zh40')
            y += 52

    # ------------------------------------------------------------ 声音
    def play_wav(self, path):
        pcm = wav_pcm24(path)
        spk = DrainingSpeaker(output_rate=24000, volume=VOLUME)
        spk.start()
        try:
            for off in range(0, len(pcm), PUT_BYTES):
                if self.halt.is_set():
                    return
                spk.put(pcm[off:off + PUT_BYTES], 24000)
            spk.drain(self.halt)
        finally:
            spk.stop()

    def tts_path(self, text, st=None):
        st = st or (self.state or {}).get('settings') or {}
        ref = st.get('voice_ref') or ''
        ref = ref if ref and os.path.exists(ref) else ''
        key = hashlib.sha1(f'{text}|{ref}|{os.path.getmtime(ref) if ref else 0}|{st.get("voice_style")}'.encode()).hexdigest()
        return DATA / 'tts' / f'{key[:20]}.wav', ref, st

    def synth(self, text):
        path, ref, st = self.tts_path(text)
        if path.exists():
            return path
        with self.tts_lock:
            if not path.exists():
                spoken = text if ref else f'({st.get("voice_style") or "温柔，语速稍慢"}){text}'
                self.client().tts(spoken, path, ref_wav=ref or None, ref_text=st.get('voice_ref_text') or None)
        return path

    def say(self, text):
        """VoxCPM2 合成（有家人声音就克隆家人的声音，结果缓存）并播放；失败只记日志。"""
        try:
            self.play_wav(self.synth(text))
        except Exception as e:  # noqa: BLE001
            log.warning('语音失败: %s', e)
            self.detail = '语音失败：' + type(e).__name__

    async def speak(self, text):
        """服药流程里用的 say：断网时最多等 SPEAK_WAIT_S，超时就不出声，流程继续往下走。"""
        try:
            path = await asyncio.wait_for(asyncio.to_thread(self.synth, text), SPEAK_WAIT_S)
            await asyncio.to_thread(self.play_wav, path)
        except Exception as e:  # noqa: BLE001
            log.warning('语音失败: %s %s', type(e).__name__, e)
            self.detail = '语音失败：' + type(e).__name__

    def client(self):
        if self.cli is None:
            self.cli = mc.Client()
        return self.cli

    # ------------------------------------------------------------ 流程
    def start(self, coro, page):
        self.cancel = threading.Event()
        self.halt = threading.Event()
        self.done = threading.Event()
        self.snoozed = threading.Event()
        self.page, self.status, self.detail, self.lines, self.steps = page, '', '', [], []
        self.preview, self.hands, self.done_wait = None, 0, False
        self.task = asyncio.create_task(self.run(coro))

    async def run(self, coro):
        try:
            with busy_guard():                   # 用摄像头 / 麦克风 / 模型期间，别让 OTA 中途升级
                await coro
        except Exception as e:  # noqa: BLE001
            log.exception('流程出错')
            if isinstance(e, mc.MapError):
                self.status = '出错了：云端暂时没法处理'
            elif isinstance(e, OSError):
                self.status = '出错了：网络不通，请看 Wi-Fi'
            else:
                self.status = '出错了：' + type(e).__name__
            self.detail = str(e)[:40]
            await asyncio.sleep(3)
        finally:
            self.box.all_off()
            self.preview = None
            self.flow_end = time.monotonic()
            if not self.exit_requested and self.page != 'scan' and self.page != 'record':
                self.page = 'home'
                self.status = self.status if self.status.startswith('出错') else ''
            self.last_poll = 0

    def on_preview(self, img, hands):
        if img.width() != self.w or img.height() != self.h:
            img = img.resize(self.w, self.h)
        self.preview = img
        self.preview_n += 1
        self.hands = hands

    async def remind_flow(self, dose, manual=False):
        """到点提醒（manual=False）或老人主动说"我吃药了"（manual=True）→ 看着吃药 → 确认 → 记录。"""
        st = (self.state or {}).get('settings') or {}
        call = st.get('elder_call') or ''
        self.cur_dose = dose
        self.box.show(dose['slot'])
        if manual:
            self.status = '请对着镜头吃药'
            await self.speak(f'好的，{call}，请对着镜头吃药，我帮您看着。')
        else:
            self.status = '该吃药了'
            await self.speak(remind_text(dose, call))
            await asyncio.to_thread(svc, f'/api/dose/{dose["id"]}/reminded', {})
        if self.cancel.is_set():
            return
        if self.snoozed.is_set():
            return await self.snooze(dose, call)
        self.halt = threading.Event()
        self.status = '我在看着，吃完会自动记下'
        self.detail = '端侧 NPU 手部检测中'
        w = Watcher(preview_cb=self.on_preview)
        reason = await asyncio.to_thread(w.run, self.halt, self.done, 120)
        self.preview = None
        if self.cancel.is_set():
            return
        if self.snoozed.is_set():
            return await self.snooze(dose, call)
        if reason == 'error':
            self.status = '摄像头出错了，吃好了请点"吃好了"'
        frames = w.pick(8)
        verdict, evidence, judged = None, None, True
        if frames and (w.saw_action or reason == 'button'):
            self.status = '正在确认有没有吃下去…'
            self.detail = f'MiniCPM-V 看 {len(frames)} 帧'
            try:
                verdict = await asyncio.wait_for(asyncio.to_thread(
                    pipeline.judge_intake, self.client(), [f for _, f in frames],
                    [m['name'] for m in dose['meds']], times=[t for t, _ in frames]), JUDGE_WAIT_S)
            except Exception as e:  # noqa: BLE001  断网 / 云端出错：当作没看清，走按键确认，这一顿照样能记上
                log.warning('服药判断没做成，改由老人按键确认: %s %s', type(e).__name__, e)
                judged = False
                offline = isinstance(e, (OSError, asyncio.TimeoutError))
                verdict = {'took': 'unsure', 'reason': '网络不通，没能看画面' if offline else '云端出错，没能看画面'}
            k = verdict.get('key_frame')
            idx = (k - 1) if isinstance(k, int) and 1 <= k <= len(frames) else len(frames) // 2
            evidence = frames[idx][1]
            log.info('服药判断: %s', verdict)
        clip = self.save_clip(dose, frames, verdict, reason) if verdict else None
        if self.done.is_set():                    # 等判断的时候老人按了"吃好了"，同样算按键确认
            reason = 'button'
        took = bool(verdict and verdict['took'] == 'yes')
        if not took and reason != 'button':
            if reason == 'timeout' and not w.saw_action:
                self.status = '没看到吃药，过会儿再提醒'
                await self.speak(f'{call}，我没看到您吃药，过一会儿我再提醒您。')
                return
            self.status = ('没看清' if judged else '暂时没法判断') + '，吃好了请点"吃好了"'
            self.detail = (verdict or {}).get('reason', '')[:24]
            self.done.clear()                     # 先清再说话：说话期间按下的"吃好了"也算数
            await self.speak('我没看太清楚。您吃好了的话，点一下"吃好了"。')
            for _ in range(600):
                if self.done.is_set() or self.cancel.is_set() or self.snoozed.is_set():
                    break
                await asyncio.sleep(0.1)
            if self.cancel.is_set():
                return
            if self.snoozed.is_set():
                return await self.snooze(dose, call)
            if not self.done.is_set():
                return
        if took:
            method, conf = 'vision', verdict['confidence']
        else:
            method, conf = 'button', 0.6 if not verdict or verdict['took'] == 'unsure' else 0.4
            if verdict:
                verdict['reason'] = '老人按键确认；画面判断：' + (verdict.get('reason') or verdict['took'])
        self.update_clip(clip, recorded_as=method)
        res = await asyncio.to_thread(svc, f'/api/dose/{dose["id"]}/taken', {
            'method': method, 'confidence': conf, 'verdict': verdict,
            'evidence_b64': base64.b64encode(evidence).decode('ascii') if evidence else None})
        self.box.all_off()
        self.status = '记下了，吃好了' if res and res.get('ok') else '记录失败（服务没响应）'
        msg = (res or {}).get('message') or f'{SLOT_NAMES[dose["slot"]]}的药吃好了，我记下了。'
        await self.speak(('看到您吃好了。' if took else '好的。') + msg.replace('记下了，', ''))

    async def snooze(self, dose, call):
        self.halt = threading.Event()             # "等一会儿"打断了提醒，这句确认要能播出来
        await asyncio.to_thread(svc, f'/api/dose/{dose["id"]}/snooze', {'minutes': 10})
        self.box.all_off()
        self.status = '好，10 分钟后再提醒'
        await self.speak(f'好的，{call}，十分钟以后我再提醒您。')

    def save_scan(self, jpeg, result=None):
        """认药照片和识别结果留档（复盘、做评测集用），只存在板子上。"""
        if not ((self.state or {}).get('settings') or {}).get('save_clips', True):
            return
        try:
            d = DATA / 'scans'
            d.mkdir(parents=True, exist_ok=True)
            if result is None:
                self.scan_name = time.strftime('%Y%m%d-%H%M%S')
                (d / f'{self.scan_name}.jpg').write_bytes(jpeg)
            else:
                (d / f'{self.scan_name}.json').write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str),
                                                          encoding='utf-8')
        except Exception as e:  # noqa: BLE001
            log.warning('保存认药照片失败: %s', e)

    def save_clip(self, dose, frames, verdict, reason):
        """服药画面留档（eval/intake_eval.py 的样本），只存在板子上。返回目录，没存返回 None。
        meta.json：dose、verdict（模型当时的判断）、end（watcher 结束原因）、recorded_as（最后记成了什么，None = 没记）。"""
        if not ((self.state or {}).get('settings') or {}).get('save_clips', True) or not frames:
            return None
        try:
            name = 'sample' if dose.get('collect') else f'dose{dose["id"]}'
            d = DATA / 'clips' / f'{name}_{time.strftime("%Y%m%d-%H%M%S")}'
            d.mkdir(parents=True, exist_ok=True)
            for i, (t, f) in enumerate(frames):
                (d / f'{i + 1:02d}_{t:05.1f}s.jpg').write_bytes(f)
            (d / 'meta.json').write_text(json.dumps({'dose': dose, 'verdict': verdict, 'end': reason,
                                                     'recorded_as': None}, ensure_ascii=False, indent=1),
                                         encoding='utf-8')
            log.info('服药画面已保存: %s', d.name)
            return d
        except Exception as e:  # noqa: BLE001
            log.warning('保存服药画面失败: %s', e)
            return None

    @staticmethod
    def update_clip(d, **kw):
        if not d:
            return
        try:
            f = d / 'meta.json'
            meta = json.loads(f.read_text(encoding='utf-8'))
            meta.update(kw)
            f.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding='utf-8')
        except Exception as e:  # noqa: BLE001
            log.warning('更新服药画面记录失败: %s', e)

    async def collect_flow(self):
        """采集模式：不用等到点，对着镜头做一次动作 → NPU 看手 → MiniCPM-V 判断 → 存下画面。
        不调用 /taken，不影响用药记录。用来攒 eval/intake_eval.py 的样本（真吃、拿起又放下、空手假装……）。"""
        res = await asyncio.to_thread(svc, '/api/medicines') or {}
        meds = [{'name': m['name'], 'dose': m.get('dose') or '', 'timing': m.get('timing') or ''}
                for m in res.get('items', []) if m.get('status') == 'active']
        clips = DATA / 'clips'
        n = len([p for p in clips.glob('sample_*') if p.is_dir()]) + 1 if clips.exists() else 1
        dose = {'id': 0, 'slot': '采集', 'due': f'第 {n} 段', 'meds': meds, 'collect': True}
        self.cur_dose = dose
        self.page = 'remind'
        self.status = '做一次动作，做完点"录好了"'
        first = not getattr(self, 'collect_told', False)        # 完整说明只念第一次，连录时不啰嗦
        self.collect_told = True
        await asyncio.to_thread(self.say, '采集模式。请对着镜头做一次动作，做完点录好了，或者把手拿开等三秒。'
                                if first else f'第{n}段，请开始。')
        if self.cancel.is_set():
            return
        self.halt = threading.Event()
        self.detail = '端侧 NPU 手部检测中'
        w = Watcher(preview_cb=self.on_preview)
        reason = await asyncio.to_thread(w.run, self.halt, self.done, 60)
        self.preview = None
        if self.cancel.is_set():
            return
        frames = w.pick(8)
        if not frames:
            self.status = '没录到画面，再试一次'
            await asyncio.to_thread(self.say, '没录到画面，再试一次吧。')
            return
        self.status = '正在判断…'
        self.detail = f'MiniCPM-V 看 {len(frames)} 帧'
        verdict = await asyncio.to_thread(pipeline.judge_intake, self.client(), [f for _, f in frames],
                                          [m['name'] for m in meds], times=[t for t, _ in frames])
        log.info('采集样本判断: %s', verdict)
        clip = self.save_clip(dose, frames, verdict, reason)
        word = {'yes': '吃了', 'no': '没吃', 'unsure': '没看清'}.get(verdict['took'], '没看清')
        self.status = f'模型判断：{word}' + (f'（第 {n} 段已存）' if clip else '（没存上）')
        self.detail = (verdict.get('reason') or '')[:24]
        await asyncio.to_thread(self.say, f'我看到的是{word}。' + ('已经存好，可以接着录下一段。' if clip else '这段没存上。'))
        await asyncio.sleep(2)

    async def took_flow(self):
        """老人主动点"我吃药了"：先防重复，再看着吃。"""
        state = await asyncio.to_thread(svc, '/api/device/state') or self.state
        self.state = state or self.state
        call = ((state or {}).get('settings') or {}).get('elder_call') or ''
        d = current_dose(state)
        if COLLECT_FLAG.exists() and (d is None or d['status'] == 'taken'):
            return await self.collect_flow()
        if d is None:
            self.page = 'message'
            self.status = '现在没有要吃的药'
            self.lines = ['下一顿：' + ((state or {}).get('next') or '')]
            await asyncio.to_thread(self.say, f'{call}，现在没有要吃的药。下一顿是' + ((state or {}).get('next') or '') + '。')
            await asyncio.sleep(2)
            return
        if d['status'] == 'taken':
            self.page = 'message'
            self.status = '这顿已经吃过了'
            self.lines = [f'{SLOT_NAMES[d["slot"]]}的药 {d["taken"]} 已经吃过了，不要重复吃。']
            await asyncio.to_thread(self.say, f'{call}，{SLOT_NAMES[d["slot"]]}的药{d["taken"]}已经吃过了，'
                                              '不要重复吃哦。')
            await asyncio.sleep(3)
            return
        self.page = 'remind'
        await self.remind_flow(d, manual=True)

    async def scan_flow(self):
        """认新药：拍药盒 → OCR → Jev → 15B → 规则核对 → 念给老人 → 发给家人确认。"""
        call = ((self.state or {}).get('settings') or {}).get('elder_call') or ''
        self.status = '药盒有药名的一面对准镜头'
        feed = CameraFeed(width=SCAN_SIZE[0], height=SCAN_SIZE[1], jpeg_quality=90, fps=5, preview_size=(self.w, self.h))
        live = camera_feed.FRAME_INTERVAL_S
        camera_feed.FRAME_INTERVAL_S = 0.25
        jpeg = None
        try:
            if not feed.start():
                raise RuntimeError('摄像头打开失败')
            t0 = time.monotonic()
            while not self.cancel.is_set() and time.monotonic() - t0 < 120:
                p = feed.preview()
                if p is not None:
                    self.preview = p
                    self.preview_n += 1
                if self.done.is_set():
                    before, shot_at = feed.latest(), time.monotonic()
                    while feed.latest() == before and time.monotonic() - shot_at < 1.5:
                        await asyncio.sleep(0.05)       # 取点击之后编码的新一帧，避开按键时的手抖
                    if feed.latest():
                        jpeg = base64.b64decode(feed.latest())
                        break
                    self.done.clear()
                await asyncio.sleep(0.05)
        finally:
            await asyncio.to_thread(feed.stop)          # 先关摄像头再请求模型
            camera_feed.FRAME_INTERVAL_S = live
            self.preview = None
        if jpeg is None:
            self.page = 'home'
            return
        self.done_wait = False
        self.steps = [('① MiniCPM-OCR 读字…', MUTED)]
        self.save_scan(jpeg)
        lines = await asyncio.to_thread(npu_ocr.detect_lines, jpeg)       # 端侧 NPU 找文字行（0.2 秒）
        log.info('端侧 PP-OCR %d 行', len(lines))

        def progress(kind, value):
            if kind == 'OCR':
                self.steps[0] = (f'① MiniCPM-OCR 读到 {len(value)} 字', OK)
                self.steps.append(('② MiniCPM5 整理用法用量…', MUTED))
            elif kind == 'Jev':
                doc = f'，整图可信度 {value * 100:.0f}%' if value is not None else ''
                self.steps[1] = ('② MiniCPM5 整理完成' + doc, OK)
                self.steps.append((f'③ OCR-Jev 逐行校验（端侧找到 {len(lines)} 行）…', MUTED))
            elif kind == 'Fields':
                parts = [f'{c["field"]}{c["jev"] * 100:.0f}%' for c in value if c.get('jev') is not None]
                good = all(c['ok'] for c in value)
                self.steps[2] = ('③ 校验 ' + ' '.join(parts) if parts else '③ 没找到药名位置', OK if good else WARN)
        r = await asyncio.to_thread(pipeline.read_medicine, self.client(), jpeg, log=progress, npu_lines=lines)
        self.save_scan(jpeg, r)
        if not r['ok']:
            self.steps.append(('没有认出来', BAD))
            tip = {'no_text': '没看清字，请把药盒靠近一点、正对镜头再拍一次。',
                   'not_medicine': '这好像不是药盒或说明书，请换一面再拍。',
                   'policy': '这一面暂时识别不了，请拍印着药名的正面。'}.get(r['reason'], '没整理出来，请再拍一次。')
            log.warning('认药没成功: %s %s', r['reason'], r.get('error', ''))
            self.status = tip[:26]
            self.done_wait = True
            await asyncio.to_thread(self.say, tip)
            return
        info = r['info']
        self.lines = [f'{info.get("name")}', f'每次 {info.get("dose") or "?"}  ·  '
                      f'一天 {info.get("times_per_day") or "?"} 次  ·  {info.get("timing")}']
        res = await asyncio.to_thread(svc, '/api/medicines', {
            'info': info, 'ocr_text': r['ocr_text'], 'jev': r['jev'], 'checks': r['checks'],
            'confidence': r['confidence'], 'photo_b64': base64.b64encode(jpeg).decode('ascii'), 'source': 'camera'})
        self.done_wait = True
        if res and res.get('duplicate'):
            self.status = '这个药已经在提醒列表里了'
            speech = f'{call + "，" if call else ""}{info.get("name") or "这个药"}已经在您的药单里了，到点我会提醒您，不用再拍。'
        else:
            self.status = '已发给家人确认' if res and res.get('ok') else '保存失败（服务没响应）'
            speech = pipeline.readback(info, call)
            if r['confidence'] == 'low':
                speech += '有几个字我没看太清，家里人会帮您仔细核对。'
        await asyncio.to_thread(self.say, speech)

    async def chat_flow(self):
        state = await asyncio.to_thread(svc, '/api/device/state') or self.state or {}
        creds = credentials()
        tr = companion.Transcript()
        feed = audio_io = receiver = session = None
        self.status = '正在连接…'
        try:
            feed = CameraFeed(width=CHAT_SIZE[0], height=CHAT_SIZE[1], jpeg_quality=60, fps=5, preview_size=(self.w, self.h))
            if not feed.start():
                raise RuntimeError('摄像头打开失败')
            async with open_realtime(creds.api_key, signer=creds.signer) as ws:
                session = RealtimeSession(ws, system_prompt=companion.build_prompt(state))
                deadline = time.monotonic() + 60
                while not self.cancel.is_set() and not self.done.is_set() and session.state != 'ready':
                    if time.monotonic() > deadline:
                        raise TimeoutError('等待会话超时')
                    try:
                        ev = await asyncio.wait_for(session.receive(), timeout=1)
                    except asyncio.TimeoutError:
                        continue
                    if ev['type'] == 'queued':
                        self.status = f'排队中（第{ev.get("position")}位）'
                    if ev['type'] in ('error', 'closed'):
                        raise RuntimeError('会话没有建立：' + str(ev.get('code') or ev.get('reason')))
                if self.cancel.is_set() or self.done.is_set():
                    return
                audio_io = AudioIO(output_volume=VOLUME, aec_mode='subband', mic_duck=0.2)   # 官方回声抑制参数
                speaker = audio_io.start_speaker()
                loop = asyncio.get_running_loop()
                units = asyncio.Queue()
                audio_io.set_on_unit(lambda unit, _t: loop.call_soon_threadsafe(units.put_nowait, unit))
                audio_io.start_mic()
                self.status = '请说话，我在听'
                t_start = time.monotonic()

                async def outputs():
                    while True:
                        ev = await session.receive()
                        if ev['type'] == 'text':
                            tr.add(ev.get('text') or '')
                            self.detail = tr.cur[-26:]
                        elif ev['type'] == 'listen':
                            tr.flush()
                        elif ev['type'] == 'audio':
                            pcm = float24_to_cam2(ev['pcm_f32_24k'])
                            for off in range(0, len(pcm), PUT_BYTES):
                                speaker.put(pcm[off:off + PUT_BYTES], 24000)
                        elif ev['type'] in ('closed', 'error'):
                            self.status = '会话已断开'
                            return

                receiver = asyncio.create_task(outputs())
                while not (self.cancel.is_set() or self.done.is_set() or receiver.done()):
                    if time.monotonic() - t_start > CHAT_MAX_S:
                        break
                    if not audio_io.mic_healthy():
                        raise RuntimeError('麦克风没有数据')
                    try:
                        unit = await asyncio.wait_for(units.get(), timeout=.2)
                    except asyncio.TimeoutError:
                        p = feed.preview()
                        if p is not None:
                            self.preview = p
                            self.preview_n += 1
                        continue
                    latest = feed.latest()
                    if latest is None:
                        continue
                    await session.send_input(pcm16_to_float16k(unit), base64.b64decode(latest))
        finally:
            if session:
                try:
                    await session.close()
                except Exception:  # noqa: BLE001
                    pass
            if receiver:
                receiver.cancel()
                try:
                    await receiver
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            if audio_io:
                await asyncio.to_thread(audio_io.stop_mic)
                await asyncio.to_thread(audio_io.stop_speaker)
            if feed:
                await asyncio.to_thread(feed.stop)
            self.preview = None
        tr.flush()
        if tr.turns and not self.cancel.is_set():
            self.status = '正在整理刚才说的事…'
            self.detail = 'MiniCPM5 后台代理'
            try:
                done = await asyncio.to_thread(companion.after_chat, self.client(), tr.turns, state)
            except Exception as e:  # noqa: BLE001
                log.warning('后台代理失败: %s', e)
                done = []
            if done:
                names = {'mark_taken': '记了吃药', 'report_symptom': '记了身体情况', 'notify_family': '给家人带了话'}
                self.status = '已帮您' + '、'.join(dict.fromkeys(names[d['tool']] for d in done))
                await asyncio.sleep(3)

    async def record_flow(self):
        """录家人声音（克隆用）：最长 10 秒，16 kHz WAV。"""
        st = (self.state or {}).get('settings') or {}
        call = st.get('elder_call') or '爸'
        script = f'{call}，该吃药了，吃完记得喝口水。我晚上再给您打电话。'
        self.lines = ['请家里人用平常说话的语气，', '对着设备读这句话：', f'"{script}"']
        self.rec_state = 'idle'
        self.status = '点"开始录音"，读完点"录好了"'
        while not self.done.is_set() and not self.cancel.is_set():
            await asyncio.sleep(0.05)
        if self.cancel.is_set():
            return
        self.done.clear()
        self.rec_state = 'recording'
        self.status = '正在录音…读完点"录好了"'
        recorder = audio.Recorder(sample_rate=16000, format=audio.Format.FMT_S16_LE, channel=1, block=False)
        recorder.reset(True)
        cap = ContinuousRecorder(recorder, max_seconds=10)
        timer = threading.Timer(9.5, self.done.set)     # 最长 10 秒，到时自动结束
        timer.start()
        try:
            wav = await asyncio.to_thread(cap.take_reference, self.done, self.cancel, 10)
        except (TimeoutError, ValueError) as e:
            self.status = str(e)[:26]
            wav = None
        finally:
            timer.cancel()
            cap.close()
            recorder.reset(False)
        self.rec_state = 'busy'
        if not wav:
            await asyncio.sleep(2)
            self.page = 'home'
            return
        self.status = '保存中…'
        res = await asyncio.to_thread(svc, '/api/voice', {'wav_b64': base64.b64encode(wav).decode('ascii'), 'text': script})
        if not res or not res.get('ok'):
            self.status = '保存失败'
            await asyncio.sleep(2)
            self.page = 'home'
            return
        self.state = await asyncio.to_thread(svc, '/api/device/state') or self.state
        self.status = '录好了，听听像不像'
        await asyncio.to_thread(self.say, f'{call}，以后就用这个声音提醒您吃药啦。')
        await asyncio.sleep(1)
        self.page = 'home'

    async def message_flow(self, msg):
        st = (self.state or {}).get('settings') or {}
        self.status = f'{st.get("family_name") or "家人"}的留言'
        self.lines = [msg['text']]
        await asyncio.to_thread(self.say, msg['text'])
        await asyncio.to_thread(svc, f'/api/messages/{msg["id"]}/played', {})
        await asyncio.sleep(4)

    # ------------------------------------------------------------ 后台
    def idle(self):
        return self.task is None or self.task.done()

    async def poll(self):
        while not self.exit_requested:
            state = await asyncio.to_thread(svc, '/api/device/state')
            if state is not None:
                self.state = state
                # 结果页（认药结果、留言）只是停在那儿给人看：45 秒没人管就回首页，也不能挡住到点提醒
                passive = self.idle() and self.page in ('scan', 'message')
                if passive and (state['due'] or time.monotonic() - self.flow_end > 45):
                    self.page = 'home'
                if self.idle() and self.page == 'home' and has_credentials():
                    if state['due']:
                        self.start(self.remind_flow(state['due'][0]), 'remind')
                    elif state['messages']:
                        self.start(self.message_flow(state['messages'][0]), 'message')
                    else:
                        self.prefetch(state)
            await asyncio.sleep(POLL_S)

    def prefetch(self, state):
        """提前 5 分钟把下一顿的提醒语音合成好，到点立刻能播。"""
        call = (state.get('settings') or {}).get('elder_call') or ''
        for d in state.get('today') or []:
            if d['status'] == 'pending' and 0 < d['due_ts'] - time.time() < 300:
                text = remind_text(d, call)
                if not self.tts_path(text, state.get('settings'))[0].exists():
                    threading.Thread(target=self._prefetch_one, args=(text,), daemon=True).start()
                break

    def _prefetch_one(self, text):
        try:
            self.synth(text)
        except Exception as e:  # noqa: BLE001
            log.warning('预合成失败: %s', e)

    def on_tap(self, x, y):
        key = None
        for bx, by, bw, bh, k in self.buttons:
            if bx <= x < bx + bw and by <= y < by + bh:
                key = k
        if key is None:
            return
        if key == 'exit':
            self.exit_requested = True
            self.cancel.set()
            self.halt.set()
        elif key == 'back':
            self.cancel.set()
            self.halt.set()
            self.page = 'home'
        elif key in ('done', 'shoot', 'rec'):
            self.done.set()
        elif key == 'ok':
            self.page = 'home'
            self.cancel.set()
            self.halt.set()
        elif key == 'snooze':
            self.snoozed.set()
            self.halt.set()
        elif self.idle():
            if key == 'scan':
                self.start(self.scan_flow(), 'scan')
            elif key == 'took':
                self.start(self.took_flow(), 'message')
            elif key == 'chat':
                self.start(self.chat_flow(), 'chat')
            elif key == 'record':
                self.start(self.record_flow(), 'record')

    def dev_command(self):
        if not DEV_FLAG.exists() or not DEV_CMD.exists():
            return
        try:
            cmd = DEV_CMD.read_text(encoding='utf-8').strip()
            DEV_CMD.unlink()
        except OSError:
            return
        log.info('开发指令: %s', cmd)
        if cmd.startswith('tap '):
            x, y = (int(v) for v in cmd[4:].split(','))
            return self.on_tap(x, y)
        for bx, by, bw, bh, k in self.buttons:
            if k == cmd:
                return self.on_tap(bx + bw // 2, by + bh // 2)
        log.info('当前页面没有按钮 %s（有：%s）', cmd, [b[4] for b in self.buttons])

    async def main(self):
        DATA.mkdir(parents=True, exist_ok=True)
        if not has_credentials():
            self.page = 'nobind'
        self.rec_state = 'idle'
        self.done_wait = False
        self.paint()
        await asyncio.to_thread(mark_started)
        poller = asyncio.create_task(self.poll())
        try:
            while not app.need_exit():
                if self.exit_requested and self.idle():
                    break
                x, y, pressed = self.touch.read()
                if pressed and not self.pressed:
                    self.on_tap(x, y)
                    self.last_view = None
                self.pressed = bool(pressed)
                self.dev_command()
                view = (self.page, self.status, self.detail, self.preview_n, len(self.steps), tuple(self.lines),
                        json.dumps(self.state, sort_keys=True, default=str)[:4000] if self.page == 'home' else '',
                        time.strftime('%H:%M'), self.idle(), self.done_wait, getattr(self, 'rec_state', ''))
                if view != self.last_view or (DEV_FLAG.exists() and time.monotonic() - self.snap_t > 3):
                    self.paint()
                    self.last_view = view
                await asyncio.sleep(.04)
        finally:
            self.exit_requested = True
            self.cancel.set()
            self.halt.set()
            if self.task:
                try:
                    await self.task
                except Exception:  # noqa: BLE001
                    pass
            poller.cancel()
            self.box.all_off()
            self.touch.close()
            self.screen.close()


if __name__ == '__main__':
    asyncio.run(YaoAnXin().main())
