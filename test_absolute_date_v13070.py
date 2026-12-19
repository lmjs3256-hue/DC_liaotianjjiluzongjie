#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""社区日报相对时间必须换算成绝对日期（v1.30.70）。

事故：2026-12-14 社区日报写「const 宣布 Release 505 明日上线」，
原话实际发自 2026-12-15 08:40（北京时间），「明日」应为 2026-12-16；
但输入层每条消息只给 HH:MM，模型无法判断日期，输出也没有绝对日期。

修复：输入层每条消息带完整 `YYYY-MM-DD HH:MM`，提示词硬性要求按消息日期
换算 tomorrow/昨日 等相对时间，未给具体钟点时注明原文未说明。
"""
import datetime
import re
import sys

import community_digest as C
import pipeline as P

PASS = []
FAIL = []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)


ck(P.__version__ in ("1.30.70", "1.30.71", "1.30.72", "1.30.73", "1.30.74", "1.30.75", "1.30.76", "1.30.77"), "流水线版本 v1.30.70+")
prompt = C.COMMUNITY_SYSTEM_PROMPT
ck("相对时间必须换算成绝对日期" in prompt, "提示词含相对时间硬性规则")
ck("v1.30.70 硬性" in prompt, "提示词版本标记")
ck("tomorrow" in prompt and "YYYY-MM-DD" in prompt, "提示词含换算示例与日期格式")
ck("具体时刻原文未说明" in prompt, "提示词禁止推测具体钟点")
retry = C._community_retry_prompt(prompt)
ck("相对时间必须换算成绝对日期" in retry, "重试提示词继承日期规则")

TZ = C.TZ
MSG_MS = int(datetime.datetime(2026, 12, 15, 8, 40, 45, tzinfo=TZ).timestamp() * 1000)
payload = {
    "day": "2026-12-15",
    "bounds": {
        "start": int(datetime.datetime(2026, 12, 15, 0, 0, tzinfo=TZ).timestamp()),
        "end": int(datetime.datetime(2026, 12, 15, 14, 0, tzinfo=TZ).timestamp()),
    },
    "stats": {
        "total": 1,
        "with_sn": 0,
        "by_platform": {"twitter": 0, "telegram": 0, "discord": 1},
    },
    "events": [{
        "id": "test-505",
        "author": "consttt,备注:const",
        "content": "Release 505 goes live tomorrow",
        "occurredAt": MSG_MS,
        "platform": "discord",
        "sn": [],
    }],
}
text, _ordered, _excerpts = C.build_input(payload, {})

ck("2026-12-15 08:40" in text, "子网消息输入带完整日期时间")
ck("Release 505 goes live tomorrow" in text, "原始相对时间保留在输入供换算")
ck(not re.search(r"- \[\d{2}:\d{2}\]", text), "输入层不再出现只有 HH:MM 的消息行")
ck("时间为北京时间 YYYY-MM-DD HH:MM" in text, "输入头声明日期格式")
ck("===== 关键人物全部消息" in text, "关键人物段落仍保留")

print("结果：%d PASS / %d FAIL" % (len(PASS), len(FAIL)))
if FAIL:
    for f in FAIL:
        print("  FAIL", f)
sys.exit(0 if not FAIL else 1)
