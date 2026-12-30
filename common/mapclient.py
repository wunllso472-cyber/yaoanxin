"""MAP 模型调用：板上用扫码绑定的设备签名，电脑上用 MAP 个人 Key（环境变量 MAP_API_KEY）。

只依赖 Python 标准库；板上签名用官方 map_demos/devsig.py（OTA 自带，只读引用，不修改）。

  chat(model, messages, ...)        POST /v1/chat/completions（文本 / 图像 / 多帧）
  image_part(jpeg) / text_part(s)   拼 OpenAI 风格的多模态 content
  ocr(jpeg)                         MiniCPM-OCR-1.0 文档解析（读字）
                                    注意：MiniCPM-OCR-Jev 不是读字模型，而是 OCR 结果打分模型（图 + 候选文字 → 可信度），
                                    用法见 pipeline.jev_score
  tts(text, out_wav, ref_wav=...)   VoxCPM2 语音合成（SSE 分片落盘成 WAV），可用参考音频克隆音色
  extract_json(text)                从模型回答里取出第一个 JSON 对象 / 数组
"""
import base64
import binascii
import json
import os
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

API = os.environ.get('MAP_API_ORIGIN', 'https://api.modelbest.cn')
SHARED_DIRS = [
    os.environ.get('MAP_SHARED_DIR', ''),
    str(Path(__file__).resolve().parent),                  # 首页应用目录：mapclient.py 和 map_demos/ 同级
    str(Path(__file__).resolve().parent.parent),
    '/maixapp/apps/yaoanxin',
    '/maixapp/modelbest/current/apps/map_vision_cam2',     # OTA 自带的官方共享代码
]

TEXT_MODEL = 'MiniCPM5-15B-A2.5B'
TEXT_FALLBACK = ('MiniCPM5-2B',)
VISION_MODEL = 'MiniCPM-V-4.7-35B-A3B'
VISION_FALLBACK = ('MiniCPM-V-4.7-1B',)
OCR_MODEL = 'MiniCPM-OCR-1.0'
OCR_FALLBACK = ()
OCR_JEV_MODEL = 'MiniCPM-OCR-Jev'
TTS_MODEL = 'VoxCPM2'
NO_THINK = {'chat_template_kwargs': {'enable_thinking': False}}   # MiniCPM5 关闭思考（实测 70s → 2s）


class MapError(RuntimeError):
    def __init__(self, status, body, model='', request_id=''):
        rid = f' [x-request-id {request_id}]' if request_id else ''
        super().__init__(f'MAP HTTP {status} {model}: {body[:300]}{rid}')
        self.status, self.body, self.model, self.request_id = status, body, model, request_id

    @property
    def model_missing(self):
        return self.status in (400, 403, 404) and ('model' in self.body.lower()) and not self.policy

    @property
    def policy(self):
        """平台内容审核拒绝（400 content_policy_violation）：换模型、重试都没用。"""
        return 'content_policy' in self.body


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):     # 不跟随重定向：Authorization 头不能被转发到别的主机
        return None


_OPENER = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl.create_default_context()), _NoRedirect)


def _import_devsig():
    for d in SHARED_DIRS:
        if d and (Path(d) / 'map_demos' / 'devsig.py').is_file():
            if d not in sys.path:
                sys.path.insert(0, d)
            from map_demos import devsig  # noqa: WPS433
            from map_demos.config import credentials  # noqa: WPS433
            return devsig, credentials
    raise RuntimeError('找不到官方 map_demos（板上应在 /maixapp/modelbest/current/apps/map_vision_cam2）；'
                       '在电脑上运行请设置环境变量 MAP_API_KEY')


class Client:
    def __init__(self, api_key=None):
        key = api_key or os.environ.get('MAP_API_KEY') or os.environ.get('MODELBEST_API_KEY')
        self.devsig = None
        self.signer = None
        if key:
            self.key = key.strip()
        else:
            devsig, credentials = _import_devsig()
            c = credentials()
            self.key, self.signer, self.devsig = c.api_key, c.signer, devsig
        self.kind = '设备签名' if self.signer else '个人 Key'

    # ---------------- 传输 ----------------
    def _request(self, path, payload):
        url = API + path
        if self.signer is not None:
            s = self.devsig.build(self.signer, 'POST', url, payload=payload, api_key=self.key)
            return urllib.request.Request(s.url, data=s.body, method='POST', headers=s.headers)
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        return urllib.request.Request(url, data=body, method='POST', headers={
            'Content-Type': 'application/json', 'Authorization': 'Bearer ' + self.key})

    def _open(self, path, payload, timeout, model=''):
        last = None
        for attempt in range(3):
            req = self._request(path, payload)          # 每次重试都要新的签名（nonce/时间戳）
            try:
                return _OPENER.open(req, timeout=timeout)
            except urllib.error.HTTPError as e:
                body = e.read(2000).decode('utf-8', 'replace')
                rid = (e.headers.get('x-request-id') or '') if e.headers else ''
                if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                    last = MapError(e.code, body, model, rid)
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise MapError(e.code, body, model, rid) from None
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last = e
                if attempt == 2:
                    raise
                time.sleep(1.0)
        raise last

    # ---------------- 对话 ----------------
    def chat(self, model, messages, *, tools=None, temperature=None, max_tokens=None, timeout=90,
             fallbacks=(), raw=False, extra=None):
        """返回 assistant 文本；raw=True 时返回完整 message（含 tool_calls）。模型不可用时依次换 fallbacks。"""
        models = [model, *[m for m in fallbacks if m != model]]
        err = None
        for m in models:
            payload = {'model': m, 'messages': messages, 'stream': False}
            if tools:
                payload['tools'] = tools
            if temperature is not None:
                payload['temperature'] = temperature
            if max_tokens is not None:
                payload['max_tokens'] = max_tokens
            if extra:
                payload.update(extra)
            t0 = time.monotonic()
            try:
                with self._open('/v1/chat/completions', payload, timeout, m) as r:
                    data = json.loads(r.read().decode('utf-8'))
            except MapError as e:
                err = e
                if e.model_missing:
                    continue
                raise
            msg = data['choices'][0]['message']
            msg['_model'] = m
            msg['_seconds'] = round(time.monotonic() - t0, 2)
            msg['_usage'] = data.get('usage')
            if raw:
                return msg
            text = msg.get('content') or ''
            if isinstance(text, list):
                text = ''.join(p.get('text', '') for p in text if isinstance(p, dict))
            return text
        raise err

    def ocr(self, jpeg, prompt=None, timeout=90):
        prompt = prompt or '请识别并输出图片中的所有文字，保持原有排版。'
        return self.chat(OCR_MODEL, [{'role': 'user', 'content': [text_part(prompt), image_part(jpeg)]}],
                         timeout=timeout, fallbacks=OCR_FALLBACK)

    # ---------------- 语音 ----------------
    def tts(self, text, out_wav, *, ref_wav=None, ref_text=None, timeout=120):
        """VoxCPM2：返回 SSE（speech.audio.delta … speech.audio.done），拼成 WAV 原子写入 out_wav。
        声音描述写在文本前的括号里，如 "(温柔，语速慢)爸，该吃药了"。"""
        payload = {'model': TTS_MODEL, 'input': text, 'response_format': 'wav'}
        if ref_wav:
            data = Path(ref_wav).read_bytes() if not isinstance(ref_wav, (bytes, bytearray)) else bytes(ref_wav)
            if not data.startswith(b'RIFF') or data[8:12] != b'WAVE':
                raise ValueError('参考音频必须是 WAV')
            payload['ref_audio'] = 'data:audio/wav;base64,' + base64.b64encode(data).decode('ascii')
            if ref_text:
                payload['ref_text'] = ref_text
        out = Path(out_wav)
        out.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='.tts-', suffix='.wav', dir=str(out.parent))
        done, total = False, 0
        try:
            with os.fdopen(fd, 'wb') as f, self._open('/v1/audio/speech', payload, timeout, TTS_MODEL) as r:
                for raw in r:
                    line = raw.decode('utf-8', 'replace').strip()
                    if not line.startswith('data:'):
                        continue
                    line = line[5:].strip()
                    if not line or line == '[DONE]':
                        continue
                    ev = json.loads(line)
                    t = ev.get('type')
                    if t == 'speech.audio.delta':
                        try:
                            chunk = base64.b64decode(ev.get('audio') or ev.get('delta') or '', validate=True)
                        except binascii.Error:
                            raise ValueError('语音分片不是合法 base64') from None
                        total += len(chunk)
                        f.write(chunk)
                    elif t == 'speech.audio.done':
                        done = True
                        break
                    elif t == 'error':
                        raise ValueError(f'语音合成失败: {ev}')
            if not done or total < 44:
                raise ValueError('语音合成没有完整返回')
            os.replace(tmp, out)
            return out
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


# ---------------- 小工具 ----------------

def text_part(s):
    return {'type': 'text', 'text': s}


def image_part(jpeg):
    if isinstance(jpeg, (str, Path)):
        jpeg = Path(jpeg).read_bytes()
    return {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,' + base64.b64encode(jpeg).decode('ascii')}}


def extract_json(text):
    """取出回答里的第一个 JSON 对象或数组（模型有时会包 ```json 代码块或多说一句）。"""
    if not text:
        raise ValueError('空回答')
    s = text.strip()
    if s.startswith('```'):
        s = s.split('\n', 1)[-1]
        s = s.rsplit('```', 1)[0]
    starts = [i for i in (s.find('{'), s.find('[')) if i >= 0]
    if not starts:
        raise ValueError('回答里没有 JSON')
    start = min(starts)
    dec = json.JSONDecoder()
    obj, _ = dec.raw_decode(s[start:])
    return obj
