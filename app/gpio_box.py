"""智能药盒：每个时段一格，格上一颗 LED（PMOD GPIO 输出），可选一个开盖检测开关（GPIO 输入）。

接线和引脚写在 /root/yaoanxin/box.json，没有这个文件时整个模块是空操作（屏幕上照样显示该开哪一格）：
{
  "leds": {"早": "A0", "中": "A1", "晚": "A2", "睡前": "A4"},   // 引脚名，见外壳丝印 / MaixCAM2 引脚图
  "active_high": true,                                          // LED 正极接 GPIO（经 330Ω 电阻），负极接 GND
  "lid": "A6",                                                  // 可选：开盖开关，一端接 GPIO 一端接 GND（内部上拉）
  "lid_open_level": 1
}
引脚测试：python3 /root/yaoanxin/deploy/gpio_test.py A0
"""
import json
import logging
import threading
import time
from pathlib import Path

CONFIG = Path('/root/yaoanxin/box.json')
log = logging.getLogger('yaoanxin.box')


class PillBox:
    def __init__(self, config=CONFIG):
        self.leds = {}
        self.lid = None
        self.cfg = {}
        self._blink = None
        self._lid_events = []
        try:
            if Path(config).is_file():
                self.cfg = json.loads(Path(config).read_text(encoding='utf-8'))
                self._open()
        except Exception as e:  # noqa: BLE001  药盒是锦上添花，坏了不能影响提醒
            log.warning('药盒 GPIO 初始化失败，退回屏幕提示: %s', e)
            self.leds, self.lid = {}, None

    @property
    def enabled(self):
        return bool(self.leds)

    def _open(self):
        from maix import gpio, pinmap
        on_high = self.cfg.get('active_high', True)
        for slot, pin in (self.cfg.get('leds') or {}).items():
            pinmap.set_pin_function(pin, 'GPIO' + pin)
            g = gpio.GPIO('GPIO' + pin, gpio.Mode.OUT)
            g.value(0 if on_high else 1)
            self.leds[slot] = g
        lid = self.cfg.get('lid')
        if lid:
            pinmap.set_pin_function(lid, 'GPIO' + lid)
            self.lid = gpio.GPIO('GPIO' + lid, gpio.Mode.IN, gpio.Pull.PULL_UP)
        log.info('药盒已连接：LED %s，开盖检测 %s', list(self.leds), lid or '无')

    def _set(self, slot, on):
        g = self.leds.get(slot)
        if g is not None:
            high = self.cfg.get('active_high', True)
            g.value(1 if on == high else 0)

    def all_off(self):
        self.stop_blink()
        for s in self.leds:
            self._set(s, False)

    def show(self, slot, blink=True):
        """点亮该吃的那一格；blink=True 时闪烁，更容易被老人注意到。"""
        self.all_off()
        if slot not in self.leds:
            return
        if not blink:
            self._set(slot, True)
            return
        stop = threading.Event()

        def run():
            on = False
            while not stop.wait(0.5):
                on = not on
                self._set(slot, on)
            self._set(slot, False)
        self._blink = (stop, threading.Thread(target=run, daemon=True))
        self._blink[1].start()

    def stop_blink(self):
        if self._blink:
            self._blink[0].set()
            self._blink[1].join(timeout=1)
            self._blink = None

    def lid_open(self):
        if self.lid is None:
            return None
        return self.lid.value() == int(self.cfg.get('lid_open_level', 1))

    def watch_lid(self, stop, out):
        """在后台线程里记录开盖时刻（out 列表追加 time.monotonic()）。"""
        if self.lid is None:
            return
        last = self.lid_open()
        while not stop.wait(0.05):
            cur = self.lid_open()
            if cur and not last:
                out.append(time.monotonic())
            last = cur
