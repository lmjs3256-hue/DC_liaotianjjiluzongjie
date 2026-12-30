#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TG 群消息日报（dtt 管理员群消息库）提炼层
==========================================================
与 DC 日报 / dtt 关键词社区日报**完全隔离**：独立数据源、提示词、落盘、命令，
只复用 pipeline 的 AI 调用 / 清洗 / 飞书·TG 推送层，以及 community_digest 的
辅助函数（别名映射 / 关键人物判定 / SN 名称对照）。

数据流：
    tg_group_fetch.fetch_day()  →  build_input()（严格相关筛选 + 按群分组）
    →  call_llm（独立提示词）  →  sanitize  →  push_feishu / push_telegram

对外接口：
    run_tg_group_day(cfg, day_str, log=print, push=True) -> dict
"""

import datetime
import json
import os
import re

import community_fetch as CF
import tg_group_fetch as TGF
import tweet_fetch as TF

HERE = os.path.dirname(os.path.abspath(__file__))
TZ = datetime.timezone(datetime.timedelta(hours=8))

MAX_MSG_CHARS = 300       # 单条正文截断
MAX_PER_GROUP = 30        # 每群最多喂多少条（严格相关后）
MAX_KEY_PERSON = 12       # 关键人物最多保留多少条

# 复用 dtt 关键词社区日报的正则 / 关键人物 / 别名逻辑
import community_digest as CD


# 官方机器人转发号：TAO-update-DC 群的全部消息都是这个 bot 发的 ⛳sn:NN 动态，
# 属于"项目/机器人例行播报"，按用户口径不算「人」，但实质动态要归到子网动态。
_BOT_AUTHORS = {"tao-update-dc", "bot", "tensorscope_bot"}

# 噪音：机器人斜杠指令、纯链接、纯表情/GM、纯 @提及、"正在输入"占位
_NOISE_PAT = re.compile(
    r"(?i)^\s*(/(chart|openinterest|price|help|start)\b|https?://\S+\s*$|"
    r"gm\b|gn\b|收到|👌|👍|🙏|用户正在输入|typing\.\.\.)"
)
_LINK_ONLY = re.compile(r"^\s*(https?://\S+\s*)+$")


def _author_name(author):
    """群消息作者 `群名@用户名` → 取 @ 后的真实用户名，去装饰/辨识码，再走别名映射。

    群消息格式与关键词流不同：关键词流是 `人名,备注:频道`，群消息是 `群名@用户名`。
    community_digest._display_author 会取 @ 前的群名（错误），故这里自己解析。
    """
    a = (author or "").strip()
    if "@" in a:
        a = a.rsplit("@", 1)[-1].strip()   # 取 @ 后：Hanlin.AI@Paulius → Paulius
    # 去辨识码后缀、装饰（复用 CD 的简化 + 别名映射）
    a = re.sub(r"_\d{2,6}$", "", a).strip()
    a = re.sub(r"[（(].*?[）)]", "", a).strip()  # Cicada(Never DM First) → Cicada
    name = CD._simplify_name(a)
    return CD._display_alias(name, None)  # 别名映射不依赖 cfg（写死在 config 的映射由调用方再套）


def _display_author(author, cfg=None):
    """带 cfg 的作者显示名（应用 config.author_display_alias，如 5gurl/baobab→iuac）。"""
    a = (author or "").strip()
    if "@" in a:
        a = a.rsplit("@", 1)[-1].strip()
    a = re.sub(r"_\d{2,6}$", "", a).strip()
    a = re.sub(r"[（(].*?[）)]", "", a).strip()
    name = CD._simplify_name(a)
    return CD._display_alias(name, cfg)


def _is_bot_msg(e):
    raw = (e.get("author") or "").rsplit("@", 1)[-1].strip().lower()
    return raw in _BOT_AUTHORS


def _sn_tags(content):
    """抽取正文里的 SN 编号（含 ⛳sn:NN 形态），返回 1-512 的 int 列表。

    过滤 bot 把 SN 字段填成 emoji/文字的无效值（⛳sn:🪙｜price-τalk）与 SN0。
    """
    out = []
    for x in re.findall(r"(?i)\bsn[: ]?(\d{1,3})\b", content or ""):
        n = int(x)
        if 1 <= n <= 512:
            out.append(n)
    return out


def _anchors(cfg=None):
    """config.research_sn_anchors 里登记的专名（合集成集合，小写）。"""
    m = (cfg or {}).get("research_sn_anchors") or {}
    out = set()
    for v in m.values():
        if isinstance(v, list):
            out |= {str(x).strip().lower() for x in v if str(x).strip()}
    return out


def _key_hit(e, cfg=None):
    """相关性用：作者本人或正文提及关键人物，都算相关（const 被讨论也重要）。"""
    name = _author_name(e.get("author"))
    return CD._key_author_hit({"author": name, "content": e.get("content") or ""}, cfg)


def _key_self(e, cfg=None):
    """「关键人物观点」段用：仅作者本人是关键人物，不含「别人提到 const」。"""
    name = _author_name(e.get("author")).lower()
    for n in CD._key_author_names(cfg):
        pat = r"(?<![a-z0-9])" + re.escape(n) + r"(?:_[a-z0-9]+|tt|[0-9]{2,6})?(?![a-z])"
        if re.search(pat, name):
            return True
    return False


def _is_noise(e):
    c = (e.get("content") or "").strip()
    if not c or len(c) < 3:
        return True
    if _LINK_ONLY.match(c):
        return True
    if _NOISE_PAT.match(c):
        return True
    # TAO-update-DC bot 的 "⛳sn:NN  用户正在输入..." 占位
    if re.search(r"(?i)用户正在输入|typing\.\.\.", c) and len(c) < 40:
        return True
    # bot 转发的无关通知：TW粉丝列表 / 新事件通知里 NBA 八卦这类，与子网无关
    if re.search(r"(?i)新事件通知|关键词:\s*TW粉丝|粉丝列表.*关注了", c) \
            and not re.search(r"(?i)\bsn[: ]?\d{1,3}\b|subnet|buyback|回购|emission|排放", c):
        return True
    return False


def _strict_related(e, cfg=None, anchor_set=None):
    """严格相关筛选（用户 v1.24.0 定）：命中任一才保留。

    群消息是原始聊天，噪音大。保留：
      1. 含 SN 编号（⛳sn:NN / SN99 / sn:22）；
      2. 含 Bittensor 关键词（复用 CD._BT_KW：subnet/buyback/emission/tao/子网/回购…）；
      3. 含 config.research_sn_anchors 登记的专名；
      4. 关键人物（const/iuac/rrik）发言；
      5. 含中文（中文频道几乎都是圈内讨论）。
    纯水聊/表情/机器人指令/纯链接/Gm 一律剔除（_is_noise 前置）。
    """
    if _is_noise(e):
        return False
    c = e.get("content") or ""
    if _sn_tags(c):
        return True
    if CD._BT_KW.search(c):
        return True
    if CD._SN_TAG.search(c):
        return True
    if anchor_set:
        low = c.lower()
        if any(k and len(k) >= 3 and k in low for k in anchor_set):
            return True
    if _key_hit(e, cfg):
        return True
    if CD._CN_RE.search(c):
        return True
    return False


def _body_clean(e):
    """规整正文：bot 的 ⛳sn:NN 机器前缀 → [SNnn] 标记；emoji/无效 SN 前缀去掉。"""
    body = re.sub(r"\s+", " ", (e.get("content") or "")).strip()
    # 有效 SN 前缀 → [SNnn]（保留归属信息，去机器腔）
    def _sn_repl(m):
        n = int(m.group(1))
        return "[SN%d]" % n if 1 <= n <= 512 else ""
    body = re.sub(r"(?i)⛳\s*sn[: ]?(\d{1,3})\b", _sn_repl, body)
    # 无效 SN 前缀（⛳sn:🪙｜price-τalk 这种）去掉
    body = re.sub(r"(?i)⛳\s*sn[: ]?[^\s].{0,12}?price[-\s]?τalk\s*", "", body)
    body = re.sub(r"(?i)⛳\s*sn[: ]?\S{1,8}(?=\s|$)", "", body)
    # Discord 提及占位 <@&123> / <@123> 去掉
    body = re.sub(r"<@!?&?\d+>", "", body)
    return body.strip()


def _tweet_lines(e, cfg=None):
    """把核实过的推文正文 + 热度 + 评论附到消息行后（v1.30.17 推文四要素）。

    转发人取消息作者（上层 build_input 已在行首给出），这里给出：
    发布人 / 正文 / 热度 / 评论观点。失败项逐项如实标注，禁止编造。
    """
    out = []
    for tw in (e.get("_tweets") or []):
        if not (tw.get("ok") and tw.get("text")):
            out.append("  ↳ 🔗推文核实：%s；只写该消息里已有的上下文，禁止编造推文正文。"
                       % (tw.get("note") or "内容未能核实"))
            continue
        # 发布人名是 X 账号名：只去「名字_名字」这类重复辨识码（如
        # SN91 cascade@SN91 cascade → SN91 cascade），保留括号里的 @handle
        # （社区日报四要素要求「发布人 @handle」完整呈现）。不用 _simplify_name，
        # 它会把「SN91 cascade」截成「SN91」丢掉项目名。
        who = "发布人未核实"
        if tw.get("author"):
            author = str(tw["author"]).strip()
            # 「X@Y」且 Y 去掉非字母数字后等于 X → 只留 X
            if "@" in author and "(" not in author and "（" not in author:
                head, tail = author.split("@", 1)
                norm = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())
                nh, nt = norm(head), norm(tail)
                # tail 就是 head，或 tail 是 head 的重复（SN91 cascade_SN91 cascade）
                if nh and (nh == nt or nh in nt and len(nt) <= len(nh) * 2):
                    author = head.strip()
            author = re.sub(r"_\d{2,6}$", "", author).strip()
            if author:
                who = "发布人 %s" % author
        line = "  ↳ 🔗推文核实（%s）：%s" % (who, CD._clean(tw["text"], TF.MAX_TWEET_CHARS))
        out.append(line)
        # 热度：能取到几个写几个
        eng = tw.get("engagement") or {}
        eng_txt = " ".join("%s %s" % (k, v) for k, v in eng.items()
                           if isinstance(v, int) and v >= 0)
        if eng_txt:
            out.append("    ↳ 热度：%s（按真实抓取数字反馈，不得改动）" % eng_txt)
        # 评论观点
        replies = tw.get("replies") or []
        if tw.get("replies_ok") and replies:
            parts = []
            for r in replies[:TF.MAX_REPLIES]:
                parts.append("%s：%s" % (r.get("who") or "某用户", r.get("text") or ""))
            out.append("    ↳ 评论观点（可见回复）：%s" % " ｜ ".join(parts))
        else:
            note = tw.get("reply_note") or "评论内容未能核实"
            out.append("    ↳ 评论观点：%s；只报评论数量，禁止编造评论内容。" % note)
    return out


def _used_sn_names(related, tagged_sns):
    """本次报告真正涉及的子网名对照：只取已标编号 + 正文里确实出现的名字。

    不把整张 129 行知识库塞给模型，也不做全局后处理——否则 "score" 这种
    通用词会被一律改写成 SN44。返回 {sn: 规范名}。
    """
    try:
        import subnet_archive as A
        names = CD._sn_names()
        text = "\n".join((e.get("content") or "") for e in (related or []))
    except Exception:
        return {}
    used = set(int(x) for x in (tagged_sns or set()) if str(x).isdigit())
    for sn, nm in names.items():
        if len(nm) < 4:
            continue
        if nm.lower() in A.GENERIC_NAMES and sn not in used:
            continue
        if re.search(r"(?<![\w])" + re.escape(nm) + r"(?![\w])", text, re.I):
            used.add(int(sn))
    return {sn: names[sn] for sn in sorted(used) if sn in names}


def normalize_sn_names(text, names):
    """兜底把模型输出的「SN Almanac / Almanac / SN41」统一成「SN41 Almanac」。

    模型偶尔会漏编号（实测出现过「SN AlMANAC」），只改提示词不够。这里做确定性
    后处理：先保护已正确的写法，再补编号/名字，最后还原，避免重复改写。
    """
    if not text or not names:
        return text
    stash = {}

    def _keep(s):
        k = "\x01%d\x02" % len(stash)
        stash[k] = s
        return k

    items = sorted(((int(s), str(n)) for s, n in names.items()),
                   key=lambda x: -len(x[1]))
    # \w 在 Python 默认匹配 Unicode 数字/圈号（① ② 也是 \w），会让
    # 「①SN44 Score」这类正确写法被步骤 0 漏掉、步骤 3 又补一次编号，
    # 变成「①SN44 SN44 Score」。边界统一限定 ASCII 字母数字。
    B, A = r"(?<![A-Za-z0-9])", r"(?![A-Za-z0-9])"
    # 0) 已经正确的「SN41 Almanac」（含 **加粗**）先保护
    for sn, nm in items:
        pat = re.compile(r"%sSN\s*%d\s+%s%s" % (B, sn, re.escape(nm), A), re.I)
        text = pat.sub(lambda m: _keep(m.group(0)), text)

    # 1) 「SN AlMANAC」这类漏编号
    for sn, nm in items:
        pat = re.compile(r"%sSN\s+(?:\*\*)?%s(?:\*\*)?%s" % (B, re.escape(nm), A), re.I)
        text = pat.sub(lambda m: _keep("SN%d %s" % (sn, nm)), text)

    # 2) 「SN41（Almanac）」这类括号补名
    for sn, nm in items:
        pat = re.compile(r"%sSN\s*%d\s*[（(]\s*%s\s*[）)]%s"
                         % (B, sn, re.escape(nm), A), re.I)
        text = pat.sub(lambda m: _keep("SN%d %s" % (sn, nm)), text)

    # 3) 只写名字（Almanac / 「Almanac 子网」）
    for sn, nm in items:
        pat = re.compile(r"%s%s(?:\s*子网)?%s" % (B, re.escape(nm), A), re.I)
        text = pat.sub(lambda m: _keep("SN%d %s" % (sn, nm)), text)

    # 4) 只写编号（SN41）
    for sn, nm in items:
        pat = re.compile(r"%sSN\s*%d%s" % (B, sn, A), re.I)
        text = pat.sub(lambda m: _keep("SN%d %s" % (sn, nm)), text)

    for k, v in stash.items():
        text = text.replace(k, v)
    return text


def build_input(payload, cfg=None):
    """严格相关筛选 + 按群分组 + 关键人物单列，返回给模型的输入文本。

    返回 (text_block, stats)：stats = {total, related, by_group, key_count, sns}
    """
    events = payload.get("events") or []
    anchor_set = _anchors(cfg)

    related = [e for e in events if _strict_related(e, cfg, anchor_set)]
    # 按群分桶
    by_group = {}
    for e in related:
        g = e.get("groupName") or e.get("groupId") or "未知群"
        by_group.setdefault(g, []).append(e)

    bounds = payload.get("bounds") or {}
    bs, be = bounds.get("start"), bounds.get("end")
    def _bstr(ms):
        return (datetime.datetime.fromtimestamp(ms / 1000, TZ).strftime("%m-%d %H:%M")
                if ms else "?")
    _range = ("%s → %s" % (_bstr(bs), _bstr(be))) if bs and be else "所选日 00:00 → 当前"

    all_sns = set()
    for e in related:
        all_sns |= set(_sn_tags(e.get("content") or ""))
    sn_names = _used_sn_names(related, all_sns)

    lines = [
        "平台：dtt 管理员群消息库（Telegram 群原始聊天，与关键词事件流隔离）",
        "日期：%s（北京时间 %s）" % (payload.get("day", ""), _range),
        "当日群消息 %d 条，严格相关筛选后保留 %d 条（水聊/表情/机器人指令/纯链接已剔除）"
        % (len(events), len(related)),
        "",
        "【铁律】以下都是群聊原文，混有观点、传闻、喊单、玩笑。按「有人说」处理，"
        "不写成既定事实；不补原文没有的数字/人名/SN；不贴原始链接；中文短句、词必达意。",
        "【讨论归集】同一群内前后相邻、围绕同一子网/事件的消息常是同一场讨论的接力、"
        "质疑与回应；输出「分群讨论」时须把这场讨论合并为一条「人物：观点」一句话，"
        "用分号串起各人立场，不得拆成多条，也不得张冠李戴。",
        "【提问必带答复】若某条是提问/追问（如「何时上线」「有没有数据」「谁回复」），"
        "在输入里前后文找是否有人作答：有则把「XX 回复：要点」并入同一条；"
        "通篇无人作答就明确写「无人回复」，不能只写问题不写答复状态。",
        "",
        "【子网名称对照（硬性写法）】",
        "  ".join("SN%d %s" % (s, sn_names[s]) for s in sorted(sn_names)) or "（本次未识别到具体子网）",
        "所有子网一律写成「SN编号 子网名」（例：SN41 Almanac、SN53 engy）；"
        "严禁只写「SN Almanac」「Almanac 子网」「SN41」或大小写随意写法。",
        "",
        "===== 按群分组的当日相关消息（每条已标时间+发言人显示名）=====",
    ]
    for g, es in by_group.items():
        # 官方 bot 群（TAO-update-DC）消息多，按 SN 聚合呈现；其余按时间
        es.sort(key=lambda x: x.get("occurredAt") or 0, reverse=True)
        lines.append("\n--- %s（%d 条）---" % (g, len(es)))
        seen, n = set(), 0
        for e in es:
            body = _body_clean(e)
            key = body[:70]
            if key in seen:
                continue
            seen.add(key)
            all_sns |= set(_sn_tags(e.get("content") or ""))
            author = _display_author(e.get("author"), cfg)
            t = e.get("_time") or "??:??"
            lines.append("- [%s][%s] %s" % (t, author, CD._clean(body, MAX_MSG_CHARS)))
            lines.extend(_tweet_lines(e, cfg))
            n += 1
            if n >= MAX_PER_GROUP:
                lines.append("  …（该群另有 %d 条已省略）" % (len(es) - n))
                break

    # 关键人物（const/iuac/rrik）**本人发言**单列，强制逐条提炼。
    # 「别人提到 const」不算 const 的观点，留在分群讨论里，避免张冠李戴。
    key_es = [e for e in related if _key_self(e, cfg)]
    key_es.sort(key=lambda x: x.get("occurredAt") or 0, reverse=True)
    if key_es:
        names = CD._key_author_names(cfg)
        lines.append("\n===== 关键人物发言（%s，必须逐条提炼真正观点，不得当普通群友过滤）====="
                     % "、".join("@" + CD._display_alias(x, cfg) for x in names))
        seen = set()
        for e in key_es[:MAX_KEY_PERSON]:
            body = _body_clean(e)
            if body[:70] in seen:
                continue
            seen.add(body[:70])
            lines.append("- [%s][%s][%s] %s" % (
                e.get("_time") or "??:??",
                e.get("groupName") or "",
                _display_author(e.get("author"), cfg),
                CD._clean(body, MAX_MSG_CHARS)))
            lines.extend(_tweet_lines(e, cfg))

    stats = {
        "total": len(events),
        "related": len(related),
        "by_group": {g: len(es) for g, es in by_group.items()},
        "key_count": len(key_es),
        "sns": sorted(all_sns),
        "sn_names": sn_names,
    }
    return "\n".join(lines), stats


TG_GROUP_SYSTEM_PROMPT = (
    "你是一名 Bittensor 生态资深研究员，负责把「Telegram 群原始聊天」当日消息"
    "整理成一份中文 TG 群消息日报。数据来自 dtt 管理员群消息库，已做严格相关筛选"
    "（水聊/表情/机器人指令/纯链接已剔除）。\n"
    "\n"
    "【输出结构（严格按顺序，标题一律 **加粗**；无内容的小节整节省略）】\n"
    "**🔥 群内热点**（当天群里被反复提及、或明显重要的事件，3-6 条；"
    "每条一句说清「**话题**（关联 **SN**）：**人物** 的什么观点」，"
    "关键主体与 **SN编号** 加粗，标群名）\n"
    "**📢 子网动态**（官方 bot 转发的 ⛳sn:NN 动态，按 SN 分组：每个有实质的 SN 写一块，"
    "格式「**SN53 engy**（N 条）」下接 1-2 条要点；同一 SN 的多条零散播报合并成一句，"
    "不逐条复述机器人腔。名称严格取输入的「子网名称对照」，查不到才只写 SN编号）\n"
    "**💬 分群讨论**（按群名分组，如 Hanlin.AI / Subnet Summer - τ；"
    "**格式对齐社区日报「👀 人物与观点」**：每条一句「**人物**（用输入里的显示名）："
    "回复/接话谁 + 他真正的立场（看多/看空/质疑/依据/指向）」，"
    "**禁止写「①话题→②人物→③观点」三段式、禁止话题标签/箭头/破折号**，"
    "话题与 SN 线索自然写进这一句话里（标 SN），不单列；"
    "**同一话题的多人接力、质疑、回应、补充归集到同一条**："
    "按「谁主张→谁质疑→谁回应/补充」用分号串成一句，别把同一场讨论拆成多条、"
    "也别把无关讨论硬并到一条；"
    "**凡是提问/求解答/追问类发言（如「谁回复」「什么时候上线」「有没有数据」），"
    "必须在本条末尾写清是否有人回复（当天群内可见范围内）：有人答就写「XX 回复：要点」并归集进同一条，"
    "无人答就明确写「无人回复」——绝不允许只写问题不写答复状态**；"
    "玩笑调侃如实写、不硬拔高；与子网无关的话题不列）\n"
    "**🔗 推文核实**（输入里带「↳ 🔗推文核实」的消息逐条写全**四要素**："
    "**①转发人**（群内转发者，用显示名）→ **②发布人**（输入「发布人 XXX」里的推文作者）"
    "→ **③内容观点**（推文实际讲了什么、关联哪个 **SN**，中文短句、词必达意）"
    "→ **④热度与评论观点**（输入「热度：浏览/评论/赞/转发…」按真实数字反馈，"
    "「评论观点」把可见回复提炼成一两句、注明是谁的立场）；"
    "标的「内容未能核实 / 评论内容未能核实」的如实说明、只报评论数量、"
    "**绝不编造推文正文、热度数字或评论内容**；"
    "**严禁只写「某人转发了一条推特链接」这种空话**；本日无推文链接则整节省略）\n"
    "**👀 关键人物观点**（输入末尾「关键人物发言」里的人必须单列、逐条提炼真正立场，"
    "严禁当普通群友合并或一句带过；人名用输入里的显示名，如 const、iuac、rrik）\n"
    "**💡 一句话总结**（当天群内情绪与主线，一句收束）\n"
    "\n"
    "【人物一句话观点与推文核实（最高优先级）】\n"
    "- 「💬 分群讨论」每条是「**人物**：一句话观点」，人物和观点必须都有，"
    "**不写①/②/③话题标签**；观点写清词达意的立场，不写「已准备接入」这种没头没尾的表述。"
    "同一话题多人的回复/质疑/补充合并成一条、各人立场用分号分开，不拆成多条。\n"
    "- **提问必带答复状态（硬性）**：任何人提问/追问/求解答，本条末尾必须写「**XX 回复：要点**」"
    "或「**无人回复**」，不能只写问题就结束；回复者用输入里的显示名，答复内容照原文提炼、不得编造。\n"
    "- 转发推特链接的消息，**必须写全四要素：转发人→发布人→内容观点→热度与评论观点**"
    "（输入已在「↳ 🔗推文核实 / 热度 / 评论观点」给出），不能只点出人物和「转发链接」；"
    "正文是英文的翻成中文短句再提炼，标清关联 SN。\n"
    "- 热度数字照抄输入的「浏览/评论/赞/转发/引用/收藏」，有几个写几个，"
    "**严禁编造或估算没给的数字**；评论观点只写输入「评论观点（可见回复）」里出现的回复，"
    "注明是谁（@handle）的立场，未抓到就写「评论内容未能核实（共 N 条）」。\n"
    "- 核实失败的推文如实写「内容未能核实」，可根据群里已有上下文判断是否与子网相关，"
    "但不得补原文没有的推文细节、热度或评论。\n"
    "\n"
    "【人名与写法（硬性）】\n"
    "- **子网统一写「SN编号 子网名」**：SN41 就写 `SN41 Almanac`，SN53 就写 `SN53 engy`。"
    "名称只认输入里的「子网名称对照」；**严禁**写 `SN Almanac`、`Almanac 子网`、"
    "`SN41（Almanac）`、只写 `Almanac` 或只写 `SN41`——不熟悉子网的人必须一眼看到编号。\n"
    "- 人名照抄输入 `<>`/方括号里的显示名（已是规范名：备注名优先、映射后 iuac/rrik），"
    "禁止写 `群名@用户名`、`名字_数字`、`备注:` 这类账号辨识码后缀。\n"
    "- **const 必须单列**：只写他当天相关发言，每条提炼成一句「const 表示/质疑/附和：要点」，"
    "写清他说了什么，不贴原始链接、不照抄全文。\n"
    "- 关键人物观点「词必达意」：把零散中英夹杂的发言串成完整意思，"
    "利好讲清「谁把什么导向哪里、预期效果」，不要只写「已准备接入」这种没头没尾的表述。\n"
    "\n"
    "【铁律】\n"
    "- 不贴任何原始链接 / x.com / discord.gg 地址；推文链接的正文已从「↳ 🔗推文核实」给出，"
    "必须提炼进「🔗 推文核实」节，不许贴链接、更不许只写「转发链接」四个字。\n"
    "- **禁止编造**：不补原文没有的数字、人名、SN 编号、交易细节；原文没有就说没有。\n"
    "- 官方 bot 的「⛳sn:NN 用户正在输入」「请打开 DC 查看」这类占位不算实质内容，不写进报告。\n"
    "- 与 Bittensor 子网、代币机制、团队动态无关的话题不列。\n"
    "\n"
    "【排版与篇幅（飞书/TG 双平台通用）】\n"
    "- 关键主体 **加粗**：人物、**SN41 Almanac** 这种「编号+名字」整体、代币、事件、关键数字。\n"
    "- emoji 标程度：🔥 热点、✅ 落地、⚠️ 风险、📌 关注、❌ 利空。\n"
    "- 每条单独成行用 - 项目符号，小节间空行，适合手机端；不用 # 标题、不用 > 引用。\n"
    "- **字数上限 3000 字**（含标点）；消息少就少写，简洁+信息全=合格。\n"
    "- 禁止废话：不写「此外」「总体来看」「可以看出」这类填充词；不复述已说过的事实；"
    "一条只说一件事。\n"
    "- 绝对不许在正文里写任何字数标注或元信息。\n"
)


def _looks_like_tg_group_body(text):
    """判断生成结果是不是一份完整 TG 群日报正文（防残篇/元说明被当正文推送）。

    2026-12-04 事故：kimi-k3.1-pro 偶发把 API 响应 JSON
    （`[{"type":"text","text":"{\\"status\\":\\"success\\"...}"}]`，38 token）
    当正文吐出，TG 群日报**没有正文闸门**（DC 日报/社区日报都有），
    直接落盘并推送飞书+TG，用户收到一段废 JSON。这里补上同款闸门。
    """
    s = re.sub(r"\s", "", text or "")
    if len(s) < 150:
        return False
    marks = ("群内热点", "子网动态", "分群讨论", "推文核实", "关键人物观点", "一句话总结")
    return sum(1 for w in marks if w in s) >= 2


def _tg_group_retry_prompt(system_prompt):
    return (system_prompt + "\n\n【上一轮没有输出完整日报正文，只输出了 API 响应残片/说明】"
            "这次必须直接输出 TG 群消息日报正文（🔥 群内热点 / 📢 子网动态 / 💬 分群讨论 / "
            "💡 一句话总结小节），不要写任何 JSON、状态码、操作说明或「已梳理」之类的话。")


def _out_dir(cfg=None):
    return TGF._out_dir(cfg)


def _stale_upstream(payload):
    """0 条时判定上游是否停更：全库最后入库距今 >12h 才算，避免误伤安静群。"""
    up = (payload or {}).get("upstream") or {}
    lag = up.get("lag_hours")
    last = up.get("last_bj")
    if last and isinstance(lag, (int, float)) and lag > TGF.STALE_LAG_HOURS:
        return last, lag
    return None


def run_tg_group_day(cfg, day_str, log=print, push=True, group_id=None):
    """主流程：取数 -> (单群过滤) -> 推文核实 -> 严格筛选构建 -> AI 生成 -> 清洗 -> 落档 -> 双推。

    group_id：非空则只总结该群（分步选群点击后传入），标题与落盘文件名带群标识。
    """
    import pipeline as P

    day_str = P._resolve_day_alias(day_str, TZ)
    today = datetime.datetime.now(TZ).strftime("%Y-%m-%d")
    yest = (datetime.datetime.now(TZ) - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    day_label = ("今日" if day_str == today else "昨日" if day_str == yest else day_str)

    # 1) 取数（窗口 00:00→当前，缓存不覆盖当下则重取）
    payload = TGF.read_day(day_str, cfg)
    if payload is not None and "upstream" in payload and TGF.cache_covers_now(payload, cfg):
        log("TG群日报：复用已取数的 %s（%d 条，边界覆盖到当前）"
            % (day_str, payload.get("stats", {}).get("total", 0)))
    else:
        if payload is not None:
            log("TG群日报：%s 旧快照边界未覆盖当前时刻，重取中…" % day_str)
        payload = TGF.fetch_day(day_str, cfg, log=log, until_now=True)

    # 1.5) 单群模式：只保留选中群的事件（分步选群点击后走这里）
    group_name = ""
    if group_id:
        gid = str(group_id).strip()
        before = len(payload.get("events") or [])
        only = [e for e in (payload.get("events") or [])
                if str(e.get("groupId")) == gid
                or (e.get("groupName") or "").strip().lower() == gid.lower()]
        payload = dict(payload)
        payload["events"] = only
        group_name = TGF.group_label(gid, gid)
        log("TG群日报单群模式：%s，保留 %d/%d 条" % (group_name, len(only), before))

    if not (payload.get("events") or []):
        stale = _stale_upstream(payload)
        if stale:
            last, lag = stale
            digest = ("⚠️ %s %s未生成日报：dtt 群消息库停更于 %s（距今约 %.1f 小时），"
                      "所选日无入库数据。这不是「群内无消息」，请检查 dtt 群消息采集/上传机器人后重取。"
                      % (day_str, (group_name + " " if group_name else ""), last, lag))
            log("TG群数据源停更：最后入库 %s（滞后 %.1f 小时），%s 取数 0 条，未生成日报"
                % (last, lag, day_str))
            return {"ok": True, "day": day_str, "digest": digest, "empty": True,
                    "stale": True, "group_id": group_id, "group_name": group_name}
        digest = "📭 %s %s当日无消息。" % (day_str, (group_name + " " if group_name else "TG 群消息库 "))
        return {"ok": True, "day": day_str, "digest": digest, "empty": True,
                "group_id": group_id, "group_name": group_name}

    # 1.8) 推文链接核实：对相关消息抓正文（失败如实标注，不编造）
    try:
        anchor_set = _anchors(cfg)
        cand = [e for e in payload["events"] if _strict_related(e, cfg, anchor_set)]
        vf = TF.verify_links(cand, cfg, log=log)
        log("TG群日报推文核实：%d 条消息含链接，抓取 %d / 缓存 %d / 失败 %d；评论抓取 %d 条"
            % (vf["checked"], vf["fetched"], vf["cached"], vf["failed"], vf.get("replies", 0)))
    except Exception as e:
        log("TG群日报推文核实跳过（不影响生成）：%s" % e)

    # 2) 严格筛选 + 构建输入
    text_block, stats = build_input(payload, cfg)
    log("TG群日报：严格筛选后 %d/%d 条相关（%s），关键人物 %d 条，覆盖 SN %s，调用 AI 生成…"
        % (stats["related"], stats["total"],
           " ".join("%s=%d" % (k, v) for k, v in stats["by_group"].items()),
           stats["key_count"], stats["sns"] or "无"))
    if stats["related"] == 0:
        digest = "📭 %s TG 群消息当日无与 Bittensor 子网相关的内容。" % day_str
        return {"ok": True, "day": day_str, "digest": digest, "empty": True,
                "stats": stats}

    gen_cfg = dict(cfg)
    # v1.30.87：6000→12000。同社区日报的理由——网关拒绝 thinking 后模型会先思考，
    # 思考 token 与正文抢同一份额度，6000 太容易在中途触顶（TG 群日报篇幅虽短，
    # 但单群仍要点名多人多条，实体摘要一多就顶到边）。
    gen_cfg["deepseek_max_tokens"] = max(int(cfg.get("deepseek_max_tokens", 2500) or 2500), 12000)
    digest = P.call_llm(gen_cfg, text_block, system_prompt=TG_GROUP_SYSTEM_PROMPT)
    digest = P.sanitize_digest(digest)
    # 正文闸门（v1.30.26）：与 DC 日报/社区日报对齐。模型偶发吐 API 响应 JSON / 工具调用
    # 标记 / 元说明（实测 38 token 的 `{"status":"success"...}` 被当正文推送）。严格指令
    # 重试一次，仍失败则拒绝落盘/推送，保留上一版正常稿，不让废稿覆盖并推给用户。
    if not _looks_like_tg_group_body(digest):
        log("TG群日报正文闸门：生成结果像残篇/API响应（%d 字），严格指令重试一次…"
            % len(re.sub(r"\s", "", digest or "")))
        digest = P.sanitize_digest(P.call_llm(
            gen_cfg, text_block, system_prompt=_tg_group_retry_prompt(TG_GROUP_SYSTEM_PROMPT)))
        if not _looks_like_tg_group_body(digest):
            raise RuntimeError("TG群日报模型连续两次未输出完整正文，拒绝落盘/推送（保留上次报告）")
    # 兜底清理模型吐出的人名串（复用社区日报的清理）
    try:
        digest = CD.strip_name_dump(digest, log=log)
    except Exception:
        pass
    # 模型偶发漏编号（实测「SN AlMANAC」），落盘前做确定性统一
    try:
        digest = normalize_sn_names(digest, stats.get("sn_names") or {})
    except Exception as e:
        log("子网写法统一失败（忽略）：%s" % e)
    if not _looks_like_tg_group_body(digest):
        raise RuntimeError("TG群日报清洗后正文不完整（不足 150 字或板块缺失），"
                           "拒绝落盘/推送，保留上次报告")

    # 3) 落盘（单群用独立文件名，不覆盖全群日报）
    out_dir = _out_dir(cfg)
    os.makedirs(out_dir, exist_ok=True)
    safe_gid = re.sub(r"[^\w-]", "", str(group_id)) if group_id else ""
    fname = "tg_group_%s%s.digest.txt" % (day_str, ("_" + safe_gid) if safe_gid else "")
    dp = os.path.join(out_dir, fname)
    with open(dp, "w", encoding="utf-8") as f:
        f.write(digest.strip())

    # 4) 按 SN 落进子网档案 community_digests[]（与关键词社区日报同字段，source 标 tg_group）
    archived = 0
    try:
        import subnet_archive as SA
        rel_dp = os.path.relpath(dp, HERE).replace("\\", "/")
        for sn in stats["sns"]:
            try:
                if SA.is_retired_sn(sn):
                    log("TG群日报落档 SN%d 跳过（已注销归档）" % sn)
                    continue
                SA.attach_community_digest(
                    cfg, day_str, sn, "TG群消息 SN%d 相关动态（详见 %s）" % (sn, rel_dp),
                    platforms=["Telegram"], source_file=rel_dp, log=log)
                archived += 1
            except Exception as e:
                log("TG群日报落档 SN%d 失败（忽略）：%s" % (sn, e))
        log("TG群日报落档完成：%d 个子网写入社区线索" % archived)
    except Exception as e:
        log("TG群日报落档跳过（不影响推送）：%s" % e)

    # 5) 双推
    scope = ("【%s】" % group_name) if group_name else ""
    title = "💬 Bittensor TG 群消息日报%s · %s（%s）" % (scope, day_str, day_label)
    # TG群日报缓存 bounds 是毫秒（unit=ms），用自身取数边界而非 DC 日报的 range。
    rng = P.bounds_range_text(payload.get("bounds"))
    if push:
        log("TG群日报推送：飞书 + TG（覆盖 %s）" % (rng or "未记录"))
        try:
            P.push_feishu(cfg, title, digest, range_text=rng)
        except Exception as e:
            log("TG群日报飞书推送失败（不影响 TG）：%s" % e)
        try:
            P.push_telegram(cfg, title, digest, range_text=rng)
        except Exception as e:
            log("TG群日报 TG 推送失败：%s" % e)

    return {"ok": True, "day": day_str, "digest": digest, "stats": stats,
            "path": dp, "archived_sn": archived, "total": stats["total"],
            "group_id": group_id, "group_name": group_name}


if __name__ == "__main__":
    import sys
    cfg = json.load(open(os.path.join(HERE, "config.json"), encoding="utf-8"))
    day = sys.argv[1] if len(sys.argv) > 1 else datetime.datetime.now(TZ).strftime("%Y-%m-%d")
    r = run_tg_group_day(cfg, day, push=False)
    print("OK:", r.get("day"), r.get("stats"))
    print((r.get("digest") or "")[:1500])
