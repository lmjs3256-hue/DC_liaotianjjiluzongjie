# -*- coding: utf-8 -*-
"""链上治理权挑战（Conviction 所有权争夺）查询 v1.30.47

机制（Bittensor Conviction / ownership enforcement）：
  挑战者把 alpha 锁到某个 hotkey，随时间累积 conviction；
  当子网注册满 1 年（2,629,800 区块），且**单个 hotkey** 的聚合 conviction
  严格超过 eligible alpha（SubnetAlphaOut − SubnetProtocolAlpha − AlphaBurned）
  的 18% 时，该 hotkey 在下一个 epoch 直接成为 SubnetOwnerHotkey。
  支持者把锁投到挑战者的 hotkey，conviction 计入该 hotkey 的聚合值（coalition）。

数据源：taostats API（复用 gamma_intel._api_get / _api_all，走项目代理与 key）
  /v1/subnets/conviction   当前锁仓快照（hotkey/coldkey/conviction/amount_locked/is_owner_hotkey/perpetual）
  /v1/subnets/owners       当前 owner coldkey、previous_owner
  /v1/subnets/pools        alpha_out / subnet_protocol_alpha（门槛分母）
  /v1/subnets/metrics      owner_hotkey / registration_timestamp（满 1 年判定）
  POST /v1/rpc/http        state_getStorage 读 SubtensorModule::Owner(hotkey) → coldkey，
                           即「挑战 hotkey 绑定的 coldkey」，挑战易主后成为新 owner coldkey（v1.30.47）

"实质挑战"筛选：
  1) 排除 is_owner_hotkey 的锁（owner 自己锁在自己 hotkey 上）
  2) 排除 coldkey == 当前 owner coldkey 的锁（owner 换 hotkey 自锁，如 SN126，不是真挑战）
  3) 按 hotkey 聚合 conviction，取最高者
  4) **只列锁仓总量（amount_locked 聚合）已达 18% 门槛者**——锁总量够不到门槛，
     再怎么用时间成熟也无法达标；这类小额观察不再占用报告篇幅

地址展示（v1.30.37）：hotkey/coldkey 只显示首尾各 4 位，中间以省略号隐藏；
  完整地址放进 Markdown 链接 `https://taostats.io/account/<地址>`，飞书/TG 均可点击。

锁仓形式（v1.30.47）：每个锁仓地址标注「永续」（perpetual=true，锁定量不衰减）或
  「衰减」（perpetual=false，锁定量随时间解锁），报告不再只标永续、把衰减锁留白。

预计达成时间（perpetual 锁为主时）：
  conviction 指数趋近 locked mass：c(t) = m − (m − c₀)·e^(−t/τ)
  τ = MaturityRate ≈ 311,622 区块 ≈ 43.3 天（12 秒/块）
  求 c(t) = 门槛得 t = τ·ln((m − c₀)/(m − 门槛))；m ≤ 门槛则无法达标（除非追加锁仓）。
  这是启发式估算：假设锁仓量与 alpha 记账不变，且所有锁同步成熟。
"""
import collections
import datetime
import hashlib
import json
import math
import os
import re
import urllib.error
import urllib.request

import pipeline as P
import gamma_intel as G
import taostats_keys as TK

_TZ8 = datetime.timezone(datetime.timedelta(hours=8))
_GATE = 0.18                       # 所有权转移门槛：18% eligible alpha
_ONE_YEAR_BLOCKS = 2629800         # 子网满 1 年（注册起算）
_MATURITY_BLOCKS = 311622          # MaturityRate（docs 记载的主网值，~43 天）
_BLOCK_SECONDS = 12                # Bittensor 出块间隔
_TAU_DAYS = _MATURITY_BLOCKS * _BLOCK_SECONDS / 86400.0   # ≈ 43.28 天
_MIN_CONV_ALPHA = 1000.0           # 实质挑战最小 conviction（α）
_MIN_GATE_RATIO = 0.03             # 或至少达到门槛的 3%
_MAX_SHOW = 12                     # 报告最多列多少子网
_MAX_COALITION = 20                # 单个子网最多列多少个联合锁仓地址（防报告过长）
_ACCOUNT_URL = "https://taostats.io/account/%s"   # taostats 单地址详情页（官方文档口径）
_ADDR_HEAD = 4                     # 地址只显示前 4 位
_ADDR_TAIL = 4                     # 地址只显示后 4 位
_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "exports", "_challenge_cache.json")
_CACHE_MAX_HOURS = 24              # 缓存最长有效期；超时后宁可报失败也不拿陈旧数据冒充
_stale_cache_hours = None          # 本次报告是否来自缓存（小时数），format_report 读取


def _num(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _alpha(v):
    """taostats 的 conviction / amount_locked / alpha_out 都是 base units（1e-9），转 α。"""
    return _num(v) / 1e9


def _mask_addr(addr):
    """地址只显示首尾各 4 位，中间隐藏（v1.30.37）。"""
    s = (addr or "").strip()
    if not s:
        return ""
    if len(s) <= _ADDR_HEAD + _ADDR_TAIL:
        return s
    return "%s…%s" % (s[:_ADDR_HEAD], s[-_ADDR_TAIL:])


def _addr_link(addr):
    """掩码地址包成 taostats 可点击链接；完整地址只在 URL 里，不在正文暴露。"""
    s = (addr or "").strip()
    if not s:
        return "未获取"
    return "[%s](%s)" % (_mask_addr(s), _ACCOUNT_URL % s)


# ---------------------------------------------------------------------------
# hotkey → owner coldkey（v1.30.47）
# Bittensor 链上 SubtensorModule::Owner 是 StorageMap<AccountId, AccountId>：
#   key = Twox128("SubtensorModule") + Twox128("Owner") + Blake2_128Concat(hotkey 公钥)
#   value = SCALE 编码的 coldkey 公钥（32 字节裸公钥）
# 用 taostats 的 POST /v1/rpc/http 代理 state_getStorage 读取，避免本地装 substrate 库。
# 纯 Python 实现 xxhash64 + SS58 编解码，zero 依赖。
# ---------------------------------------------------------------------------
_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_U64MASK = (1 << 64) - 1
_XX_P1 = 11400714785074694791
_XX_P2 = 14029467366897019727
_XX_P3 = 1609587929392839161
_XX_P4 = 9650029242287828579
_XX_P5 = 2870177450012600261
_OWNER_KEY_PREFIX = None   # 延迟计算，避免 import 期开销


def _xx_rotl(x, r):
    return ((x << r) | (x >> (64 - r))) & _U64MASK


def _xx_round(acc, inp):
    acc = (acc + inp * _XX_P2) & _U64MASK
    acc = _xx_rotl(acc, 31)
    return (acc * _XX_P1) & _U64MASK


def _xx_merge(acc, val):
    val = _xx_round(0, val)
    acc ^= val
    return (acc * _XX_P1 + _XX_P4) & _U64MASK


def _xxhash64(data, seed=0):
    """标准 xxHash64（little-endian 读取字节），用于 Substrate Twox128 存储键。"""
    n, i = len(data), 0
    if n >= 32:
        v1 = (seed + _XX_P1 + _XX_P2) & _U64MASK
        v2 = (seed + _XX_P2) & _U64MASK
        v3 = seed
        v4 = (seed - _XX_P1) & _U64MASK
        while i + 32 <= n:
            v1 = _xx_round(v1, int.from_bytes(data[i:i + 8], "little")); i += 8
            v2 = _xx_round(v2, int.from_bytes(data[i:i + 8], "little")); i += 8
            v3 = _xx_round(v3, int.from_bytes(data[i:i + 8], "little")); i += 8
            v4 = _xx_round(v4, int.from_bytes(data[i:i + 8], "little")); i += 8
        h = (_xx_rotl(v1, 1) + _xx_rotl(v2, 7) + _xx_rotl(v3, 12) + _xx_rotl(v4, 18)) & _U64MASK
        for v in (v1, v2, v3, v4):
            h = _xx_merge(h, v)
    else:
        h = (seed + _XX_P5) & _U64MASK
    h = (h + n) & _U64MASK
    while i + 8 <= n:
        h ^= _xx_round(0, int.from_bytes(data[i:i + 8], "little"))
        h = (_xx_rotl(h, 27) * _XX_P1 + _XX_P4) & _U64MASK
        i += 8
    if i + 4 <= n:
        h ^= (int.from_bytes(data[i:i + 4], "little") * _XX_P1) & _U64MASK
        h = (_xx_rotl(h, 23) * _XX_P2 + _XX_P3) & _U64MASK
        i += 4
    while i < n:
        h ^= (data[i] * _XX_P5) & _U64MASK
        h = (_xx_rotl(h, 11) * _XX_P1) & _U64MASK
        i += 1
    h ^= h >> 33
    h = (h * _XX_P2) & _U64MASK
    h ^= h >> 29
    h = (h * _XX_P3) & _U64MASK
    h ^= h >> 32
    return h


def _twox128(data):
    return _xxhash64(data, 0).to_bytes(8, "little") + _xxhash64(data, 1).to_bytes(8, "little")


def _b58decode(s):
    s = (s or "").strip()
    if not s:
        return b""
    n = 0
    for c in s:
        try:
            n = n * 58 + _B58_ALPHABET.index(c)
        except ValueError:
            return b""
    lead = len(s) - len(s.lstrip("1"))
    body = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\x00" * lead + body


def _b58encode(raw):
    n = int.from_bytes(raw, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58_ALPHABET[r] + out
    lead = len(raw) - len(raw.lstrip(b"\x00"))
    return "1" * lead + out


def _ss58_encode(pubkey, prefix=42):
    """裸 32 字节公钥 → SS58 地址（finney prefix=42）。"""
    if len(pubkey) != 32:
        return ""
    pfx = prefix.to_bytes(1, "little") if prefix < 64 else (0x40 | prefix).to_bytes(1, "little") + (prefix >> 8).to_bytes(1, "little")
    checksum = hashlib.blake2b(b"SS58PRE" + pfx + pubkey, digest_size=64).digest()[:2]
    return _b58encode(pfx + pubkey + checksum)


def _hotkey_pubkey(hotkey):
    """SS58 地址 → 32 字节裸公钥（SS58 = 1 字节 prefix + 32 公钥 + 2 字节校验）。"""
    raw = _b58decode(hotkey)
    return raw[1:33] if len(raw) >= 34 else b""


def _owner_storage_key(hotkey):
    """SubtensorModule::Owner(hotkey) 的 storage key（hex，带 0x）。"""
    global _OWNER_KEY_PREFIX
    if _OWNER_KEY_PREFIX is None:
        _OWNER_KEY_PREFIX = _twox128(b"SubtensorModule") + _twox128(b"Owner")
    pub = _hotkey_pubkey(hotkey)
    if not pub:
        return ""
    key = _OWNER_KEY_PREFIX + hashlib.blake2b(pub, digest_size=16).digest() + pub
    return "0x" + key.hex()


def _rpc_post(cfg, payload, log=None):
    """POST /v1/rpc/http，走项目代理与 taostats key；fallback=False 防重复提交。

    v1.0.8：key 改走统一 key 池（taostats_keys），支持多 key 轮换；
    只配单 key 时取到主 key，行为与旧版一致。POST 不能重试（防重复提交），
    但撞 429/401/403 时换下一把 key 重发是安全的（上一次并未生效）。
    """
    keys = TK.key_list(cfg)
    if not keys:
        raise RuntimeError("未配置 taostats_api_key，无法查询链上 Owner")
    body = json.dumps(payload).encode("utf-8")
    P._CFG = cfg
    key = keys[0]
    last = None
    for i in range(max(1, min(len(keys), 3))):
        req = urllib.request.Request(
            G.API_BASE + "/v1/rpc/http", data=body,
            headers={"Authorization": key, "Accept": "application/json",
                     "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
        )
        try:
            raw = P.net_open(req, timeout=30, url=G.API_BASE + "/v1/rpc/http", fallback=False)
            obj = json.loads(raw.decode("utf-8"))
            if isinstance(obj, list):
                return obj
            return [obj]
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (401, 403, 429):
                nxt = TK.next_key(cfg, key)
                if nxt and nxt != key:
                    key = nxt
                    continue
            raise
    if last:
        raise last
    raise RuntimeError("taostats RPC 请求失败")


def resolve_owner_coldkeys(cfg, hotkeys, log=None):
    """批量查 hotkey → 绑定 coldkey（链上 Owner storage）。返回 {hotkey: coldkey}。

    用 JSON-RPC batch 一次请求全部；单个 hotkey 失败不影响其它。
    """
    result = {}
    hks = list(dict.fromkeys([h for h in (hotkeys or []) if h]))
    if not hks:
        return result
    payload = []
    for i, hk in enumerate(hks, 1):
        sk = _owner_storage_key(hk)
        if not sk:
            continue
        payload.append({"jsonrpc": "2.0", "id": i, "method": "state_getStorage",
                        "params": [sk]})
    if not payload:
        return result
    try:
        replies = _rpc_post(cfg, payload, log)
    except Exception as e:
        if log:
            log("链上 Owner 查询失败：%s" % e)
        return result
    by_id = {}
    for rep in replies:
        if isinstance(rep, dict) and "id" in rep:
            by_id[rep.get("id")] = rep
    for i, hk in enumerate(hks, 1):
        rep = by_id.get(i) or {}
        val = rep.get("result")
        if not val or not isinstance(val, str):
            continue
        try:
            pub = bytes.fromhex(val[2:] if val.startswith("0x") else val)
            ck = _ss58_encode(pub)
            if ck:
                result[hk] = ck
        except (ValueError, TypeError):
            continue
    return result


def _age_ok(registration_timestamp, log=None):
    """子网注册是否已满 1 年。"""
    if not registration_timestamp:
        return None
    try:
        s = registration_timestamp.replace("Z", "+00:00")
        t = datetime.datetime.fromisoformat(s)
        if t.tzinfo is None:
            t = t.replace(tzinfo=datetime.timezone.utc)
        age = (datetime.datetime.now(datetime.timezone.utc) - t).total_seconds()
        return age >= _ONE_YEAR_BLOCKS * _BLOCK_SECONDS
    except Exception as e:
        if log:
            log("注册时间解析失败：%s（%s）" % (registration_timestamp, e))
        return None


def _running_under_test():
    """判断是否跑在测试进程里（供缓存/日志类副作用自行避让）。

    v1.30.93：12-30 20:01 一次 `python test_*.py` 全量跑测把 exports/_challenge_cache.json
    覆盖成了只有 SN74 一行的 mock 数据。原因是若干测试 mock 了 `_rows` /
    `G._api_all` 后直接调 `C.collect({})`，而 collect 成功取数即 `_save_cache`
    ——mock 数据就这样写进了生产快照，之后真实 429 降级时会读到假数据。
    生产快照应是全表 532 行，不该由测试决定。

    判据放在本模块而非各测试：新增测试忘了隔离也不会污染，从源头避让。
    """
    import sys as _sys
    if _sys.modules.get("unittest") is not None and "unittest" in _sys.modules:
        # 只有在 unittest 已被导入且正在跑用例时才算（避免误伤正常 import unittest 的脚本）
        if any("unittest" in (getattr(f, "__module__", "") or "")
               for f in _inspect_stack()):
            return True
    argv = " ".join(_sys.argv or [])
    if "pytest" in argv or "py.test" in argv:
        return True
    main = _sys.modules.get("__main__")
    script = getattr(main, "__file__", "") or ""
    base = os.path.basename(script)
    return base.startswith("test_") and base.endswith(".py")


def _inspect_stack(limit=8):
    """取当前调用栈的若干帧；失败返回空列表（不影响主流程）。"""
    frames = []
    try:
        import inspect
        for fr in inspect.stack()[1:1 + limit]:
            frames.append(fr.frame)
    except Exception:
        pass
    return frames


def _save_cache(locks, owners, pools, metrics):
    """取数成功后落盘一份链上快照，供 429 限流时降级使用（v1.30.60）。

    v1.30.93：测试进程内不落盘（见 `_running_under_test` 的说明）。
    2026-12-30 一次跑测把生产快照覆盖成只有 SN74 一行的 mock 数据。
    """
    if _running_under_test():
        return
    try:
        payload = {
            "ts": datetime.datetime.now(_TZ8).isoformat(),
            "locks": locks, "owners": owners, "pools": pools, "metrics": metrics,
        }
        os.makedirs(os.path.dirname(_CACHE_PATH), exist_ok=True)
        tmp = _CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, _CACHE_PATH)
    except Exception:
        pass


def _load_cache(log=None):
    """读取最近一次成功快照；超过 24h 视为失效。返回 (locks, owners, pools, metrics, hours) 或 None。"""
    global _stale_cache_hours
    try:
        with open(_CACHE_PATH, "r", encoding="utf-8") as f:
            obj = json.load(f)
        ts = datetime.datetime.fromisoformat(obj["ts"])
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=_TZ8)
        hours = (datetime.datetime.now(_TZ8) - ts).total_seconds() / 3600.0
        if hours < 0 or hours > _CACHE_MAX_HOURS:
            if log:
                log("治理权挑战缓存已过期（%.1f 小时前），不采用" % hours)
            return None
        if not obj.get("locks") or not obj.get("pools"):
            return None
        _stale_cache_hours = hours
        if log:
            log("⚠️ taostats 限流，改用 %.1f 小时前缓存快照（可能非最新，报告已标注）" % hours)
        return (obj["locks"], obj.get("owners") or [], obj["pools"],
                obj.get("metrics") or [], hours)
    except Exception:
        return None


def _rows(cfg, path, params=None, log=None, required=False):
    """取 taostats 端点。required=True 时失败/空数据抛错，避免静默降级成假「0 挑战」。

    v1.30.60：pools 是 18% 门槛的分母，缺失时 threshold=0，全部子网被跳过，
    旧版照常输出「0 个子网达门槛」，让人误以为挑战消失（12-10 429 事故）。
    """
    try:
        rows = G._api_all(cfg, path, params or {}, log)[0]
    except Exception as e:
        if log:
            log("taostats %s 取数失败：%s" % (path, e))
        if required:
            raise RuntimeError("taostats %s 取数失败：%s（数据源限流或 key 额度不足，非「无挑战」）" % (path, e))
        return []
    if required and not rows:
        raise RuntimeError("taostats %s 返回空数据（限流或 key 额度不足，非「无挑战」）" % path)
    return rows


def collect(cfg, log=None, netuid=None):
    """拉取并聚合链上数据，返回「有实质挑战」的子网列表（按达成比例降序）。

    v1.30.60：netuid 指定时做「专项查询」——只算该子网，且即使锁仓未达门槛也保留，
    展示 conviction/锁仓总量/门槛/达成比例/预计时间，便于 /挑战 74 这类点对点查询。
    """
    targeted = netuid is not None
    P._CFG = cfg
    # conviction / pools 是硬依赖：锁仓快照 + 门槛分母，缺一不可。
    # owners / metrics 有兜底（is_owner_* 标志 + conviction 自锁行），缺失仅告警不阻断。
    global _stale_cache_hours
    _stale_cache_hours = None
    try:
        locks = _rows(cfg, "/v1/subnets/conviction", {"order_by": "conviction", "order_dir": "desc"}, log, required=True)
        owners = _rows(cfg, "/v1/subnets/owners", {}, log)
        pools = _rows(cfg, "/v1/subnets/pools", {}, log, required=True)
        metrics = _rows(cfg, "/v1/subnets/metrics", {}, log)
        _save_cache(locks, owners, pools, metrics)   # 成功取数即刷新快照
    except RuntimeError as e:
        # 429 限流不直接「消失」：24h 内有可用缓存则降级展示，并在报告显著标注。
        cached = _load_cache(log)
        if not cached:
            raise
        locks, owners, pools, metrics, hours = cached
    if not owners and log:
        log("⚠️ taostats owners 取数失败：owner 冷钱包改用 conviction 自锁标志兜底，精度下降")
    if not metrics and log:
        log("⚠️ taostats metrics 取数失败：注册时间/owner_hotkey 缺失，满 1 年判定不可用")

    # owners 端点是「所有权变更历史」：同一 netuid 有多条记录，API 返回顺序是
    # 新→旧（第一条是当前 owner，previous_owner 是旧 owner；后面是被换掉的历史记录）。
    # 不能简单 dict 覆盖——那会把最后写入的「最旧记录」当成当前 owner（SN74 coldkey swap 踩坑）。
    # 按 block_number 取最新一条作为当前 owner。
    owner_by_nid = {}
    for r in owners:
        nid = r.get("netuid")
        cur = owner_by_nid.get(nid)
        if cur is None or _num(r.get("block_number")) > _num(cur.get("block_number")):
            owner_by_nid[nid] = r
    pool_by_nid = {r.get("netuid"): r for r in pools}
    met_by_nid = {r.get("netuid"): r for r in metrics}

    by_nid = collections.defaultdict(list)
    for r in locks:
        by_nid[r.get("netuid")].append(r)

    out = []
    seen_target = False
    for nid, rs in by_nid.items():
        if not nid:                       # netuid 0 = root，不是子网
            continue
        if targeted and _num(nid) != _num(netuid):
            continue
        if targeted:
            seen_target = True
        owner = owner_by_nid.get(nid) or {}
        met = met_by_nid.get(nid) or {}
        pool = pool_by_nid.get(nid) or {}
        # owner 冷钱包来源优先级：
        #   ① metrics.owner —— 当前快照的权威 owner（coldkey swap 后已是新 owner）
        #   ② owners 历史表 —— 按 block_number 取到的最新一条（上面已处理，可能是 coldkey swap 记录，
        #      其 owner 字段即当前 owner，previous_owner 才是旧 owner）
        #   ③ conviction 自锁行反推 —— 前两者都缺失时兜底
        # SN74 教训：旧版只看 owners 且 dict 覆盖取到最后一条历史（旧 owner 5HdKJJ…），
        # 而 metrics.owner 已是 5D1VX…（2025-10-21 coldkey swap），故显示成了被换掉的旧地址。
        owner_cold = (met.get("owner") or "").strip() or (owner.get("owner") or "").strip()
        owner_hot = (met.get("owner_hotkey") or "").strip()
        reg = met.get("registration_timestamp") or ""

        if not owner_cold:
            # 优先 is_owner_coldkey 行；否则用 is_owner_hotkey 行的 coldkey
            for flag in ("is_owner_coldkey", "is_owner_hotkey"):
                for r in rs:
                    if r.get(flag) and (r.get("coldkey") or "").strip():
                        owner_cold = r["coldkey"].strip()
                        break
                if owner_cold:
                    break
        if not owner_hot:
            for r in rs:
                if r.get("is_owner_hotkey") and (r.get("hotkey") or "").strip():
                    owner_hot = r["hotkey"].strip()
                    break

        # 门槛分母：eligible alpha = alpha_out − 协议持有（taostats 不提供 AlphaBurned，
        # 实际门槛略低，这里偏保守，宁可少报也不误报挑战）
        alpha_out = _alpha(pool.get("alpha_out"))
        protocol = _alpha(pool.get("subnet_protocol_alpha"))
        eligible = max(0.0, alpha_out - protocol)
        threshold = eligible * _GATE
        if threshold <= 0 and not targeted:
            continue

        # 只算非 owner 的锁：
        #   ① is_owner_hotkey（owner 自己锁在 owner hotkey）
        #   ② is_owner_coldkey（owner 换一个 hotkey 自锁，如 SN126——不是真挑战）
        #   ③ coldkey 与已识别 owner 冷钱包一致（上面两种的兜底）
        cand = [r for r in rs
                if not r.get("is_owner_hotkey")
                and not r.get("is_owner_coldkey")
                and not (owner_cold and (r.get("coldkey") or "").strip() == owner_cold)]
        if not cand:
            continue

        # 按 hotkey 聚合（coalition：多个 coldkey 锁到同一个挑战 hotkey）
        agg = collections.defaultdict(lambda: {
            "conv": 0.0, "mass": 0.0, "perp_conv": 0.0, "perpetual": 0.0,
            "coldkeys": set(), "locks": 0, "coldkey": "", "ck_detail": {},
        })
        for r in cand:
            a = agg[r.get("hotkey")]
            c = _alpha(r.get("conviction"))
            m = _alpha(r.get("amount_locked"))
            a["conv"] += c
            a["mass"] += m
            a["locks"] += 1
            ck = (r.get("coldkey") or "").strip()
            if ck:
                a["coldkeys"].add(ck)
                # 每个 coldkey 的锁仓明细（金额 + conviction + 是否永续），供报告逐行展示
                d = a["ck_detail"].setdefault(ck, {"mass": 0.0, "conv": 0.0, "perp": 0.0})
                d["mass"] += m
                d["conv"] += c
                if r.get("perpetual"):
                    d["perp"] += c
            if r.get("perpetual"):
                a["perp_conv"] += c
                a["perpetual"] += m
        if not agg:
            continue
        hot, top = max(agg.items(), key=lambda kv: kv[1]["conv"])
        # v1.30.37：只列锁仓总量已达门槛者。锁总量 < 门槛时，conviction 再成熟
        # 也只能趋近锁总量，永远过不了 18% 线，属于小额观察，不再占报告篇幅。
        if top["mass"] < threshold and not targeted:
            if log:
                log("SN%d 锁仓总量 %.0f α 未达门槛 %.0f α，跳过" %
                    (nid, top["mass"], threshold))
            continue
        if top["conv"] < max(_MIN_CONV_ALPHA, threshold * _MIN_GATE_RATIO) and not targeted:
            continue

        # 发起挑战地址：hotkey（conviction 落点）+ 出钱最多的 coldkey
        coldkeys_sorted = sorted(top["coldkeys"])
        main_cold = ""
        if coldkeys_sorted:
            # 用当前快照里该 hotkey 下 conviction 最大的 coldkey 作代表
            reps = [r for r in cand if r.get("hotkey") == hot]
            main_cold = max(reps, key=lambda r: _num(r.get("conviction"))).get("coldkey", "") or coldkeys_sorted[0]

        # 联合锁仓地址明细：按锁仓量降序，每个地址一行展示（v1.30.40）
        ck_detail = [
            {"coldkey": ck, "locked": d["mass"], "conv": d["conv"],
             "perpetual": bool(d["perp"] >= d["conv"] * 0.5)}
            for ck, d in top["ck_detail"].items()
        ]
        ck_detail.sort(key=lambda x: -x["locked"])

        ratio = top["conv"] / threshold if threshold else 0.0
        age_ok = _age_ok(reg, log)
        reg_days = None
        if age_ok is False and reg:
            try:
                t = datetime.datetime.fromisoformat(reg.replace("Z", "+00:00"))
                if t.tzinfo is None:
                    t = t.replace(tzinfo=datetime.timezone.utc)
                reg_days = (_ONE_YEAR_BLOCKS * _BLOCK_SECONDS -
                            (datetime.datetime.now(datetime.timezone.utc) - t).total_seconds()) / 86400.0
            except Exception:
                reg_days = None
        if targeted and top["mass"] < threshold:
            # 专项查询：锁仓总量不够门槛，明确告知需追加多少，而非隐藏
            need = threshold - top["mass"]
            eta_days, eta_note = None, ("锁仓总量 %.0f α 尚差 %.0f α 才达门槛，按当前锁仓无法易主，需追加锁仓"
                                        % (top["mass"], need))
        elif targeted and threshold <= 0:
            eta_days, eta_note = None, "门槛数据缺失（pools 无该子网 alpha 数据），无法判定"
        else:
            eta_days, eta_note = _estimate(top, threshold, age_ok, reg_days)

        out.append({
            "netuid": int(nid),
            "challenger_hotkey": hot,
            "challenger_coldkey": main_cold,
            # v1.30.47：挑战 hotkey 绑定的 coldkey = 挑战易主后的新 owner coldkey，
            # 由链上 Owner storage 反查（下面批量填充），初值空
            "challenger_owner_coldkey": "",
            "challenger_supporters": len(top["coldkeys"]),
            "challenger_ck_detail": ck_detail,
            "owner_hotkey": owner_hot,
            "owner_coldkey": owner_cold,
            "conviction": top["conv"],
            "locked_mass": top["mass"],
            "threshold": threshold,
            "eligible_alpha": eligible,
            "ratio": ratio,
            "eta_days": eta_days,
            "eta_note": eta_note,
            "age_ok": _age_ok(reg, log),
            "registration": reg[:10] if reg else "",
            "perpetual": bool(top["perp_conv"] >= top["conv"] * 0.5),
            "targeted": targeted,
        })
    if targeted and not seen_target:
        # 该子网在 conviction 快照里没有任何锁仓记录（或只有 owner 自锁被过滤）——
        # 返回占位项，让报告明确「SN74 当前无治理权挑战锁仓」，而不是空列表误导。
        pool = pool_by_nid.get(netuid) or {}
        eligible = max(0.0, _alpha(pool.get("alpha_out")) - _alpha(pool.get("subnet_protocol_alpha")))
        out.append({
            "netuid": int(netuid), "challenger_hotkey": "", "challenger_coldkey": "",
            "challenger_owner_coldkey": "", "challenger_supporters": 0,
            "challenger_ck_detail": [], "owner_hotkey": "", "owner_coldkey": "",
            "conviction": 0.0, "locked_mass": 0.0, "threshold": eligible * _GATE,
            "eligible_alpha": eligible, "ratio": 0.0, "eta_days": None,
            "eta_note": "当前无任何治理权挑战锁仓记录（快照内无该子网的非 owner 锁仓）",
            "age_ok": None, "registration": "", "perpetual": False, "targeted": True,
            "no_lock": True,
        })
    # v1.30.47：批量反查每个挑战 hotkey 绑定的 coldkey（挑战成功后的新 owner coldkey）。
    # 走链上 Owner storage（权威），失败/查不到时留空，报告回退为「未获取」，不影响主流程。
    real_hotkeys = [it["challenger_hotkey"] for it in out if it.get("challenger_hotkey")]
    if real_hotkeys:
        owner_map = resolve_owner_coldkeys(cfg, real_hotkeys, log)
        for it in out:
            if it.get("challenger_hotkey"):
                it["challenger_owner_coldkey"] = owner_map.get(it["challenger_hotkey"], "")
    out.sort(key=lambda x: -x["ratio"])
    return out


def _estimate(top, threshold, age_ok, reg_days=None):
    """启发式估算距离达标的天数，返回 (days_or_None, note)。

    所有权转移需同时满足「conviction 过线」与「注册满 1 年」——
    未满 1 年的子网，即使 conviction 已达标也要等到注册满一年后的 epoch。
    """
    c, m = top["conv"], top["mass"]
    conv_days = None
    if c < threshold:
        if m <= threshold:
            return None, "锁仓总量不足门槛，除非追加锁仓否则无法达标"
        if top["perp_conv"] < c * 0.5:
            return None, "衰减锁为主，conviction 先升后降，无法可靠估算"
        try:
            conv_days = _TAU_DAYS * math.log((m - c) / (m - threshold))
        except (ValueError, ZeroDivisionError):
            return None, "按当前锁仓无法估算"
        if conv_days > 3650:
            return None, "按当前锁仓需 10 年以上"

    # 未满 1 年：还需等待注册满一年，取两个条件的较晚者
    wait_age = (reg_days if reg_days and reg_days > 0 else 0) if age_ok is False else 0
    if wait_age or conv_days is not None:
        days = max(conv_days or 0.0, wait_age)
        note = "按指数成熟估算（未满 1 年，需等到注册满一年）" if wait_age else "按指数成熟估算"
        return days, note
    return 0.0, "已达标，下个 epoch 生效"


def format_report(items, now=None, netuid=None):
    """生成可推送的中文报告（纯模板，不调模型、不编造）。

    netuid 指定时为专项查询：标题标注子网，规则行说明「未达门槛也展示进度」。
    """
    now = now or datetime.datetime.now(_TZ8)
    headline = ("⚔️ SN%d 治理权挑战进度 · %s" % (netuid, now.strftime("%Y-%m-%d %H:%M"))
                if netuid is not None else "⚔️ 链上治理权挑战快照 · %s" % now.strftime("%Y-%m-%d %H:%M"))
    lines = [headline]
    if _stale_cache_hours is not None:
        _age = "刚刚" if _stale_cache_hours < 0.1 else "%.1f 小时前" % _stale_cache_hours
        lines.append("⚠️ 数据源限流中，本报告为 %s 链上快照，非实时；地址/进度可能已变化" % _age)
    lines += [
        "数据源：taostats conviction / owners / pools / metrics（链上快照）",
        "规则：子网满 1 年 + 单个 hotkey conviction > 18% eligible alpha → 下个 epoch 易主",
    ]
    if netuid is not None:
        lines.append("专项查询：仅 SN%d，未达门槛也展示当前进度；已排除 owner 自身 hotkey/冷钱包自锁" % netuid)
    else:
        lines.append("仅列锁仓总量已达门槛的子网；已排除 owner 自身 hotkey/冷钱包自锁")
    lines += [
        "预计时间按 MaturityRate≈43 天指数成熟估算（假设锁仓不变）；点地址看 taostats 详情",
        "术语：永续锁=锁定量冻结不衰减、conviction 持续增长至锁仓量（不可取回，可外推时间）；"
        "衰减锁=锁仓量随时间解锁、conviction 先升后降（无法外推）",
        "",
    ]
    if not items:
        lines.append("当前无锁仓总量达门槛的治理权挑战；小额锁仓即使成熟也无法过 18% 线，不再列出。")
        return "\n".join(lines)

    for i, it in enumerate(items[:_MAX_SHOW], 1):
        if it.get("no_lock"):
            lines.append("1️⃣ SN%d  暂无治理权挑战锁仓记录" % it["netuid"])
            lines.append("  %s" % it["eta_note"])
            if it.get("threshold"):
                lines.append("  当前门槛：%s α（eligible %s α × 18%%）——锁仓达到该线才会开始累积 conviction"
                             % (_fmt(it["threshold"]), _fmt(it["eligible_alpha"])))
            lines.append("")
            lines.append("⚠️ 无锁仓即无挑战；若你看到过「逼近/预计易主」的历史报告，说明该子网锁仓已被撤回或快照口径变化。")
            lines.append("详见 https://taostats.io/subnets/conviction")
            return "\n".join(lines)
        lines.append("%d️⃣ SN%d  %s（挑战进度 %.1f%%）" %
                     (i, it["netuid"],
                      "🔴 已达标" if it["ratio"] >= 1 else ("🟠 逼近" if it["ratio"] >= 0.5 else "🟡 观察"),
                      it["ratio"] * 100))
        if it.get("targeted"):
            lines.append("  锁仓总量：%s α ｜ conviction：%s α ｜ 门槛：%s α（eligible %s α × 18%%）" %
                         (_fmt(it["locked_mass"]), _fmt(it["conviction"]),
                          _fmt(it["threshold"]), _fmt(it["eligible_alpha"])))
        lines.append("  挑战方 hotkey（联合锁仓目标）：%s" % _addr_link(it["challenger_hotkey"]))
        # v1.30.47：hotkey 绑定的 coldkey = 易主后的新 owner coldkey（链上 Owner storage 反查）
        lines.append("  挑战成功后新 owner coldkey（hotkey 绑定）：%s" %
                     _addr_link(it.get("challenger_owner_coldkey") or ""))
        # v1.30.40：联合锁仓的地址逐个列出，每个一行，掩码+可点链接（细节少的老数据回退单行）
        # v1.30.47：每笔锁仓标注形式——永续（锁定量不衰减）/ 衰减（随时间解锁）
        detail = it.get("challenger_ck_detail") or []
        if len(detail) > 1:
            lines.append("  以下 %d 个地址联合锁仓到该 hotkey（按锁仓量降序）：" % len(detail))
            for j, d in enumerate(detail[:_MAX_COALITION], 1):
                lines.append("    %d. %s  锁仓 %s α / conv %s α（%s）" %
                             (j, _addr_link(d["coldkey"]), _fmt(d["locked"]),
                              _fmt(d["conv"]), _lock_kind(d)))
            if len(detail) > _MAX_COALITION:
                lines.append("    （其余 %d 个地址省略）" % (len(detail) - _MAX_COALITION))
        else:
            lines.append("  挑战方 coldkey：%s%s%s" %
                         (_addr_link(it["challenger_coldkey"]),
                          "（%d 个地址联合锁仓）" % it["challenger_supporters"]
                          if it["challenger_supporters"] > 1 else "",
                          "（%s）" % _lock_kind(
                              {"perpetual": any(ld.get("perpetual") for ld in detail)})
                          if detail else ""))
        lines.append("  被挑战 owner：%s（hotkey %s）" %
                     (_addr_link(it["owner_coldkey"]), _addr_link(it["owner_hotkey"])))
        lines.append("  conviction：%s α / 门槛 %s α（eligible %s α）" %
                     (_fmt(it["conviction"]), _fmt(it["threshold"]), _fmt(it["eligible_alpha"])))
        if it["eta_days"] is not None and it["eta_days"] > 0:
            eta = (now + datetime.timedelta(days=it["eta_days"])).strftime("%Y-%m-%d")
            lines.append("  预计易主：约 %d 天后（%s）" % (round(it["eta_days"]), eta))
        else:
            lines.append("  预计易主：%s" % it["eta_note"])
        reg = ("注册 %s，已满 1 年" % it["registration"]) if it["age_ok"] is True else \
              ("注册 %s，未满 1 年" % it["registration"]) if it["age_ok"] is False else ""
        if reg:
            lines.append("  子网年龄：%s" % reg)
        lines.append("")

    if len(items) > _MAX_SHOW:
        lines.append("（另有 %d 个子网有小额非 owner 锁仓，未达实质挑战门槛）" % (len(items) - _MAX_SHOW))
    lines.append("⚠️ 预计时间为链上锁仓曲线外推，不代表必然易主；加仓/解锁/协议参数变更都会改变结果。")
    lines.append("详见 https://taostats.io/subnets/conviction")
    return "\n".join(lines)


def _lock_kind(d):
    """锁仓形式标注（v1.30.47）：永续（锁定量不衰减）/ 衰减（随时间解锁）。"""
    return "永续" if d.get("perpetual") else "衰减"


def _fmt(v):
    v = float(v or 0)
    if v >= 1e6:
        return "%.2fM" % (v / 1e6)
    if v >= 1e3:
        return "%.1fK" % (v / 1e3)
    return "%.0f" % v


def run_challenge(cfg, push=True, log=None, now=None, netuid=None):
    """主入口。netuid 指定时只查该子网的治理权挑战进度（未达门槛也展示）。"""
    P._CFG = cfg
    log = log or (lambda s: None)
    try:
        items = collect(cfg, log, netuid=netuid)
        digest = format_report(items, now, netuid=netuid)
        title = ("⚔️ SN%d 治理权挑战进度" % netuid if netuid is not None
                 else "⚔️ 链上治理权挑战快照")
        log("治理权挑战查询完成（%s）：%d 个子网" %
            ("专项 SN%d" % netuid if netuid is not None else "全量", len(items)))
        if push:
            try:
                P.push_feishu(cfg, title, digest)
            except Exception as e:
                log("治理权挑战 飞书推送失败（不影响 TG）：%s" % e)
            try:
                P.push_telegram(cfg, title, digest)
            except Exception as e:
                log("治理权挑战 TG 推送失败：%s" % e)
        return {"ok": True, "title": title, "digest": digest,
                "items": items, "kind": "challenge"}
    except Exception as e:
        log("治理权挑战查询失败：%s" % e)
        return {"ok": False, "error": str(e),
                "title": "⚠️ 链上治理权挑战查询失败",
                "digest": ("链上治理权挑战查询失败：%s\n"
                           "数据源 taostats 可能正在限流（HTTP 429）、key 额度不足或网络异常，请稍后重试。\n"
                           "⚠️ 查询失败 ≠ 没有挑战，本次结果不可用，勿按「0 个挑战」解读。" % e),
                "items": [], "kind": "challenge"}
