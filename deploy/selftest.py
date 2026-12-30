#!/usr/bin/env python3
"""板上无界面自检：服务、凭证、拍照、认药流水线、NPU 观察 + 服药判断、语音、后台代理（只看不执行）。

  cd /root/yaoanxin && python3 deploy/selftest.py [药盒照片.jpg]
会占用摄像头和扬声器约 30 秒：请先在板子首页退出药安心和其他用摄像头的应用。不会改动用药数据。
"""
import base64
import json
import sys
import time
import traceback
from pathlib import Path

APP = Path('/maixapp/apps/yaoanxin')
sys.path.insert(0, str(APP))

import companion  # noqa: E402
import mapclient as mc  # noqa: E402
import pipeline  # noqa: E402
from device.cam2_audio import PUT_BYTES, DrainingSpeaker, wav_pcm24  # noqa: E402
from device.o5_vendor import camera_feed  # noqa: E402
from device.o5_vendor.camera_feed import CameraFeed  # noqa: E402
from gpio_box import PillBox  # noqa: E402
from watcher import Watcher  # noqa: E402

OUT = Path('/root/yaoanxin/data/selftest')
OUT.mkdir(parents=True, exist_ok=True)
res = {}


def step(name):
    def deco(fn):
        print(f'\n===== {name} =====', flush=True)
        t0 = time.monotonic()
        try:
            out = fn()
            res[name] = f'OK {time.monotonic() - t0:.1f}s' + (f' · {out}' if out else '')
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            res[name] = f'失败 {type(e).__name__}: {str(e)[:120]}'
        return fn
    return deco


@step('1 板上服务')
def _():
    import urllib.request
    st = json.loads(urllib.request.urlopen('http://127.0.0.1:8100/api/device/state', timeout=5).read())
    return f'今天 {len(st["today"])} 顿，待确认新药 {st["pending_meds"]} 个，下一顿：{st["next"]}'


cli = mc.Client()
print('凭证:', cli.kind)
SHOT = None


@step('2 拍照 1280x960')
def _():
    global SHOT
    feed = CameraFeed(width=1280, height=960, jpeg_quality=90, fps=5, preview_size=(640, 480))
    camera_feed.FRAME_INTERVAL_S = 0.25
    if not feed.start():
        raise RuntimeError('摄像头打开失败')
    try:
        t0, first = time.monotonic(), None
        while time.monotonic() - t0 < 6:
            latest = feed.latest()
            first = first or latest
            if time.monotonic() - t0 > 1.4 and latest and latest != first:
                SHOT = base64.b64decode(latest)
                break
            time.sleep(0.05)
        else:
            raise RuntimeError('摄像头没有返回画面')
    finally:
        feed.stop()
    (OUT / 'shot.jpg').write_bytes(SHOT)
    return f'{len(SHOT) // 1024} KB → {OUT / "shot.jpg"}'


label = Path(sys.argv[1]) if len(sys.argv) > 1 else Path('/root/yaoanxin/probe/label.jpg')


@step('3 认药流水线（OCR → Jev → 15B → 核对）')
def _():
    img = label.read_bytes() if label.is_file() else SHOT
    r = pipeline.read_medicine(cli, img, log=lambda k, v: print(' ', k, str(v)[:120].replace('\n', ' '), flush=True))
    print(json.dumps({k: v for k, v in r.items() if k != 'ocr_text'}, ensure_ascii=False, indent=1)[:1500])
    if not r['ok']:
        return f'{label.name}: {r["reason"]}'
    return f'{r["info"]["name"]} · Jev {r["jev"]:.2f} · {r["confidence"]} · {r["timing"]}'


@step('4 NPU 观察 8 秒 + MiniCPM-V 服药判断')
def _():
    import threading
    stop, done = threading.Event(), threading.Event()
    threading.Timer(8, done.set).start()
    w = Watcher()
    reason = w.run(stop, done, max_s=20, auto_finish=False)
    frames = w.pick(6)
    print(f'  结束原因 {reason}，NPU={w.npu}，存帧 {len(w.frames)}，有手 {w.hand_time:.1f}s，选 {len(frames)} 帧')
    for i, (t, f) in enumerate(frames):
        (OUT / f'watch_{i + 1:02d}.jpg').write_bytes(f)
    v = pipeline.judge_intake(cli, [f for _, f in frames], ['测试药'], times=[t for t, _ in frames])
    print('  判断:', json.dumps(v, ensure_ascii=False))
    return f'took={v["took"]} · {v["seconds"]}s（画面里没人吃药时应为 no/unsure）'


@step('5 VoxCPM2 语音 + 扬声器')
def _():
    p = OUT / 'tts.wav'
    t0 = time.monotonic()
    cli.tts('(温柔，语速稍慢)药安心自检，声音正常。', p)
    syn = time.monotonic() - t0
    pcm = wav_pcm24(p)
    spk = DrainingSpeaker(output_rate=24000, volume=85)
    spk.start()
    try:
        for off in range(0, len(pcm), PUT_BYTES):
            spk.put(pcm[off:off + PUT_BYTES], 24000)
        spk.drain()
    finally:
        spk.stop()
    return f'合成 {syn:.1f}s，播放 {len(pcm) / 48000:.1f}s'


@step('6 MiniCPM5 后台代理（只看工具调用，不执行）')
def _():
    turns = ['好的爸，早上的药我记下了，您刚吃完记得喝点水。',
             '头有点晕是吧？多久了？您先坐下歇一会儿，我会告诉家里人。',
             '好，我帮您转告小芳：周末想吃她包的饺子。']
    msg = cli.chat(mc.TEXT_MODEL, [
        {'role': 'system', 'content': companion.AGENT_SYSTEM.format(now='09:10', slots='早 08:00、晚 18:00')},
        {'role': 'user', 'content': '\n'.join(f'{i + 1}. {t}' for i, t in enumerate(turns))}],
        tools=companion.AGENT_TOOLS, temperature=0.1, max_tokens=1500, raw=True, extra=mc.NO_THINK)
    calls = [(c['function']['name'], c['function']['arguments']) for c in msg.get('tool_calls') or []]
    for c in calls:
        print('  ', c)
    return f'{len(calls)} 个工具调用（期望 mark_taken + report_symptom + notify_family）'


@step('7 药盒 GPIO')
def _():
    b = PillBox()
    return '已配置：' + ','.join(b.leds) if b.enabled else '未配置 /root/yaoanxin/box.json（屏幕提示代替）'


print('\n结果:\n' + '\n'.join(f'  {k}: {v}' for k, v in res.items()))
