"""松果CAM 板子操作小工具（通过 USB 虚拟网卡 / Wi-Fi 的 SSH）。

用法:
  python yaoanxin/deploy/board.py run "<命令>"
  python yaoanxin/deploy/board.py put <本地文件或目录> <板上路径>
  python yaoanxin/deploy/board.py get <板上文件> <本地文件>

环境变量:
  PINEACAM_HOST  板子地址（必填），如 192.168.x.x
  PINEACAM_PASS  root 密码，默认 sipeed
"""
import os
import posixpath
import socket
import subprocess
import sys

import paramiko

def _candidates():
    env = os.environ.get("PINEACAM_HOST")
    if env:
        return [env]
    raise SystemExit("请先设置 PINEACAM_HOST=板子地址（板子「设置 → 设备信息」里能看到 IP）")


def connect():
    last = None
    for host in _candidates():
        try:
            fam = socket.AF_INET6 if ":" in host else socket.AF_INET
            sock = socket.socket(fam, socket.SOCK_STREAM)
            sock.settimeout(5)
            addr = socket.getaddrinfo(host, 22, fam, socket.SOCK_STREAM)[0][4]
            sock.connect(addr)
            cli = paramiko.SSHClient()
            cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            cli.connect(host, username="root",
                        password=os.environ.get("PINEACAM_PASS", "sipeed"),
                        sock=sock, timeout=10, allow_agent=False, look_for_keys=False)
            return cli
        except Exception as e:  # noqa: BLE001
            last = e
    raise SystemExit(f"连接板子失败: {last}")


def run(cmd, timeout=None):
    timeout = timeout or int(os.environ.get("PINEACAM_TIMEOUT", "120"))
    cli = connect()
    try:
        _, out, err = cli.exec_command(cmd, timeout=timeout)
        o = out.read().decode("utf-8", "replace")
        e = err.read().decode("utf-8", "replace")
        code = out.channel.recv_exit_status()
    finally:
        cli.close()
    sys.stdout.write(o)
    if e:
        sys.stderr.write(e)
    return code


def _put_tree(sftp, local, remote):
    if os.path.isdir(local):
        try:
            sftp.mkdir(remote)
        except OSError:
            pass
        for name in os.listdir(local):
            if name in ("__pycache__",) or name.endswith(".pyc"):
                continue
            _put_tree(sftp, os.path.join(local, name), posixpath.join(remote, name))
    else:
        sftp.put(local, remote)
        print(f"  上传 {local} -> {remote}")


def put(local, remote):
    cli = connect()
    try:
        sftp = cli.open_sftp()
        _put_tree(sftp, local, remote)
    finally:
        cli.close()


def get(remote, local):
    cli = connect()
    try:
        cli.open_sftp().get(remote, local)
    finally:
        cli.close()


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(1)
    op = sys.argv[1]
    if op == "run":
        sys.exit(run(sys.argv[2]))
    elif op == "put":
        put(sys.argv[2], sys.argv[3])
    elif op == "get":
        get(sys.argv[2], sys.argv[3])
