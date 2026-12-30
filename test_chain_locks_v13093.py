# -*- coding: utf-8 -*-
"""链上锁仓直读 + 索引滞后交叉校验（v1.30.93）单元测试。

背景（12-31 事故）
------------------
用户地址 5GYM…4X6N 在 SN12 锁了 55.27 万 α（03:50 上链），04:07 用 taostats
conviction 查询得到「SN12 共 2 行」，据此判定「该地址零锁仓」——结论完全相反。
真相是 conviction 索引库滞后：04:07 时该行还没被收录，04:27 才进库。

这里锁死四件事：
  1) Lock 存储键布局（98B body）解析必须正确，哈希校验不过的键必须丢弃
  2) LockState 的字段偏移（locked_mass@0 / conviction@16 / last_update@24）
  3) 「索引没有、链上有」必须补进来，不能把索引当全集
  4) 「链上取不到」必须报错，不能伪装成「没有锁」
另外锁死测试进程不得写生产缓存（12-30 快照被 mock 数据覆盖事故）。

不联网：RPC 与 taostats 全部 mock。
"""
import os
import struct
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import challenge_intel as C
import chain_locks as CL
import lock_report as LR

PASS, FAIL = [], []


def ck(cond, msg):
    (PASS if cond else FAIL).append(msg)


# ---------------------------------------------------------------- 构造工具
CK_A = "5GYMAxXVNCcVhpKr3rzUmfYp2Ao1FhejFXnCJNwS5iPE4X6N"
HK_A = "5FyB5ou9wY73Nrese92jVhLTZ3QuuDuXKGQYnQnHB8tRdown"
CK_B = "5EyAENsdrtahPLcg9uNU6WoYjudNUbAdXmhU2tt1RPmvRtg1"
HK_B = "5ELzhHvgUqmnAYs74vFWjMMehXNeHkRtkreAa3g8QQS96PCp"


def _lock_key_hex(coldkey_ss58, hotkey_ss58, netuid):
    """按实测布局造一个 Lock 键：H(ck)+ck+netuid(2)+H(hk)+hk。"""
    ck_pub = CL.ss58_decode(coldkey_ss58)
    hk_pub = CL.ss58_decode(hotkey_ss58)
    body = (CL._blake2_128(ck_pub) + ck_pub
            + int(netuid).to_bytes(2, "little")
            + CL._blake2_128(hk_pub) + hk_pub)
    return "0x" + (CL.lock_storage_prefix() + body).hex()


def _lock_state_hex(locked_rao, conv_rao, last_block):
    """造 state_call 返回：Option 前缀 0x01 + 32B LockState。"""
    body = (int(locked_rao).to_bytes(8, "little")
            + b"\x00" * 8
            + int(conv_rao).to_bytes(8, "little")
            + int(last_block).to_bytes(8, "little"))
    return "0x01" + body.hex()


class _FakeRpc:
    """按方法分发；maps 分别模拟键枚举与 state_call。"""

    def __init__(self, keys=None, states=None, fail_keys=False, fail_call=False):
        self.keys = keys or []
        self.states = states or {}
        self.fail_keys = fail_keys
        self.fail_call = fail_call
        self.last_error = None
        self.calls = []

    def call(self, method, params):
        self.calls.append((method, params))
        if method == "state_getKeysPaged":
            if self.fail_keys:
                self.last_error = "mock 429"
                return None
            return self.keys if not params[2:] else []
        if method == "state_call":
            if self.fail_call:
                self.last_error = "mock timeout"
                return None
            arg = params[1]
            pub = bytes.fromhex(arg[2:-4])
            netuid = int.from_bytes(bytes.fromhex(arg[-4:]), "little")
            return self.states.get((CL.ss58_encode(pub), netuid), "0x00")
        if method == "state_getStorage":
            return None                      # DecayingLock 一律取不到 -> is_perpetual=None
        if method == "chain_getHeader":
            return {"number": "0x1"}
        return None


class T1_SS58(unittest.TestCase):
    def test_roundtrip(self):
        ck(CL.ss58_decode(CK_A).hex().startswith("c6062ca1"), "SS58 解码 coldkey 前 4 字节正确")
        ck(CL.ss58_encode(CL.ss58_decode(CK_A)) == CK_A, "SS58 编解码可逆")
        ck(CL.ss58_encode(CL.ss58_decode(HK_A)) == HK_A, "SS58 编解码可逆（hotkey）")
        ck(CL.ss58_decode("bad") == b"", "非法地址返回空")
        ck(CL.ss58_decode("") == b"", "空地址返回空")


class T2_StorageKey(unittest.TestCase):
    def test_layout(self):
        k = _lock_key_hex(CK_A, HK_A, 12)
        raw = bytes.fromhex(k[2:])
        ck(len(raw) == 130, "Lock 键总长 130 字节")
        body = raw[32:]
        ck(len(body) == CL._BODY_LEN == 98, "body 长 98 字节")
        pub = CL.ss58_decode(CK_A)
        ck(body[CL._OFF_CK:CL._OFF_CK + 32] == pub, "coldkey 在 [16:48]")
        ck(body[CL._OFF_NETUID:CL._OFF_NETUID + 2] == b"\x0c\x00", "netuid 在 [48:50]，12 = 0c00")
        ck(CL._blake2_128(pub) == body[0:16], "coldkey 哈希段正确")
        ck(CL.lock_storage_prefix().hex().startswith("658faa38"), "Lock 存储前缀正确")

    def test_parse_and_verify(self):
        keys = [_lock_key_hex(CK_A, HK_A, 12), _lock_key_hex(CK_B, HK_B, 12)]
        parsed, bad = CL.parse_lock_keys(keys)
        ck(len(parsed) == 2 and bad == 0, "两条合法键全部解析成功")
        ck(parsed[0] == (CK_A, HK_A, 12), "解析结果与输入一致")
        # 篡改 hotkey，哈希校验必须失败
        raw = bytearray(bytes.fromhex(keys[0][2:]))
        raw[32 + CL._OFF_HK] ^= 0xFF
        tampered = "0x" + raw.hex()
        parsed2, bad2 = CL.parse_lock_keys([tampered])
        ck(len(parsed2) == 0 and bad2 == 1, "hotkey 被篡改的键被丢弃")
        ck(CL.parse_lock_keys(["0x1234"])[1] == 1, "长度不符的键被丢弃")
        ck(CL.parse_lock_keys(["zz"])[1] == 1, "非法 hex 被丢弃")


class T3_LockState(unittest.TestCase):
    def test_offsets(self):
        raw = _lock_state_hex(552725821866002, 873745700000, 9837341)
        b = bytes.fromhex(raw[2:])
        ck(len(b) == 33 and b[0] == 1, "Option 前缀 + 32B LockState = 33 字节")
        ck(len(b[1:]) == 32, "LockState 本体 32 字节")
        ck(struct.unpack_from("<Q", b, 0)[0] != 552725821866002, "未去 Option 头时字段会错位（反面验证）")
        body = b[1:]
        ck(struct.unpack_from("<Q", body, 0)[0] == 552725821866002, "locked_mass 在 body @0")
        ck(struct.unpack_from("<Q", body, 16)[0] == 873745700000, "conviction 在 body @16")
        ck(struct.unpack_from("<Q", body, 24)[0] == 9837341, "last_update 在 body @24")

    def test_read_lock_decodes(self):
        rpc = _FakeRpc(states={(CK_A, 12): _lock_state_hex(552725821866002, 873745700000, 9837341)})
        st = CL.read_lock(CK_A, 12, rpc)
        ck(st is not None, "有锁时返回 dict")
        ck(round(st["locked_alpha"], 6) == 552725.821866, "locked_alpha 换算正确")
        ck(round(st["conviction_alpha"], 4) == 873.7457, "conviction_alpha 取整数部分")
        ck(st["last_update_block"] == 9837341, "区块号正确")

    def test_no_lock_vs_failure(self):
        ok = _FakeRpc(states={})
        ck(CL.read_lock(CK_A, 12, ok) is None, "链上 Option=0 -> 返回 None（确实无锁）")
        bad = _FakeRpc(fail_call=True)
        try:
            CL.read_lock(CK_A, 12, bad)
            ck(False, "取数失败必须抛错")
        except RuntimeError:
            ck(True, "取数失败抛 RuntimeError，不伪装成「没有锁」")

    def test_maturity(self):
        t = CL.maturity_from_conviction(552725.821866002, 873.7457)
        ck(t is not None and 90 < t < 105, "永续锁成熟度反解锁龄落在 90~105 分钟")
        ck(CL.maturity_from_conviction(100.0, 100.0) is None, "conviction≥锁仓时不做反推")
        ck(CL.maturity_from_conviction(0, 0) is None, "零锁仓不做反推")


class T4_SubnetScan(unittest.TestCase):
    def test_scan_ok(self):
        keys = [_lock_key_hex(CK_A, HK_A, 12), _lock_key_hex(CK_B, HK_B, 12),
                _lock_key_hex(CK_B, HK_B, 74)]
        rpc = _FakeRpc(keys=keys, states={
            (CK_A, 12): _lock_state_hex(552725821866002, 873745700000, 100),
            (CK_B, 12): _lock_state_hex(6418700000000, 6418700000000, 100),
            (CK_B, 74): _lock_state_hex(1, 1, 100),
        })
        rows, err = CL.locks_on_subnet(12, rpc)
        ck(err is None, "扫描成功无错误")
        ck(len(rows) == 2, "只返回 netuid=12 的两条，SN74 不混入")
        ck(rows[0]["locked_alpha"] > rows[1]["locked_alpha"], "按锁仓量降序")

    def test_scan_empty_vs_fail(self):
        rpc = _FakeRpc(keys=[_lock_key_hex(CK_B, HK_B, 74)], states={})
        rows, err = CL.locks_on_subnet(12, rpc)
        ck(rows == [] and err is None, "该子网确实无锁 -> 空列表 + 无错误")
        bad = _FakeRpc(fail_keys=True)
        rows2, err2 = CL.locks_on_subnet(12, bad)
        ck(rows2 == [] and err2, "键枚举失败 -> 必须返回错误，不能当「无锁」")

    def test_state_call_missing_row(self):
        """链上有键但 state_call 无数据时，跳过该行（不编造 0 锁仓）。"""
        keys = [_lock_key_hex(CK_A, HK_A, 12)]
        rpc = _FakeRpc(keys=keys, states={})
        rows, err = CL.locks_on_subnet(12, rpc)
        ck(rows == [] and err is None, "无 LockState 的行被跳过，不产生 0 值假行")


class T5_CrossCheck(unittest.TestCase):
    """索引滞后时，collect 必须用链上数据补齐。"""

    def _run(self, idx_rows, chain_rows, chain_err=None):
        orig_rows, orig_scan = C._rows, CL.locks_on_subnet
        orig_available = CL.available
        C._rows = lambda cfg, path, params=None, log=None, required=False: {
            "/v1/subnets/conviction": idx_rows,
            "/v1/subnets/pools": [{"netuid": 12, "alpha_out": "2000000000000000",
                                   "subnet_protocol_alpha": "100000000000000",
                                   "price": "0.003", "block_number": 100,
                                   "timestamp": "2026-12-31T04:27:00Z"}],
            "/v1/subnets/metrics": [{"netuid": 12, "owner": CK_B, "owner_hotkey": HK_B,
                                     "registration_timestamp": "2025-01-01T00:00:00Z"}],
        }.get(path, [])
        CL.locks_on_subnet = lambda sn, *a, **k: (chain_rows, chain_err)
        CL.available = lambda: True
        try:
            # 测试进程自动模式下 with_chain 会关掉，这里显式打开
            return LR.collect({}, 12, with_ratio=False, with_rank=False, with_chain=True)
        finally:
            C._rows, CL.locks_on_subnet, CL.available = orig_rows, orig_scan, orig_available

    def test_chain_fills_index_gap(self):
        idx = [{"netuid": 12, "coldkey": CK_B, "hotkey": HK_B,
                "amount_locked": "6418700000000", "conviction": "6418700000000",
                "is_owner_hotkey": True}]
        chain = [{"coldkey": CK_B, "hotkey": HK_B, "netuid": 12,
                  "locked_alpha": 6418.70, "conviction_alpha": 6418.70,
                  "last_update_block": 100, "is_perpetual": False},
                 {"coldkey": CK_A, "hotkey": HK_A, "netuid": 12,
                  "locked_alpha": 552725.821866, "conviction_alpha": 873.7457,
                  "last_update_block": 100, "is_perpetual": True}]
        d = self._run(idx, chain)
        ck(d["chain"]["ok"] is True, "链上校验成功")
        ck(d["chain"]["added"] == 1, "索引漏掉的 1 行被链上补入")
        ck(len(d["rows"]) == 2, "总计 2 行")
        added = [r for r in d["rows"] if r["coldkey"] == CK_A]
        ck(added and added[0]["src"] == "chain", "补入行标记来源为 chain")
        ck(added and abs(added[0]["mass"] - 552725.821866) < 1e-6, "补入行锁仓量正确")
        ck(added and added[0]["owner_side"] is False, "补入行 owner 判定正确（第三方）")

    def test_chain_refreshes_stale(self):
        idx = [{"netuid": 12, "coldkey": CK_A, "hotkey": HK_A,
                "amount_locked": "1000000000000", "conviction": "1000000000",
                "is_owner_hotkey": False}]
        chain = [{"coldkey": CK_A, "hotkey": HK_A, "netuid": 12,
                  "locked_alpha": 552725.821866, "conviction_alpha": 873.7457,
                  "last_update_block": 100, "is_perpetual": True}]
        d = self._run(idx, chain)
        ck(d["chain"]["refreshed"] == 1, "索引滞后行被链上刷新")
        row = d["rows"][0]
        ck(abs(row["mass"] - 552725.821866) < 1e-6, "锁仓量以链上为准")
        ck(abs(row["conv"] - 873.7457) < 1e-4, "conviction 取较大值")

    def test_chain_fail_degrades(self):
        idx = [{"netuid": 12, "coldkey": CK_B, "hotkey": HK_B,
                "amount_locked": "6418700000000", "conviction": "6418700000000",
                "is_owner_hotkey": True}]
        d = self._run(idx, [], chain_err="mock 429")
        ck(d["chain"]["ok"] is False, "链上失败标记为未校验")
        ck(len(d["rows"]) == 1, "索引结果仍保留，不阻断报告")
        note = LR._fmt_chain_note(d["chain"])
        ck("交叉校验失败" in note, "说明文案如实写出校验失败")

    def test_no_lock_statement_needs_chain(self):
        """两源都空才敢说「确实没有锁仓」。"""
        d = self._run([], [])
        txt = LR.format_lock_detail(d) if hasattr(LR, "format_lock_detail") else ""
        ck(d["chain"]["ok"] and d["chain"]["chain_total"] == 0, "链上确认零锁仓")
        note = LR._fmt_chain_note(d["chain"])
        ck("两源一致" in note, "两源一致时文案写明")


class T6_CacheGuard(unittest.TestCase):
    """测试进程不得写生产挑战快照（12-30 事故）。"""

    def test_under_test_detected(self):
        ck(C._running_under_test() is True, "unittest 进程内能识别为测试环境")

    def test_save_cache_skipped(self):
        orig = C._CACHE_PATH
        import tempfile
        tmpdir = tempfile.mkdtemp(prefix="cacheguard_")
        C._CACHE_PATH = os.path.join(tmpdir, "_challenge_cache.json")
        try:
            C._save_cache([{"netuid": 74}], [], [], [])
            ck(not os.path.exists(C._CACHE_PATH), "测试进程调用 _save_cache 不落盘")
        finally:
            C._CACHE_PATH = orig

    def test_prod_snapshot_intact(self):
        """生产快照不应只有 1 行——若被 mock 覆盖，这里会提醒。"""
        p = C._CACHE_PATH
        if not os.path.exists(p):
            ck(True, "生产快照不存在（跳过完整性检查）")
            return
        import json
        with open(p, encoding="utf-8") as f:
            obj = json.load(f)
        n = len(obj.get("locks") or [])
        ck(n != 1, "生产快照不是单行 mock 数据（当前 %d 行）" % n)


class T7_ServerFilter(unittest.TestCase):
    """点对点查询必须带 netuid 服务端过滤，不再拉全表。"""

    def test_netuid_param_sent(self):
        seen = []

        def fake_rows(cfg, path, params=None, log=None, required=False):
            seen.append((path, dict(params or {})))
            if path == "/v1/subnets/conviction":
                return [{"netuid": 12, "coldkey": CK_A, "hotkey": HK_A,
                         "amount_locked": "1", "conviction": "1"}]
            if path == "/v1/subnets/pools":
                return [{"netuid": 12, "alpha_out": "1000", "subnet_protocol_alpha": "0",
                         "price": "0.001", "block_number": 1,
                         "timestamp": "2026-12-31T04:00:00Z"}]
            return []

        orig_rows, orig_scan, orig_av = C._rows, CL.locks_on_subnet, CL.available
        C._rows, CL.locks_on_subnet, CL.available = fake_rows, lambda *a, **k: ([], None), lambda: True
        try:
            LR.collect({}, 12, with_ratio=False, with_rank=False, with_chain=True)
        finally:
            C._rows, CL.locks_on_subnet, CL.available = orig_rows, orig_scan, orig_av
        conv = [p for path, p in seen if path == "/v1/subnets/conviction"]
        ck(conv and conv[0].get("netuid") == 12, "conviction 请求带 netuid=12 服务端过滤")
        ck(len(conv) == 1, "过滤命中时不再回退全表（只发 1 次请求）")


def main():
    for cls in (T1_SS58, T2_StorageKey, T3_LockState, T4_SubnetScan,
                T5_CrossCheck, T6_CacheGuard, T7_ServerFilter):
        suite = unittest.TestLoader().loadTestsFromTestCase(cls)
        unittest.TextTestRunner(verbosity=0, stream=open(os.devnull, "w")).run(suite)
    print("通过 %d 项，失败 %d 项" % (len(PASS), len(FAIL)))
    for m in PASS:
        print("  PASS", m)
    for m in FAIL:
        print("  FAIL", m)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
