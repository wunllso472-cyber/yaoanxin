"""服药观察：摄像头 + 板上 NPU 手部检测（hand_landmarks.mud，实测 5ms/帧）。

端侧负责"什么时候看、看哪几帧"，云端 MiniCPM-V 负责"看懂有没有吃下去"：
  - 每帧做手部检测，画面上画出手的位置，让老人知道"它在看"；
  - 每 0.5 秒存一帧 JPEG（环形缓冲，最多保留 90 秒）；
  - 自动结束：检测到手累计 ≥ 2 秒，之后手离开画面 ≥ 3 秒 = 一次服药动作结束；
  - 选帧：只取有动作的那一段（首次出现手前 1 秒 ~ 最后一次出现后 1.5 秒），均匀挑 ≤ 8 帧给大模型。
摄像头用完立即关闭，再请求模型（板端约定）。所有时间都是相对开始观察的秒数。
"""
import logging
import time

log = logging.getLogger('yaoanxin.watch')
HAND_MODEL = '/root/models/hand_landmarks.mud'
SIZE = (640, 480)
SAVE_EVERY_S = 0.5
KEEP_S = 90
HAND_MIN_S = 2.0
GONE_S = 3.0


class Watcher:
    def __init__(self, preview_cb=None):
        self.preview_cb = preview_cb          # 每帧回调 (maix Image, 本帧手的数量)，用于屏幕显示
        self.frames = []                      # [(秒, jpeg bytes, 手的数量)]
        self.hand_time = 0.0                  # 画面里有手的累计秒数
        self.first_hand = None                # 第一次 / 最后一次看到手的秒数
        self.last_hand = None
        self.reason = ''
        self.error = None
        self.npu = False

    def run(self, stop, done, max_s=120, auto_finish=True):
        """阻塞运行，直到 stop（取消）/ done（老人点了"吃好了"）、动作自动结束或超时。返回结束原因。"""
        from maix import camera, image, nn
        det = None
        try:
            det = nn.HandLandmarks(model=HAND_MODEL)
            fmt = det.input_format()
            self.npu = True
        except Exception as e:  # noqa: BLE001  没有模型也能看，只是不能自动判断动作结束
            log.warning('手部检测模型加载失败，改为只录像: %s', e)
            fmt = image.Format.FMT_RGB888
        cam = camera.Camera(SIZE[0], SIZE[1], fmt)
        t0 = time.monotonic()
        prev = 0.0
        last_save = -SAVE_EVERY_S
        try:
            while True:
                t = time.monotonic() - t0
                if stop.is_set():
                    self.reason = 'cancel'
                    break
                if done.is_set():
                    self.reason = 'button'
                    break
                if t > max_s:
                    self.reason = 'timeout'
                    break
                img = cam.read()
                hands = []
                if det is not None:
                    try:
                        hands = det.detect(img, conf_th=0.7, iou_th=0.45, conf_th2=0.8)
                    except Exception as e:  # noqa: BLE001
                        log.warning('手部检测出错，后面只录像: %s', e)
                        det = None
                if hands:
                    self.hand_time += min(t - prev, 0.5)
                    if self.first_hand is None:
                        self.first_hand = t
                    self.last_hand = t
                prev = t
                if t - last_save >= SAVE_EVERY_S:
                    last_save = t
                    self.frames.append((t, bytes(img.to_jpeg(80).to_bytes()), len(hands)))
                    while self.frames and t - self.frames[0][0] > KEEP_S:
                        self.frames.pop(0)
                if self.preview_cb is not None:
                    shown = img.copy()
                    for h in hands:
                        try:
                            det.draw_hand(shown, h.class_id, h.points, 3, 6, box=True)
                        except Exception:  # noqa: BLE001
                            pass
                    self.preview_cb(shown, len(hands))
                if (auto_finish and self.hand_time >= HAND_MIN_S and self.last_hand is not None
                        and t - self.last_hand >= GONE_S):
                    self.reason = 'auto'
                    break
                time.sleep(0.005)
        except Exception as e:  # noqa: BLE001
            self.error = e
            self.reason = 'error'
            log.exception('观察出错')
        finally:
            cam.close()                       # 先关摄像头，再请求模型
            del cam
        return self.reason

    @property
    def saw_action(self):
        return self.hand_time >= 1.0

    def pick(self, n=8):
        """挑出给大模型看的帧：[(秒, jpeg)]，按时间顺序。"""
        if not self.frames:
            return []
        if self.first_hand is not None:
            lo, hi = self.first_hand - 1.0, self.last_hand + 1.5
            seg = [f for f in self.frames if lo <= f[0] <= hi]
        else:
            seg = self.frames[-2 * n:]
        seg = seg or self.frames[-n:]
        if len(seg) > n:
            step = (len(seg) - 1) / (n - 1)
            seg = [seg[round(i * step)] for i in range(n)]
        return [(f[0], f[1]) for f in seg]
