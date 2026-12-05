#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.30.17 回归：推文四要素（正文+热度+评论观点）+ 降级标注。

不触发真实 LLM / 网络 / CDP；用假数据与 monkeypatch 验证纯逻辑。
"""
import io
import json
import os
import sys
import time

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

import tweet_fetch as TF
import tg_group_digest as TGD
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


# ------------------------------------------------ 1) 版本号
print("== 1) 版本号 ==")
check("v1.30.17+", tuple(int(x) for x in P.__version__.split(".")) >= (1, 30, 17), P.__version__)

# ------------------------------------------------ 2) 热度解析
print("== 2) 热度解析（_parse_engagement）==")
eng = TF._parse_engagement({"views": 3713, "replies": 4, "likes": 89,
                            "retweets": 4, "quotes": 2, "bookmarks": 4,
                            "foo": "x", "bar": None})
check("六个热度字段", eng == {"浏览": 3713, "评论": 4, "赞": 89, "转发": 4, "引用": 2, "收藏": 4}, eng)
check("忽略非数字", TF._parse_engagement({"views": "abc", "likes": None}) == {}, TF._parse_engagement({"views": "abc"}))
check("零值保留", TF._parse_engagement({"views": 0, "replies": 0}) == {"浏览": 0, "评论": 0})

# ------------------------------------------------ 3) 评论抓取降级
print("== 3) 评论抓取（_fetch_replies）==")
import community_fetch as CF
_orig_avail = CF.cdp_available
_orig_replies = CF.cdp_tweet_replies
CF.cdp_available = lambda cfg=None: False
check("CDP 不可用返回 None", TF._fetch_replies("123", log=lambda *_: None) is None)
CF.cdp_available = lambda cfg=None: True
CF.cdp_tweet_replies = lambda tid, cfg=None, log=None: {"ok": True, "replies": [
    {"author": "Bitts", "handle": "bitts_io", "text": "fixing the wallet,  " + "x" * 300},
    {"author": "", "handle": "", "text": "   "},
]}
reps = TF._fetch_replies("123", log=lambda *_: None)
check("评论条数", len(reps) == 1, reps)
check("评论截断", len(reps[0]["text"]) <= TF.MAX_REPLY_CHARS, len(reps[0]["text"]))
check("评论作者handle", reps[0]["who"] == "Bitts(@bitts_io)", reps[0])
CF.cdp_tweet_replies = lambda tid, cfg=None, log=None: (_ for _ in ()).throw(RuntimeError("boom"))
check("抓取异常降级 None", TF._fetch_replies("123", log=lambda *_: None) is None)
CF.cdp_available, CF.cdp_tweet_replies = _orig_avail, _orig_replies

# ------------------------------------------------ 4) verify_links 注入热度+评论
print("== 4) verify_links 注入四要素 ==")
_orig_load, _orig_save = TF._load_cache, TF._save_cache
_orig_fetch_one, _orig_fetch_replies = TF._fetch_one, TF._fetch_replies
_mem = {}
TF._load_cache = lambda cfg=None: _mem
TF._save_cache = lambda cache, cfg=None: None
TF._fetch_one = lambda tid, log=None: {"ok": True, "text": "Tweet says SN114 is great",
                                        "author": "Mark (@markjeffrey)",
                                        "engagement": {"浏览": 3713, "评论": 2, "赞": 89}}
TF._fetch_replies = lambda tid, cfg=None, log=None: [{"who": "A(@a)", "text": "nice"},
                                                      {"who": "B(@b)", "text": "not sure"}]
ev = [{"content": "看 https://x.com/u/status/1111111111111111111"}]
st = TF.verify_links(ev, cfg={}, log=lambda *_: None)
tw = ev[0]["_tweets"][0]
check("热度注入", tw["engagement"] == {"浏览": 3713, "评论": 2, "赞": 89}, tw)
check("评论注入", len(tw["replies"]) == 2 and tw["replies_ok"] is True, tw)
check("评论统计", st["replies"] == 2, st)
check("评论缓存", "1111111111111111111" in _mem and _mem["1111111111111111111"].get("replies"), _mem)

# 无评论数时不抓评论
_mem.clear()
TF._fetch_one = lambda tid, log=None: {"ok": True, "text": "no replies", "author": "X",
                                        "engagement": {"浏览": 10, "评论": 0}}
called = []
TF._fetch_replies = lambda tid, cfg=None, log=None: called.append(tid) or []
ev2 = [{"content": "https://x.com/u/status/2222222222222222222"}]
TF.verify_links(ev2, cfg={}, log=lambda *_: None)
check("零评论不抓评论", not called, called)

# 评论抓取失败降级
_mem.clear()
TF._fetch_one = lambda tid, log=None: {"ok": True, "text": "has replies", "author": "X",
                                        "engagement": {"浏览": 10, "评论": 3}}
TF._fetch_replies = lambda tid, cfg=None, log=None: None
ev3 = [{"content": "https://x.com/u/status/3333333333333333333"}]
TF.verify_links(ev3, cfg={}, log=lambda *_: None)
tw3 = ev3[0]["_tweets"][0]
check("评论失败标注", tw3["replies_ok"] is False and "未能核实" in tw3["reply_note"], tw3)

# 缓存命中（同一 id 抓两次：第二次正文/热度都走缓存）
_mem.clear()
TF._fetch_one = lambda tid, log=None: {"ok": True, "text": "cached body", "author": "X",
                                        "engagement": {"浏览": 100, "评论": 0}}
TF._fetch_replies = lambda tid, cfg=None, log=None: []
TF.verify_links([{"content": "https://x.com/u/status/4444444444444444444"}], cfg={}, log=lambda *_: None)
st4 = TF.verify_links([{"content": "https://x.com/u/status/4444444444444444444"}], cfg={}, log=lambda *_: None)
check("缓存命中", st4["cached"] >= 1 and st4["fetched"] == 0, st4)

TF._load_cache, TF._save_cache = _orig_load, _orig_save
TF._fetch_one, TF._fetch_replies = _orig_fetch_one, _orig_fetch_replies

# ------------------------------------------------ 5) _tweet_lines 四要素输入行
print("== 5) _tweet_lines 四要素 ==")
e = {"_tweets": [{
    "ok": True, "id": "1", "author": "Mark Jeffrey (@markjeffrey)",
    "text": "Testing bitts_io wallet issue", "engagement": {"浏览": 3713, "评论": 4, "赞": 89},
    "replies_ok": True, "replies": [{"who": "Bitts(@bitts_io)", "text": "fixing it"},
                                     {"who": "Oli(@oli_soma)", "text": "on it"}],
    "note": "", "reply_note": "",
}]}
lines = TGD._tweet_lines(e)
joined = "\n".join(lines)
check("发布人出现", "发布人 Mark Jeffrey (@markjeffrey)" in joined, joined)
check("热度出现", "浏览 3713 评论 4 赞 89" in joined, joined)
check("评论观点出现", "Bitts(@bitts_io)：fixing it" in joined, joined)
check("多位评论人", "Oli(@oli_soma)" in joined, joined)
check("不贴链接", "https://" not in joined, joined)

e2 = {"_tweets": [{
    "ok": True, "id": "2", "author": "X", "text": "some text",
    "engagement": {"浏览": 10, "评论": 3}, "replies_ok": False, "replies": [],
    "note": "", "reply_note": "评论内容未能核实",
}]}
j2 = "\n".join(TGD._tweet_lines(e2))
check("降级标注", "评论内容未能核实" in j2 and "禁止编造" in j2, j2)
check("仍报评论数", "评论 3" in j2, j2)

e3 = {"_tweets": [{"ok": False, "note": "内容未能核实（fake）"}]}
j3 = "\n".join(TGD._tweet_lines(e3))
check("正文失败标注", "内容未能核实" in j3 and "禁止编造推文正文" in j3, j3)

# ------------------------------------------------ 6) 提示词四要素约束
print("== 6) 提示词四要素 ==")
sp = TGD.TG_GROUP_SYSTEM_PROMPT
check("四要素①转发人", "①转发人" in sp, sp[:200])
check("四要素②发布人", "②发布人" in sp)
check("四要素③内容观点", "③内容观点" in sp)
check("四要素④热度与评论观点", "④热度与评论观点" in sp)
check("按真实数字反馈", "按真实数字反馈" in sp)
check("严禁编造热度", "严禁编造或估算没给的数字" in sp)
check("未抓到评论标注", "评论内容未能核实（共 N 条）" in sp)

# ------------------------------------------------ 7) 规则文档 v1.27
print("== 7) 规则文档 ==")
rule = open(r"E:\子网投研档案\DTAO日报项目-规则文档.md", encoding="utf-8").read()
_vlines = [l for l in rule.splitlines() if l.startswith("- **版本**：v1.")]
check("文档版本 >= v1.27",
      any(int(l.split("v1.")[-1].strip()) >= 27 for l in _vlines))
check("四要素规则", "推文四要素（v1.27 硬性" in rule)
check("热度字段写入规则", "views/replies/likes/retweets/quotes/bookmarks" in rule)

print("\n结果：PASS=%d FAIL=%d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
