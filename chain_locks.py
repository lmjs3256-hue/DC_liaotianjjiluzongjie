# -*- coding: utf-8 -*-
"""链上锁仓直读（SubtensorModule.Lock + StakeInfoRuntimeApi）。

为什么需要这个模块
------------------
taostats 的 /v1/subnets/conviction 是**索引库**，与链上存在 20~40 分钟滞后。
2026-12-31 03:50 有一笔 SN12 锁仓上链，04:07 查 conviction 只回 2 行（真实 3 行），
到 04:27 才被索引到、04:49 外部工具才读到。若把「索引里没有」当成「链上没有」，
结论会完全相反。本模块直接读链上，消除这层滞后。

取数路径（两条，互为补充）
------------------------
1) **runtime API**（主路径，用于拿数量）
   state_call("StakeInfoRuntimeApi_get_coldkey_lock", coldkey_pub ++ netuid_u16le)
   返回 Option<LockState>，SCALE 布局（实测 32B，字段严格对齐）：
       0x01 | locked_mass:u64 | (8B 保留/u64f64 高位) | conviction:U64F64 | last_update:u64
   conviction 取整数部分（alpha rao）。

2) **storage 枚举**（辅助路径，用于发现「哪些 coldkey 在该子网有锁」）
   SubtensorModule::Lock，key = twox128("SubtensorModule") + twox128("Lock")
                                 + blake2_128(coldkey) + coldkey(32)
                                 + netuid(u16 LE)
   data = hotkey(32)，即该锁指向的验证者热钱包。
   实测 529/529 条键的 coldkey 哈希全部校验通过。

为什么不走 bittensor SDK
------------------------
SDK 只走 wss，实测短时间多次建连会被节点以 HTTP 429 拒绝
（policy=ws_upgrade_60s）。本项目是常驻进程 + 高频查询，用 wss 更脆弱，
故用 HTTP JSON-RPC + 纯 Python SCALE 解析。依赖仅 xxhash（算存储前缀）。

重要：state_getStorage 在本场景不可靠
-----------------------------------
实测同一区块下，state_getStorage 对该 Lock 键返回 null，而 state_call 正常。
原因是不同公共节点的 pruning 策略不一致（archive vs pruned）。
因此**数量一律走 state_call**，storage 只用来枚举键，不用来读值。
"""
from __future__ import annotations

import hashlib
import json
import math
import time
import urllib.request

try:
    import xxhash
except ImportError:                                  # pragma: no cover
    xxhash = None

__all__ = [
    "available", "ss58_decode", "ss58_encode",
    "read_lock", "locks_on_subnet", "locks_for_coldkey",
    "chain_head", "lock_storage_prefix", "lock_key", "lock_all_keys",
    "parse_lock_keys", "maturity_from_conviction",
]

_RPC_ENDPOINTS = (
    "https://bittensor-finney.api.onfinality.io/public",
    "https://lite.chain.opentensor.ai",
    "https://entrypoint-finney.opentensor.ai:443",
)
_RPC_TIMEOUT = 30
_RPC_ROUNDS = 2

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

# Lock 键布局（body 相对偏移，实测 98B，529/529 条哈希校验通过）
#   [0:16]   blake2_128(coldkey)
#   [16:48]  coldkey
#   [48:50]  netuid (u16 LE，无哈希)
#   [50:66]  blake2_128(hotkey)
#   [66:98]  hotkey
_BODY_LEN = 98
_OFF_CK_HASH = 0
_OFF_CK = 16
_OFF_NETUID = 48
_OFF_HK_HASH = 50
_OFF_HK = 66

# LockState（state_call 返回，Option 去头后 32B）
_ST_MASS = 0
_ST_CONV = 16
_ST_LAST = 24
_ST_LEN = 32

# 成熟度时间常数：43.28 天（与 lock_report 的反解口径一致）
_TAU_MIN = 43.28 * 24 * 60


def available() -> bool:
    return xxhash is not None


# --------------------------------------------------------------------------
# SS58
# --------------------------------------------------------------------------
def ss58_decode(addr: str) -> bytes:
    addr = (addr or "").strip()
    if not addr or len(addr) < 47:
        return b""
    n = 0
    for ch in addr:
        i = _B58.find(ch)
        if i < 0:
            return b""
        n = n * 58 + i
    return n.to_bytes(35, "big")[1:33]


def ss58_encode(pub: bytes, prefix: int = 42) -> str:
    if len(pub) != 32:
        return ""
    payload = bytes([prefix]) + pub
    ck = hashlib.blake2b(b"SS58PRE" + payload, digest_size=64).digest()[:2]
    full = payload + ck
    n = int.from_bytes(full, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    for x in full:
        if x == 0:
            out = "1" + out
        else:
            break
    return out


# --------------------------------------------------------------------------
# 存储键
# --------------------------------------------------------------------------
def _twox64(data: bytes, seed: int = 0) -> bytes:
    return xxhash.xxh64(data, seed=seed).digest()[::-1]


def _twox128(data: bytes) -> bytes:
    return _twox64(data, 0) + _twox64(data, 1)


def _blake2_128(data: bytes) -> bytes:
    return hashlib.blake2b(data, digest_size=16).digest()


def lock_storage_prefix() -> bytes:
    return _twox128(b"SubtensorModule") + _twox128(b"Lock")


def lock_key(coldkey_pub: bytes, netuid: int) -> str:
    body = _blake2_128(coldkey_pub) + coldkey_pub + int(netuid).to_bytes(2, "little")
    return "0x" + (lock_storage_prefix() + body).hex()


# --------------------------------------------------------------------------
# RPC
# --------------------------------------------------------------------------
class _Rpc:
    def __init__(self, endpoints=None, timeout=_RPC_TIMEOUT):
        self.endpoints = list(endpoints or _RPC_ENDPOINTS)
        self.timeout = timeout
        self._idx = 0
        self._id = 0
        self.last_error = None

    def call(self, method, params):
        self.last_error = None
        n = len(self.endpoints)
        for _round in range(_RPC_ROUNDS):
            for _ in range(n):
                url = self.endpoints[self._idx % n]
                self._idx += 1
                self._id += 1
                try:
                    req = urllib.request.Request(
                        url, data=json.dumps({"jsonrpc": "2.0", "id": self._id,
                                              "method": method, "params": params}).encode(),
                        headers={"Content-Type": "application/json",
                                 "User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                        obj = json.loads(resp.read().decode("utf-8"))
                    if obj.get("error"):
                        self.last_error = "%s: %s" % (url, obj["error"])
                        continue
                    return obj.get("result")
                except Exception as e:
                    self.last_error = "%s: %s" % (url, e)
                    continue
            time.sleep(0.4)
        return None


def _rpc():
    return _Rpc()


# --------------------------------------------------------------------------
# 读链
# --------------------------------------------------------------------------
def chain_head(rpc=None) -> int:
    r = (rpc or _rpc()).call("chain_getHeader", [])
    try:
        return int(r["number"], 16)
    except (TypeError, KeyError, ValueError):
        return 0


def read_lock(coldkey: str, netuid: int, rpc=None):
    """读单笔锁仓。返回 dict；无锁返回 None；取数失败抛 RuntimeError。

    区分「没有锁」与「取不到」很重要——旧版把两者混为一谈，
    恰好赶上节点/索引异常就会输出「零锁仓」的错误结论。
    """
    pub = ss58_decode(coldkey)
    if not pub:
        raise RuntimeError("SS58 地址无效：%r" % (coldkey,))
    rpc = rpc or _rpc()
    arg = "0x" + (pub + int(netuid).to_bytes(2, "little")).hex()
    raw = rpc.call("state_call", ["StakeInfoRuntimeApi_get_coldkey_lock", arg])
    if raw is None:
        raise RuntimeError("链上 get_coldkey_lock 取数失败（%s）" % (rpc.last_error or "无返回"))
    try:
        b = bytes.fromhex(raw[2:] if raw.startswith("0x") else raw)
    except ValueError:
        raise RuntimeError("链上返回无法解码：%r" % (raw,))
    if not b or b[0] == 0:
        return None                                   # 链上明确：无锁
    body = b[1:1 + _ST_LEN]
    if len(body) < _ST_LEN:
        raise RuntimeError("LockState 长度异常：%d 字节" % len(body))
    mass = int.from_bytes(body[_ST_MASS:_ST_MASS + 8], "little")
    conv = int.from_bytes(body[_ST_CONV:_ST_CONV + 8], "little")
    last = int.from_bytes(body[_ST_LAST:_ST_LAST + 8], "little")
    return {
        "coldkey": coldkey,
        "netuid": int(netuid),
        "locked_mass_rao": mass,
        "locked_alpha": mass / 1e9,
        "conviction_rao": conv,
        "conviction_alpha": conv / 1e9,
        "last_update_block": last,
        "is_perpetual": None,          # 由 read_decaying 补
        "source": "chain",
    }


def read_decaying(coldkey: str, netuid: int, rpc=None):
    """DecayingLock(coldkey, netuid)：False=永久锁。取不到返回 None（不臆测）。"""
    pub = ss58_decode(coldkey)
    if not pub:
        return None
    rpc = rpc or _rpc()
    key = "0x" + (_twox128(b"SubtensorModule") + _twox128(b"DecayingLock")
                  + _blake2_128(pub) + pub + int(netuid).to_bytes(2, "little")).hex()
    raw = rpc.call("state_getStorage", [key])
    if not raw or raw in ("0x", "null"):
        return None
    try:
        b = bytes.fromhex(raw[2:] if raw.startswith("0x") else raw)
    except ValueError:
        return None
    return bool(b[0]) if b else None


def lock_all_keys(rpc=None, max_keys=20000):
    """枚举全部 Lock 键。返回 (keys, err)——err 非空表示取数失败。"""
    rpc = rpc or _rpc()
    prefix = "0x" + lock_storage_prefix().hex()
    keys, start = [], None
    while len(keys) < max_keys:
        page = rpc.call("state_getKeysPaged", [prefix, 1000] + ([start] if start else []))
        if page is None:
            return keys, "Lock 键枚举失败（%s）" % (rpc.last_error or "无返回")
        if not page:
            break
        keys.extend(page)
        if len(page) < 1000:
            break
        start = page[-1]
    return keys, None


def parse_lock_keys(keys):
    """Lock 键 → [(coldkey_ss58, hotkey_ss58, netuid)]，哈希校验不过的丢弃。"""
    out, bad = [], 0
    for k in keys or []:
        try:
            raw = bytes.fromhex(k[2:] if k.startswith("0x") else k)
        except ValueError:
            bad += 1
            continue
        body = raw[32:]
        if len(body) != _BODY_LEN:
            bad += 1
            continue
        ck = body[_OFF_CK:_OFF_CK + 32]
        hk = body[_OFF_HK:_OFF_HK + 32]
        if _blake2_128(ck) != body[_OFF_CK_HASH:_OFF_CK_HASH + 16]:
            bad += 1
            continue
        if _blake2_128(hk) != body[_OFF_HK_HASH:_OFF_HK_HASH + 16]:
            bad += 1
            continue
        out.append((ss58_encode(ck), ss58_encode(hk),
                    int.from_bytes(body[_OFF_NETUID:_OFF_NETUID + 2], "little")))
    return out, bad


def maturity_from_conviction(locked_alpha: float, conviction_alpha: float):
    """按永续锁成熟公式反解锁龄（分钟）。conviction≥locked 或数据异常返回 None。"""
    if not locked_alpha or locked_alpha <= 0:
        return None
    ratio = conviction_alpha / locked_alpha
    if ratio <= 0 or ratio >= 1:
        return None
    try:
        return -_TAU_MIN * math.log(1 - ratio)
    except (ValueError, OverflowError):
        return None


def locks_on_subnet(netuid: int, rpc=None, max_workers=8):
    """列出该子网链上全部锁仓（数量走 state_call）。返回 (rows, err)。"""
    rpc = rpc or _rpc()
    keys, err = lock_all_keys(rpc)
    if err:
        return [], err
    parsed, _bad = parse_lock_keys(keys)
    hit = [r for r in parsed if r[2] == int(netuid)]
    if not hit:
        return [], None

    rows = []
    for coldkey, hotkey, nid in hit:
        try:
            st = read_lock(coldkey, nid, rpc)
        except RuntimeError as e:
            return [], "读取 %s 的 SN%s 锁仓失败：%s" % (coldkey[:8], nid, e)
        if not st:
            continue
        dec = read_decaying(coldkey, nid, rpc)
        st["hotkey"] = hotkey
        st["is_perpetual"] = (dec is False)
        st["maturity_min"] = maturity_from_conviction(st["locked_alpha"], st["conviction_alpha"])
        rows.append(st)
    rows.sort(key=lambda x: -x["locked_alpha"])
    return rows, None


def locks_for_coldkey(coldkey: str, rpc=None):
    """列出某 coldkey 全链锁仓。返回 (rows, err)。"""
    rpc = rpc or _rpc()
    keys, err = lock_all_keys(rpc)
    if err:
        return [], err
    parsed, _bad = parse_lock_keys(keys)
    want = (coldkey or "").strip()
    rows = []
    for ck, hk, nid in parsed:
        if ck != want:
            continue
        try:
            st = read_lock(ck, nid, rpc)
        except RuntimeError as e:
            return [], str(e)
        if not st:
            continue
        st["hotkey"] = hk
        st["is_perpetual"] = (read_decaying(ck, nid, rpc) is False)
        st["maturity_min"] = maturity_from_conviction(st["locked_alpha"], st["conviction_alpha"])
        rows.append(st)
    rows.sort(key=lambda x: x["netuid"])
    return rows, None
