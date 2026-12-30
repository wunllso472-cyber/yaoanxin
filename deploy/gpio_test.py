#!/usr/bin/env python3
"""药盒接线测试：让一个引脚上的 LED 闪 5 次，或读开盖开关 10 秒。

  python3 gpio_test.py A0          # LED 接在 A0：闪 5 次
  python3 gpio_test.py A6 --input  # 开关接在 A6（另一端接 GND）：每 0.5 秒打印一次电平

可用引脚：python3 -c "from maix import pinmap; print(pinmap.get_pins())"
注意 A21/A22 被系统串口协议占用，不要用。确认好后写进 /root/yaoanxin/box.json（格式见 app/gpio_box.py）。
"""
import sys
import time

from maix import gpio, pinmap

pin = sys.argv[1] if len(sys.argv) > 1 else 'A0'
pinmap.set_pin_function(pin, 'GPIO' + pin)
if '--input' in sys.argv:
    g = gpio.GPIO('GPIO' + pin, gpio.Mode.IN, gpio.Pull.PULL_UP)
    for _ in range(20):
        print(pin, '电平', g.value(), flush=True)
        time.sleep(0.5)
else:
    g = gpio.GPIO('GPIO' + pin, gpio.Mode.OUT)
    for i in range(5):
        g.value(1)
        print(pin, '亮', flush=True)
        time.sleep(0.4)
        g.value(0)
        time.sleep(0.4)
    print('结束：LED 应该闪了 5 次')
