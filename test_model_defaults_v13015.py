#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.15 自测：SN53/SN28 默认 kimi-k3.1-pro，旧 kimi-k3 保留回退档案。"""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import llm_profiles as LP
import pipeline as P
import tg_listener as TL

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS %s" % name)
    else:
        FAIL += 1
        print("  FAIL %s %s" % (name, extra))


print("=== v1.30.15 SN53/SN28 默认模型 ===")

profs, act = LP.list_profiles()
by_name = {p["name"]: p for p in profs}

for sn in ("sn53", "sn28"):
    check("%s 默认 pro" % sn, by_name.get(sn, {}).get("model") == "kimi-k3.1-pro",
          by_name.get(sn))
    check("%s 回退档案保留旧版" % sn,
          by_name.get(sn + "-k3", {}).get("model") == "kimi-k3", by_name.get(sn + "-k3"))
    check("%s 回退档案沿用网关" % sn,
          by_name.get(sn, {}).get("base_url") == by_name.get(sn + "-k3", {}).get("base_url"))
    check("%s 回退档案沿用密钥" % sn,
          by_name.get(sn, {}).get("key_mask") == by_name.get(sn + "-k3", {}).get("key_mask"))

cur = LP.current()
check("主配置已切到新默认模型", cur["model"] == "kimi-k3.1-pro", cur)
check("当前档案仍是 sn53", (act or "").lower() == "sn53", act)

# add() 显式可选项覆盖 / 未传时沿用旧值（用临时配置，不碰真实 config.json）
orig_path = LP.CONFIG_PATH
fd, tmp = tempfile.mkstemp(prefix="llm_test_", suffix=".json", dir=HERE)
os.close(fd)
try:
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"llm_profiles": [{"name": "demo", "base_url": "https://x/v1",
                                      "model": "old", "api_key": "k",
                                      "extra_params": {"thinking": {"type": "disabled"}},
                                      "max_tokens": 5000, "timeout": 100}]}, f)
    LP.CONFIG_PATH = tmp
    LP.add("demo", "https://x/v1", "new", "k", extra_params={}, max_tokens=123, timeout=7)
    cfg = LP._load()
    p = cfg["llm_profiles"][0]
    check("显式可选项覆盖", p["extra_params"] == {} and p["max_tokens"] == 123
          and p["timeout"] == 7, p)
    LP.add("demo", "https://x/v1", "new2", "k")
    p2 = LP._load()["llm_profiles"][0]
    check("未传可选项沿用旧值", p2.get("max_tokens") == 123 and p2.get("timeout") == 7, p2)
finally:
    LP.CONFIG_PATH = orig_path
    os.unlink(tmp)

help_txt = TL.HELP_TEXT if hasattr(TL, "HELP_TEXT") else ""
if not help_txt:
    src = open(os.path.join(HERE, "tg_listener.py"), encoding="utf-8").read()
else:
    src = help_txt
check("帮助文本提示默认 pro", "kimi-k3.1-pro" in src and "sn53-k3" in src)
check("版本号已更新", tuple(int(x) for x in P.__version__.split(".")) >= (1, 30, 15),
      P.__version__)

print("\n结果：%d PASS / %d FAIL" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
