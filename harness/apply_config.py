#!/usr/bin/env python3
"""在板上运行：MiniCPM-o 5 开通后，把药安心的人设和 7 个工具合并进 O5 Harness 配置。

o5 开通前，药安心「聊一聊」用的是 MiniCPM-o 4.5 实时会话 + 会后 MiniCPM5-15B 调工具（app/companion.py）。
o5 开通后用本脚本切到 O5 Harness：前台 o5 边聊边直接调用板上服务的工具（http://127.0.0.1:8100/tools/...）。

- 以 /root/o5_config.json 为基础；不存在时从 config.example.json 复制（按文档要求，不只写几个字段）。
- 改前备份为 /root/o5_config.json.bak-<时间>。
- 只改：foreground.mode / taskPrompt / voice / autoStartSession、foregroundMemory.enabled、
  tools.custom.http 里的同名工具（其他自定义工具保留）。
- 称呼（如"爸"）从药安心服务的设置里读，写进人设。
- 运行前请先在首页退出 O5 Harness，否则它退出时会写回旧设置。

用法: python3 apply_config.py [--voice builtin:zh-female-calm.wav] [--no-memory] [--restore]
"""
import argparse
import glob
import json
import os
import shutil
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
USER_CFG = "/root/o5_config.json"
EXAMPLE = "/maixapp/modelbest/current/apps/map_omni_cam2/config.example.json"
SERVICE = "http://127.0.0.1:8100"


def elder_call():
    try:
        with urllib.request.urlopen(SERVICE + "/api/device/state", timeout=3) as r:
            return (json.load(r).get("settings") or {}).get("elder_call") or ""
    except OSError:
        return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--voice", default="builtin:zh-female-calm.wav")
    ap.add_argument("--no-memory", action="store_true", help="不开启前台记忆")
    ap.add_argument("--restore", action="store_true", help="恢复最近一次备份")
    a = ap.parse_args()

    if a.restore:
        baks = sorted(glob.glob(USER_CFG + ".bak-*"))
        if not baks:
            sys.exit("没有找到备份")
        shutil.copy(baks[-1], USER_CFG)
        print(f"已从 {baks[-1]} 恢复")
        return

    if os.path.exists(USER_CFG):
        base_path = USER_CFG
        shutil.copy(USER_CFG, f"{USER_CFG}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    elif os.path.exists(EXAMPLE):
        base_path = EXAMPLE
    else:
        sys.exit(f"找不到 {USER_CFG} 和 {EXAMPLE}，请先确认 O5 Harness 已通过 OTA 安装")

    with open(base_path, encoding="utf-8") as f:
        cfg = json.load(f)
    with open(os.path.join(HERE, "task_prompt.md"), encoding="utf-8") as f:
        prompt = f.read().strip()
    with open(os.path.join(HERE, "tools.json"), encoding="utf-8") as f:
        my_tools = json.load(f)

    call = elder_call()
    if call:
        prompt = f'称呼老人"{call}"。\n' + prompt
    else:
        print("提示：药安心服务没响应，人设里没写称呼（先运行 deploy/install.sh 启动服务）")

    fg = cfg.setdefault("foreground", {})
    fg["mode"] = "omni"                 # 带画面：能看到老人拿药、吃药
    fg["taskPrompt"] = prompt
    fg["voice"] = a.voice
    fg["autoStartSession"] = True
    fg["protocolVersion"] = "5"         # 文档要求保持的值
    fg["omniMode"] = "video"

    if not a.no_memory:
        cfg.setdefault("foregroundMemory", {})["enabled"] = True

    custom = cfg.setdefault("tools", {}).setdefault("custom", {})
    names = {t["name"] for t in my_tools}
    http = [t for t in custom.get("http", []) if t.get("name") not in names]
    custom["http"] = http + my_tools

    tmp = USER_CFG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, USER_CFG)
    print(f"已写入 {USER_CFG}（基于 {base_path}）：mode=omni，voice={a.voice}，称呼={call or '未设置'}，"
          f"记忆={'关' if a.no_memory else '开'}，自定义 HTTP 工具 {len(custom['http'])} 个")


if __name__ == "__main__":
    main()
