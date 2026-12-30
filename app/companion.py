"""聊一聊：MiniCPM-o 4.5 实时音视频陪伴 + MiniCPM5-15B 后台代理。

MiniCPM-o 4.5 实时会话没有 Function Call，所以：
  1. 会话开始前，把"今天的用药安排和完成情况"写进 system_prompt，老人问"我吃过药没有"时它能如实回答、防止重复吃；
  2. 会话结束后，把它说过的话交给 MiniCPM5-15B-A2.5B（支持 Function Call），由 15B 判断要不要
     记录吃药、记录身体不适、给家人带话，再调用板上服务的工具执行。
o5 开通后换成 O5 Harness：前台 o5 直接调用同一组工具（harness/tools.json），本模块保留作备用。
"""
import json
import logging
import time
import urllib.request
from datetime import datetime

import mapclient as mc

log = logging.getLogger('yaoanxin.chat')
SERVICE = 'http://127.0.0.1:8100'
SLOT_NAMES = {'早': '早上', '中': '中午', '晚': '晚上', '睡前': '睡前'}
STATUS = {'taken': '已经吃过', 'missed': '超时没吃（漏服）', 'pending': '还没到点', 'reminding': '到点了还没吃'}


def build_prompt(state):
    call = (state.get('settings') or {}).get('elder_call') or '您'
    lines = []
    for d in state.get('today') or []:
        meds = '、'.join(f'{m["name"]}{m["dose"]}（{m["timing"]}）' for m in d['meds'])
        st = STATUS.get(d['status'], d['status'])
        if d['status'] == 'taken' and d.get('taken'):
            st += f'（{d["taken"]}）'
        lines.append(f'- {SLOT_NAMES.get(d["slot"], d["slot"])} {d["due"]}：{meds} —— {st}')
    plan = '\n'.join(lines) or '- 今天没有安排吃药'
    return f"""你是"药安心"，住在老人家里的用药小管家，也是会看会听的聊天伙伴。你通过摄像头看到画面，用语音和老人说话。
说话方式：口语、简短、语速慢一点，每次不超过三句话；称呼老人"{call}"；不要念符号和列表。
现在时间 {datetime.now().strftime('%H:%M')}。今天的用药安排和完成情况（以此为准）：
{plan}
规则：
一、老人问"吃过药没有""这顿该不该吃"，严格按上面的情况回答。已经吃过的，一定要说"已经吃过了，不要重复吃"。
二、你只转述说明书上的用法；加量、减量、停药、换药，一律请老人问医生或子女，不要自己给建议。
三、老人说刚吃了药，你回答时要说出是哪一顿，例如"好的，早上的药我记下了"。
四、老人说身体不舒服，先关心，问清楚哪里不舒服、多久了，并说"我会告诉家里人"；如果是胸痛、喘不上气、摔倒、说话不清，让老人马上打 120 或叫邻居。
五、老人想让你给子女带话，说"好，我帮您转告"，并把要带的话复述一遍。
六、可以陪老人聊家常、讲讲天气和健康常识，语气亲切耐心，不推销任何东西。"""


class Transcript:
    """收集 4.5 每一轮说的话（兼容增量和累积两种下发方式）。"""

    def __init__(self):
        self.turns = []
        self.cur = ''

    def add(self, piece):
        if self.cur and piece.startswith(self.cur):
            self.cur = piece
        else:
            self.cur += piece

    def flush(self):
        t = self.cur.strip()
        self.cur = ''
        if len(t) >= 2:
            self.turns.append(t)


AGENT_TOOLS = [
    {'type': 'function', 'function': {
        'name': 'mark_taken', 'description': '老人在对话里说自己刚吃了某一顿的药，记录下来',
        'parameters': {'type': 'object', 'properties': {
            'slot': {'type': 'string', 'enum': ['早', '中', '晚', '睡前'], 'description': '哪一顿'}}, 'required': ['slot']}}},
    {'type': 'function', 'function': {
        'name': 'report_symptom', 'description': '老人说身体不舒服，记录症状，严重时立即通知家人',
        'parameters': {'type': 'object', 'properties': {
            'text': {'type': 'string', 'description': '症状描述，如 早上起来头晕，持续半小时'},
            'severity': {'type': 'string', 'enum': ['一般', '严重', '紧急']}}, 'required': ['text']}}},
    {'type': 'function', 'function': {
        'name': 'notify_family', 'description': '老人请你给子女带话',
        'parameters': {'type': 'object', 'properties': {
            'message': {'type': 'string', 'description': '要带的话，用老人的口吻'}}, 'required': ['message']}}},
]

AGENT_SYSTEM = """你是用药小管家的后台助手。下面是小管家和老人语音聊天时，小管家说过的话（按顺序；老人的话没有转写，
请从小管家的回应里推断老人说了什么）。只在对话里明确出现以下情况时调用工具，没有就不要调用：
- 老人说自己刚吃了某一顿的药 → mark_taken
- 老人说身体不舒服 → report_symptom（胸痛、喘不上气、摔倒、说话不清 = 紧急）
- 老人请小管家给子女带话 → notify_family
可以同时调用多个工具。现在时间 {now}，今天各顿的时间：{slots}。"""


def call_service(path, body, timeout=8):
    req = urllib.request.Request(SERVICE + path, data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
                                 method='POST', headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))


def after_chat(cli, turns, state):
    """会话结束后：15B 读对话、决定调用哪些工具，再由板上服务执行。返回执行结果列表。"""
    if not turns:
        return []
    slots = '、'.join(f'{d["slot"]} {d["due"]}' for d in state.get('today') or []) or '无'
    convo = '\n'.join(f'{i + 1}. {t}' for i, t in enumerate(turns[-30:]))
    t0 = time.monotonic()
    msg = cli.chat(mc.TEXT_MODEL, [
        {'role': 'system', 'content': AGENT_SYSTEM.format(now=datetime.now().strftime('%H:%M'), slots=slots)},
        {'role': 'user', 'content': convo}], tools=AGENT_TOOLS, temperature=0.1, max_tokens=1500, raw=True,
        extra=mc.NO_THINK, timeout=60)                     # 关闭思考：实测 1.6 秒，三个工具都能调出来
    calls = msg.get('tool_calls') or []
    log.info('后台代理 %.1fs，工具调用 %d 个', time.monotonic() - t0, len(calls))
    done = []
    for c in calls:
        fn = (c.get('function') or {})
        name = fn.get('name')
        try:
            args = json.loads(fn.get('arguments') or '{}')
        except ValueError:
            args = {}
        if name not in ('mark_taken', 'report_symptom', 'notify_family'):
            continue
        if name == 'mark_taken':
            args['method'] = 'voice'
        try:
            res = call_service('/tools/' + name, args)
        except Exception as e:  # noqa: BLE001
            res = {'ok': False, 'message': str(e)}
        done.append({'tool': name, 'args': args, 'result': res.get('message')})
    try:
        call_service('/api/event', {'kind': 'chat', 'text': f'聊天 {len(turns)} 轮；后台代理执行：'
                                    + ('；'.join(f'{d["tool"]}({json.dumps(d["args"], ensure_ascii=False)})' for d in done)
                                       or '无'), 'data': {'turns': turns[-30:], 'actions': done}})
    except Exception:  # noqa: BLE001
        pass
    return done
