#!/usr/bin/env python3
"""认药评测：真实药盒照片 + 人工标注 → 字段准确率、置信度是否可靠、OCR-Jev 能不能拦住读错的字。

板上或电脑上都能跑：
  电脑：export MAP_API_KEY=...（个人 Key，不要写进仓库）；关键字段用 MiniCPM-V 定位
  板上：用设备签名；加 --npu 时关键字段用端侧 PP-OCR（NPU）定位，和设备实际流程一致

  python3 eval/ocr_eval.py                               # 跑 eval/ocr/labels.json 里的样本
  python3 eval/ocr_eval.py --dir eval/ocr --npu          # 板上
  python3 eval/ocr_eval.py --make-labels /root/yaoanxin/data/scans
        # 把设备留档的认药照片（scans/*.jpg + 识别结果）生成标注模板 labels.template.json，
        # 人工改对之后另存为 labels.json 再评测

输出三部分：
  1. 字段准确率：药名 / 规格 / 每日次数 与标注一致的比例
  2. 置信度可靠性：判为 high 的样本里有多少是全对的（精确率）；读错的样本有多少被标成了 low（拦截率）
  3. 篡改测试：把每张图的药名、规格各改一个字（形近字 / 小数点 / 换成别的药），看 OCR-Jev 区域分
     在正确文字与篡改文字之间能不能分开，并给出不同阈值下的通过率 / 误放率
结果写到 eval/out/ocr_<时间>.json。
"""
import argparse
import json
import os
import random
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
for p in (HERE.parent / 'common', HERE.parent / 'app', Path('/maixapp/apps/yaoanxin')):
    if p.is_dir():
        sys.path.insert(0, str(p))
import mapclient as mc  # noqa: E402
import pipeline  # noqa: E402

# 药名里常见的形近字（OCR 最容易读错的就是这一类）
SIMILAR = {'片': '斤', '胶': '肢', '囊': '嚢', '酸': '峻', '盐': '盆', '汀': '丁订', '地': '他', '平': '乎', '氯': '绿',
           '西': '酉', '托': '拖', '莫': '草', '磺': '黄', '苯': '笨', '钠': '纳', '钾': '甲', '素': '索', '颗': '棵',
           '粒': '拉', '丸': '九', '洛': '络', '沙': '砂', '坦': '担', '普': '谱', '尔': '尓', '二': '三', '甲': '申',
           '双': '又', '胍': '孤', '阿': '啊', '司': '可', '匹': '四', '林': '材', '他': '地', '钙': '钓', '缓': '暖'}
OTHER_DRUGS = ['盐酸二甲双胍片', '阿司匹林肠溶片', '硝苯地平控释片', '阿托伐他汀钙片', '厄贝沙坦片', '格列美脲片']


def norm(s):
    return pipeline._norm(s or '')


def tamper_name(name, rng):
    idx = [i for i, c in enumerate(name) if c in SIMILAR]
    out = []
    for i in rng.sample(idx, min(3, len(idx))):          # 每个药名最多改 3 个不同位置，每次只改一个字
        out.append(('形近字', name[:i] + rng.choice(SIMILAR[name[i]]) + name[i + 1:]))
    out.append(('换成别的药', rng.choice([d for d in OTHER_DRUGS if d != name])))
    return out


def tamper_spec(spec, rng):
    import re
    m = re.search(r'\d+(?:\.\d+)?', spec or '')
    if not m:
        return []
    n = m.group(0)
    if '.' in n:
        bad = n.replace('.', '')
    elif len(n) >= 2:
        bad = n[0] + '.' + n[1:]
    else:
        bad = n + '0'
    return [('剂量数字', spec[:m.start()] + bad + spec[m.end():])]


def field_ok(truth, pred, key):
    if key not in truth or truth[key] in (None, ''):
        return None
    if key == 'times_per_day':
        return str(pred.get(key)) == str(truth[key])
    return norm(pred.get(key)) == norm(truth[key])


def make_labels(scan_dir):
    scan_dir = Path(scan_dir)
    items = []
    for jpg in sorted(scan_dir.glob('*.jpg')):
        meta = jpg.with_suffix('.json')
        info = {}
        if meta.exists():
            info = (json.loads(meta.read_text(encoding='utf-8')).get('info') or {})
        items.append({'file': str(jpg), 'name': info.get('name') or '', 'spec': info.get('spec') or '',
                      'times_per_day': info.get('times_per_day'), 'note': '请对照照片改成正确值；不是药盒的删掉这一条'})
    out = scan_dir / 'labels.template.json'
    out.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding='utf-8')
    print(f'已生成 {out}（{len(items)} 条）。人工改对后另存为 labels.json，再用 --dir {scan_dir} 评测')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dir', default=str(HERE / 'ocr'), help='放照片和 labels.json 的目录')
    ap.add_argument('--npu', action='store_true', help='板上：用端侧 PP-OCR 定位关键字段')
    ap.add_argument('--no-tamper', action='store_true', help='跳过篡改测试')
    ap.add_argument('--make-labels', metavar='SCAN_DIR', help='从设备留档生成标注模板')
    ap.add_argument('--seed', type=int, default=7)
    a = ap.parse_args()
    if a.make_labels:
        return make_labels(a.make_labels)

    root = Path(a.dir)
    labels = json.loads((root / 'labels.json').read_text(encoding='utf-8'))
    cli = mc.Client()
    rng = random.Random(a.seed)
    npu = None
    if a.npu:
        import npu_ocr
        npu = npu_ocr.detect_lines

    rows, tamper = [], []
    for lab in labels:
        path = Path(lab['file'])
        path = path if path.is_absolute() else root / path
        jpeg = path.read_bytes()
        lines = npu(jpeg) if npu else None
        t0 = time.monotonic()
        try:
            r = pipeline.read_medicine(cli, jpeg, npu_lines=lines)
        except Exception as e:  # noqa: BLE001
            r = {'ok': False, 'reason': f'{type(e).__name__}: {e}'[:120]}
        sec = round(time.monotonic() - t0, 2)
        info = r.get('info') or {}
        res = {k: field_ok(lab, info, k) for k in ('name', 'spec', 'times_per_day')}
        judged = [v for v in res.values() if v is not None]
        all_ok = bool(r.get('ok')) and all(judged)
        row = {'file': path.name, 'ok': r.get('ok'), 'reason': r.get('reason'), 'seconds': sec,
               'pred': {k: info.get(k) for k in ('name', 'spec', 'dose', 'times_per_day')},
               'truth': {k: lab.get(k) for k in ('name', 'spec', 'times_per_day')}, 'fields': res,
               'all_ok': all_ok, 'confidence': r.get('confidence'), 'doc_jev': r.get('jev'),
               'checks': r.get('checks'), 'timing': r.get('timing')}
        rows.append(row)
        print(f"{'✓' if all_ok else '✗'} {path.name}  {info.get('name')} | {info.get('spec')} | 置信 {r.get('confidence')}"
              f" | {sec}s  {'' if r.get('ok') else r.get('reason')}", flush=True)

        if a.no_tamper or not r.get('ok'):
            continue
        # 篡改测试：和设备流程一样，取识别时裁出来的那一行（checks 里的 line / box），
        # 比较"这一行的原文"和"把其中的药名 / 规格改了一个字"的 OCR-Jev 分数
        for field, key, fn in (('药名', 'name', tamper_name), ('规格', 'spec', tamper_spec)):
            truth = lab.get(key)
            c = next((c for c in r.get('checks') or [] if c['field'] == field and c.get('box')), None)
            if not truth or not c:
                print(f'    {field}：识别时没定位到这一行，跳过篡改测试')
                continue
            line = c['line']
            crop = pipeline.crop_jpeg(jpeg, c['box'])
            good = pipeline.jev_score(cli, crop, line)[0]
            tamper.append({'file': path.name, 'field': field, 'kind': '正确', 'text': line, 'jev': good, 'by': c.get('by')})
            target = truth if truth in line else line
            for kind, bad in fn(target, rng):
                bad_line = line.replace(target, bad, 1)
                s = pipeline.jev_score(cli, crop, bad_line)[0]
                tamper.append({'file': path.name, 'field': field, 'kind': kind, 'text': bad_line, 'jev': s,
                               'by': c.get('by')})
                print(f'    {field}「{line}」{good if good is None else round(good, 3)}  {kind}「{bad_line}」'
                      f' {s if s is None else round(s, 3)}', flush=True)

    # ---------- 汇总
    n = len(rows)
    print(f'\n== 字段准确率（{n} 张）')
    for k, label in (('name', '药名'), ('spec', '规格'), ('times_per_day', '每日次数')):
        v = [r['fields'][k] for r in rows if r['fields'][k] is not None]
        if v:
            print(f'  {label}: {sum(v)}/{len(v)} = {sum(v) / len(v):.0%}')
    high = [r for r in rows if r['confidence'] == 'high']
    wrong = [r for r in rows if r['ok'] and not r['all_ok']]
    print('== 置信度')
    if high:
        print(f'  判为 high 的 {len(high)} 张里全对 {sum(r["all_ok"] for r in high)} 张（精确率 '
              f'{sum(r["all_ok"] for r in high) / len(high):.0%}）')
    if wrong:
        print(f'  读错的 {len(wrong)} 张里被标成 low {sum(r["confidence"] == "low" for r in wrong)} 张（拦截率 '
              f'{sum(r["confidence"] == "low" for r in wrong) / len(wrong):.0%}）')
    else:
        print('  没有读错的样本，拦截率无法统计（需要更多、更难的照片）')
    sec = sorted(r['seconds'] for r in rows)
    if sec:
        print(f'  耗时 中位数 {sec[len(sec) // 2]}s，最长 {sec[-1]}s')

    summary = {}
    if tamper:
        print('== 篡改测试（OCR-Jev 区域分）')
        pos = [t['jev'] for t in tamper if t['kind'] == '正确' and t['jev'] is not None]
        neg = [t['jev'] for t in tamper if t['kind'] != '正确' and t['jev'] is not None]
        for kind in sorted({t['kind'] for t in tamper}):
            v = [t['jev'] for t in tamper if t['kind'] == kind and t['jev'] is not None]
            if v:
                print(f'  {kind}: {len(v)} 条，平均 {sum(v) / len(v):.3f}，最低 {min(v):.3f}，最高 {max(v):.3f}')
        for th in (0.5, 0.7, 0.8, 0.9, 0.95):
            tp = sum(s >= th for s in pos) / len(pos) if pos else 0
            fp = sum(s >= th for s in neg) / len(neg) if neg else 0
            mark = '  ← 当前阈值' if abs(th - pipeline.FIELD_ACCEPT) < 1e-9 else ''
            print(f'  阈值 {th:.2f}: 正确文字通过 {tp:.0%}，篡改文字误放 {fp:.0%}{mark}')
            summary[str(th)] = {'pass': tp, 'false_pass': fp}

    out = HERE / 'out'
    out.mkdir(exist_ok=True)
    f = out / f'ocr_{time.strftime("%Y%m%d-%H%M%S")}.json'
    f.write_text(json.dumps({'rows': rows, 'tamper': tamper, 'threshold_sweep': summary,
                             'field_accept': pipeline.FIELD_ACCEPT, 'npu': bool(npu)},
                            ensure_ascii=False, indent=1, default=str), encoding='utf-8')
    print(f'\n明细已保存：{f}')


if __name__ == '__main__':
    main()
