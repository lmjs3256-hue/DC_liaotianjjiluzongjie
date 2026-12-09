# -*- coding: utf-8 -*-
"""v1.30.49 回归：/排放 SN 三方排放比例查询 + 收入模块三组排版。

覆盖：
  1. emission_intel.format_report 三方比例/总量/链上状态/未列一方如实标注；
  2. run_emission 主入口（mock src_income + 推送）、取数失败兜底、SN 校验；
  3. pipeline mode 'emission' 已注册、TG 命令分派存在；
  4. income_block 三组顺序 + 开关拆两行 + 三方比例行。
"""
import io
import json
import sys
import contextlib

import emission_intel as E
import subnet_research as R

ok = 0
bad = []


def check(name, cond):
    global ok
    if cond:
        ok += 1
    else:
        bad.append(name)
        print("FAIL", name)


def sample_inc(**kw):
    inc = {"ok": True, "sn": 118,
           "owner_cut_pct": None, "daily_alpha": "7200.0000", "daily_tao": "15.8642",
           "owner_pct": "18.00", "miner_pct": "33.00", "validator_pct": "49.00",
           "owner_alpha": "1296.0000", "owner_tao": "2.8555",
           "miner_alpha": "2376.0000", "miner_tao": "5.2352",
           "validator_alpha": "3528.0000", "validator_tao": "7.7734",
           "chain_flags": {"ok": True, "emission_enabled": True, "gamma_enabled": True,
                           "err": ""}}
    inc.update(kw)
    return inc


# ---- 1. format_report 三方比例 ----
rep = E.format_report(118, sample_inc())
check("标题含SN", "SN118 排放比例分配" in rep)
check("三方所有者", "所有者（Owner Cut）：18.00%" in rep)
check("三方矿工", "矿工（Miners）：33.00%" in rep)
check("三方验证人", "验证人（Validators）：49.00%" in rep)
check("每日总量", "7,200 α/日" in rep and "15.86 τ/日" in rep)
check("三方各自α/τ", "2,376 α/日" in rep and "5.24 τ/日" in rep)
check("链上状态", "排放：开 ｜ gamma支付：开 [taostats API]" in rep)
check("来源标注", "[bittensor.ai]" in rep)
check("详见链接", "bittensor.ai/subnets/118" in rep)
check("口径说明", "协议补贴" in rep and "不等于项目卖产品赚的钱" in rep)

# 三方顺序：所有者 → 矿工 → 验证人
check("三方顺序", rep.index("所有者（Owner Cut）") < rep.index("矿工（Miners）")
      < rep.index("验证人（Validators）"))

# 未列一方（SN50 owner cut=0，无 Owner 行）
rep50 = E.format_report(50, sample_inc(sn=50, owner_pct=None, owner_alpha=None,
                                        owner_tao=None, miner_pct="50.00",
                                        validator_pct="50.00", miner_alpha="3600",
                                        validator_alpha="3600",
                                        miner_tao="22.68", validator_tao="22.68"))
check("SN50所有者未单列", "所有者（Owner Cut）：页面未单列" in rep50)
check("SN50不臆造0%", "所有者（Owner Cut）：0%" not in rep50)
check("SN50矿工验证人", "矿工（Miners）：50.00%" in rep50 and "验证人（Validators）：50.00%" in rep50)

# 取数失败兜底
rep_fail = E.format_report(99, {"ok": False, "err": "页面未返回"})
check("取数失败如实标注", "未获取到 SN99" in rep_fail and "页面未返回" in rep_fail)
check("失败不编造比例", "所有者（Owner Cut）：" not in rep_fail)

# 链上状态未获取
rep_noflag = E.format_report(118, sample_inc(chain_flags={"ok": False, "err": "接口未返回"}))
check("链上状态未获取", "排放：未获取 ｜ gamma支付：未获取" in rep_noflag)

# chain_flags None 兜底
rep_nocf = E.format_report(118, sample_inc(chain_flags=None))
check("无chain_flags不崩", "排放：未获取" in rep_nocf)

# ---- 2. run_emission 主入口（mock）----
saved_collect = E.collect
saved_push_f = E.P.push_feishu
saved_push_t = E.P.push_telegram
pushed = []
try:
    E.collect = lambda sn, log=None: sample_inc(sn=sn)
    E.P.push_feishu = lambda cfg, title, digest: pushed.append(("feishu", title))
    E.P.push_telegram = lambda cfg, title, digest: pushed.append(("tg", title))
    res = E.run_emission({}, 118, push=True)
    check("run_emission ok", res["ok"] is True and res["kind"] == "emission")
    check("run_emission SN", res["sn"] == 118)
    check("双推", len(pushed) == 2 and {x[0] for x in pushed} == {"feishu", "tg"})
    check("标题", "SN118 排放比例分配" in res["title"])

    pushed.clear()
    res2 = E.run_emission({}, 118, push=False)
    check("nopush不推", res2["ok"] is True and len(pushed) == 0)

    # 取数失败：ok=False，仍返回结构
    E.collect = lambda sn, log=None: {"ok": False, "sn": sn, "err": "取数失败"}
    res3 = E.run_emission({}, 77, push=False)
    check("取数失败ok=False", res3["ok"] is False and "取数失败" in res3.get("error", ""))

    # SN 越界
    res4 = E.run_emission({}, 99999, push=False)
    check("SN越界拒绝", res4["ok"] is False and "1~4096" in res4["error"])
finally:
    E.collect = saved_collect
    E.P.push_feishu = saved_push_f
    E.P.push_telegram = saved_push_t

# ---- 3. pipeline mode / TG 命令注册 ----
import pipeline as P
psrc = open(P.__file__, encoding="utf-8").read()
check("pipeline有emission mode", 'args.mode == "emission"' in psrc)
check("pipeline choices含emission", '"emission"' in psrc and "emission" in psrc)
check("pipeline导入emission_intel", "import emission_intel as EI" in psrc)
import tg_listener as T
tsrc = open(T.__file__, encoding="utf-8").read()
check("TG命令分派含排放", 'cmd in ("排放", "排放比例", "排放分配", "emission")' in tsrc)
check("TG HELP含/排放", "/排放 子网排放比例分配" in tsrc)
check("TG键盘含/排放", "/排放 50" in tsrc)
bf = open("botfather_commands.txt", encoding="utf-8").read()
check("BotFather含emission", bf.startswith("emission") or "\nemission " in bf)

# ---- 4. income_block 三组排版 ----
inc = sample_inc()
txt, snap = R.income_block(inc)
check("三组顺序", txt.index("【① 排放") < txt.index("【② Gamma") < txt.index("【③ 外部收入与回购"))
check("排放开关单独行", "- 排放开关：开 [taostats API]" in txt)
check("gamma开关单独行", "- gamma支付开关：开 [taostats API]" in txt)
check("无合并行", "- 排放：开 ｜ gamma支付：开" not in txt)
check("三方比例行", "排放比例分配：所有者 18.00% / 矿工 33.00% / 验证人 49.00%" in txt)
check("三方各自明细", "所有者：18.00%" in txt and "矿工：33.00%" in txt and "验证人：49.00%" in txt)
check("排放收入在排放组", txt.index("【① 排放") < txt.index("- 链上排放收入（") < txt.index("【② Gamma"))
check("gamma明细在gamma组", txt.index("【② Gamma") < txt.index("gamma支付明细") < txt.index("【③ 外部收入与回购"))
check("外部收入在第三组", txt.index("【③ 外部收入与回购") < txt.index("外部收入：未获取"))
check("外部收入不解释", "不披露链外客户营收" not in txt)
check("回购在第三组", txt.index("【③ 外部收入与回购") < txt.index("协议回购"))
check("协议回购无日期范围", "协议回购（近 30 天，" not in txt and "2026-11-07 ~ 2026-12-06" not in txt)
check("快照仍记owner_tao", "owner_tao" in snap)
sp = R.research_prompt(14)
check("提示词三组顺序", "①「排放」组" in sp and "②「Gamma」组" in sp and "③「外部收入与回购」组" in sp)
check("提示词三方比例", "三方排放比例必须写" in sp)
check("提示词开关拆行", "- 排放开关：开 [taostats API]" in sp and "- gamma支付开关：开 [taostats API]" in sp)

print("\n%d/%d PASS" % (ok, ok + len(bad)))
if bad:
    sys.exit(1)
