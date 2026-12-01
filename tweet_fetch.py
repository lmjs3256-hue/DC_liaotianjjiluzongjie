#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""推文链接正文 + 热度 + 评论核实（TG 群日报专用）
==========================================================
用户 v1.25.0 硬性要求：群里转发的 x.com / twitter.com 推文链接，
不能只写「某人转发了一条推特链接」就一带而过 —— 必须按推文 ID
抓取核实正文，把推文实际讲了什么提炼出来；抓取失败如实标注
「内容未能核实」，绝不编造。

v1.30.17 扩展（规则文档 v1.27 推文四要素）：
    - fxtwitter 镜像同时返回 views/replies/likes/retweets/quotes/bookmarks 热度；
    - 评论正文走真人 Edge CDP 访问 x.com 推文页抓可见回复（最多 5 条）；
    - 四项任一失败逐项如实标注，禁止编造数字/作者/观点。

实现：
    - fxtwitter 公开镜像 API（无需登录），走 pipeline.net_open（代理优先、直连兜底）。
    - 评论走 community_fetch.cdp_tweet_replies（真人 Edge CDP，webdriver=false）。
    - 按推文 ID 落持久缓存 exports/tg_group/tweet_cache.json：
      正文/热度长缓存、评论短 TTL（评论会增长），失败短 TTL 后可重试。

对外接口：
    extract_tweet_urls(text) -> [(url, tweet_id), ...]
    verify_links(events, cfg=None, log=print) -> dict
        给每条 event 附加 e["_tweets"] = [{url, id, ok, text, author,
            engagement, replies, replies_ok, note}]
        返回统计 {checked, tweets, cached, fetched, failed, replies}
"""

import datetime
import json
import os
import re
import time
import urllib.request

import pipeline as P

HERE = os.path.dirname(os.path.abspath(__file__))
TZ = datetime.timezone(datetime.timedelta(hours=8))

# 单日最多核实多少条推文（防异常高频刷接口）
MAX_FETCH_PER_RUN = 40
# 单条推文正文喂给模型的上限（字符）
MAX_TWEET_CHARS = 700
# 评论最多抓几条、单条评论正文上限
MAX_REPLIES = 5
MAX_REPLY_CHARS = 220
# 失败结果多久后可重试（秒）
FAIL_TTL = 600
# 评论缓存 TTL（秒，评论会增长，比正文短）
REPLY_TTL = 1800
# 推文热度字段（镜像原始键 → 中文显示名）
_ENGAGEMENT_KEYS = (
    ("views", "浏览"), ("replies", "评论"), ("likes", "赞"),
    ("retweets", "转发"), ("quotes", "引用"), ("bookmarks", "收藏"),
)

# x.com / twitter.com / fxtwitter.com / vxtwitter.com 的 /status/<id>
# 也兼容 /i/web/status/<id> 与带 ?s=xx 等查询串
_TWEET_RE = re.compile(
    r"(?<![a-z0-9])(?:https?://)?(?:www\.)?"
    r"(?:x\.com|twitter\.com|fxtwitter\.com|vxtwitter\.com)"
    r"/(?:[A-Za-z0-9_]{1,20}/status/|i/web/status/)(\d{10,25})",
    re.I)

# 镜像 API：主 + 备
_MIRRORS = [
    "https://api.fxtwitter.com",
    "https://api.vxtwitter.com",
]


def _cache_path(cfg=None):
    d = (cfg or {}).get("tg_group_output_dir") or "exports/tg_group"
    if not os.path.isabs(d):
        d = os.path.join(HERE, d)
    return os.path.join(d, "tweet_cache.json")


def _load_cache(cfg=None):
    p = _cache_path(cfg)
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_cache(cache, cfg=None):
    p = _cache_path(cfg)
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)
    except Exception as e:
        # 缓存写失败不影响本次核实
        pass


def extract_tweet_urls(text):
    """从正文抽取推文链接，返回去重后的 [(url, tweet_id)]（按出现顺序）。"""
    out, seen = [], set()
    for m in _TWEET_RE.finditer(text or ""):
        url, tid = m.group(0), m.group(1)
        if tid in seen:
            continue
        seen.add(tid)
        out.append((url, tid))
    return out


def _clean_text(s):
    """推文正文规整：去图片短链、压空白、截断。"""
    s = re.sub(r"https?://pbs\.twimg\.com/\S+", "", s or "")
    s = re.sub(r"\s+", " ", s).strip()
    return s[:MAX_TWEET_CHARS]


def _parse_engagement(t):
    """从镜像返回的 tweet dict 抽热度 {浏览:n,...}，只收正整数，不臆造。"""
    out = {}
    for key, label in _ENGAGEMENT_KEYS:
        v = t.get(key)
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if n >= 0:
            out[label] = n
    return out


def _fetch_one(tweet_id, log=print):
    """抓单条推文正文 + 热度。成功返回 {ok,text,author,engagement}；失败 {ok:False,note}。"""
    last_err = ""
    for base in _MIRRORS:
        # fxtwitter 镜像支持 /status/<id> 无用户名路径（实测可用，最通用）
        url = "%s/status/%s" % (base, tweet_id)
        try:
            raw = P.net_open(urllib.request.Request(
                url, headers={"User-Agent": "Mozilla/5.0"}),
                timeout=12, limit=200000)
            d = json.loads(raw.decode("utf-8", "replace"))
            t = d.get("tweet") or {}
            author_obj = t.get("author") or {}
            author = author_obj.get("name") or author_obj.get("screen_name") or ""
            screen = author_obj.get("screen_name") or ""
            text = _clean_text(t.get("text") or t.get("full_text") or "")
            if text:
                return {"ok": True, "text": text,
                        "author": ("%s (@%s)" % (author, screen) if screen else author).strip(),
                        "engagement": _parse_engagement(t)}
            last_err = "empty text"
        except Exception as e:
            last_err = "%s: %s" % (type(e).__name__, str(e)[:80])
    return {"ok": False, "note": "内容未能核实（%s）" % last_err}


def _fetch_replies(tweet_id, cfg=None, log=print):
    """走真人 Edge CDP 抓推文可见评论。成功返回 [{author,handle,text}]；失败返回 None。"""
    try:
        import community_fetch as CF
        if not CF.cdp_available(cfg):
            return None
        res = CF.cdp_tweet_replies(tweet_id, cfg=cfg, log=log)
        out = []
        for r in (res.get("replies") or [])[:MAX_REPLIES]:
            txt = re.sub(r"\s+", " ", r.get("text") or "").strip()[:MAX_REPLY_CHARS]
            if not txt:
                continue
            who = (r.get("author") or "").strip()
            handle = (r.get("handle") or "").strip()
            label = ("%s(@%s)" % (who, handle)) if who and handle else (who or handle)
            out.append({"who": label, "text": txt})
        return out
    except Exception as e:
        log("推文评论抓取失败（%s），降级为只报评论数" % str(e)[:100])
        return None


def verify_links(events, cfg=None, log=print):
    """核实 events 里每条消息的推文链接，附加 e["_tweets"]。

    正文/热度走镜像 API（缓存），评论走真人 Edge CDP（短缓存）。
    返回统计 dict：checked/tweets/cached/fetched/failed/replies。
    """
    cache = _load_cache(cfg)
    now = time.time()
    stats = {"checked": 0, "tweets": 0, "cached": 0, "fetched": 0,
             "failed": 0, "replies": 0}
    budget = MAX_FETCH_PER_RUN
    cache_dirty = False

    for e in events:
        pairs = extract_tweet_urls(e.get("content") or "")
        if not pairs:
            continue
        stats["checked"] += 1
        tweets = []
        for url, tid in pairs:
            stats["tweets"] += 1
            hit = cache.get(tid)
            fresh = hit and (hit.get("ok") or now - hit.get("ts", 0) < FAIL_TTL)
            if fresh:
                body = {"ok": bool(hit.get("ok")), "text": hit.get("text", ""),
                        "author": hit.get("author", ""), "engagement": hit.get("engagement") or {},
                        "note": hit.get("note", "")}
                stats["cached"] += 1
            elif budget > 0:
                budget -= 1
                got = _fetch_one(tid, log=log)
                body = {"ok": got.get("ok", False), "text": got.get("text", ""),
                        "author": got.get("author", ""), "engagement": got.get("engagement") or {},
                        "note": got.get("note", "")}
                hit = dict(cache.get(tid) or {})
                hit.update(body)
                hit["ts"] = now
                cache[tid] = hit
                cache_dirty = True
                stats["fetched"] += 1
                if not got.get("ok"):
                    stats["failed"] += 1
                else:
                    log("推文核实：%s → %s（热度 %s）" % (tid, body["text"][:40], body["engagement"]))
            else:
                body = {"ok": False, "text": "", "author": "", "engagement": {},
                        "note": "内容未能核实（超出本次核实上限）"}
                stats["failed"] += 1

            # 评论：正文核实成功且有评论数时才抓；缓存有效期内复用
            replies, replies_ok = None, False
            reply_note = ""
            engagement = body.get("engagement") or {}
            has_replies = isinstance(engagement.get("评论"), int) and engagement["评论"] > 0
            cache_replies = (hit or {}).get("replies")
            cache_reply_ts = (hit or {}).get("reply_ts", 0)
            if cache_replies is not None and now - cache_reply_ts < REPLY_TTL:
                replies, replies_ok = cache_replies, True
            elif body.get("ok") and has_replies:
                replies = _fetch_replies(tid, cfg=cfg, log=log)
                replies_ok = replies is not None
                if replies_ok:
                    stats["replies"] += len(replies)
                    hit = dict(cache.get(tid) or {})
                    hit["replies"] = replies
                    hit["reply_ts"] = now
                    cache[tid] = hit
                    cache_dirty = True
                else:
                    reply_note = "评论内容未能核实" if has_replies else ""
            elif has_replies:
                reply_note = "评论内容未能核实"

            info = {"url": url, "id": tid, "ok": body["ok"],
                    "text": body["text"], "author": body["author"],
                    "engagement": engagement, "replies": replies or [],
                    "replies_ok": replies_ok, "note": body["note"],
                    "reply_note": reply_note}
            tweets.append(info)
        e["_tweets"] = tweets

    if cache_dirty:
        _save_cache(cache, cfg)
    return stats


if __name__ == "__main__":
    import sys
    cfg = None
    try:
        with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        pass
    urls = sys.argv[1:] or ["https://x.com/bitcoinnewscom/status/2124111559332856196"]
    print("抽链接：", extract_tweet_urls(" ".join(urls)))
    print("核实：", json.dumps(verify_links([{"content": " ".join(urls)}], cfg), ensure_ascii=False))
