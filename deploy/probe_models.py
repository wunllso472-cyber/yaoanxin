#!/usr/bin/env python3
"""探测账号能用的模型能力（板上用设备签名，电脑上用 MAP_API_KEY）。不改任何配置，可随时运行。

  python3 probe_models.py [药盒照片.jpg] [其他照片.jpg ...]

依次测试：OCR-Jev 读药盒、15B 结构化、15B Function Call、V-4.7 多帧输入、VoxCPM2 合成与克隆。
"""
import json
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'common'))
import mapclient as mc  # noqa: E402

imgs = [Path(p) for p in sys.argv[1:]]
cli = mc.Client()
print('凭证:', cli.kind, flush=True)
res = {}


def step(name, fn):
    print(f'\n===== {name} =====', flush=True)
    t0 = time.monotonic()
    try:
        out = fn()
        res[name] = f'OK {time.monotonic() - t0:.1f}s'
        return out
    except Exception as e:  # noqa: BLE001
        res[name] = f'失败 {type(e).__name__}: {str(e)[:160]}'
        traceback.print_exc()
        return None


ocr_text = None
if imgs:
    def _ocr():
        global ocr_text
        for m in (mc.OCR_MODEL, *mc.OCR_FALLBACK):
            t0 = time.monotonic()
            txt = cli.chat(m, [{'role': 'user', 'content': [mc.text_part('请识别并输出图片中的所有文字，保持原有排版。'),
                                                            mc.image_part(imgs[0])]}])
            print(f'--- {m} {time.monotonic() - t0:.1f}s:\n{txt[:1200]}', flush=True)
            ocr_text = ocr_text or txt
    step('OCR', _ocr)


def _struct():
    src = ocr_text or '苯磺酸氨氯地平片 规格：5mg×7片 【用法用量】口服。通常起始剂量为一次5mg，一日1次。'
    msg = cli.chat(mc.TEXT_MODEL, [
        {'role': 'system', 'content': '你把药品包装/说明书文字整理成 JSON，只输出 JSON。'},
        {'role': 'user', 'content': '字段：name, spec, dose_per_time, times_per_day, timing(饭前/饭后/随餐/睡前/不限), '
                                    'warnings(数组)。文字如下：\n' + src}], temperature=0.1, raw=True)
    print(msg['_model'], msg['_seconds'], 's', msg.get('_usage'))
    print(msg.get('content'))
    print('解析:', mc.extract_json(msg.get('content')))


step('15B 结构化', _struct)


def _fc():
    tools = [{'type': 'function', 'function': {
        'name': 'mark_taken', 'description': '记录老人已经吃了某次药',
        'parameters': {'type': 'object', 'properties': {'slot': {'type': 'string', 'description': '早/中/晚/睡前'}},
                       'required': ['slot']}}}]
    msg = cli.chat(mc.TEXT_MODEL, [{'role': 'user', 'content': '我刚把早上的降压药吃了'}], tools=tools, raw=True)
    print(json.dumps({k: v for k, v in msg.items() if not k.startswith('_')}, ensure_ascii=False)[:800])
    print('tool_calls:', bool(msg.get('tool_calls')))


step('15B Function Call', _fc)

if len(imgs) >= 2:
    def _multi():
        content = [mc.text_part('下面按时间顺序给你几张图片（视频抽帧）。请逐张用一句话说出画面内容，再说它们之间发生了什么变化。')]
        for p in imgs[:6]:
            content.append(mc.image_part(p))
        msg = cli.chat(mc.VISION_MODEL, [{'role': 'user', 'content': content}], raw=True, fallbacks=mc.VISION_FALLBACK)
        print(msg['_model'], msg['_seconds'], 's', msg.get('_usage'))
        print(msg.get('content'))
    step('V-4.7 多帧', _multi)


def _tts():
    out = Path('/tmp/yaoanxin_probe.wav')
    cli.tts('(温柔，语速稍慢)爸，到点了，该吃降压药了，吃完记得喝口水。', out)
    print('合成', out.stat().st_size, '字节')
    out2 = Path('/tmp/yaoanxin_probe_clone.wav')
    cli.tts('爸，药吃了吗？我晚上给你打电话。', out2, ref_wav=out, ref_text='爸，到点了，该吃降压药了，吃完记得喝口水。')
    print('克隆合成', out2.stat().st_size, '字节')


step('VoxCPM2', _tts)
print('\n结果:', json.dumps(res, ensure_ascii=False, indent=1))
