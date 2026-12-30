"""药安心的两条模型流水线（板上应用、自检和评测脚本共用，只依赖标准库 + mapclient）。

1. read_medicine(cli, jpeg)  认药：
     MiniCPM-OCR-1.0 读出药盒 / 说明书全部文字（去掉 Markdown 痕迹）
     → MiniCPM5-15B-A2.5B 把文字整理成结构化用药信息（只依据原文，不补充）；同时 OCR-Jev 给整张图打参考分
     → 规则核对：药名、剂量数字、每日次数必须能在 OCR 原文里找到，防止大模型编造
     → 关键字段逐行校验：端侧 PP-OCR（NPU）或 MiniCPM-V 找到药名 / 规格那一行的位置，裁出来交给
       MiniCPM-OCR-Jev 单独打分（区域级才准：整图带着图案和背景，分数不可靠）
2. judge_intake(cli, frames)  服药确认：
     MiniCPM-V-4.7 看按时间排列的多帧画面，判断是否完成 取药 → 入口 → 送服。
"""
import json
import re

import mapclient as mc

SLOTS = ('早', '中', '晚', '睡前')
TIMINGS = ('饭前', '饭后', '随餐', '空腹', '睡前', '不限')
FIELD_ACCEPT = 0.9        # 关键字段（药名 / 规格那一行）的 Jev 阈值。实测：正确 0.953~0.995；形近字大多 ≤0.11，最难的 汀→丁 0.75；换药、改数字 ≤0.001
DOC_ACCEPT = 0.3          # 整张图的 Jev 只作参考：真实药盒有图案、背景和手，读对了也只有 0.7 左右
JEV_ACCEPT = FIELD_ACCEPT # 官方说明没有通用阈值，以上数值需用 eval/ 里的标注样本继续校准
OCR_PROMPT = '请识别并输出图片中的所有文字，保持原有排版。'

STRUCT_SYSTEM = """你是药师助手，把药盒或说明书上识别出的文字整理成老人用药提醒需要的信息。
硬性要求：
- 只依据给出的原文，原文没有的信息填 null，并把字段名写进 uncertain；绝不凭常识补充剂量或次数。
- dose 写"每次用量"，尽量换算成片/粒/袋（例如规格 5mg、每次 5mg → "1片"）；换算不了就照抄原文剂量。
- 原文写"通常起始剂量""遵医嘱"时照实填写，并在 uncertain 里加 "dose_by_doctor"，提醒家属按医嘱核对。
- timing 只能取：饭前、饭后、随餐、空腹、睡前、不限。
- warnings 挑 2~3 条对老人最要紧的注意事项（如头晕、低血糖、不能和酒同服），用短句。
只输出一个 JSON 对象，不要输出其他文字。"""

STRUCT_USER = """输出字段：
{"is_medicine": true, "name": "通用名", "brand": "商品名或null", "spec": "规格", "dose": "每次用量",
 "times_per_day": 整数或null, "timing": "饭后", "usage_text": "用法用量原文",
 "warnings": ["..."], "uncertain": ["..."]}
如果这不是药品包装或说明书，只输出 {"is_medicine": false}。
识别出的文字：
"""

INTAKE_PROMPT = """下面是同一段视频按时间顺序抽出的 {n} 帧画面（第 1 帧最早），画面里应该是老人在吃药。
这一顿要吃的药：{meds}。
请判断老人有没有真的把药吃下去，分三步看：
A 取药：从药盒、药板或药瓶里拿出药片 / 胶囊；
B 入口：把药放进嘴里；
C 送服：喝水或明显的吞咽动作。
只根据画面判断，看不清就如实说看不清，不要猜。只输出一个 JSON 对象：
{{"took": "yes 或 no 或 unsure", "pick": true/false/null, "mouth": true/false/null, "water": true/false/null,
 "pill_count": 整数或null, "key_frame": 最能说明问题的帧号, "reason": "一句话说明依据"}}"""


# ---------------------------------------------------------------- 认药

def _norm(s):
    return re.sub(r'[\s\*#`|>·•\-—_:：,，。.;；、()（）【】\[\]]', '', s or '')


CN_NUM = {'一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5, '六': 6, '1': 1, '2': 2, '3': 3, '4': 4, '5': 5, '6': 6}


def times_in_text(text):
    """原文里出现过的"一日 N 次 / 每日 N 次 / 1日N次 / 每天N次"的 N 集合。"""
    out = set()
    for m in re.finditer(r'(?:一|每|1)\s*[日天]\s*([一二两三四五六1-6])\s*次', text or ''):
        out.add(CN_NUM[m.group(1)])
    return out


def suggest_slots(times_per_day, timing):
    if timing == '睡前':
        return ['睡前']
    return {1: ['早'], 2: ['早', '晚'], 3: ['早', '中', '晚'], 4: ['早', '中', '晚', '睡前']}.get(times_per_day or 0, [])


def jev_score(cli, jpeg, text):
    """OCR-Jev：图 + 候选文字 → 文字忠实于图片的概率。返回 (分数 或 None, 原始回答)。
    平台拒绝（实测部分说明书文字会触发 400 content_policy_violation）、超时等都返回 None，不打断认药。"""
    try:
        raw = cli.chat(mc.OCR_JEV_MODEL, [{'role': 'user', 'content': [mc.text_part(text), mc.image_part(jpeg)]}],
                       timeout=60)
    except (mc.MapError, OSError) as e:
        return None, f'{type(e).__name__}: {e}'[:300]
    try:
        r = json.loads(raw)['results'][0]
        if r.get('verdict') != 'scored':        # 官方说明：0.0 / -1.0 是失败占位值，先看 verdict
            return None, raw
        return float(r['prob_yes']), raw
    except (ValueError, KeyError, IndexError, TypeError):
        return None, raw


def clean_ocr(text):
    """去掉 OCR 输出里的 Markdown 痕迹。实测真实药盒：带着 ![image]() 占位时整图 Jev 0.02，去掉后 0.72。"""
    s = re.sub(r'!\[[^\]]*\]\([^)]*\)', '', text or '')
    s = re.sub(r'<[^>]+>', ' ', s)
    s = re.sub(r'^[#>\s]+', '', s, flags=re.M)
    s = s.replace('**', '').replace('`', '')
    s = re.sub(r'\n\s*\n+', '\n', s)
    return s.strip()


def similarity(a, b):
    import difflib
    return difflib.SequenceMatcher(None, _norm(a), _norm(b)).ratio()


def field_lines(info, text):
    """关键字段（药名、规格）各自所在的那一行 OCR 文字。"""
    lines = [ln.strip() for ln in text.split('\n') if _norm(ln)]
    out = []
    for field, key in (('药名', 'name'), ('规格', 'spec')):
        v = _norm(info.get(key))
        if not v or not lines:
            continue
        cand = [ln for ln in lines if v in _norm(ln)]
        line = min(cand, key=len) if cand else max(lines, key=lambda ln: similarity(ln, v))
        if cand or similarity(line, v) >= 0.5:
            out.append((field, line))
    return out


def _flat_box(b):
    while isinstance(b, (list, tuple)) and b and isinstance(b[0], (list, tuple)):
        b = b[0]
    return [float(v) for v in b] if isinstance(b, (list, tuple)) and len(b) == 4 else None


def locate_lines(cli, jpeg, lines, npu_lines=None):
    """每行文字在图上的外框（像素）。先用端侧 PP-OCR 的行框（NPU 0.2 秒）匹配，匹配不上的交给 MiniCPM-V 定位。
    返回 {行: (框, 'npu'|'vlm')}。实测：框要贴着这一行，带上相邻行的一点边，Jev 判断会被干扰。"""
    out = {}
    for line in lines:
        if npu_lines:
            text, box = max(npu_lines, key=lambda nl: similarity(nl[0], line))
            if similarity(text, line) >= 0.6:
                out[line] = (box, 'npu')
    rest = [ln for ln in lines if ln not in out]
    if rest:
        import io
        from PIL import Image
        W, H = Image.open(io.BytesIO(jpeg)).size
        q = ('图片里是药盒或药品说明书。请找出下面每一行文字在图中的位置，用 0~1000 的归一化坐标给出外框 [x1,y1,x2,y2]，'
             '只框这一行文字本身，不要包含上下的其他行。只输出 JSON，键是行号，例如 {"1":[x1,y1,x2,y2]}。\n'
             + '\n'.join(f'{i + 1}. {ln}' for i, ln in enumerate(rest)))
        try:
            g = mc.extract_json(cli.chat(mc.VISION_MODEL, [{'role': 'user', 'content': [mc.text_part(q), mc.image_part(jpeg)]}],
                                         temperature=0.0, max_tokens=400, fallbacks=mc.VISION_FALLBACK, timeout=60))
        except (ValueError, mc.MapError):
            g = {}
        for i, ln in enumerate(rest):
            b = _flat_box(g.get(str(i + 1))) if isinstance(g, dict) else None
            if b and b[2] > b[0] and b[3] > b[1]:
                out[ln] = ((b[0] * W / 1000, b[1] * H / 1000, b[2] * W / 1000, b[3] * H / 1000), 'vlm')
    return out


def crop_jpeg(jpeg, box):
    import io
    from PIL import Image
    im = Image.open(io.BytesIO(jpeg))
    x1, y1, x2, y2 = (int(round(v)) for v in box)
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(im.width, max(x2, x1 + 4)), min(im.height, max(y2, y1 + 4))
    buf = io.BytesIO()
    im.convert('RGB').crop((x1, y1, x2, y2)).save(buf, 'JPEG', quality=92)
    return buf.getvalue()


def verify_fields(info, ocr_text):
    """规则核对：大模型整理出来的关键字段必须能在 OCR 原文里找到依据。"""
    src = _norm(ocr_text)
    checks = []
    name = _norm(info.get('name'))
    checks.append({'field': '药名', 'ok': bool(name) and name in src, 'value': info.get('name')})
    dose = info.get('dose') or ''
    nums = re.findall(r'\d+(?:\.\d+)?', dose)
    if nums:
        ok = all(n in (ocr_text or '') for n in nums) or '片' in dose or '粒' in dose or '袋' in dose
        checks.append({'field': '每次用量', 'ok': ok, 'value': dose})
    tpd = info.get('times_per_day')
    if tpd:
        found = times_in_text(ocr_text)
        checks.append({'field': '每日次数', 'ok': (not found) or tpd in found, 'value': f'一日{tpd}次',
                       'source': sorted(found)})
    return checks


def read_medicine(cli, jpeg, *, think=False, log=None, npu_lines=None):
    """认药流水线。返回 dict：ok、info（结构化）、ocr_text、jev（整图）、checks（含关键字段区域 Jev）、
    confidence(high/low)、timing（各步耗时）。

    npu_lines：端侧 PP-OCR 的 [(文字, 框)]，用来给关键字段定位；不给（电脑上评测时）就用 MiniCPM-V 定位。
    think：15B 是混合思考模型。实测关闭思考 2.6 秒、结果正确；打开思考要 70 秒以上（4700+ token），
    老人等不了，默认关闭；评测脚本可以用 think=True 做对照。"""
    import time
    from concurrent.futures import ThreadPoolExecutor
    log = log or (lambda *a: None)
    t = {}
    t0 = time.monotonic()
    try:
        raw = cli.chat(mc.OCR_MODEL, [{'role': 'user', 'content': [mc.text_part(OCR_PROMPT), mc.image_part(jpeg)]}],
                       timeout=90, fallbacks=mc.OCR_FALLBACK)
    except mc.MapError as e:
        if e.policy:
            return {'ok': False, 'reason': 'policy', 'error': str(e)[:200], 'ocr_text': '', 'timing': t}
        raise
    ocr_text = clean_ocr(raw)
    t['ocr'] = round(time.monotonic() - t0, 2)
    log('OCR', ocr_text)
    if len(_norm(ocr_text)) < 4:
        return {'ok': False, 'reason': 'no_text', 'ocr_text': ocr_text, 'timing': t}

    t0 = time.monotonic()
    with ThreadPoolExecutor(3) as pool:              # 整图 Jev 和 15B 整理并行
        f_jev = pool.submit(jev_score, cli, jpeg, ocr_text)
        extra = None if think else mc.NO_THINK
        try:
            msg = cli.chat(mc.TEXT_MODEL, [{'role': 'system', 'content': STRUCT_SYSTEM},
                                           {'role': 'user', 'content': STRUCT_USER + ocr_text}],
                           temperature=0.1, max_tokens=8000 if think else 1200, raw=True, extra=extra,
                           fallbacks=mc.TEXT_FALLBACK, timeout=180 if think else 60)
        except mc.MapError as e:
            if e.policy:
                return {'ok': False, 'reason': 'policy', 'error': str(e)[:200], 'ocr_text': ocr_text, 'timing': t}
            raise
        t['structure'] = round(time.monotonic() - t0, 2)
        jev = f_jev.result()[0]
        log('Jev', jev)
        try:
            info = mc.extract_json(msg.get('content') or '')
        except ValueError:
            return {'ok': False, 'reason': 'bad_json', 'ocr_text': ocr_text, 'jev': jev, 'timing': t,
                    'raw': (msg.get('content') or '')[:500]}
        if not isinstance(info, dict) or info.get('is_medicine') is False:
            return {'ok': False, 'reason': 'not_medicine', 'ocr_text': ocr_text, 'jev': jev, 'timing': t}

        if info.get('timing') not in TIMINGS:
            info['timing'] = '不限'
        try:
            info['times_per_day'] = int(info['times_per_day']) if info.get('times_per_day') else None
        except (TypeError, ValueError):
            info['times_per_day'] = None
        info['slots'] = suggest_slots(info['times_per_day'], info['timing'])
        info['warnings'] = [str(w)[:40] for w in (info.get('warnings') or [])][:4]
        info['uncertain'] = [str(u)[:30] for u in (info.get('uncertain') or [])][:6]
        checks = verify_fields(info, ocr_text)

        # 关键字段逐行校验：裁出药名 / 规格所在那一行，交给 OCR-Jev 单独打分
        t0 = time.monotonic()
        fl = field_lines(info, ocr_text)
        boxes = locate_lines(cli, jpeg, [ln for _, ln in fl], npu_lines)
        jobs = {f: (ln, boxes[ln], pool.submit(jev_score, cli, crop_jpeg(jpeg, boxes[ln][0]), ln))
                for f, ln in fl if ln in boxes}
        for c in checks + [{'field': '规格', 'ok': True, 'value': info.get('spec')}]:
            if c['field'] not in jobs:
                continue
            ln, (box, by), fut = jobs.pop(c['field'])
            score = fut.result()[0]
            c.update({'line': ln, 'jev': score, 'by': by, 'box': [int(v) for v in box]})
            c['ok'] = c['ok'] and score is not None and score >= FIELD_ACCEPT
            if c not in checks:
                checks.append(c)
        t['verify'] = round(time.monotonic() - t0, 2)
    log('Fields', checks)
    fields_ok = all(c['ok'] for c in checks) and any('jev' in c for c in checks)
    good = fields_ok and (jev is None or jev >= DOC_ACCEPT)
    return {'ok': True, 'info': info, 'ocr_text': ocr_text, 'jev': jev, 'checks': checks,
            'confidence': 'high' if good else 'low', 'model': msg.get('_model'), 'timing': t}


def readback(info, elder_call=''):
    """念给老人听的确认句。"""
    parts = [f"这是{info.get('name') or '一种药'}"]
    if info.get('dose'):
        parts.append(f"每次{info['dose']}")
    if info.get('times_per_day'):
        parts.append(f"一天{info['times_per_day']}次")
    if info.get('timing') and info['timing'] != '不限':
        parts.append(info['timing'] + '吃')
    s = '，'.join(parts) + '。'
    s += '我已经发给家里人确认，确认好了我会按时提醒您。'
    return (elder_call + '，' if elder_call else '') + s


# ---------------------------------------------------------------- 服药确认

def judge_intake(cli, frames, meds=(), *, model=None, times=None):
    """frames：按时间顺序的 JPEG 字节列表（建议 6~8 帧）。返回 dict：took(yes/no/unsure)、各步骤、reason、key_frame。"""
    import time
    n = len(frames)
    content = [mc.text_part(INTAKE_PROMPT.format(n=n, meds='、'.join(meds) or '若干'))]
    for i, f in enumerate(frames):
        cap = f'第 {i + 1} 帧' + (f'（{times[i]:.1f} 秒）' if times else '')
        content += [mc.text_part(cap), mc.image_part(f)]
    t0 = time.monotonic()
    msg = cli.chat(model or mc.VISION_MODEL, [{'role': 'user', 'content': content}], temperature=0.1,
                   max_tokens=600, raw=True, fallbacks=mc.VISION_FALLBACK, timeout=90)
    seconds = round(time.monotonic() - t0, 2)
    try:
        v = mc.extract_json(msg.get('content') or '')
    except ValueError:
        v = {'took': 'unsure', 'reason': (msg.get('content') or '')[:80]}
    took = str(v.get('took', 'unsure')).lower()
    v['took'] = took if took in ('yes', 'no', 'unsure') else 'unsure'
    v['model'] = msg.get('_model')
    v['seconds'] = seconds
    # 只有看到"入口"才算高置信度吃下；"取药 + 喝水"但没看清入口算中等
    if v['took'] == 'yes' and v.get('mouth') is True:
        v['confidence'] = 0.9
    elif v['took'] == 'yes':
        v['confidence'] = 0.7
    elif v['took'] == 'unsure':
        v['confidence'] = 0.4
    else:
        v['confidence'] = 0.1
    return v
