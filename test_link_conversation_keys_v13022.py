#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.22 回归：链接解读 + 引用对话合并 + 重要人物名单。

不触发真实 LLM / 网络 / CDP；用假数据与 monkeypatch 验证纯逻辑。
"""
import io
import json
import os
import sys

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

import pipeline as P

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  ✅", name)
    else:
        FAIL += 1
        print("  ❌", name, "|", str(detail)[:220])


print("== 1) 版本号 ==")
check("v1.30.22+", tuple(int(x) for x in P.__version__.split(".")) >= (1, 30, 22), P.__version__)

print("== 2) 纯推文链接消息不再被过滤 ==")
URL = "https://x.com/someone/status/2127770943883804923?s=20"
check("纯链接=实质消息", P.is_substantive(URL) is True, P.is_substantive(URL))
check("纯链接绕过NOISE", not (P.NOISE.match(URL) and not P.is_substantive(URL)))
check("普通网址仍是水聊", P.is_substantive("https://example.com/a/b") is False,
      P.is_substantive("https://example.com/a/b"))
check("纯表情仍是水聊", P.is_substantive("🔥🔥") is False)

print("== 3) 链接解读四要素渲染 ==")
fake_tweets = [{
    "ok": True, "text": "Trishool Betalist is open, 25M tokens a day.",
    "author": "Trishool (@trishoolai)",
    "engagement": {"浏览": 887, "评论": 2, "赞": 15},
    "replies": [{"who": "alice(@alice)", "text": "looks great"}],
    "replies_ok": True, "note": "", "reply_note": "",
}]
lines = P._tweet_interpret_lines(fake_tweets)
blob = "\n".join(lines)
check("有发布人", "发布人" in blob, blob)
check("有正文观点", "Betalist is open" in blob, blob)
check("有热度数字", "浏览 887" in blob and "赞 15" in blob, blob)
check("有评论观点", "评论观点（可见回复）" in blob and "alice" in blob, blob)
# 失败降级：如实标注、不编造
fail_lines = "\n".join(P._tweet_interpret_lines([{"ok": False, "note": "内容未能核实（超时）"}]))
check("失败如实标注", "内容未能核实" in fail_lines and "禁止编造" in fail_lines, fail_lines)

print("== 4) @提及替换（谁回应谁）==")
author_ids = {"123": "alice", "456": "kakashi"}
src = "<@123> did you open source taoapp yet? and <@456> what about SN41"
out = P._mention_label(src, author_ids)
check("<@id>换成名字", "@alice" in out and "@kakashi" in out, out)
check("无残留数字ID", "<@" not in out, out)

print("== 5) 核心人物名单（dtt监控反查）==")
cfg = P.load_config()
keys = P._daily_key_authors(cfg)
for who in ("baobab", "kakashi", "orange"):
    check("%s 是核心人物" % who, P._is_daily_key(who, cfg), keys)
check("默认名单含kakashi", "kakashi" in P.DEFAULT_DAILY_KEY_AUTHORS, P.DEFAULT_DAILY_KEY_AUTHORS)
check("extra配置可叠加", "kakashi" in P._daily_key_authors({"daily_key_authors_extra": ["kakashi"]}))

print("== 6) 提示词硬规则 ==")
sp = P.SYSTEM_PROMPT
check("对话链规则", "对话链" in sp and "多轮对话" in sp)
check("链接四要素规则", "转发人" in sp and "发布人" in sp and "评论观点" in sp)
check("重要人物全覆盖规则", "重要人物表态全覆盖" in sp and "baobab" in sp)
cp = P.COMPRESS_PROMPT
check("压缩禁删对话链", "多轮对话" in cp and "不许整条砍掉" in cp)
check("压缩禁删链接四要素", "四要素" in cp)

print("== 7) build_text_block 注入解读与关注人物 ==")
items = [(0, "12:00", "alice", "<@123> " + URL)]
block = P.build_text_block(
    "price-talk", "2026-12-01", items, cfg=cfg,
    link_map={1: fake_tweets}, author_ids=author_ids,
    watch_authors=["orange1004", "5gurl"])
check("消息行含回复标记", "↳回复" in block and "@alice" in block, block[:500])
check("块里有链接解读", "🔗链接解读" in block, block[-400:])
check("块里有dtt关注人物", "dtt 监控关注人物" in block and "orange1004" in block)
check("对话规则在输入里", "谁主张" in block)

print("\n合计 PASS=%d FAIL=%d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
