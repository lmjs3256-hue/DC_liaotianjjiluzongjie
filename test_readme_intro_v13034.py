#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.34：知识库/链上无业务描述时，从 GitHub README 补项目介绍。

SN33 反例：subnets.json 的 desc 为空、链上身份也没给描述，
旧逻辑 _intro_needs_recheck('') 直接 return False → 不复核 → 写「未知」。
但仓库 README 里写得清清楚楚（低成本结构化数据/语义标注管道），
WorkBuddy 能读 README 所以查得到，脚本只读 releases/commits 就漏了。

回归点：
  1. 空描述 + README 命中 → 触发复核，产出具体中文介绍；
  2. 复核成功写回 meta，changed_from 非空（下期沿用档案 biz，不反复读 README）；
  3. 空描述 + 无 README（SN130）→ 保持「未知」，不拿链上数字编一句；
  4. README 解析：只取介绍段，剔除 badge / 目录 / 代码块 / 图片。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import subnet_research as SR

PASS = FAIL = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS", name)
    else:
        FAIL += 1
        print("FAIL", name, extra)


META33 = {"sn": 33, "name": "ReadyAI", "desc": "",
          "url": "", "github": "https://github.com/afterpartyai/bittensor-conversation-genome-project"}
README_EN = ("ReadyAI is an open-source pipeline that turns raw text into structured data "
             "and semantic tags for vector databases and AI applications.")


# 1) 空描述 + README → 复核成中文
calls = []
def llm(payload, system_prompt=None):
    calls.append((payload, system_prompt))
    return "把原始文本自动打标签转为结构化数据，供向量数据库和AI应用使用"

intro, changed = SR._project_intro_block(
    dict(META33), llm=llm, text_block="链上价格 0.01 τ；近30天回购 2.89 τ",
    readme_intro=README_EN, log=lambda *a: None)
check("产出中文介绍", "把原始文本自动打标签转为结构化数据" in intro, intro)
check("命中 README 时触发复核", len(calls) == 1, str(len(calls)))
check("README 放进复核素材", "一手来源" in calls[0][0] and README_EN in calls[0][0],
      calls[0][0][:200])
check("复核成功写回", changed and "README" in changed, repr(changed))


# 2) 空描述 + 无 README（SN130）→ 未获取，不调模型
calls2 = []
intro2, changed2 = SR._project_intro_block(
    {"sn": 130, "name": "Unknown", "desc": "", "url": "", "github": ""},
    llm=lambda *a, **k: calls2.append(1) or "不该被调用",
    text_block="链上区块 9606311；价格 0.004881 τ；Owner Cut 18%",
    log=lambda *a: None)
check("无 README 不调模型", not calls2, str(calls2))
check("无来源仍写未知", "SN130 Unknown：未知。" in intro2, intro2)


# 3) README 解析：从本地样本提取介绍段，剔除 badge/目录/代码块
SAMPLE = """# ReadyAI

[![Discord](https://img.shields.io/x.svg)](https://discord.gg/x)

- [Introduction](#introduction)
- [Getting Started](#getting-started)

# Introduction to ReadyAI

ReadyAI is an open-source pipeline that turns raw text into structured data and semantic tags.

```console
git clone https://github.com/x/y.git
```

## Getting Started

Install dependencies.
"""
orig_fetch = SR.fetch
SR.fetch = lambda url, **kw: (True, SAMPLE)
try:
    seg = SR._github_readme_intro(
        {"github": "https://github.com/afterpartyai/demo"}, log=lambda *a: None)
finally:
    SR.fetch = orig_fetch
check("提取到介绍句", "structured data and semantic tags" in seg, seg[:200])
check("剔除代码块", "git clone" not in seg, seg[:200])
check("剔除目录", "[Introduction]" not in seg, seg[:200])
check("剔除 badge", "img.shields.io" not in seg, seg[:200])


# 4) 非 GitHub 地址不误抓
SR.fetch = lambda url, **kw: (_ for _ in ()).throw(AssertionError("不该请求"))
try:
    seg2 = SR._github_readme_intro({"github": ""}, log=lambda *a: None)
    check("无仓库不请求", seg2 == "", seg2)
finally:
    SR.fetch = orig_fetch

print("\n通过 %d / 失败 %d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
