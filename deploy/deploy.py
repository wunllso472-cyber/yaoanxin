"""在电脑上运行：把药安心上传到板子并安装。

  PowerShell:  $env:PINEACAM_HOST = "192.168.3.204"; python yaoanxin/deploy/deploy.py
  加 --selftest 安装后跑一遍板上自检（会用摄像头拍几张、用扬声器说一句话）。
板子地址见板子「设置 → 设备信息」；也可以用 USB 链路地址。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))   # 同目录的 board.py（SSH，需要 paramiko）
import board  # noqa: E402

REMOTE = '/root/yaoanxin'


def main():
    board.run(f'mkdir -p {REMOTE}/data')
    for sub in ('common', 'service', 'app', 'harness', 'deploy', 'eval'):
        path = os.path.join(ROOT, sub)
        if os.path.isdir(path):
            board.put(path, f'{REMOTE}/{sub}')
    code = board.run(f"sed -i 's/\\r$//' {REMOTE}/deploy/*.sh {REMOTE}/deploy/*.service && sh {REMOTE}/deploy/install.sh")
    if code == 0 and '--selftest' in sys.argv:
        os.environ.setdefault('PINEACAM_TIMEOUT', '600')
        code = board.run(f'cd {REMOTE} && python3 deploy/selftest.py')
    sys.exit(code)


if __name__ == '__main__':
    main()
