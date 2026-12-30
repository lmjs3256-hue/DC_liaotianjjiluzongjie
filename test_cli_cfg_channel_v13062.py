# -*- coding: utf-8 -*-
"""CLI 非 daily 模式配置缺失 + /retry 频道跟随回归（v1.30.62）。

事故（2026-12-11 14:14）：`/retry rao频道今日消息，如何获取测试网1000TAO积分？`
→ pipeline.py `resummarize` 分支 NameError: name 'cfg' is not defined。
根因是 v1.30.53 起 repush/resummarize 分支直接吃 cfg，却没有任何分支加载它；
同时 TG 反馈里的「rao频道」没有被传给子进程，修完 NameError 也会拿 dtao 日报改 rao 反馈。

本测试只用本地假配置/假函数，不调网络、不调 LLM、不推送。
"""
import os
import sys
import tempfile

import pipeline as P
import tg_listener as T

# 测试不写生产日志：tg_listener.log / run.log 是线上排障依据，
# 测试里的 mock 失败、假流水线异常一旦落进去，查日志时会误判成真实故障
# （曾出现「流水线线程异常：fake_run() got an unexpected keyword argument」这种假告警）。
T.log = lambda *_a, **_kw: None
P.log = lambda *_a, **_kw: None

PASS = []
FAIL = []


def ck(cond, name):
    (PASS if cond else FAIL).append(name)


ck(P.__version__ in ("1.30.62", "1.30.63", "1.30.64", "1.30.65", "1.30.66", "1.30.67", "1.30.68", "1.30.69", "1.30.70", "1.30.71", "1.30.72", "1.30.73", "1.30.74", "1.30.75", "1.30.76", "1.30.77", "1.30.78", "1.30.79", "1.30.80", "1.30.81", "1.30.82", "1.30.83", "1.30.84", "1.30.85", "1.30.86", "1.30.87", "1.30.88", "1.30.89", "1.30.90"), "版本号 1.30.62+")


# ===== 1) 直接执行 pipeline.py 的 __main__ 块，验证 CLI 统一加载 cfg 并应用频道 =====
def _run_cli_tail(argv, patches):
    src = open(P.__file__, encoding="utf-8").read()
    marker = 'if __name__ == "__main__":'
    tail = src[src.index(marker):]
    ns = dict(P.__dict__)
    ns["__name__"] = "__main__"
    ns.update(patches)
    old_argv = sys.argv
    sys.argv = ["pipeline.py"] + argv
    try:
        exec(compile(tail, P.__file__ + "<main>", "exec"), ns)
    except SystemExit as e:
        return e.code
    finally:
        sys.argv = old_argv
    return 0


with tempfile.TemporaryDirectory() as td:
    fake_cfg = {
        "output_dir": td,
        "channels": {
            "rao": {"channel_id": "1230665820859007039", "title": "RAO 日报"}
        },
    }
    for name in ("rao_2026-12-09.digest.txt", "dtao_2026-12-10.digest.txt"):
        with open(os.path.join(td, name), "w", encoding="utf-8") as fh:
            fh.write("正文")

    # resummarize：原事故路径，必须带 cfg 且频道为 rao
    got = {}

    def _fake_load():
        return dict(fake_cfg)

    def _cap_res(cfg, day, feedback, targets):
        got.update(cfg=cfg, day=day, feedback=feedback, targets=targets)

    rc = _run_cli_tail(
        ["resummarize", "--channel", "rao", "2026-12-10", "rao频道这条写错了", "tg"],
        {"load_config": _fake_load, "resummarize_with_feedback": _cap_res},
    )
    ck(rc == 0, "resummarize CLI 无 NameError，正常退出")
    ck(got.get("cfg", {}).get("_channel_key") == "rao", "resummarize 收到 rao 频道配置")
    ck(got.get("cfg", {}).get("channel_id") == "1230665820859007039",
       "apply_channel 已应用 rao 频道参数")
    ck(got.get("day") == "2026-12-10" and got.get("targets") == ["tg"],
       "resummarize 参数解析正确（日期/推送目标）")

    # repush 最新：同一潜伏 bug，必须按频道挑最新日报
    repush_got = {}

    def _cap_repush(cfg, day, targets):
        repush_got.update(cfg=cfg, day=day, targets=targets)

    rc = _run_cli_tail(
        ["repush", "最新", "--channel", "rao"],
        {"load_config": _fake_load, "run_repush": _cap_repush},
    )
    ck(rc == 0, "repush 最新 CLI 无 NameError，正常退出")
    ck(repush_got.get("day") == "2026-12-09", "repush 最新按 rao 前缀取日期（不是 dtao 12-10）")
    ck(repush_got.get("cfg", {}).get("_channel_key") == "rao", "repush 频道配置正确")

    # digest_qa：核查后若判错会调用 resummarize_with_feedback，入口也须带正确频道
    qa_got = {}

    def _cap_qa(cfg, question, day_str, targets):
        qa_got.update(cfg=cfg, question=question, day=day_str, targets=targets)
        return ("t", "a", day_str)

    rc = _run_cli_tail(
        ["digest_qa", "--channel", "rao", "2026-12-09", "这句对吗"],
        {"load_config": _fake_load, "digest_qa": _cap_qa},
    )
    ck(rc == 0, "digest_qa CLI 无 NameError，正常退出")
    ck(qa_got.get("cfg", {}).get("_channel_key") == "rao", "digest_qa 收到 rao 频道配置")


# ===== 2) TG 路由：反馈点名频道时，问答/重总结/兜底日期都跟随该频道 =====
REAL = "rao频道今日消息，如何获取测试网1000TAO积分？"
ck(T._infer_channel(REAL) == "rao", "从中英混排反馈识别 rao（\\b 陷阱已修）")
ck(T._infer_channel("DTAO price-talk日报这句什么意思") == "dtao", "price-talk 反馈判 dtao")
ck(T._infer_channel("SN116 的 IM 是什么") == "dtao", "无频道线索默认 dtao")
ck(T._is_digest_question(REAL) is True, "频道名+今日消息+提问 → 日报问答（不是重总结）")
for fb in ["SN23 phase4 是什么意思？", "SN116 的 IM 机制是什么？"]:
    ck(T._is_digest_question(fb) is False, "真投研提问不被新强信号抢走：%s" % fb[:18])

with tempfile.TemporaryDirectory() as td:
    exp_dir = os.path.join(td, "exports")
    os.mkdir(exp_dir)
    for name in ("rao_2026-12-08.digest.txt", "dtao_2026-12-10.digest.txt"):
        with open(os.path.join(exp_dir, name), "w", encoding="utf-8") as fh:
            fh.write("正文")
    old_here = T.HERE
    T.HERE = td
    try:
        ck(T._latest_digest_date("rao") == "2026-12-08", "兜底日期按 rao 日报文件取")
        ck(T._latest_digest_date("dtao") == "2026-12-10", "兜底日期按 dtao 日报文件取")
    finally:
        T.HERE = old_here

# ===== 3) 子进程命令行必须显式带 --channel =====
def _capture_worker(func, args, kwargs, expect_prefix):
    got = {}
    old_run, old_send = T._run_pipeline_sync, T.safe_send
    T._run_pipeline_sync = lambda cmd, chat_id: got.update(cmd=cmd, chat_id=chat_id)
    T.safe_send = lambda *a, **k: None
    try:
        func(*args, **kwargs)
    finally:
        T._run_pipeline_sync, T.safe_send = old_run, old_send
    ck(got.get("cmd", [])[:3] == expect_prefix,
       "%s 子进程带频道：%s" % (func.__name__, " ".join(got.get("cmd", []))))


_capture_worker(T._feedback_worker, ("2026-12-10", "rao频道这句写错", "chat"),
                {"channel": "rao"}, ["resummarize", "--channel", "rao"])
_capture_worker(T._digest_qa_worker, (REAL, "chat", "2026-12-09", "rao"), {},
                ["digest_qa", "--channel", "rao"])

print("PASS %d / FAIL %d" % (len(PASS), len(FAIL)))
for n in FAIL:
    print("  FAIL:", n)
sys.exit(1 if FAIL else 0)
