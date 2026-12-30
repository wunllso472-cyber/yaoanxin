#!/usr/bin/env python3
"""服药确认评测：设备留档的服药画面（data/clips/dose*_*/）+ 人工标注 → 混淆矩阵、耗时。

每段画面是提醒后摄像头看到的关键帧（watcher.pick 选出的 6~8 帧），和 meta.json（当时的判断）。
本脚本用同样的帧重新调用 MiniCPM-V 判断，和人工标注比对，得出"吃了 / 没吃"判对的比例。

  python3 eval/intake_eval.py --make-labels /root/yaoanxin/data/clips
        # 生成 label.html（在浏览器里点选"吃了 / 没吃"，导出 labels.json）、labels.template.json、每段的 sheet.jpg。
        # truth 一律留空，要人看画面后填，不拿模型的判断当答案
  python3 eval/intake_eval.py --dir /root/yaoanxin/data/clips          # 用 labels.json 评测
  python3 eval/intake_eval.py --dir ... --model MiniCPM-V-4.7-1B       # 换模型对照

建议录这几类各若干段：正常吃药；只拿起药盒又放下；假装往嘴里放（手是空的）；喝水但没吃药；画面里没人。
不用等到点：touch /root/yaoanxin/data/.collect 打开采集模式，按「我吃药了」就录一段（不记服药），录完 rm 掉这个文件。
结果写到 eval/out/intake_<时间>.json。
"""
import argparse
import json
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
for p in (HERE.parent / 'common', Path('/maixapp/apps/yaoanxin')):
    if p.is_dir():
        sys.path.insert(0, str(p))
import mapclient as mc  # noqa: E402
import pipeline  # noqa: E402


def load_clip(d):
    frames, times = [], []
    for f in sorted(d.glob('*.jpg')):
        m = re.match(r'^\d+_(\d+(?:\.\d+)?)s\.jpg$', f.name)     # 只认 01_03.5s.jpg 这样的帧，跳过 sheet.jpg
        if not m:
            continue
        frames.append(f.read_bytes())
        times.append(float(m.group(1)))
    meta = json.loads((d / 'meta.json').read_text(encoding='utf-8')) if (d / 'meta.json').exists() else {}
    return frames, times, meta


def contact_sheet(d, frames, times, cols=4, w=320):
    """把一段的关键帧拼成一张图（带时间），方便人工标注。"""
    import io
    from PIL import Image, ImageDraw
    ims = [Image.open(io.BytesIO(f)).convert('RGB') for f in frames]
    if not ims:
        return None
    h = int(ims[0].height * w / ims[0].width)
    rows = (len(ims) + cols - 1) // cols
    sheet = Image.new('RGB', (cols * w, rows * h), (20, 20, 20))
    dr = ImageDraw.Draw(sheet)
    for k, (im, t) in enumerate(zip(ims, times)):
        x, y = (k % cols) * w, (k // cols) * h
        sheet.paste(im.resize((w, h)), (x, y))
        dr.rectangle((x, y, x + 92, y + 22), fill=(0, 0, 0))
        dr.text((x + 6, y + 5), f'#{k + 1}  {t:.1f}s', fill=(255, 255, 255))
    sheet.save(d / 'sheet.jpg', quality=85)
    return 'sheet.jpg'


LABEL_HTML = """<!DOCTYPE html><html lang="zh"><head><meta charset="utf-8"><title>服药画面标注</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
body{font-family:system-ui,"Microsoft YaHei",sans-serif;margin:0;background:#f4f1ea;color:#222}
header{position:sticky;top:0;background:#1f6f78;color:#fff;padding:10px 16px;display:flex;gap:16px;align-items:center;z-index:2}
header b{font-size:18px} header button{margin-left:auto;font-size:15px;padding:8px 14px;border:0;border-radius:8px;background:#fff;color:#1f6f78;cursor:pointer}
.clip{background:#fff;margin:14px;padding:12px;border-radius:12px;box-shadow:0 1px 3px #0002}
.clip img{width:100%;max-width:1280px;border-radius:6px;display:block}
.row{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-top:10px}
.row label{padding:8px 14px;border-radius:8px;border:2px solid #ccc;cursor:pointer;font-size:16px}
.row input[type=radio]{display:none}
.row input[value=yes]:checked+span{color:#1a7f4b;font-weight:bold}
.row input[value=no]:checked+span{color:#c0392b;font-weight:bold}
.row label:has(input:checked){border-color:#1f6f78;background:#eaf5f5}
.row input[type=text]{flex:1;min-width:200px;font-size:15px;padding:8px;border:1px solid #ccc;border-radius:8px}
.muted{color:#777;font-size:13px}
</style></head><body>
<header><b>服药画面标注</b><span id="count"></span><button onclick="save()">导出 labels.json</button></header>
<p class="muted" style="margin:10px 16px">每段看完关键帧，选"真的吃了"或"没吃"（以真实发生的为准，不要看模型怎么说）。场景可以写：正常吃药 / 拿起又放下 / 空手假装 / 只喝水 / 没人。
看不清、自己也说不准的选"跳过"，不计入评测。标完点右上角导出，把 labels.json 放回这个目录。</p>
<div id="list"></div>
<script>
const ITEMS = __ITEMS__;
const SCENES = ['正常吃药', '拿起又放下', '空手假装', '只喝水', '没人'];
const WORD = {yes: '吃了', no: '没吃', unsure: '没看清'};
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
document.getElementById('list').innerHTML = ITEMS.map((it, i) => `
<div class="clip"><div><b>${i + 1}. ${esc(it.clip)}</b> <span class="muted">${it.sample ? '采集样本' : '真实提醒'} · 结束：${esc(it.end)} · 最后记成：${esc(it.recorded_as || '没记')}</span></div>
${it.sheet ? `<img src="${esc(it.clip)}/${esc(it.sheet)}" loading="lazy">` : '<p class="muted">没有关键帧</p>'}
<div class="row">
<label><input type="radio" name="t${i}" value="yes" ${it.truth === 'yes' ? 'checked' : ''}><span>真的吃了</span></label>
<label><input type="radio" name="t${i}" value="no" ${it.truth === 'no' ? 'checked' : ''}><span>没吃</span></label>
<label><input type="radio" name="t${i}" value="" ${!it.truth ? 'checked' : ''}><span>跳过</span></label>
<input type="text" id="s${i}" list="scenes" placeholder="场景" value="${esc(it.scene)}"></div>
<details class="muted" style="margin-top:6px"><summary>模型当时的判断（标完再看）</summary>${esc(WORD[it.device_said] || it.device_said)}：${esc(it.device_reason)}</details>
</div>`).join('') + `<datalist id="scenes">${SCENES.map(s => `<option value="${s}">`).join('')}</datalist>`;
function collect() {
  return ITEMS.map((it, i) => ({...it, truth: (document.querySelector(`input[name=t${i}]:checked`) || {}).value || '',
    scene: document.getElementById('s' + i).value.trim()}));
}
function count() {
  const c = collect(); document.getElementById('count').textContent =
    `已标 ${c.filter(x => x.truth).length} / ${c.length}（吃了 ${c.filter(x => x.truth === 'yes').length}，没吃 ${c.filter(x => x.truth === 'no').length}）`;
}
document.addEventListener('change', count); count();
function save() {
  const out = collect().map(({clip, truth, scene, device_said, device_reason}) => ({clip, truth, scene, device_said, device_reason}));
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([JSON.stringify(out, null, 1)], {type: 'application/json'}));
  a.download = 'labels.json'; a.click();
}
</script></body></html>"""


def make_labels(root):
    """生成标注模板 labels.template.json、每段的关键帧拼图 sheet.jpg、标注页 label.html。
    truth 一律留空：要人看了画面再填，不拿模型的判断当答案（否则没改的条目会把准确率虚高）。
    已有 labels.json 时保留里面标过的结果。"""
    root = Path(root)
    old = {}
    if (root / 'labels.json').exists():
        old = {x['clip']: x for x in json.loads((root / 'labels.json').read_text(encoding='utf-8'))}
    items = []
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        frames, times, meta = load_clip(d)
        v = meta.get('verdict') or {}
        prev = old.get(d.name, {})
        items.append({'clip': d.name, 'truth': prev.get('truth', ''), 'scene': prev.get('scene', ''),
                      'device_said': v.get('took'), 'device_reason': v.get('reason'), 'end': meta.get('end'),
                      'recorded_as': meta.get('recorded_as'), 'sample': bool((meta.get('dose') or {}).get('collect')),
                      'frames': len(frames), 'sheet': contact_sheet(d, frames, times)})
    (root / 'labels.template.json').write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding='utf-8')
    (root / 'label.html').write_text(LABEL_HTML.replace('__ITEMS__', json.dumps(items, ensure_ascii=False)),
                                     encoding='utf-8')
    done = sum(1 for x in items if x['truth'])
    print(f'{len(items)} 段（已标 {done}）：{root / "label.html"}、{root / "labels.template.json"}')
    print('在浏览器里打开 label.html 标注，导出的 labels.json 放回这个目录后运行：'
          f'python3 eval/intake_eval.py --dir {root}')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dir', default='/root/yaoanxin/data/clips')
    ap.add_argument('--model', default=None, help=f'默认 {mc.VISION_MODEL}')
    ap.add_argument('--make-labels', metavar='CLIP_DIR')
    a = ap.parse_args()
    if a.make_labels:
        return make_labels(a.make_labels)

    root = Path(a.dir)
    labels = [x for x in json.loads((root / 'labels.json').read_text(encoding='utf-8')) if x.get('truth') in ('yes', 'no')]
    cli = mc.Client()
    rows = []
    for lab in labels:
        frames, times, meta = load_clip(root / lab['clip'])
        meds = [m['name'] for m in ((meta.get('dose') or {}).get('meds') or [])]
        try:
            v = pipeline.judge_intake(cli, frames, meds, model=a.model, times=times)
        except Exception as e:  # noqa: BLE001
            v = {'took': 'unsure', 'reason': f'{type(e).__name__}: {e}'[:100], 'seconds': None}
        rows.append({'clip': lab['clip'], 'scene': lab.get('scene'), 'truth': lab['truth'], 'pred': v['took'],
                     'confidence': v.get('confidence'), 'seconds': v.get('seconds'), 'reason': v.get('reason'),
                     'frames': len(frames)})
        ok = '✓' if v['took'] == lab['truth'] else ('?' if v['took'] == 'unsure' else '✗')
        print(f"{ok} {lab['clip']} [{lab.get('scene') or ''}] 标注 {lab['truth']} → {v['took']}  {v.get('seconds')}s  "
              f"{(v.get('reason') or '')[:40]}", flush=True)

    if not rows:
        sys.exit('labels.json 里没有标好 truth 的样本')
    print('\n== 混淆矩阵（行 = 标注，列 = 模型）')
    print('          yes   no   unsure')
    for t in ('yes', 'no'):
        print(f'  {t:>6} ' + ''.join(f'{sum(r["truth"] == t and r["pred"] == p for r in rows):>6}'
                                     for p in ('yes', 'no', 'unsure')))
    n = len(rows)
    correct = sum(r['truth'] == r['pred'] for r in rows)
    false_yes = sum(r['truth'] == 'no' and r['pred'] == 'yes' for r in rows)
    no_cnt = sum(r['truth'] == 'no' for r in rows)
    print(f'  判对 {correct}/{n} = {correct / n:.0%}；unsure 的会让老人按键确认，不算错')
    if no_cnt:
        print(f'  最危险的错误：没吃却判成吃了 {false_yes}/{no_cnt}（这种会漏提醒，必须压到最低）')
    sec = sorted(r['seconds'] for r in rows if r['seconds'])
    if sec:
        print(f'  耗时 中位数 {sec[len(sec) // 2]}s，最长 {sec[-1]}s')
    by_scene = {}
    for r in rows:
        by_scene.setdefault(r['scene'] or '未写场景', []).append(r['truth'] == r['pred'])
    if len(by_scene) > 1:
        print('== 分场景')
        for s, v in by_scene.items():
            print(f'  {s}: {sum(v)}/{len(v)}')

    out = HERE / 'out'
    out.mkdir(exist_ok=True)
    f = out / f'intake_{time.strftime("%Y%m%d-%H%M%S")}.json'
    f.write_text(json.dumps({'model': a.model or mc.VISION_MODEL, 'rows': rows}, ensure_ascii=False, indent=1),
                 encoding='utf-8')
    print(f'\n明细已保存：{f}')


if __name__ == '__main__':
    main()
