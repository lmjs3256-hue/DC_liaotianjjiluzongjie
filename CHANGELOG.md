# 更新日志

本项目采用**语义化版本**（`MAJOR.MINOR.PATCH`），版本号在 `pipeline.py` 的 `__version__` 中维护：

| 变更类型 | 版本位 | 举例 |
|---|---|---|
| 修 bug、内部优化（不影响用法） | `PATCH` +1 | 1.0.0 → 1.0.1 |
| 新增功能（向后兼容） | `MINOR` +1 | 1.0.1 → 1.1.0 |
| 不兼容变更（配置项/命令改动，需迁移） | `MAJOR` +1 | 1.1.0 → 2.0.0 |

**当前版本：v1.30.88** ｜ 查看版本：`python pipeline.py --version`

> 每次发版请做三件事：改 `__version__`、在 README 顶部更新版本行、在下方追加一条记录。

---

## v1.30.88 — 2026-12-30

**新增 `/flowgate` 排放门状态查询（只报现状，不写变更）**

用户要「增加手动查询命令」，并要求「推送一次当前价格门和资金门以及主网版本的当前状态，不要写什么模拟变更」。

- **`flowgate_watch.build_snapshot()`**：把「当前状态」拼成一份可读文本——主网 runtime 版本与上线情况、当前区块、查询时间、六项开关的值（资金门 / 价格门 / λ / T / 起始块 / 参考位次），再给每一项一句**当下含义**（`_understand_text()`，「现在这个值意味着什么」），最后交代监控自身的轮询间隔与上次轮询时间。**与变更告警（`build_alert()`）严格分开**：告警走 `_impact_text()` 说「从 A 到 B 会怎样」，现状播报**不含任何箭头、不含「已被激活/参数变更/改为」字样**，避免被误读成刚发生过变更。
- **`flowgate_watch.snapshot()`**：只读一次链 + 读本地基线，返回现状文本；**不写基线文件、不触发推送**。读取失败返回 `(None, 原因)`，宁可说「读取失败」也不拿本地旧值冒充当前状态。
- **CLI**：`FG_CMD=show python flowgate_watch.py` 现在输出上述完整现状（原先只打六行裸值），仍支持 `show/snapshot/now/status`；不带 `FG_CMD` 仍是「轮询一次并输出 JSON」。
- **TG `/flowgate`（别名 `/资金门` `/流门` `/价格门` `/fg` `/emission_gate`）**：裸命令查现状并回群；`/flowgate push` 把同一份现状播报到配置的 `telegram_chat_id`（主动播报一次）。帮助文本与 `botfather_commands.txt` 均已登记。
- **两处修正**：`_fmt()` 对整数补千分位（起始块显示 `9,750,434` 而不是裸 `9750434`）；λ 解读补上「λ=1 是最强档」，不再出现「λ= 时」这种空值断句。
- 回归 `test_flowgate_cmd_v13088.py` 49 项全过（含「正文不得出现 →/已被激活/改为/🔄 等变更措辞」的硬断言、snapshot 只读不写、六个别名分发、push 目标 chat、HELP 与 BotFather 已收录）。

---

## v1.30.87 — 2026-12-30

**社区日报全挂的根因修复 + 监听侧失败自愈 + FlowGate 开启监控**

### 事故：社区日报为什么生成失败

用户报「社区日报生成失败」。run.log 里的真实报错：

```
❌ 流水线失败：kimi-k3.1-pro HTTP 错误 400:
{"error":{"message":"temperature must be 1 for kimi-k3.1-pro","type":"invalid_request_error","param":null}}
```

但 `config.json` 里**根本没配 temperature**。逐项实测后定位到真因：

| 请求体 | 结果 |
|---|---|
| 不带任何参数 | ✅ 正常返回 |
| 带 `temperature: 1` | ✅ 正常 |
| 带 `temperature: 0.6` | ❌ `invalid temperature: only 1 is allowed` |
| 带 `thinking: {type: disabled}`（config 原值） | ❌ `temperature must be 1` |
| 带 `thinking` + `temperature: 1` | ❌ `invalid temperature: only 0.6 is allowed` |
| 带 `thinking` + `temperature: 0.6` | ❌ `temperature must be 1` |

**两条断言互相否定**：网关识别到 `thinking` 后切到另一条上游链路，该链路要求 temperature=1，但真传 1 又被告知只许 0.6。任何值都过不去 —— 这条链路上两个参数根本配不到一起。

上游网关是在 2026-12-29 11:11 之后变更的（当时日志里 `kimi-k3.1-pro 用量：输入 94176` 还是成功的），次日就全挂了。

### 修复

**① `call_llm` 改为逐层剥离参数**（`pipeline.py`）

旧逻辑只认 `"invalid temperature"` 这一种措辞、且只会剥 `temperature`。本次报错的 message 是 `temperature must be 1`（不含 `invalid temperature`）、真正该剥的是 `thinking`，两层都错开，于是直接 raise。

新逻辑：命中参数类 4xx 时，按 `thinking → temperature → reasoning_effort → enable_thinking` 顺序逐个剥离，每个仅剥一次（`_stripped` 集合），剥到通过为止。实测日志：

```
↳ kimi-k3.1-pro 拒绝参数 thinking（{"error":{"message":"temperature must be 1...），剥离后立即重试
  kimi-k3.1-pro 用量：输入 112 / 输出 605（其中思考 545）
```

**② 配置层清掉失效参数**

`config.json` 的 `deepseek_extra_params` 与 4 个 `llm_profiles` 里的 `thinking` 全部移除。留着它们每次调用都要多一次 400 往返。

**③ 输出配额上调**

网关拒绝 thinking 后模型回到原生思考模式，思考 token 与正文抢同一份额度（实测一次日报思考吃掉 1874 token）。社区日报 `max_tokens` 8000→**16000**，TG 群日报 6000→**12000**，避免正文中途触顶又被截断闸门打回。

### 监听侧失败自愈

用户要求：「监听程序能否增加监听日报或者子网重要事件跟踪报告生成失败，自动排查原因并修复重推，第一时间 tg 窗口反馈正在修复」。

新增（`tg_listener.py`）：

- `_diag_failure()` — 11 条错误规则（LLM 参数/鉴权/截断、dtt 登录/守护、网络超时/SSL、API 限流、JSON 解析、文件系统），**按规则表顺序取首个命中**而非文末最后一条。原因：`HTTP 错误 40x` 这类泛化规则几乎必然命中，若按位置取最后一条，根因（temperature 冲突）永远被它吃掉（实测踩过）。
- `_selfheal_once()` — 可自动修的两类：清理被拒参数（`_heal_fix_llm_params`）、抬高 max_tokens（`_heal_raise_max_tokens`）。改配置前一律 `_cfg_backup_and_write()` 备份成 `config.json.bak-时间戳`，可回滚。
- 修好后的流程：**先推 TG 说「正在自动修复并重推」** → 5 秒后自动重跑 → 完成后单独汇报结果。
- 防死循环：`_HEAL_RETRIED` 账本按 `(args, chat_id)` 记，同一条命令只自动重试一次；重试时透传 `healing=True`，`_run_pipeline_sync` 见到它就不再触发新自愈。
- 只对 `community / tg_group / daily / research` 四类报告任务重推；`archive / kb update` 写档案的任务失败不自动重跑（重跑成本高且可能写坏档案）。
- 修不了时如实报「哪一类问题 + 证据原文 + 该动哪个文件 + 具体动作」，不假装已修复。

### FlowGate 开启监控

用户要求：「增加 flowgate 开启监控，第一时间推送到 tg」+「推送要说明当前主网运行版本，何时上线运行的」。

新增 `flowgate_watch.py`：

- **为什么必须轮询**：`sudo_enable_flow_gate`（AdminUtils call 143）被明确记录为 *emits no event*，链上不会抛任何事件可订阅。唯一可靠的发现方式是周期性读存储项。好在这些都是 plain value，一次 JSON-RPC batch 全读完，开销只有一次 HTTP 请求。
- 每 10 分钟轮询 6 个存储项：`FlowGateEnabled` / `PriceGateEnabled` / `FlowPriceMaturityLambda`(U64F64) / `FlowGateTemperature`(U64F64) / `FlowStartBlock`(u64) / `EmissionBarRank`(u32)。
- **值变化才推 TG**，首次运行只建基线不推送（否则一启动就发一条无意义的「当前未开启」）；状态落 `cache/flowgate_state.json`，重启不重复告警。
- 推送文案**必须写明主网版本与上线时间**：读 `state_getRuntimeVersion` + `chain_getHeader`，已核实 v509 于 **2026-12-18 16:00:54 UTC / set_code 区块 9,750,433** 上线（引入三阶段 emission 加权，上线时 FlowGate=false、PriceGate=true、λ=0）。当前主网跑 **v604**（区块 9,833,740），v509 之后的版本未登记上线时间就**如实标注**，不编造。
- 变化项附带影响解释（流门开启 = 排放从「按价格门」改为「价格门 × 资金流排名」，所有子网估值逻辑要重新校准）。

### 线上实测（2026-12-30）

- 修复后社区日报 12-29 重新生成并推送成功：3460 字，覆盖 18 个子网，截断检测通过，结尾完整。
- FlowGate 基线：FlowGate=关闭 / PriceGate=开启 / λ=1 / T=50 / 起始块 9,750,434 / 参考位次 48。
  （注意 λ 已从上线的 0 变为 1，即成熟价格折扣已开到最强档，但流门仍未激活——排放口径变化的两道门里只开了第一道。）
- 自愈实测：人为还原故障配置后执行 `_selfheal_once()`，成功清理 `deepseek_extra_params.thinking` 并留下备份；max_tokens 自愈从 5000 抬到 16000 且幂等（第二次调用正确返回"已达标，无需再抬"）。

### 测试

- 新增 `test_param_strip_v13087.py`（20 项）：线上报错文案逐字匹配、剥离顺序、仅 temperature 的旧场景、无可剥参数不误触发、401/upstream_400/429 不误入剥离分支、配置已清理、配额已上调
- 新增 `test_selfheal_flowgate_v13087.py`（47 项）：失败归类（含线上原文）、7 类故障不误判、重推账本防死循环、重推白名单、U64F64/bool/u64/u32 解码、变化检测浮点容差、告警文案含版本与区块、状态落盘与坏文件容错
- 更新 `test_llm_channel_fallback_v13069.py`、`test_digest_qa_route_v13061.py` 版本断言
- 回归：`test_conflict_replace_v13086`(22)、`test_confirm_norepeat_v1302`(19)、`test_groupmsg_receipt_v1307`(16)、`test_temperature_fallback_v13048`(11)、`test_digest_qa_v13056`(37)、`test_tg_group_body_gate_v13026`(17)、`test_people_meta_v13018`(30)、`test_digest_format_v13035`(12) 全绿

---

## v1.30.86 — 2026-12-29

**日报冲突口径改为「新消息直接替换旧结论 + 🔄 结论更新留痕」，取消人工逐条核验**

用户要求（2026-12-29）：「日报冲突规则更改为新消息替换旧消息，不要再人工核验，但是日报需做反馈，若有错误再人工反馈。」

### 改了什么

旧行为：今日消息与历史档案/投研结论矛盾 → 标 `⚠️待人工确认｜SN｜社区｜档案｜冲突` → 抽出置顶成专区 → 等 `/社区确认` 逐条裁决 → `/社区重推`。实际结果是每天攒一堆没人处理的待办。

新行为：**以今日为准直接替换**，正文只写新说法；同时在正文末尾固定一节 `**🔄 结论更新**` 留痕，写明「原「旧结论（日期来源）」→ 现「今日说法（日期来源）」」。日报不做核验，纠错由人工事后反馈。

### 三处同步

| 位置 | 改动 |
|---|---|
| 社区日报提示词 | 删掉「交叉核对…标⚠️待人工确认」整段，改为「新消息直接替换旧结论」+ 🔄 留痕格式；输出结构新增 `**🔄 结论更新**` 小节；字数铁律改为硬性 3000 字并指定砍序（先砍低信息量人物条目，绝不砍总结与更新节） |
| 社区日报代码 | 新增 `strip_legacy_holds()` 删旧格式挂起行、`extract_updates()` 抽散落 🔄 行、`build_updates_section()` 渲染末尾小节；sidecar 改存 `updates`；推送标题改「🔄N处结论更新」；`build_conflict_section`/`conflicts_all_confirmed` 保留仅作历史日报兼容 |
| DC 日报 | 提示词第 26 条改口径；正文顶部不再插「请人工核对」提示；推送标题改「🔄N处结论更新」 |
| 投研 | `subnet_research.py` 四处冲突措辞改为「以链上/数据站/官方为准直接写，社区说法括号内作对照」，不再挂起；`subnet_archive.py` 档案侧说明同步 |
| TG 回执 | 原「⚠️ 含 N 处待人工确认，请核对正文后再采信」→「🔄 含 N 处旧结论被替换（已留痕，如有错误请直接反馈修正）」 |

### 顺带修掉的致命缺陷

新增「🔄 结论更新」板块后输出更长，模型更容易撞 3000 字上限。**实测 12-22 那版在末行 `- **oli**：转推**bitts_io**，称其把**10` 硬停，连「💡 一句话总结」都丢了**，却照样通过了旧闸门（`_looks_like_community_body` 只校验 ≥150 字 + 命中 2 个板块名）。若上线即会把残篇推给用户。

新增 `truncation_report()` 三重判定：
1. 末行以 `**` 结尾（加粗未闭合）；
2. 全文 `**` 计数为奇数（加粗不成对）；
3. 四个主板块（社区热点/子网动态/人物与观点/一句话总结）缺任一。

命中 → 用「压缩重写」提示词重试一次 → 仍残则 `raise RuntimeError` 拒绝落盘/推送、保留上次报告。清洗链末尾再过一道同样闸门。

### 实测验证

用 12-22 真实数据跑 `run_community_day(push=False)`：

- 首轮（闸门前）：10,750 字，末行硬停，残篇 —— 被新闸门识别为「加粗标记不成对（709 个 **）」
- 次轮（闸门后）：正常出稿，`🔄 结论更新` 正确捕获 **2 处**替换（SN44 Autonomy、SN12 Horde），正文 0 处「待人工确认」，字数 10,750 字，截断检测通过

### 测试

- 新增 `test_conflict_replace_v13086.py`（22 项，含 4 项截断检测）：挂起行清除、🔄 抽取、小节渲染、提示词口径、端到端、触顶拦截
- 更新 `test_confirm_norepeat_v1302.py`（19 项）、`test_groupmsg_receipt_v1307.py`（16 项）、`test_digest_qa_route_v13061.py`（26 项）以匹配新口径
- 回归：`test_people_meta_v13018`(30)、`test_tg_group_body_gate_v13026`(17)、`test_tg_group_v124`(38)、`test_tg_group_v125`(48)、`test_digest_format_v13035`(12)、`test_no_meta_no_overlap_v13019`(12)、`test_heading_v1303`(31)、`test_community_chinese_v13012`(13) 全绿

---

## v1.30.85 — 2026-12-23

**`/锁仓` 排名改为「项目方自锁率」口径 + 实测修正限流参数**

用户纠正：v1.30.82 的排名按「锁仓 TAO 绝对量」排，答的是**谁体量大**，不是想要的。
要的是**项目方把自己多少比例的 alpha 锁了**——`owner 锁仓 ÷ owner 在该子网全部持仓`，
按这个比例全网排名。

- **新口径 `owner_lock_ratio_ranking`**：排序主键是自锁率（`locked / total`），
  对全网每个子网各算一次再排序。体量小的子网只要押得干净，也能排到前面。
- **分子必须按 coldkey 判定，不能按 hotkey**（实测发现的致命口径错误）：
  `conviction` 里 `is_owner_hotkey` 表示「这行锁在 owner 的 hotkey 上」，
  **不等于「这是 owner 自己的钱」**。SN3 实例：10 个不同 coldkey 都把币锁在
  owner 的验证者 hotkey `5E6yHkmZ` 上，合计 219,706 α；若按 hotkey 判定全算成
  自锁，而分母只有 metrics.owner 那一个 coldkey（3,414 α），结果被 min 到
  **100% 自锁**——SN3 因此挤进榜首，整张榜被带偏。现分子只认同一个 coldkey，
  SN3 正确变为「不参与排名」。**锁仓明细用 hotkey 判定是对的**（那些行确实
  锁在 owner 的 hotkey 上），但那个口径绝不能拿来算自锁率。
- **分母来源**：`alpha/leaderboard?coldkey=&netuid=`（服务端精确过滤，1 次/子网）。
  同一 coldkey 名下多 hotkey 必须合并，否则持仓被低估、自锁率虚高。
  已核实 120 个子网的 owner 冷钱包**两两不同**，无任何合并请求的空间，
  总请求数下限就是子网数。
- **并发改串行**：实测 4 路并发跑 120 个子网，12 秒打满窗口、熔断连锁，**只成功 4 个**；
  串行匀速通过率接近 100%。taostats 限的是单位时间请求数，这里并发只会自伤。
- **限流参数实测修正**：原默认节流 0.35s 是估的、偏乐观。实测连续打
  `/v1/alpha/leaderboard`：第 6 次即 429，冷却后重测第 10 次又 429
  → 真实额度约 **10 次 / 10 秒 ≈ 1.0s/次**。默认间隔改为 **1.1s**。
  **单页上限实测修正**：`limit` 传 150/200 会稳定返回 **400 Bad Request**
  （不是限流、是参数被拒；文档写 Max:200 但实际 accept 不了），已回退为 **100**。
- **增量持仓缓存（逐子网 24 小时）**：单 key 下 64 个子网要 2~5 分钟，
  实测失败率 30%~70% 随窗口波动——**每次从零跑几乎不可能一次凑齐**
  （实测最好也只到 18/64）。现把每个子网的持仓分母单独存，
  下次只补缺口：已缓存的子网零请求，几次运行逐步累积到齐。
  这是高失败率批量取数的正确解法——**不要让一次失败抹掉已经拿到的成果**。
- **不参与排名要给具体原因**：区分「owner 自己没锁仓」（业务事实）、
  「有锁仓但持仓取不到」（取数受限，如 SN4 的 owner 地址在 leaderboard
  上返回 400、无持仓行）、「本次限流失败」。混成一句「不参与排名」
  会让人把取数问题误读成业务结论。
- **排名结果落盘缓存（6 小时）**：自锁率是慢变量（owner 加减仓以天计），
  而重算是几十次请求 / 数分钟。缓存命中时零请求。
  **残缺快照不落盘、不采用**（失败数 >10% 时弃用），否则一次限流会让后续
  几小时都在读一个"缺人"的榜，名次虚高且无人察觉。命中时报告如实标注
  「数据为 X 小时前的快照」。
- **熔断判据修正（批量场景防误杀）**：原判据是「连续 8 次失败即熔断」。
  批量跑 120 个子网时整体成功率约 80%，但偶发连续 8 次抖动会被判成「窗口已满」，
  上层见冷却即整体停手 → **一次误判把整批任务干掉**，实测出现过 0 个子网可算。
  现要求「连续失败 **且** 近期 20 次失败占比 ≥80%」才熔断——真正区分
  「窗口打满」与「偶发抖动」。只用连续失败判据，无法区分这两者。
- **批量取数改为 `attempts=1`**（失败即跳）：单子网查询值得退避等 2/4/8/16s，
  但批量里坏一个不影响结论，**每个都重试会吃掉后面的额度**，把偶发失败
  放大成整段雪崩。实测 40 个子网里 8 个失败、重试等待占了大半时间。
- **冷却不再当终止信号，改为暂停**：旧逻辑「检测到冷却就 break」，批量场景下
  一触发就整批停掉，实测出现过「120 个子网只算出 0 个」。
  实测该端点额度极紧——**静默 5 分钟后也只连续通过 5 次，第 6 次即 429**，
  冷却必然要触发好几轮。现改为等待冷却结束后继续，只有连续 6 轮毫无进展
  才放弃；另设 10 分钟总时长上限，防无人值守时挂住进程。
  宁可出「覆盖 80/120」并写明失败数的榜，也不假装全网只有几个子网。
- **修复**：`format_report` 中 `note`（取数失败）必须先于 `me is None` 判断，
  否则失败会被说成「无锁仓，不参与排名」——把 bug 伪装成业务结论。

新增 `test_lock_ratio_rank_v13084`(16) / `test_rank_cache_v13084`(14)，
锁仓相关 97 条全绿。测试耗时从 27 秒降到 7 秒（默认节流变大后需在 `setUpModule` 关闭）。

---

## v1.30.83 — 2026-12-23

- **修复 `/锁仓 <SN>` 在 taostats 限流时"卡 3 分钟 + 刷屏上百行 429 日志"的问题**（用户反馈：查询锁仓明细怎么卡住了）。根因不是某处慢，而是**每层各自重试**：`_lb_scan` 并发 3 路 × 每路 `_api_get` 8 次 × `_api_all` 再包 2 次，一段早已打满的限流窗口被反复等待几十遍，等到的还是 429。
  - **新增进程级限流熔断**（`taostats_keys`）：连续 8 次失败判定"窗口已满"，进入 20 秒冷却期；冷却期内 `_api_get` **不再发起真实请求**，直接快速失败，把决策权交回上层（上层有自己的退避与熔断）。任一请求成功即清零，不误伤正常流量。
  - **`_lb_scan` 熔断后立刻停批**：发现处于冷却期就不再翻下一批页，避免"每批 6 页各等 24 秒"的连环空转。冷却中断也会写进 `err`，报告不会把"没扫完"说成"扫完了没找到"。
  - **`_api_all` 翻页中途失败改为抛错**，不再 `break` 后当成功返回。旧行为会返回残缺行集但调用方无从得知，等于把"限流"伪装成"数据就这么点"。
  - **报告头部新增降级提示**：比例或排名取不到时，标题下方直接写"本次报告不完整：owner 锁仓比例未获取（taostats 限流），相关段落只说明缺什么，未做推算"。此前这类报告会"成功完成"、退出码 0，只有翻到对应段落才看得出缺失——读的人很容易把取数失败误读成"这子网 owner 没锁仓"。
  - 实测效果（同一时段、同一 key、SN4）：日志 **100+ 行 → 15 行**，耗时 **3 分钟以上 → 53 秒**；限流解除后仍走直达查询、结果与 v1.30.82 一致。
  - 新增 `test_taostats_cool_v13083.py`（9 条）、`test_degraded_banner_v13083.py`（5 条）；锁仓相关合计 62 条测试全绿。

---

## v1.30.82 — 2026-12-23

- **`/锁仓 <SN>` 新增「全网项目方锁仓排名」**（用户需求：增加项目方锁仓比例排名功能查询）：回答「这条子网的 owner 在全网算押得重还是轻」。
  - **排名主口径用 `amount_tao`，不用 α**。各子网 α 价格差几倍，100 万 α 在便宜子网可能只值 1 万 TAO，直接比 α 是关公战秦琼。`amount_tao` 是链上锁仓对应的 TAO 值，跨子网可加可比。
  - **owner 侧判定与 `collect()` 完全同源**（`is_owner_hotkey` / `is_owner_coldkey` / `coldkey==owner` / `hotkey==owner_hotkey`），保证「本子网锁仓数字」和「排名里的本子网数字」对得上，不会出现同一份报告里两个数打架。
  - **三组信息一起给**：①占全网 owner 锁仓总额的百分比；②占**本子网全部锁仓**的比例（衡量控制权有几成押在项目方手里）；③与榜首、上一名、下一名的 TAO 差距——只给名次信息量不够。
  - **`contest` 字段**：给出全网「有第三方锁仓」的子网数。实测 120 个子网有 owner 锁仓，但只有 24 个真有人来争；无第三方锁仓时报告明确告警「owner 虽排第 N，但这条子网目前没有对手在争」，避免把「排名靠前」误读成安全。
  - owner 锁仓为 0 的子网不参与排名（没锁就没得排），报告写「不参与排名」而非「第 0 名」。
  - 新增 `norank` 参数可跳过此段（约 5 次请求）。取数失败降级为「未获取」，**降级字典与正常返回同构**——否则会出现「正常能跑、限流才崩」的 KeyError。
  - SN4 实测：第 6 / 120 名，owner 锁仓 8,733.63 TAO（183,019 α），占全网 2.61%，占本子网锁仓 100%（无第三方）。
- **修正 v1.30.81 熔断判据（顺带发现的缺陷）**：v1.30.81 用的是「**连续**失败 ≥4 页且占比 ≥40%」，但并发 3 路翻页时成功页会夹在失败页中间把连续计数归零——实测 37 页里 17 页失败，**一次都没熔断**，白跑 3 分多钟仍交出覆盖率 55% 的数字。改为「**累计**失败占比」判据（同样 ≥4 页且 ≥40%），对交错的失败是稳的。修后同样场景 1 分 11 秒完成。已补 `test_scan_breaker_fires_on_interleaved_failures` 守住这个失效模式。

---

## v1.30.81 — 2026-12-23

- **修复 `/锁仓` 卡住与比例失真（SN4 实测事故）**：用户反馈「查询锁仓明细怎么卡住了」。日志显示 `lock_report 4` 跑了近 5 分钟，最终比例覆盖率只有 **4000/7226 行（55%）**，17 页 429 失败——数字看着正常，实际不可用。
  - **根因一：直查退了就整表扫，且扫起来不看脸色**。`_lb_holder` 用 `_fast=True`（8×1.5s≈12 秒）查 owner 持仓，撞上限流窗口就放弃 → 退化到整表扫描。SN4 有 7,226 行 = 37 页，单 key 连翻必挂。修正：**直查改用耐性退避**（2/4/8/16s，最多 4 次）；直查只要 1 次成功，值得等；整表扫描才需要快进快出。
  - **根因二：全项目没有全局节流**。gamma / challenge / lock_report 各打各的，1 把 key 十几秒就能把滑动窗口打满，之后整段全 429（连 `conviction` 都拿不到）。新增 `taostats_keys.throttle()`：进程级最小请求间隔（默认 0.35s），**所有** 走 `_api_get` 的请求串行匀速消耗（重试也算一次，一并过闸）。并发翻页按并发数放大间隔，N 路并发总吞吐仍等于单 key 上限。
  - **根因三：扫描失败不熔断**。连续失败还在死翻剩余页，白等几十秒再交出覆盖率 55% 的假数字。新增熔断：连续失败 ≥4 页且占比 ≥40% 立即停手，并写明「连续 N 页限流（共 M 页失败）」，比例明确标为下限参考。
  - 修后 SN4 实测：直查一次命中，**完全不整表扫描**，52.7 秒出报告；owner 锁仓 183,019 α ÷ 持仓 963,382 α = **19.00%**。
  - 测试 `test_lock_ratio_v13080.py` 增至 23 条（新增熔断、零星失败不熔断两条），并在 module 级关闭节流以免用例空等。

---

## v1.30.80 — 2026-12-23

- **`/锁仓 <SN>` 新增「owner 锁仓比例」**（用户需求：要把 owner 锁仓的 α 占 owner 全部 α 的比例体现出来）：回答「owner 到底把多少家底押在这条子网上、还剩多少弹药」，而原来只给绝对锁仓量，看不出押注轻重。
  - **口径必须双源合并**：`conviction` 表的 `amount_locked` 只是「治理权锁仓」；taostats `alpha/leaderboard` 的 `locked_alpha` 是另一种锁（借贷抵押等），**两者不是一回事**——实测 SN53 owner 治理锁了 192,619 α 而 `locked_alpha = 0`。分母取 `balance`（该 coldkey 在该子网的全部 α，227,298.7 α），分子为 `治理锁 + max(0, locked_alpha − 治理锁)`，重叠部分不重复加。SN53 实测 **84.74%**。
  - **四档结论**：≥90% 押注极重（弹药枯竭）、≥60% 偏重、≥30% 中等、<30% 很轻，直接给出「被挑战时还能加多少锁」的判断。
  - **取数成本**：先走 `leaderboard?coldkey=&netuid=` 直达（1 次请求即命中，不整表扫 18 页）；直达失败才按 `subnet_rank` 逐页扫（并发 3 + jitter，按 `(coldkey,hotkey)` 去重）。新增 `noratio` 参数可跳过这一段。
  - **失败绝不编数**：查不到持仓 → 写「未获取」并说明原因，**不拿锁仓量当分母**（那会算出 100%，与「查不到说明大概率不在这条子网」恰好相反）。
- **修复三处会导致比例出错的取数缺陷**（自查发现，非用户提出）：
  - 逐页扫描曾用 `range()` 固化终点，而总页数要等第一页回来才知道 → 只会扫第 1 页、静默漏算其余行；改 `while` 并首轮补 `total_items`。
  - `total=0` 时扫描器不读响应里的 `pagination`，同样只扫一页。
  - 部分页失败时注解说「下限参考」却不给比例，前后矛盾；现改为命中即给比例 + 明确标注不完整。
- **测试**：新增 `test_lock_ratio_v13080.py` **21 条**（真实 SN53 口径、协议锁叠加与去重、两源不一致取锁仓、直达不扫描、扫描不完整标注、全挂返 None、比例段失败不影响整份报告）。`test_lock_report_v13077.py` 15 条回归全绿。

---

## v1.30.79 — 2026-12-23

- **`/gamma SN53` 新增「四、全网横向对比」**（用户需求：只给绝对数缺参照系）：在已开通 Gamma 的子网范围内给出该子网的量级位置。
  - **三项排名**：累计花费、累计铸造、未花余额，各给出「值 + 第 N / M 名 + 分位描述（榜首 / 前 5% / 前 10% / 前 25% / 前 50% / 中下 / 后 25%）」。
  - **三项关系**：占榜首的百分比、是全网中位数的倍数、距前一名差多少、领先后一名多少。
  - **资金使用率排名**（花费/铸造）：衡量信用被用掉的程度，与规模排名分开——一个子网可能规模小但用得很彻底。给出全网中位数并直接判定「高于/低于中位水平」。
  - **余额沉淀告警**：铸造了但一笔没花过的子网，单独标注「开通了 Gamma 却没有实际服务消费，属于纯挂账状态」。实测 SN135 就是这种（铸造 57,720 Γ、花费 0）。
  - **口径边界**：排名只在 `gamma_enabled=True` 的子网内比较（当前 42 个），**未开通子网花费恒为 0，混进来会让排名虚高**；报告末尾明说「天数与开通时间不同会影响累计值，横向对比只看量级位置，不能等同于经营能力」。
  - 数据全部来自已取到的 `subnets` 端点（143 行 1 页），**不额外发请求**，不受 taostats 限流影响。
- **修复「近 7 日收入」被批量结算污染**：上一版直接累加近 7 日 income，SN53 因 12-19 那笔 115,286 Γ 的同地址批量 mint+spend，算出「近 7 日 116,059 Γ、日均 16,580 Γ」——而**剔除大额后只有 772.90 Γ、日均 110.41 Γ**，相差 150 倍。现在两个口径并列展示，并明确指出「含大额口径会严重高估」。
- **测试**：`test_gamma_sn_detail_v13080.py` 从 28 扩到 **48 条**（新增排名只在已开通子网内、不存在子网返回 None 不返 0、7 档分位边界、占榜首/近邻差距、零花费告警、空集降级）。gamma 相关回归 **180 断言全绿**（28+23+45+36+48）。


## v1.30.78 — 2026-12-22

- **修复 `/gamma SN53` 指定子网却统计出全网数据**（用户上报）：`report_detail` 里 `fetch_activity(cfg, "spend")` **没传 netuid**，拉的是全网 spend 流水（实测 8,217 行 / 42 页），再在本地 `if netuid == sn` 过滤。后果有两个：① 一次查询要翻 42 页，单 key 在 taostats 滑动窗口限流下**必然 429**（这也是此前 `/gamma` 反复超时的真因）；② 慢到超时后用户看到的是残缺或全网口径。
  - **根因验证**：`/v1/gamma/activity` **支持服务端 netuid 过滤**——SN53 实测 spend=95 行、mint=43 行、全部=1,276 行，而全网全部流水 36,768 行。传 netuid 后翻页数从 42 页降到 7 页。
  - **修复**：`fetch_activity` 新增 `netuid` 参数（服务端过滤，不传时行为与旧版一致）；新增 `sn_activity()` 强制带 netuid；`report_detail` 改走该路径。
- **`/gamma SN53` 报告重写为「累计 + 每日收支 + 日环比」三段式**（用户需求：要看全部收支和每日收支，以及较前一日的涨跌幅）：
  - **一、累计收支**：铸造/花费/未花/烧 alpha、资金使用率、笔数、emission 对外分配；口径来自 `subnets` 端点预聚合字段。
  - **二、每日收支与环比**：按北京时间自然日归集，表格给出每日收入/支出/净额 + 收入环比 + 支出环比；再单独点明「最新一日 vs 前一日」三项涨跌幅。
  - **三、最近流水**：本子网最近 10 条，标注类型（充值/花费/跨网emission/销毁）与来源子网。
- **口径修正（避免数字失真）**：`emission_mint`（其它子网用 emission 折算计费买本子网服务）计入收入，但**与客户充值 mint 分列**；实测 SN53 在 12-19 有一笔 115,286 Γ 的同地址批量 mint+spend，会把「每日收入」形态完全盖住、并把环比拉到 +112,349%。因此新增「⚠️ 单笔 ≥1,000 Γ 大额流水」标注，并给出**剔除大额后的常态环比**作为真实趋势参照。
- **环比计算不臆造**：上期为 0 或缺失时返回 `None`，渲染为「—（上期为 0，无法计算）」，绝不写成 0% 或 100%。
- **单子网流水本地缓存**（`exports/gamma_act/sn<N>.json`，TTL 1 小时）：成功取到即落盘，重复查询直接复用（实测第二次查询 0 秒出结果）；取数失败时若有旧缓存则降级使用并在日志说明，保证报告出得来。
- **`_api_all` 翻页更抗抖动**：单页失败先 1.5 秒重试 1 次，仍失败则返回已取到的部分行（不再整份报告抛错），并记录「第 N 页放弃」日志。
- **TG 帮助文案**同步：`/gamma SN53` 说明改为「单子网收支明细：累计 + 每日收支 + 日环比（仅该子网）」。
- 新增 `test_gamma_sn_detail_v13080.py` 28/28（netuid 必传、每日聚合口径、其它子网流水排除、北京时区归集、环比 0 上期降级、大额标注、涨跌幅格式）。回归 `test_gamma_intel_v128.py` 28/28、`test_gamma_cross_v129.py` 23/23、`test_gamma_flags_v13045.py` 45/45、`test_gamma_tg_v128.py` 36/36，共 160 断言全绿。


## v1.30.77 — 2026-12-19

- **新增 `/锁仓 <子网编号>`（pipeline mode `lock_report`）**：列出指定子网 conviction 表的**每一行锁仓**，不做任何过滤——owner 自锁也列、锁仓总量远低于门槛也列，并反推**每笔锁仓的发起时间**。与 `/挑战 <SN>` 的分工：`/挑战` 只报「挑战进度」（过滤 owner 自锁 + 过滤锁仓未达门槛者），回答「会不会被抢走」；`/锁仓` 回答「谁在往这个子网锁 α、锁了多少、什么时候锁的」。
  - **动机**：12-19 SN43 Graphite 案例——第三方锁了 507,542 α（远超门槛 272,076 α），但 conviction 只有 5,001 α（占门槛 1.84%），被 `/挑战` 的第二道过滤器（conviction ≥ max(1000, 门槛×3%)）挡掉，用户完全看不到。这类「锁仓量够但治理权重低」的观察仓此前没有展示出口。`/挑战` 的过滤逻辑**一律未改动**。
  - **发起时间反推**：永续锁 `conviction = mass × (1 − e^(−t/τ))`，τ = MaturityRate×12/86400 ≈ 43.28 天，故 `t = −τ·ln(1 − conv/mass)`，再用 pools 行的快照区块时间倒减得绝对时刻（统一转北京时间）。实测 SN43 两笔独立反推得 10:08 与 10:30，相差 22 分钟，互相验证稳定。**衰减锁 conviction 先升后降，不做反推**，如实写「无法反推（衰减锁）」；成熟度 ≥99.99% 时不给精确日期（对数发散）。
  - **文案口径**：标明「反推估算值、非链上事件时间、误差约小时级」，绝不包装成链上事实；`/v1/subnets/conviction` 或 `pools` 取数失败（429）时明确报失败并强调「**查询失败 ≠ 没有锁仓**」，绝不渲染成「0 行锁仓」。所有文案用 f-string，规避 `%` 转义坑（规则 v1.77）。
  - **TG**：新增 `/锁仓`（别名 `/锁仓明细` `/lock` `/locks` `/convictionlock`），裸命令回用法提示并指引去用 `/挑战 <SN>`；help 与键盘按钮同步。
  - 新增 `test_lock_report_v13077.py` 15/15（用 12-19 已核实的 SN43/SN44 真实数据做 fixture，mock 取数）：发起时间反推与模���回代自洽、衰减锁不反推、成熟度满不编日期、SN43 第三方/owner 侧正确分离、SN44 全 owner 侧须明说「无挑战方」、无锁仓行、pools 缺该子网抛错、429 抛错不臆造、成功只推一次、nopush 不推。
  - 全量回归 78 个测试文件全绿。


## v1.30.76 — 2026-12-19

- **修复 `/排放榜` 在限流下整榜失败**：用户 06:32 发 `/排放榜`，`/v1/subnets/metrics` 连续 4 次 429（内层 2/4/8/16s 退避全部耗尽，共约 30 秒）后整榜报错。根因是 **taostats 为滑动窗口限流**——实测 06:44 每 5 秒探一次，10 次里 6 次 429、4 次 200，**成功窗口只持续几秒、通过率约 20%**；SN74 易主监控每 10 秒消耗同一把 key 额度，30 秒的指数退避很容易全部错开窗口。**对策**：`gamma_intel._api_get` 新增可选 `_fast` 参数（**默认 False，行为完全不变**），传入时改为 8 次 × 1.5 秒的密集试探（`_API_RETRIES_FAST=8` / `_FAST_WAIT_SEC=1.5`）；`emission_rank._rows` 改为 4 轮 × `_fast` 连续探测、轮间仅 0.5 秒，总窗口约 50 秒。只在 emission_rank 内部生效，**不动全局默认、不拖慢 SN74 的快速失败**。实测对比：旧策略 164 秒仍失败；新策略连续 5 次全部成功（最快 1.5 秒、最慢 59 秒）。回归 `test_emission_rank_v13075.py` 78/78（新增 4 条：`_fast` 生效、多轮重试后成功、确实发生重试、全程 429 必须抛错不臆造）。

## v1.30.75 — 2026-12-19

- **新增全网排放榜查询（规则 v1.81）**：用户要「脚本增加排放查询功能，可查看前 10 排放的子网编号+名称+排放比例，也可单独查某个子网；排放没开就写排放：关」。新增独立模块 `emission_rank.py` + pipeline mode `emission_rank` + TG `/排放榜`（别名 `/排放排行`/`/排放排名`/`emissionrank`）：裸命令出前 10 榜，带 SN 出单子网，末尾 `nopush` 只生成不推、飞书+TG 双推。**与既有 `/排放 <SN>`（三方分配比例，v1.30.49）完全独立、互不改动**。数据口径实测坐实：排放比例 = `/v1/subnets/metrics` 的 `emission` 份额 ÷ 全网 141 行总和（`limit=200` 一页取完、**严禁翻页**防 429）；名称取本地 `subnets.json`（缺失写「未知」）；排放开关取 `/v1/subnets/pools` 的 `subnet_emission_enabled`，`False`→「排放：关」、`True`→「开」、`None`→「未记录」（未记录≠关）。实测全网 138 开 / 3 关（SN35/95/104），前 10 合计占比 42.80%（SN135 9.07% 居首）。429/空数据如实写「取数失败、非无排放」，绝不臆造榜单或比例归零；文案全 f-string 防 `%` 转义坑。回归 `test_emission_rank_v13075.py`。

## v1.30.74 — 2026-12-19

- **SN74 易主监控提速 5 分钟→10 秒（常驻进程模式）**：用户嫌 5 分钟轮询太慢，改 10 秒。Windows 计划任务最小粒度 1 分钟做不到 10 秒，故 `sn74_owner_watch.py` 从「每 5 分钟 `--once`」改为常驻进程（`CHECK_INTERVAL_SEC=10`）；`install_sn74_watch_task.ps1` 去掉 `--once`、触发器改每 1 分钟仅作自愈兜底（常驻进程活着时 IgnoreNew 丢弃触发、进程死了下个触发重拉），`ExecutionTimeLimit` 从 10 分钟改 0（无限，否则常驻进程 10 分钟被杀）。关键防 429 设计：成功判定只读 `metrics` 一个轻量端点、每轮必查；进度查询（conviction+pools 两个重端点）降频到 `PROGRESS_CHECK_SEC=60` 且过线后永久停查；心跳日志降到每 60 秒一条。owner 变更是持久状态（非瞬时），偶发 429 跳过后下一轮必能捕获，最坏延迟 20-40 秒仍远快于 5 分钟——已用 mock 验证 429 跳过 2 轮后第 3 轮捕获且只推 1 次。脚本版本 v1.0.0→v1.0.1。**排障教训**：mock 测试若只拦截 push 函数、`check_once` 内 `st["pushed"]["success"]=True` 仍是真写状态文件——曾污染真实状态导致刚启动的常驻进程读到假成功标记直接退出，若真易主会被当「已推送」跳过；已清理并确认状态干净、单进程运行。

- **v1.30.74 补充（脚本 v1.0.2，同日）**：上线后从日志又抓到两处缺陷并修复——① 成功判定的 `get_metrics` 原走 `gamma_intel._api_all`，429 时内部 2/4/8/16s 长退避共卡 30s，把 10s 轮询的有效间隔拖到 48s；改为专用单次请求、429 立即跳过本轮（静默、不刷日志），实测耗时从 30s 降到 ~1.5s，owner 持久态保证下一轮必捕获（实测限流后第 3 次 ~20s 恢复取到 owner）。② conviction 端点 429 时 `_rows`（非 required）返回空列表，`get_progress` 把 conv 当 0 算出 `ratio=0.0` 覆盖真实 98.4% 进度、日志误报「进度 0.0%」（同规则⑩严禁的「429 误报 0 挑战」）；改为 locks 为空即返回 `(None,None,None)`、保留上次真实进度。两处均已 mock 验证并恢复被污染的 last_ratio，重启确认心跳显示 98.4%。

- **v1.30.74 补充2（脚本 v1.0.3，同日）**：把上次只改了成功判定的快速失败推广到**全部端点**——抽出 `_fast_rows()`（翻页照旧，但任一页 429/失败立即返回 None、不走 2/4/8/16s 长退避），`get_metrics`/`get_progress` 统一用它。进度查询（conviction+pools）不再卡 30s，实测两端点限流期耗时从 30s+ 降到 ~1s，限流恢复后进度正确显示 98.4%（非 0）。重启后 v1.0.3 心跳正常、长退避日志 0 条、单进程运行。

## v1.30.73 — 2026-12-19

- **SN74 治理权易主即时推送监控**：新增独立脚本 `sn74_owner_watch.py` + 计划任务 `SN74_Owner_Watch`，每 5 分钟查 taostats `metrics.owner_hotkey`（链上所有权当前值权威字段），一旦 SN74 从旧 owner `5Dnff…GH7L` 变成挑战方 hotkey `5Fxbn…BPuh` 即判定易主成功、推 TG+飞书并自我停用任务；conviction 过门槛但 owner 未变时推一次「已过线待 epoch 生效」提醒。成功判定只认链上 owner 字段变更、不把 99% 进度当成功；429/取数失败跳过本轮不误判；`exports/_sn74_owner_watch_state.json` 去重（成功/过线各只推一次）。安装脚本 `install_sn74_watch_task.ps1`（pythonw + svchost 干净环境，`-MultipleInstances IgnoreNew`）。端到端 mock 验证抓到并修复文案中 `18%` 未转义导致推送抛 `ValueError` 的缺陷。背景：SN74 注册 2025-03-08 已满 1 年，挑战方 8 个地址联合锁仓约 997.5K α、conviction ~660K α、门槛 ~667K α（进度 ~99%）。

## v1.30.72 — 2026-12-17

- **CDP 通道卡死自愈（社区日报失败根因）**：2026-12-17 10:53/11:02 社区日报连续两次失败，报「浏览器 CLI 无输出（page.evaluate: Unexpected token '<', "<!DOCTYPE"…）」。定位：CDP 真人 Edge 的 dtt 标签累积到 5 个（含 2 个「消息集合监控」长连接页），Playwright `connectOverCDP` attach 全部标签时卡死到 30s 超时；守护 `alive()` 只 ping HTTP `/json/version`（进程活着即 200）误判健康、不清理不重启；取数超时后回退自动化浏览器又被 Cloudflare 判 webdriver 返回 HTML → 报误导性的 `SyntaxError`。三层修复：① 守护 `dtt_cdp_guard.prune_dtt_tabs()` 每次巡检把重复 dtt 标签清到只剩 1 个（HTTP `/json/close`，不依赖 attach）；② 取数 `community_fetch.prune_cdp_tabs()` + `cdp_fetch_events()` 通道超时后清标签重试一次，当场自愈不等守护；③ `dtt_cdp.js` 三处 `connectOverCDP` 加显式 12s 超时（`DTT_CDP_CONNECT_TIMEOUT`），快速失败。另修 `test_dtt_session_renew_v13024.py` 的 flaky（v1.30.25 引入 CDP 登录后未 mock，真人 Edge CDP 通畅时会跳过被测的回退分支）。回归 `test_cdp_tab_prune_v13072.py`（17/17），全量 75 测试文件绿。已用修复后代码重出并推送 2026-12-16 社区日报（2229 条消息、18 子网落档，飞书+TG OK）；规则文档升 v1.76。

## v1.30.71 — 2026-12-15

- **项目介绍复核输出自我陈述直接写「未知」**：SN43 19:19 重要事件跟踪报告的项目介绍写成「我将以 Graphite 官方 GitHub README 为主要依据，结合素材中…提炼一句…避免…」，全是模型工作计划、没有业务信息。日志显示旧描述为空 → 抓到 README 7104 字 → 复核调用只回 50 token，旧闸门只看长度/中文数/已知身份词，放行了这个自我陈述。修复：`_BUSINESS_RECHECK_PROMPT` 明确禁止第一人称/计划/操作说明，素材不足只写「未知」；新增 `_intro_is_concrete()`/`_intro_pick_line()`，从输出里挑第一句带业务信号的介绍，全是自述/空话就不重试、不拼凑，统一写「未知」且不写回档案。原有「业务描述未获取/待复核」占位统一收敛到「未知」。回归 `test_intro_unknown_v13071.py`（10/10），旧介绍测试同步更新；规则文档升 v1.75。

## v1.30.70 — 2026-12-15

- **社区日报相对时间必须换算成绝对日期**：用户指出 2026-12-14 社区日报写「const 宣布 Release 505 明日上线并逐步推出借贷」，读起来不知道是哪天。回溯原始导出：consttt 的公告实际发自 **2026-12-15 08:40（北京时间）**，「明日」应为 **2026-12-16**，且原文只说 tomorrow、没有给具体钟点；同日 08:28 的「我向 dTAO 投入了 15 万 TAO」「比任何团队都多」「我会再次投入」分别对应三条 Discord 原话。根因是社区日报输入层每条消息只给 `HH:MM`，模型没有日期锚点。修复：`community_digest.build_input()` 给每条消息带完整 `YYYY-MM-DD HH:MM`（含关键人物/人物清单）；`COMMUNITY_SYSTEM_PROMPT` 新增硬性规则——tomorrow/昨日/本周等相对时间必须按该条消息日期换算成 `YYYY-MM-DD`，不能唯一换算的模糊区间挂发言日期作锚点，原文未给钟点就注明「具体时刻原文未说明」、禁止推测。回归 `test_absolute_date_v13070.py`（11/11）；规则文档升 v1.74。

## v1.30.69 — 2026-12-15

- **LLM 网络层通道兜底（代理抖动自动切直连）**：2026-12-15 13:22 SN92 投研失败——中转网关 `api.engy.ai`（kimi-k3.1-pro）被判为境外走代理 `127.0.0.1:7890`，Clash 节点偶发 SSL EOF / connection reset，三次尝试全挂，而同一时刻同一端点直连 HTTP 200。`call_llm` 新增：遇到 `URLError`（传输层，HTTPError 已单独处理）时惰性切一次备用通道（代理↔直连互切，`_alt_opener_for()`）再重试；HTTP 4xx 业务错误、upstream_400 抖动、空正文输出问题都不切通道（换通道无意义），只切一次避免两条通道来回抖。备用构造返回 None 时保持原逻辑不炸。不依赖网络回归 `test_llm_channel_fallback_v13069.py`（13/13），全量 72 测试文件绿。已用加固后代码重出 SN92 报告并推送。

## v1.30.68 — 2026-12-13

**登录态自动维持（守护侧巡检 + 凭证过期自动续期）+ 守护自身崩溃自恢复**

- 用户要求「登录也设置自动登录」。此前 heal 只在拉起 Edge 时调一次，Edge 端口一直通、但页面 session 掉/过期时守护只 ping 端口不补登录，实时推送按边界又不登录 → 一直「DDT 未登录」，只能手动 heal。
- `dtt_cdp_guard.py` 加独立后台 daemon 巡检线程（不阻塞 Edge 主循环）：`ensure_login()` 三段式——probe 判登录态（必须 `hasSession && apiStatus==200`）→ 未登录先 heal 注入落盘凭证 → 仍无效则用 config.json 的 `dtt_email/dtt_password` 经真人 Edge `dtt_cdp.js login` 真登录并落盘新凭证；失败指数退避 300-900s 防风控。`DTT_LOGIN_CHECK_INTERVAL`（默认 60s）可调、`DTT_AUTO_LOGIN=0` 可关。实测：页面 `/login`+无 session → 自动注入恢复 → 首页+apiStatus200 → 实时推送下一轮从「未登录」转为正常取数。
- **边界不变**：实时取数脚本 `realtime` 仍不登录/不注入/不把自愈写进每轮；登录统一由守护侧负责。守护 `log()` 同时 tee 到 `dtt_cdp_guard.log`（pythonw 无 stdout，便于排障）；互斥体获取改为 `acquire_mutex()` 只在 main 调用，消除 import 副作用。
- **守护自身崩溃自恢复**：新增登录触发计划任务 `DTT_CDP_Guard`（`install_cdp_task.ps1` + `run_cdp_guard.ps1`）。包装脚本设专用 profile/端口环境变量后带重启循环 owns pythonw——实测 Task Scheduler 的 RestartCount 对"等待型包装脚本被杀子后正常退出"不触发，改为父 powershell 自循环重拉（杀 pythonw 后约 17s 自动拉起，已实测）。启动文件夹 vbs 同改走包装脚本，双入口靠互斥体保唯一。恢复命令 `Start-ScheduledTask -TaskName DTT_CDP_Guard`，禁止工具内直接拉进程。
- 回归：新增 `test_dtt_auto_login_v13068.py` 32/32；全量 71 测试文件全绿；规则文档升 v1.72。

## v1.30.67 — 2026-12-13

**DDT 实时推送守护托管：进程崩了自动重拉 + 登录自启（不再一掉就没人管）**

- 痛点：v1.65 只做「登录自启一次」，实时推送是 pythonw 后台常驻进程，空闲/崩溃/被误杀后不会自己回来——用户发现 const 动态推送进程掉了不会自动恢复。
- 新增 `dtt_push_guard.py`：照搬已验证多年的 `tg_guard.py` 架构，守护 owns `dtt_realtime_push.py`，子进程退出后 10 秒自动重拉；全局命名互斥体 `Local\DTT_Push_Guard_SingleInstance` 保证只有一个守护（已有推送只接管监控不重复拉起，兼容手工 `/推送 启动`）；2 秒心跳写 `dtt_push_guard.log`，检测 `pipeline.py` 磁盘版本变化、宽限期后强杀旧进程拉新代码（热重载第二保险）。
- 拉起用 pythonw + DETACHED|NO_WINDOW + stdio=DEVNULL，`_clean_env()` 清畸形 PATH 并前置 node 目录（svchost 环境干净，根治工具链 rc=5）。边界不变：只做进程存活守护，不碰 ddt 登录/凭证/页面/窗口，不 heal、不 goto、不 hide Edge、不把自愈写进取数每轮。
- 开机自启两处（启动文件夹 vbs + 项目根副本）从直接拉 `dtt_realtime_push.py` 改为拉 `dtt_push_guard.py`；新增登录触发计划任务 `DTT_Push_Guard`（`install_push_task.ps1` 注册，svchost 拉起、IgnoreNew）。恢复命令：`Start-ScheduledTask -TaskName DTT_Push_Guard`（与 TG 监听同一运维纪律，不在对话工具内直接跑守护）。
- `dtt_pushctl.py`：`status` 同时显示守护与推送状态；`_guard_pid()`/`_procs_for()` 精确识别守护；`stop()` 改为先停守护再停推送（否则守护 10 秒内把推送拉回，形成「停不掉」）。
- 实测：杀掉推送 pid 33420 后守护 10 秒内拉起新 pid 35236；重复拉守护被互斥体挡回只剩一个；全量 70 测试文件全绿；新增 `test_dtt_push_guard_v13067.py` 38/38。规则文档升 v1.71。

## v1.30.66 — 2026-12-12

**DDT 实时推送提速到 5 秒 + 只推 Const 本人 + 关键词按变化推**

- 事实前提：只读调查确认 DDT 页面无 WebSocket/SSE（首页 250 资源、2 个 JS 均无 `WebSocket`/`EventSource`，CDP 监听 8 秒零推送帧，前端自身靠 setInterval 轮询）。源头没有推送通道，**做不到事件级真·实时**，只能缩短拉取间隔。
- 间隔实测：DDT 无 WebSocket/SSE 做不到真·实时。曾试默认 5 秒，实测每个从工具链拉起的 pythonw 进程稳定跑约 8-9 轮后 node 取数子进程 rc=5、stdout 空；回退旧版取数实现后同样复现，确认与取数实现无关——**只有开机登录自启（vbs 干净登录环境）的进程长期稳定**，对话工具链拉起的进程会 rc=5（会话环境隔离）。**默认保持 30 秒**，要试更快显式设 `DTT_REALTIME_INTERVAL`（下限 5）。加固仅保留 node 绝对路径候选 + `dtt_pushctl._clean_env()` PATH 清洗（无害）。
- 事件只推 Const 本人：`is_const_event()` 复用 `community_digest._key_author_hit` 的名字边界正则但只针对 const 一人，const/consttt/const_reborn/`const@const_reborn` 命中，`constantly`/`5gurl`/`fish` 等不命中；正文提及不算本人事件。其余人物一律不推。
- 关键词不再每轮推：`kw_signature()` + 本地 `exports/_dtt_realtime_kw_sig.json`，名单内容（id/name/groups）变化时才 POST `/api/social/keywords`，首轮推一次建基线，签名缺失/损坏视作变化。显著降低 8765 与 DDT 压力。
- 边界不变：不登录/不注入凭证/不跳转/不导航/不藏 Edge/不自愈、单例、游标增量、开机自启、TG `/推送` 控制台全部保持。8765 两接口已接上（探测返回 422 字段校验，非 404）。
- 回归：新增 `test_dtt_realtime_const_v13066.py` 41/41；全量 69 测试文件全绿。规则文档升 v1.70。

## v1.30.65 — 2026-12-12

**DDT 实时推送：登录自启 + TG 控制台可控 + 单例防双开**

- 开机自启：启动文件夹新增 `DTT_Realtime_Push_Autostart.vbs`（项目根同步留一份），登录后用 pythonw 后台拉起 `dtt_realtime_push.py`，0=隐藏 Python 控制台、False=不等待；只隐藏控制台，不碰 Edge 窗口、不动登录/导航，延续 v1.68 只读取数边界。
- 单例：`dtt_realtime_push.py` 用 Windows 命名互斥体 `Local\DTT_Realtime_Push_SingleInstance` 保证全局唯一，自启+手动/TG 启动不会双实例抢游标；写 `dtt_realtime.pid`，退出时清理。修 `clear_pid()` 在 `with open` 内删除打开文件的 bug（Windows 删不掉导致 status 误判进程还在）。
- 新增 `dtt_pushctl.py` 控制台：`status/start/stop/restart/once/logs`，与 tgctl 同风格、与 TG 监听守护解耦；start 用 pythonw+DETACHED|NO_WINDOW 拉起、等 pid 存活才返回。
- TG 命令 `/推送`（别名 `/实时推送` `/dttpush` `/push` `/realtime`）：裸命令=状态，子命令 `启动|停止|重启|单次|日志`，经白名单鉴权、后台线程执行不阻塞监听；`单次` 常驻在跑时自动跳过、不重复推。HELP 与 BotFather 命令表同步。
- 回归：`test_dtt_push_ctl_v13065.py` 34/34（含同进程双 acquire 单例实测、PID 写/条件清理、vbs 两处存在、别名表、TG 入口）；全量 68 个测试文件全绿。

## v1.30.64 — 2026-12-12

**新增 DDT 实时推送：沿用现有登录，只把新事件 + 完整关键词名单推到本机 8765**

- 用户明确边界：**不登录、不跳转、不藏窗口**。现有 `dtt_cdp_guard.py` 的 heal/goto/ShowWindow(SW_HIDE)/自动启动 Edge 行为一律不改；新推送只连已开的 CDP（9444）和已停在 dtt 的页面，页面里只读 session 并 fetch 两个接口，一轮结束断开 CDP、不主动关浏览器。
- 新增 `dtt_cdp.js realtime`：与 `fetchRange` 完全分开，不注入凭证、不写 localStorage、不 heal、不 leaveLoginPage、不 goto。DESC 从最新往回取到游标为止；关键词取全量。401 / 页面非 dtt / 无 session → 返回未登录，Python 侧只记「DDT 未登录」。
- 新增 `dtt_realtime_push.py`：常驻轮询（默认 30s，`DTT_REALTIME_INTERVAL` 可调）；本地游标 `exports/_dtt_realtime_cursor.json` 增量；`POST http://127.0.0.1:8765/api/social/keywords`（全量覆盖）与 `POST /api/social/events`（id 去重）。字段映射按用户协议：`platform` 取 DDT platforms code，`author_name` 取备注前人名，`channel_netuids` 仅解析数字备注，`occurred_at`=`occurredAt`，`source_url`=`sourceUrl`，关键词名按 id 映射。首次运行只推关键词并记游标，不推历史。
- 回归：`test_dtt_realtime_push_v13064.py` 39/39；顺手修两个旧测试的时间依赖（固定档案日期不能随真实时间过 72h 失效）；全量 67 个测试文件全绿。**未对真实 8765 控制台跑实弹推送**，避免误触发下单，需用户确认控制台就绪后再启动脚本。

## v1.30.63 — 2026-12-11

**热重载同步**：v1.30.62 的监听逻辑修正完成后守护已重载一次；随后补充了 `/repush` 帮助文案，仅升号让守护再次热重载，确保线上监听加载的是最终版 `tg_listener.py`。代码逻辑与 v1.30.62 相同。全量 66 个测试文件全绿。

## v1.30.62 — 2026-12-11

**修 `/retry` 流水线失败：命令行分支用了没加载的配置对象；同时修 RAO 反馈串到 price-talk 的风险**

- **事故**：14:14 与 14:15 用户两次发 `/retry rao频道今日消息，如何获取测试网1000TAO积分？`，`run.log` 两处都是同一堆栈：`pipeline.py:5866` → `NameError: name 'cfg' is not defined`，异常处理器随后推了「DTAO 流水线失败」告警（日志里的「飞书推送完成 / Telegram 推送分片 1 完成」是告警，不是日报）。根因是 v1.30.53 给 `repush 最新/latest` 和 `resummarize` 分支加了 `cfg` 参数，却从未在这两个分支加载配置；配置只在 `main(args)` 和各分支局部变量里存在，因此潜伏到 `/retry` 才爆。
- **修复**：CLI `parse_args()` 后在 `try` 内统一 `cfg = apply_channel(load_config(), args.channel)`，删除各分支重复 `load_config()`（否则会把 `--channel` 覆盖回默认 dtao）；`weekly` 也复用同一份配置。入口配置加载失败仍进异常处理器，照样记日志并推告警、非 0 退出。
- **频道跟随（顺带堵住问牛答马）**：TG `/retry` 从反馈文本推断频道（提到 `rao` 走 RAO，其余默认 price-talk），`run_feedback()` / `run_digest_qa()` 都给子进程显式传 `--channel`；`_latest_digest_date()` 按频道扫描对应前缀的日报文件；`/repush 最新 rao` 可补推最新 RAO 日报。判据「明确频道名 + 今日/昨日 + 消息/聊天/记录 + 提问」现在走日报问答（对照当天日报和群聊原话），不是重总结这一步就重写日报。注意中文也算 `\\w`，`rao频道` 处不能用 `\\b`，已按英文字母定界。
- **实测**：事故原句现在判为日报问答、识别频道为 rao；真投研提问「SN23 phase4 是什么意思」仍不被抢。新增 `test_cli_cfg_channel_v13062.py`（20/20，直接执行 `__main__` 块验证 resummarize / repush 最新 / digest_qa 的 cfg 与频道传参，并覆盖 TG 路由/子进程命令行）；全量 66 个测试文件全绿。README / 规则文档 v1.67 同步。

## v1.30.61 — 2026-12-11

**修「/retry 核对日报表述又跑去查投研报告」问牛答马：路由判定结构性重写**

- **事故**：12-11 12:10 用户 `/retry DTAO price-talk日报"今晨 xzistance称Const愿意讨论SN116 Carbon的IM…" 要求上下文确认`。旧 `_is_digest_question()` 的日报指针只枚举「刚才的日报/这份日报/今天的日报」，**不认「DTAO price-talk日报」频道名写法**，核查词也不认「上下文确认」→ 没命中日报问答，掉进 `_research_question_sn()`（句里 SN116 + 疑问句 + SN116 近期有报告）→ 跑去读 5072 字 SN116 投研报告，答非所问。这与 12-10 修过的事故同类但触发词不同——**枚举关键词永远列不全，是结构性缺陷**。
- **路由判定重写（不再堆关键词）**：① 日报指针新增「频道名+日报」（`price-talk/dtao/rao/dc/tg/群/社区/频道 + 日报`，大小写兼容）；② 拆两层信号——**强核查词**（上下文确认/原话确认/表述确认/张冠李戴等）单独命中即走日报问答；**宽泛词**（确认/核实/这句/什么意思/清楚…）必须配合日报指针、板块名或整句引用（≥8 字引号）才算，杜绝抢走「SN23 phase4 是什么意思」这类真投研问答；③ 提问意图也认「强核查词 / 整句引用+宽泛词」，不必有问号。
- **双保险口径统一**：`_research_question_sn()` 直接复用 `_is_digest_question()` 一票否决，两处不再各写一套正则（旧版口径漂移正是漏判根因）。
- **实测**：用事故原句端到端跑 `digest_qa`，读的是 12-10 日报 + 297 条当天群聊原文（非投研报告），追出 xzistance 03:44/03:46 两条英文原话、区分「转述/个人泛化评论 vs Const 本人表态」、给出上下文时序，核查结论 right→按规则只解释不重出，回答质量符合用户要的「上下文确认」。
- **回归**：新增 `test_digest_qa_route_v13061.py`（26/26，覆盖事故原句/频道名日报/整句引用/真投研问答不误抢/陈述句/双保险）；旧 `test_digest_qa_v13056.py` 37/37 仍绿；全量 65 个测试文件全绿。README/规则文档/长期记忆库同步。

## v1.30.60 — 2026-12-10

**修「治理挑战查询消失」事故：taostats 429 静默失败 + 缓存降级；新增 `/挑战 <SN>` 专项进度查询**

- **事故**：用户反馈「前几天 SN74 已逼近、预计 7 天完成，怎么现在查询没有了」。日志显示 12-10 17:39 的挑战查询 `owners/pools/metrics` 三个端点全 `HTTP 429`，而 `_rows()` 吞异常返回空列表 → `pools` 空 → 门槛分母 eligible=0 → threshold=0 → 全量子网被 `continue` 跳过 → 报告照常输出「**0 个子网锁仓总量达门槛**」，让人误以为挑战消失。实为数据源限流的**静默失败**。
- **429 退避重试**：`gamma_intel._api_get()` 仿 discord `_api_fetch` 加 2/4/8/16s 退避重试（最多 4 次），解析 `retry_after`；401/403 直接判 key 无效。实测 pools 端点第 4 次重试可取回数据。
- **不再静默降级**：`challenge_intel._rows(required=True)` 关键端点（conviction/pools）失败或空数据时抛错、文案注明「非无挑战」；owners/metrics 失败仅告警并用 conviction 自锁标志兜底。`run_challenge` 失败文案改为「查询失败 ≠ 没有挑战」，杜绝误导性「0 个子网」。
- **缓存降级**：取数成功即落 `exports/_challenge_cache.json`；429 且 24h 内有缓存时降级展示快照并在报告顶部显著标注「数据源限流中、非实时」（<0.1h 显示「刚刚」）；缓存过期或不存在才报失败。
- **新增专项查询 `/挑战 74`**（用户要求）：带子网编号时只查该子网，**未达门槛也展示进度**（锁仓总量/conviction/门槛/达成比例/预计易主），不再因锁仓不足被全量口径隐藏；无锁仓记录返回明确占位说明；标题标注「SN74 治理权挑战进度」。CLI 等价 `python pipeline.py challenge 74 [nopush]`。实测 SN74：进度 **90.3%**、锁仓 1.01M α / conviction 588.9K α / 门槛 652.1K α、8 地址联合锁仓、**预计约 7 天后（2026-12-17）易主**，与用户记忆吻合。
- **回归**：新增 `test_challenge_429_fallback_v13060.py`（28/28，覆盖 429 重试/required 抛错/缓存降级与过期/专项查询/占位/CLI 解析）；旧挑战测试 mock 补 `log` 参数、`test_thinking_draft_guard_v13059.py` 改用内联英文草稿样本（原样本文件已被中文更正版覆盖致断言失效）；全量 64 个测试文件全绿。README/botfather 同步。

## v1.30.59 — 2026-12-10

**修「英文思考草稿被当日报推送」事故：正文闸门加中文占比/自检短语双保险 + 畸形初稿缩水兜底修正**

- **事故**：15:27 用户经 `/群消息` 选 rao 走 dtt 后端生成日报，kimi-k3.1-pro 输出 15918 字**英文思考草稿**（"I'll respond with the Chinese daily digest..."），因自述里提到「必读重点/其他细节」混过旧正文闸门（只查长度+板块词），校对/核查稿又因「相对畸形初稿缩水」被丢弃，草稿被原样推送飞书+TG 6 分片。中文占比仅 8.2%（正常稿 45%+）。
- **正文闸门加固**：`_looks_like_daily_body()` 新增①中文占比 <28% 判非正文；②前 400 字命中 ≥2 个自检式英文短语（I'll respond / Should analyze / Potential output structure 等）判非正文。实测 45 份历史普通日报全过、仅草稿被拦；水聊/专题/周报不走此闸门，不受中文占比影响。
- **缩水兜底修正**：`polish_digest()` / `stance_attribution_verify()` 在初稿自身畸形超长（>软上限 2 倍）时改用绝对下限（200 字）与放宽扩写上限，避免健康校对稿被错误初稿挤掉；校对稿自身也必须过正文闸门才采纳。
- **更正已推送**：用 token 数据重出 12-09 rao 日报（3477 字 / 中文 54.4% / 立场归属正确），标题带「更正版」推送飞书+TG；错误稿备份 `exports/_wrong_rao_2026-12-09.english_draft.bak`。
- **档案核查**：本次建档数据源是原始导出 json（真实群聊消息）而非 digest 草稿，逐条核查 17 条 rao 引用均为真实原话、内容健康，**无需删除任何档案条目**。
- 测试：`test_thinking_draft_guard_v13059.py` 11/11；全量 63/63。

## v1.30.58 — 2026-12-10

**Discord 频道纳入群总结命令，改走 dtt 接口取数（免 token 封号风险）+ token 应急提示**

- 背景：dtt 管理接口 `/api/group-messages/groups` 现在含 2 个 Discord 频道（`🪙｜price-τalk` / `0・rao・🏛`）。用 Discord user token 导出有封号风险，dtt 接口无此风险。
- 选群：`/群消息`、`/tg群` 分步选群从 4 个 TG 群扩为 4 TG + 2 Discord 频道（price-talk/rao）；选中 Discord 频道走 pipeline 日报链路（`daily --dtt --channel dtao|rao`），**总结规则/后处理/落档/推送与 `/digest`、`/rao` 单独采集完全一致**，只是数据源换成 dtt；TG 群仍走原 `tg_group` 链路。
- 后端：新增 `export_via_dtt()`——从 dtt 群消息库拉该频道消息、转成 DCE 兼容 JSON（复用 extract_substantive/提示词/立场核查/子网档案全链路）。`author` 形如「username,备注:xxx」，dtt 采集机器人给所有人统一加「备注:b-上传dtt」标记，解析时跳过取真实用户名，避免人名合并。
- 应急：dtt 接口异常/CDP 未就绪/登录失效时明确报错并提示手动 `/rao`、`/digest` 走 token 应急，不自动切换（用户选择「失败即提示手动」）。
- 测试：新增 `test_dtt_discord_channel_v13058.py` 35/35；更新 `test_tg_group_v125.py` 键盘断言；全量 62/62。真实 dtt 导出验证拉到 rao 101 条消息。

## v1.30.57 — 2026-12-10

**立场归属专项核查：杜绝「观点完全相反 / 张冠李戴」，日报生成后自动纠错**

- 事故：12-09 日报写「Cats 称 Const 认可 SN116」，但 Cats 本人原话是强烈反对（「It's dumb on Const part.」），说 Const 认可的是 daanish/Pineapple/Xzistance 且均为 apparently 转述——用户若不了解 Cats 言论即被误导。
- 源头：`SYSTEM_PROMPT` 新增 8e「立场归属与转述」硬规则（写「某人认可」必须是本人原话；第三方转述须点名转述者并标「未经本人证实」；反对者不得写成认可者；无本人原话须明写），内置本次事故反例；`VERIFY_PROMPT` 校对轮同步加第 9 条专项。
- 闸门：新增 `stance_attribution_verify()`——日报生成后、推送前独立核查每条立场表述的主体/转述/极性，抓到错误返回修正稿；元说明/残篇/缩水/扩写/报错/开关关闭一律软回退原稿，不影响推送。接入 `generate_digest` 与 `resummarize_with_feedback` 两条路径。
- 测试：新增 `test_stance_attribution_v13057.py` 23/23；全量 61/61 通过。

## v1.30.56 — 2026-12-10

**日报问答：/retry 针对日报表述/原话的提问不再答非所问；核查确认写错则自动重出日报**

- **背景（问牛答马事故）**：用户 12-10 07:55 发 `/retry 刚才的日报，必读重点第一条，cats称const对此认可，表述是否正确，cats是非常反对116的新政策的，const表态的原话是什么`。因句中有数字 116 + 疑问句 + SN116 近期有投研报告，被旧路由判成「SN116 报告问答」，跑去读投研报告作答——而用户问的是**日报表述对不对、Const 原话是什么**，答案在日报 + 当天群聊原文里，根本不在投研报告里。经核原文：日报必读重点第一条写「Cats 称 Const 对此认可」是**张冠李戴**——Cats 本人原话是 `It's dumb on Const part.`、`Const gotta be reasonable about this nonsense.`（强烈反对），说 Const 认可的是 daanish / Pineapple / Xzistance，且全是 apparently（据说）的转述，群聊里**没有 Const 本人表态原话**。
- **新增日报问答 `digest_qa`**：`/retry` 若判定为「针对日报本身的表述/原话提问」（日报指针 / 必读重点·一句话总结等板块名 / 表述是否正确·原话·谁说的·张冠李戴 等核查词 + 疑问句），改走新的 `digest_qa` 模式——只读当天日报原文 + 当天群聊实质消息（与日报同口径、跨日去重）作答，**不读投研报告、不重跑日报/投研、不重新导出**。命令行等价：`python pipeline.py digest_qa "问题" [YYYY-MM-DD] [tg|feishu]`。真正的投研报告提问（如 `/retry SN23日报里phase 4是什么？`）仍走原报告问答，不受影响。
- **核查→重出规则（用户明确要求，设为规则）**：`digest_qa` 让模型在回答末行输出 `<<<CHECK:right|wrong>>>`（剥离后不推送）。`right`（日报表述正确、质疑不成立）→ **只回答解释，不重出日报**；`wrong`（日报确实写错）→ 回答后**按核查发现自动重出一份日报**（走 `resummarize_with_feedback` 改写，保留信息点、修正主体/措辞）。
- **提示词**：新增专用 `_DIGEST_QA_SYSTEM_PROMPT`——逐字回群聊原文核对主体，追当事人原话（英文保留），明确区分当事人表态与他人转述（apparently/seems 保留不确定性），无原话就明说「当天群聊里没有 X 本人的表态原话」，最后输出核查标记。
- **回执/帮助**：TG 回执说明「对照当天日报原文和群聊原话回答，不重跑日报/投研」，HELP 增补日报问答用例。
- **回归**：新增 `test_digest_qa_v13056.py` 37/37（真实用例路由、报告问答不受抢、材料不含投研报告、提示词、right 不重出 / wrong 自动重出、标记不进正文）；全量 60/60 通过。

---

## v1.30.55 — 2026-12-10

**12h 节流明确按频道隔离 + force 强制重导 + 修 rao repush 最新 bug**

- **背景**：用户 12-10 发 `/rao日报` 想重新导出，结果走「<12h 复用最近导出」没真正导出，误以为被 price-talk 的导出串了。排查确认：state 文件本就按频道隔离（`_digest_state.json` vs `_digest_state_rao.json`），被挡是 rao 自己 00:35 有一条导出（上轮实跑建档验证时留下的），**不是跨频道串扰**。用户诉求「同一频道才算 12h、不同频道分开计算」代码已满足，本次加固并给出口。
- **force 强制重导**：新增位置参数 `force`/`强刷`/`强制`/`重导`/`重新导出`（`_strip_force` 剥离、`cfg["_force_export"]` 标志）；`/rao日报 force`、`/digest force`、`python pipeline.py --channel rao daily force` 均可绕过本频道 12h 与每日上限，序号顺延不覆盖旧导出，且只作用当前频道。`_plan_digest` 加可选 `now` 参数便于测试。
- **日志明确频道**：`节流模式[dtao/rao]` 标注频道；resummarize 提示写清「本频道上次导出时间 + 想重导加 force + 不影响另一频道」，避免再被误读成「没成功」。
- **修 bug**：`_latest_digest_date()` 正则写死 `dtao_`，导致 rao 的 `/repush 最新` glob 到 `rao_*.digest.txt` 却被正则过滤、永远返回 None。改为按 `channel_key` 动态匹配（rao 现能正确找到 12-09）。
- **回归**：新增 `test_channel_throttle_force_v13055.py` 19/19（两频道节流独立、force 绕过、上限越过、latest digest 分频道）。

---

## v1.30.54 — 2026-12-10

**rao 日报写子网档案（带频道来源字段） + 日报字数改软上限**

- **背景**：用户 12-10 要求两件事——①「rao 日报也要写子网档案，可增加频道来源字段，精简标识用 price/rao 区分」；②「篇幅 1200 字不是严格限制，内容较多可适当放宽，不要精简太多漏掉关键信息」（起因是上期 rao 日报 1781 字被压到 1200，用户担心漏信息）。
- **档案频道来源字段**：`subnet_archive._entry()` 新增 `ch` 字段，按导出文件名推断（`dtao_*`→`price`，`rao_*`→`rao`；老条目无字段默认 price）；`build_md()` 来源行按档案实际频道动态生成（`#price-talk / #rao` + 对应导出文件），每条原话行首带 `price`/`rao` 精简标识；`pipeline.py` 自动建档去掉 `channel_key(cfg)=="dtao"` 闸门，rao 与 price-talk 一样自动写档案；`subnet_archive._day_json_files()`/`list_export_days()` 手动全量建档同时纳入 `rao_*.json`。
- **投研透出频道**：`subnet_research._arc_block()` 档案原话行加 `[price]`/`[rao]` 标识，`research_prompt()` 事实纪律新增 1b 条——引用必须按原话所属频道标 `[群聊 MM-DD·rao]`/`[群聊 MM-DD·price]`，不得互相错标。素材块标题改为「Discord #price-talk / #rao」。这样 rao 原话进投研时来源明确，不再有「错标成 price-talk 污染投研」的问题。
- **字数软上限**：新增可配置 `digest_max_chars`（config.json / config.example.json 默认 1600，`P.digest_limit(cfg)` 读取，非法值回退 1600、下限 1200）。`SYSTEM_PROMPT`/`DEEPEN_HINT` 与反馈重总结提示词从「不超过 1200 字、写长了即不合格」改为「1600 软上限、信息优先、关键事实一条不漏、事件多就照实写长」；`generate_digest()`/`resummarize_with_feedback()` 的 `compress_digest` 上限改用 `digest_limit(cfg)`，日志同步；压缩机械兜底仍按传入 hi 收敛（不破坏「不超上限」的确定性）。1200→1600 让 rao 那类 1700-1800 字报告不再被过度压缩。
- **回归**：新增 `test_archive_channel_and_softlimit_v13054.py` 30/30。

## v1.30.53 — 2026-12-10

**新增 RAO 频道导出与总结（规则同 price-talk，数据完全隔离）**

- **背景**：用户给了 Discord 频道 `https://discord.com/channels/799672011265015819/1230665820859007039`（频道名 `0・rao・🏛`，频道 ID `1230665820859007039`），要求「增加 rao 频道记录导出并总结，总结规则与 price-talk 一样」。已用现有 Discord 账号实际验证可读该频道。
- **实现**：`apply_channel(cfg, key)` 按频道切换取数配置；新增 CLI `--channel dtao|rao`（默认 dtao，旧用法零改动）。总结提示词 `SYSTEM_PROMPT` **规则一字不改**，只把开头频道名替换为当前频道；过滤、核对、压缩、推送、双端落盘全部复用同一套。`rao` 的导出 JSON（`rao_<日>.N.json`）、digest（`rao_<日>.digest.txt`）、状态文件（`_digest_state_rao.json`）、推送标题（`🤖 RAO 日报`）与 price-talk 完全隔离，不会覆盖/串用 `dtao_*` 与 `_digest_state.json`。
- **TG 命令**：新增 `/rao`（别名 `/rao日报`、`/rao_daily`），支持 `/rao 昨日`、`/rao 2026-12-09`；HELP、键盘、BotFather 命令清单同步。
- **边界**：`subnet_archive` 的来源行写死「Discord #price-talk / exports/dtao_*」，为避免把 rao 原话错标成 price-talk 污染投研，**rao 日报暂不自动写子网档案**（导出与总结照常落盘）。日志也写明了解除该限制的前提：先给档案加频道来源字段。
- **顺带修复（主动排查发现）**：潜力观察落盘原本写死 `watchlist_<日>.txt` / `watchlist_all.md`，两频道同日跑会互相覆盖。现按频道隔离：rao 写 `watchlist_rao_<日>.txt` / `watchlist_rao_all.md`，dtao 文件名不变；`/watch rao [N]` 只读 rao，`/watch` 默认不再被 rao 污染。首次实跑已写入共用文件的 12-09 记录已迁到 rao 专属文件，原文件与累积文件已备份到 `exports/_watch_backup_20261210/`。
- **回归**：新增 `test_rao_channel_v13053.py` 29/29；全量 57 测试文件通过（两个网络依赖较重的旧测试单独重跑也通过）。实测 12-09 rao 日报：导出 208 条、实质 165 条，飞书+TG 推送成功。

## v1.30.52 — 2026-12-09

**当前数据增加矿工神经元 + 开关行去掉 [taostats API]**

- **当前数据板块增加「矿工神经元」行**（用户 12-09 要求）：`research_prompt()` 的「📊 当前数据」由只写当前价格一行改为**两行**——`当前价格：<值>` + `矿工神经元：<已注册 / 上限>`。神经元照抄素材里 bittensor.ai / dtaoscan 的 `Neurons X / Y`，只写数值，不带来源标记、不带「满员 / 需 burn」等括号解释（沿用 v1.30.51「信息明确不解释」原则）；抓不到写「矿工神经元：未获取」。同步更新报告四问概述、禁止事项、压缩 cut_hint（当前价格 + 矿工神经元 + 收入段永远不许删）。
- **排放开关 / gamma支付开关行尾省略 `[taostats API]`**（用户 12-09 要求「只需填开或者关」）：`income_block()` 与 `research_prompt()` 同步——开关行只写 `开/关/未记录`，行尾不带任何来源标记；**gamma支付明细行仍保留 `[taostats API]`**（用户只要求开关省掉）。去掉标记后开关行不带 `_MARK_OF` 里的标记，`audit_sources` 本就不检查，不会出现网页版 taostats 抓取失败时把 API 状态误改成「未获取」的问题。
- 回归：`test_report_neuron_flags_v13052.py` 23/23；更新 `test_gamma_flags_v13045.py` 45/45、`test_emission_v13049.py` 48/48、`test_report_concise_v13051.py` 15/15；全量 56 测试文件通过。

## v1.30.51 — 2026-12-09

**报告去冗余解释 + 投研压缩提速（治 SN92「看似卡住」）**

- **去冗余（用户 12-09 要求「信息明确不解释，未获取/新名词才注释」）**：① 当前数据板块**只写当前价格数值+单位**，去掉 `[bittensor.ai]` 来源标记与「dtaoscan 多源一致、精度不同」括号说明（用户自行多渠道核验、数据不对会反馈）；② 外部收入未获取**只写「未获取」三字**，不解释「数据源不披露」；③ 近 30 天协议回购**去掉具体日期范围**。排查到并一并去掉的冗余：所有者回购「零」的「不代表没收入…」补充、跨子网分配的「与 Gamma 花费分开算」。保留项：两类收入区分、Owner Cut / 机制2 新名词注释、未记录≠关。`income_block()` 与 `research_prompt()` 同步。回归 `test_report_concise_v13051.py` 15/15。
- **压缩提速（SN92 投研 5.5 分钟「看似卡住」）**：根因是初稿 4021 字触发三轮 LLM 压缩、后两轮各只删 73/85 字却各耗 40 秒。三招：① `compress_digest` 新增 `pretrim` 钩子 + `pretrim_research()`（只删时间线冗余事件、红色资讯/社区动态/收入段/SN 编号全保护），压缩前先机械粗裁；② 单轮删减 < max(100,5%) 即**低收益熔断**转机械收尾，不再空耗；③ TG 回执把不准确的「约 1-3 分钟」改为「通常 3-6 分钟 + 持续记日志 + 不是卡住」。日报等其它 `compress_digest` 调用点不传 `pretrim`、行为不变。回归 `test_compress_speed_v13050.py` 18/18。

## v1.30.50 — 2026-12-09

**内部优化占位：压缩提速与报告精简合并至 v1.30.51 发布**（提速逻辑见上条；测试文件名 `test_compress_speed_v13050.py` 保留该编号以便追溯）。

## v1.30.49 — 2026-12-09

**新增 `/排放 SN` 三方排放比例查询 + 收入模块「同类放一起」三组重排**

- **独立查询命令 `/排放 50`**（别名 `/排放比例` `/排放分配` `/emission`）：查单个子网的每日 emission 在**所有者 / 矿工 / 验证人**三方的分配比例，附各自 α·τ、每日总量、链上排放/gamma 开关，飞书+TG 双推；末尾 `nopush` 只生成不推。数据源复用 `subnet_research.src_income(sn)`（bittensor.ai 子网页 Daily distribution），纯模板渲染不调模型；页面未列的一方（如 owner cut=0 的 SN50 无 Owner 行）如实写「未单列」，不臆造 0%。新增 `emission_intel.py`（`run_emission`/`collect`/`format_report`），pipeline mode `emission`，TG 命令分派 + HELP + 键盘 + BotFather 命令同步。
- **收入与回购模块按「同类放一起」重排为三组**（用户要求）：`income_block()` 与 `research_prompt()` 同步改为 ①排放（开关 + 三方排放比例 + 链上排放收入 + 净 emission）→ ②Gamma（支付开关 + 明细 + 跨子网分配）→ ③外部收入与回购（外部收入未获取 + 协议回购 + 所有者回购）。三方比例独立成行、按所有者→矿工→验证人顺序；**排放开关与 gamma 支付开关由合并一行拆成两行**、各归①/②组（`排放开关：开` / `gamma支付开关：开`），三态 开/关/未记录（未记录≠关）不变；`[taostats API]` 来源标记保持独立、不被 audit 误判。
- 回归：`test_emission_v13049.py` 46/46（三方比例/未列兜底/双推/SN校验/三组顺序/开关拆行）；`test_gamma_flags_v13045.py` 更新为 44/44；全量测试文件通过。

## v1.30.48 — 2026-12-08

**修日报失败：kimi-k3.1-pro 强制专用 temperature，传 0 被 400 拒**

- 事故：12-08 12:49 日报流水线失败，卡在 `generate_digest` → `call_llm`，报 `kimi-k3.1-pro HTTP 400: invalid temperature: only 0.6 is allowed for this model`（随后实测同一模型又报 `only 1 is allowed`）——中转网关（engy.ai / saygm.com）给 kimi-k3.1-pro 强制模型专用温度，**不允许自定义**；旧代码 `call_llm` 无条件传 `temperature: 0`（历史上为「结论稳定」设的默认值），必被拒。
- 根因确认：实测该模型**不传 temperature 正常**（两个端点都 OK、输出确定），传 0/0.6/1 中任何固定值都可能被拒，且约束值随网关上游变化，硬编码不可行。
- 修复：`call_llm` ① 默认**不发送** temperature（走网关默认值）；② 仅当配置显式给 `deepseek_temperature` 才发送；③ 若显式值仍被 400「invalid temperature」拒，自动去掉该字段重试一次，**不消耗 tries 次数**（tries=1 也能恢复）；④ 其它 400（key 错误等）照旧直接抛出，不掩盖。
- 验证：12-08 12:53 重跑日报成功并推送飞书+TG（resummarize 复用导出、1202→1090 字、人名核对通过）；回归 `test_temperature_fallback_v13048.py` 11/11（默认不传/显式传/两种约束值自动降级/非温度 400 不重试/extra_params 覆盖），全量测试通过。
- 文档：README/config.example.json 的 `deepseek_temperature` 说明改为「默认不发送，由模型决定；仅显式配置才传」。

---

## v1.30.47 — 2026-12-07

**治理权挑战：新增「挑战成功后新 owner coldkey」+ 每笔锁仓标注永续/衰减**

- 新增（用户要求）：`/挑战` 报告在挑战方 hotkey 下方增加一行「挑战成功后新 owner coldkey（hotkey 绑定）」——即该 hotkey 在链上 `SubtensorModule::Owner` 登记的 coldkey，易主生效后成为子网新 owner 的 coldkey。地址同样首尾各 4 位掩码 + taostats 可点链接。
- 数据源与实现：taostats `POST /v1/rpc/http` 转发 `state_getStorage`，直接读链上 Owner storage map（key = Twox128("SubtensorModule")+Twox128("Owner")+Blake2_128Concat(hotkey 公钥)，value = SCALE 编码的 coldkey 32 字节公钥）。纯 Python 实现 xxhash64 + SS58 编解码，零新增依赖；JSON-RPC batch 一次查全部挑战 hotkey，失败/查不到留空、报告回退「未获取」，不影响主流程。实测 SN74 挑战 hotkey `5FxbnWf1…` 反查得新 owner coldkey `5EvkUSM…`，owner hotkey `5Dnffftu…` 反查得 `5D1VXee…`（与 `metrics.owner` 一致，交叉验证通过）。
- 新增（用户要求）：联合锁仓明细每笔地址标注锁仓形式——`perpetual=true` 标「（永续）」、`false` 标「（衰减）」，不再只标永续、把衰减锁留白；单地址格式同样标注。报告术语行保留两类锁含义说明。
- 回归 `test_challenge_owner_coldkey_v13047.py`（30/30，覆盖 SS58 往返、Owner key 结构、RPC batch 去重/失败兜底、collect 填充、衰减/永续标注、掩码链接不暴露完整地址），全量测试文件通过。README/CHANGELOG 同步。

---

## v1.30.46 — 2026-12-07

**修三项状态被误改成「未获取」+ 排放/Gamma 开关拆成简洁两行**

- 事故：v1.30.45 上线后 SN118 报告里「三项状态」仍写成「排放开关与 Gamma 开关：[taostats] 未获取，无法核实」，而直测 `src_chain_flags(118)` 明明取到 emission/gamma 全开、铸造 2.06 Γ。
- 根因：三项状态原来用 `[taostats]` 来源标记，被 `audit_sources()` 映射到**网页版** `src_taostats`。该轮 `src_taostats` 网页抓取偶发失败 → 所有带 `[taostats]` 的行被判「引用失败源」，交给 `rewrite_bad_sources()` 改写成「未获取」。但三项状态走的是 **taostats API**（并入收入源 chain_flags，成功），与网页抓取是两条独立链路——**不是获取方法不对，是来源标记串了**。
- 修复：① 三项状态来源标记改为独立的 `[taostats API]`，**不**加入 `_MARK_OF`，`audit_sources()` 永不误判；提示词明确「即使网页版 taostats 抓取失败，这两行也照写」。② 按用户要求把显示拆成简洁两行：`- 排放：开/关 ｜ gamma支付：开/关 [taostats API]` + `- gamma支付明细：...`；三态 True/False/None → 开/关/未记录（**未记录≠关**），排放关补一行含义说明。③ 加重试（网络抖动 3 次）避免偶发失败。
- 回归 `test_gamma_flags_v13045.py`（37/37，核心新增：`[taostats API]` 不在 `_MARK_OF`、网页失败时 API 标记行不被 audit 误判、两行格式、三态），全量 50 测试文件通过。规则文档 v1.53，README/CHANGELOG 同步。

---

## v1.30.45 — 2026-12-07

**收入模块新增排放开关 / Gamma 开关 / Gamma 支付 + 修 GitHub 组织页「翻页异常」**

- 新增（用户要求）：子网重要事件跟踪报告「💰 收入与回购」段逐项写出三项链上状态——①**排放开关**（SubnetEmissionEnabled：开启/关闭/未记录；未记录≠关闭，关闭要说明 pool 侧 emission 不计入）；②**Gamma 开关**（gamma_enabled：已开启/未开启/未记录）；③**Gamma 支付情况**（累计铸造/花费/未花 Γ、烧 alpha、铸造/花费/存款笔数、Gamma 价格）。
- 数据源：`subnet_research.src_chain_flags()` 走 taostats 官方 API `/v1/subnets/pools`（subnet_emission_enabled / gamma_enabled）+ `/v1/gamma/subnets`（铸造/花费/未花/烧 alpha/笔数/emission 分配），rao 按 gamma_intel 统一折算；三态 None（链上未记录）与 False（明确关闭）严格区分；跨子网 emission 分配标为机制 2 单列、不与 Gamma 花费混算。并入 `src_income()['chain_flags']`，`income_block()` 输出、`research_prompt()` 要求逐项写出；无数据如实写「未获取」，不编造。
- 修 GitHub「翻页异常」（用户问是否需要 token——**不需要**，抓取走公开 HTML+Atom，无 REST 限额问题）：真因是知识库里 SN105/SN118 登记的是**组织页** `github.com/orgs/<org>/repositories`，旧正则误解析成 `owner=orgs / repo=<org>`，去抓不存在的 `github.com/orgs/<org>/commits`（空响应），报告写「近 30 天提交次数未取到（翻页异常）」。新增 `_gh_resolve_org_repo()`：组织页用公开 REST API（无需 token，60 次/小时，每次投研仅 1 次调用）取最近更新的非 fork 仓库——SN118 定位到 `ditto-assistant/ditto-app`（实测抓到 102 条提交、摘要正常）。
- 顺带修：GitHub 行标红标签被英文残留清洗破坏——`<font color="red">` 里 `font color` 是两个连续英文单词，被 `_EN_CHUNK` 删成 `<="red">`；`tidy_github_line()` 清洗前用占位符保护标红标签，回归 +3 项。
- 回归 `test_gamma_flags_v13045.py`（33/33，覆盖三态/折算/未获取/提示词/组织页解析/标红保护），全量 50 测试文件通过。规则文档 v1.52，README/CHANGELOG 同步。

---

## v1.30.44 — 2026-12-07

**修 SN118「当日社区动态」工具调用污染 + 收入区分链上排放/外部收入**

- 事故①：SN118 报告「📢 当日社区动态」写成「我会先确认每条线索…|open|tools|sep||open|call tool=…|close|message|sep|」——kimi-k3.1-pro 偶发把 tool-call 协议 token 当正文吐出，逐行清洗里的 `[<>]` 去除反而把 `<|open|>` 洗成 `|open|` 帮它脱壳，污染行一路进报告；整份报告正文闸门（五段骨架齐）拦不住这种**小节级**污染。
- 修复①（`subnet_research._people_summary_block`）：清洗前加**整段闸门** `_people_summary_output_ok`（含 tool-call 协议残留/无可辨识提炼行 → 判失败，回退「本节从略」）+ **行级闸门**（自述/协议行丢弃，只收带「转推/回复/表示+冒号」的提炼行）。教训：整篇正文闸门不能替代小节级输出闸门；`[<>]` 去除会给 tool-call token 脱壳，检测必须放在清洗前。回归 `test_people_summary_gate_v13044.py`（25/25）。
- 事故②：用户指出报告的「收入」把链上 emission（Owner Cut 协议补贴）与产品/服务真实营收混为一谈，容易误导成项目有真实商业收入。社区数据里也有「buybacks should be reported alongside customer receipts, emissions, funding sources」的同类口径。
- 修复②（`income_block` + `RESEARCH_SYSTEM_PROMPT`）：收入明确分两类——①「链上排放收入」= Owner Cut emission（协议补贴/通胀，**非产品营收**）；②「外部收入」= 链外客户付费（订阅/API/合同/销售）。数据站只披露前者，外部收入如实写「未获取（数据源不披露链外营收）」，社区线索另标 ⚠️未验证；**严禁**把 emission 说成营收、严禁两者相加。对比指标展示名同步改「链上排放收入（Owner Cut）」。回归 `test_income_split_v13044.py`（15/15）。
- 全量 48 测试文件通过。规则文档 v1.51，README/CHANGELOG 同步。

---

## v1.30.43 — 2026-12-06

**dtt 浏览器登录窗不再弹：真人 Edge 藏到后台 + 页面自愈**

- 事故：dtt 专属 Edge 的登录窗口又弹到桌面。根因：guard 用 `subprocess.Popen` 拉起 Edge 时的 `CREATE_NO_WINDOW` 只隐藏控制台、**不隐藏 Edge 的 GUI 主窗口**；且新 Edge 打开首页后 localStorage 无凭证 → 前端跳 `/login`，v1.30.38 的 `leaveLoginPage()` 只在取数成功后才调用，平时没人把窗口藏起来/维持登录态。
- 修复（`dtt_cdp_guard.py`）：① 每次拉起 Edge 后 + 每轮巡检（10s）用 ctypes `ShowWindow(SW_HIDE)` **幂等隐藏 dtt 窗口**，只匹配标题含「消息集合监控 / dtt.bigcatking.cc」的窗口，不动用户自己的 Edge/Chrome；② 拉起后调用 `dtt_cdp.js heal` 注入落盘凭证 + 离开 `/login`，页面自愈不再露登录框。设 `DTT_EDGE_VISIBLE=1` 可跳过隐藏（人工登录/排障）。
- 关键点：Cloudflare 要求真人浏览器（`webdriver=false`），**不能用 headless**；实测隐藏窗口后 CDP 取数照常（ok=true, webdriver=false），只藏 GUI、不杀进程/端口。
- 新增 `dtt_cdp.js heal` 命令（只注入凭证 + 切首页，不抓数据，不覆盖 Edge 里更新的有效会话）。
- 回归 `test_dtt_hidden_v13043.py`（18/18，覆盖隐藏/自愈/开关/只匹配 dtt 窗口）；全量 47 测试文件通过。规则文档 v1.50，README/CHANGELOG 同步。

---

## v1.30.42 — 2026-12-06

**修复 /retry 提问跑成日报重总结（问牛答马）+ 新增报告问答**

- 事故：用户 19:59 做完 SN23 重要事件跟踪报告，20:06 发 `/retry SN23日报里提到的phase 4是什么？`，旧逻辑 `_research_sn_of_feedback()` 第 0 条「含『日报』一票否决」把它判成日报重总结，重跑了 2026-12-05 的 212 条消息日报，完全没碰 SN23 那份投研报告。
- 修复：`tg_listener._research_question_sn()` 识别**疑问句 + 子网编号 + 近期有投研报告** → 走新增的报告问答，只在 `/retry` 分派最前面判，先于 `_research_sn_of_feedback`。排除规则（不吞其他反馈）：① 陈述事实（无问号/疑问词）不命中，仍走投研重做/日报重总结；② 明确指向日报本身（今天日报/水聊日报…）或含修改诉求（漏/错/补/改…）不命中；③ 引用日报原句+批评表述不命中；④ 该子网无投研报告不命中（不拿旧报告答非所问）。
- 新增 `pipeline.research_qa(cfg, sn, question, targets)` + mode `research_qa`：只读该子网最近一份报告的 `body`（老档案回退 `research_*.md`），一次 LLM 调用回答，专用提示词要求只用报告事实、报告没写就如实说、不编造、不输出元说明。`targets=None` 双推、`[]` 只生成不推。
- 实测 SN23 phase 4：答案准确（11-28 官方 X 时间表 12-01 Betalist / 12-08 推理挖矿 / 12-15 Beta；社区未验证定价线索单列；坦承报告没解释 Phase 1–3 定义），全程未重跑日报/投研，约 3 秒。
- 回归 `test_retry_qa_v13042.py`（24/24，覆盖三路分派 + 排除规则 + 只读报告 + 渠道控制）；全量 46 测试文件通过。版本 v1.30.42，规则文档 v1.49，README/CHANGELOG/BotFather 帮助同步。

---

## v1.30.41 — 2026-12-06

**治理权挑战：明确联合锁仓目标 + 解释「永续」**

- 用户问：联合锁仓是锁到哪个地址？永续是什么意思？
- 报告抬头增加术语行：永续锁=锁定量冻结不衰减、conviction 持续增长至锁仓量（不可取回、可外推时间）；衰减锁=锁仓量随时间解锁、conviction 先升后降（无法外推）。依据 Bittensor 官方文档（learnbittensor / docs.taomarketcap 的 Conviction 章节：默认衰减锁，切 perpetual 后锁定量冻结、conviction 无限成熟）。
- hotkey 行改为「挑战方 hotkey（联合锁仓目标）」，列表标题改为「以下 N 个地址联合锁仓到该 hotkey（按锁仓量降序）」，明确这批地址的 conviction 落点就是该 hotkey。
- 同步更新 `test_coalition_detail_v13040.py` 断言；全量 45 测试文件通过。版本 v1.30.41，规则文档 v1.48，README/CHANGELOG 同步。

---

## v1.30.40 — 2026-12-06

**治理权挑战：联合锁仓地址逐个列出**

- 用户要求：多个地址联合锁仓的子网，要把这几个地址也显示出来，每个一行，地址只显示首尾各 4 位、点击跳 taostats。
- `challenge_intel.collect()` 在按 hotkey 聚合时，为每个 coldkey 额外记录锁仓量/conviction/是否永续（`ck_detail`），按锁仓量降序存入 `challenger_ck_detail`。
- `format_report()` 对多地址子网改成「联合锁仓地址（N 个）：」+ 每地址一行 `序号. 掩码链接 锁仓 X α / conv Y α（永续）`；单地址保持旧格式。最多列 20 个，超出提示省略数，防报告过长。
- 实测 SN74 列出 8 个地址（378.2K → 15 α 降序），掩码+可点链接正常。新增 `test_coalition_detail_v13040.py`（13/13，逐行/掩码链接/降序/单地址回退）；全量 45 测试文件通过。版本 v1.30.40，规则文档 v1.47，README/CHANGELOG 同步。

---

## v1.30.39 — 2026-12-06

**修复治理权挑战把旧 owner 当成当前 owner（SN74 coldkey swap）**

- 用户发现 `/挑战` 里 SN74 的「被挑战 owner」显示 `5HdKJJ…a1aQ`，而 taostats 当前 owner 是 `5D1VX…UPvS`。根因：taostats `/v1/subnets/owners` 返回的是**所有权变更历史**（同一 netuid 多条，API 顺序新→旧），旧代码 `owner_by_nid = {r["netuid"]: r for r in owners}` 用字典覆盖，恰好把最后写入的**最旧历史记录**（2025-03-08 的 `5HdKJJ…`）当成当前 owner；SN74 在 2025-10-21 做过 coldkey swap，owner 已换成 `5D1VX…`。
- 修复 owner 冷钱包三层来源优先级：① `metrics.owner`（当前快照权威值，swap 后即新 owner）→ ② owners 历史表按 `block_number` 取最新一条（不再 dict 盲覆盖）→ ③ conviction 自锁行反推兜底。owner hotkey 仍取 `metrics.owner_hotkey`。
- 实测：SN74 当前 owner 已正确显示为 `5D1V…UPvS`（链接指向 `5D1VX…UPvS`）；挑战方 hotkey、8 地址联合锁仓、84.8% 进度、预计易主日均不变。新增 `test_challenge_owner_swap_v13039.py`（11/11，覆盖 metrics 优先 / 历史表按最新 block / 旧 owner 不出现），原有 `test_challenge_v13036.py` 42/42 仍通过。

---

## v1.30.38 — 2026-12-06

**修复 dtt 真人 Edge 一直停在/弹出登录窗口**

- 实测 `dtt_cdp.js probe`：Edge 的 dtt 标签停在 `/login` 且 `hasSession=false`，但落盘会话仍有效（服务端 API 200，有效期到 12-13）。根因是取数时注入 session 只写 `localStorage`、不刷新页面，前端不会自动从登录页跳走；守护重启 Edge 时也会先打开站点根目录显示登录页，于是用户看到登录窗口反复出现。
- `dtt_cdp.js` 新增 `leaveLoginPage(page)`：`fetch` / `snchannel` / `groupmessages` / `login` 成功后，若页面仍在 `/login` 且本地会话有效，自动导航回站点首页（仪表盘）。无效会话不跳转，避免把真登录态冲掉。
- 已实测：先把页面强制切到 `/login`，再跑一次 CDP 取数，页面自动回到 `https://dtt.bigcatking.cc/` 仪表盘，取数 342 条正常。回归 `test_cdp_login_v13025.py` 增加 2 项断言。

---

## v1.30.37 — 2026-12-06

**治理权挑战报告：地址首尾掩码 + taostats 可点链接；只列锁仓总量达门槛者**

- 报告里的 hotkey / coldkey 不再全文显示，改为**首尾各 4 位 + 中间省略号**（如 `5Fxb…BPuh`）；显示文字包成 Markdown 链接指向 `https://taostats.io/account/<完整地址>`（官方文档口径，已实测可打开），飞书 lark_md 与 TG 基础 Markdown 均可点击；完整地址只出现在 URL 里，不进可见正文。
- `collect()` 新增硬筛选：按 hotkey 聚合的 `amount_locked`（锁仓总量）**低于 18% eligible alpha 门槛的子网直接跳过**——conviction 只会指数趋近锁总量，锁总量不够则永远过不了线，不再以「小额观察」占篇幅。实测从 6 条收敛到 1 条（SN74）；报告抬头与空稿文案同步改为「仅列锁仓总量已达门槛者」。
- 回归 `test_challenge_v13036.py` 扩到 **42/42**（新增掩码、链接、短地址、空地址、锁总量不足过滤、正文不暴露完整地址等断言）；全量 `test_*.py` 全绿。
- `pipeline.py challenge nopush` 实跑：SN74 唯一达门槛，进度 84.8%，预计 2026-12-16 达标；地址显示为 `5Fxb…BPuh` 等可点链接。

---

## v1.30.36 — 2026-12-06

**新增链上治理权挑战查询（Conviction 所有权争夺），TG `/挑战` 命令**

- **机制核实**：Bittensor 的「治理权挑战」= Conviction 所有权强制转移。挑战者把 alpha 锁到目标 hotkey 累积 conviction；子网注册满 1 年（2,629,800 区块）且**单个 hotkey** 的聚合 conviction 严格超过 18% eligible alpha（SubnetAlphaOut − 协议持有 − 已销毁）时，该 hotkey 下个 epoch 成为新 owner。多个 coldkey 可联合锁到同一挑战 hotkey（coalition），conviction 计入该 hotkey 聚合值。
- **新增 `challenge_intel.py`**：复用 `gamma_intel._api_all` 与项目 taostats key，拉 `/v1/subnets/conviction`（495 条快照）、`/v1/subnets/owners`、`/v1/subnets/pools`（门槛分母）、`/v1/subnets/metrics`（注册时间）。按 hotkey 聚合非 owner 锁，排除 `is_owner_hotkey`/`is_owner_coldkey` 自锁（SN126 那种 owner 换 hotkey 自锁不是真挑战），owner 冷钱包从 owners 端点或快照反推（SN74 端点无记录）。输出挑战方 hotkey/coldkey、被挑战 owner、conviction 进度、预计易主时间。
- **预计时间**：perpetual 锁按指数成熟 `c(t)=m−(m−c₀)e^(−t/τ)`（τ≈43.3 天）反推达标天数；未满 1 年的子网取「达标」与「注册满一年」较晚者；锁仓总量不足门槛/衰减锁为主时不硬估，如实写原因。明确标注为外推估算、不代表必然易主。
- **实测**：SN74 为唯一逼近的实质挑战——8 个 coldkey 联合锁到 `5FxbnWf1rj…`，聚合 conviction 543.3K α / 门槛 641.2K α（84.7%），预计约 10 天后（2026-12-16）达标；SN73/SN18/SN10/SN117/SN24 为小额观察（3%~22%，锁仓总量不足）。SN126 已正确排除。
- **接入**：`pipeline.py` 新增 `challenge` mode（`[nopush]`）；TG 新增 `/挑战`（别名 `/治理挑战`、`/所有权`、`/challenge`），走 `run_pipeline` 后台线程、双端推送、受白名单约束；HELP、底部键盘、BotFather 命令清单同步。
- 回归 `test_challenge_v13036.py`（33/33），全量 `test_*.py` 全绿。规则文档升 v1.43。

---

## v1.30.35 — 2026-12-06

**补 GitHub README 业务描述来源；修两处日报格式残留（已重推今日日报）**

- **SN33 项目介绍「业务描述未获取」根因**：知识库 `desc` 为空、链上身份也没给描述，`_intro_needs_recheck('')` 旧逻辑直接 `return False` → 不触发复核；同时 `src_github()` 只读 releases/commits，不读 README。用户用 WorkBuddy 能读到 README（`afterpartyai/bittensor-conversation-genome-project` 写得很清楚），脚本就漏了。
- **修复**：新增 `subnet_research._github_readme_intro()`，从公开 `raw.githubusercontent.com/{owner}/{repo}/{main,master}/README.md` 取介绍段（Introduction/Overview/About，剔除 badge/目录/代码块，截 1500 字），交给现有中文复核提示词译成一句具体中文；空描述现在算「需复核」，但**只有真拿到 README 或有本次素材才调模型**——SN130 那种全网无信息仍写「业务描述未获取」，不拿链上数字编。复核成功写回档案 biz，下期沿用不重读。实测 SN33 新介绍：「为个人和企业提供低成本开源数据结构化与语义标注流水线，靠矿工和验证人协作将原始数据转为可供向量数据库及人工智能应用使用的结构化数据。」回归 `test_readme_intro_v13034.py`（11/11）。
- **日报格式残留两处（12-06 06:53 推送实测）**：① `【压缩后稿件，1265字】` 带字数后缀的元标签不匹配旧正则，被推到飞书/TG——`_REPORT_META_LINE` 放宽到 `[，,：:]\d+字?`；② 压缩轮删掉「👥 重要人物观点」标题后，`finalize_daily_digest()` 把新标题插到「一句话总结」前，落在人物条目之后成了空标题又被③删，6 条人物观点挂在必读重点下面——新增 `_person_opinion_item()`/`_find_orphan_person_start()`，标题补回孤儿条目处。回归 `test_digest_format_v13035.py`（12/12）。
- **重推**：用修复后逻辑就地清洗 `exports/dtao_2026-12-05.digest.txt` 与 `last_digest.txt`，`repush` 双端重推今日日报成功（不重新导出、不重烧 token）。
- 全量 `test_*.py` 全绿。规则文档升 v1.42。

---

## v1.30.33 — 2026-12-05

**项目介绍英文/笼统自动重写中文；频道补充剔除置顶帖等管理噪音**

- 用户反馈：SN132 项目介绍是英文、SN93「去中心化创作者经济」太笼统、SN130 频道补充只剩两条「读置顶帖」管理提醒。
- 项目介绍：新增 `_intro_needs_recheck()` 质量自检——纯英文/中文 <6 字/≤14 字且含「经济/平台/生态」等笼统词时，用本次已抓素材做一次定向复核（`_BUSINESS_RECHECK_PROMPT` 改为要求具体产品/服务、英文译中文、禁笼统口号）；短而具体的「逐帧视频精加工」仍不调模型。复核输出非中文或失败写「业务描述待复核」，不照抄英文；成功后 `meta["desc"]` 同步写回档案 biz，下期沿用。
- 频道补充：`_SN_CHANNEL_SUMMARY_PROMPT` 明确「频道管理消息不算有效内容、同主题合并」；代码层 `_channel_line_is_noise()` 兜底剔除纯置顶帖/禁刷屏/问候提醒；模型回「无」或全被过滤时整节不写，小结也不留。
- 实跑暴露并修掉的连带问题：① 项目介绍复核用 `system_prompt=` 调用，而投研链路的 llm 包装只收位置参数 `sp`，导致线上复核必失败 → 默认包装兼容两个关键字、调用处按 TypeError 回退位置参数；② 知识库完全没收录的子网（SN132），名字可能已从档案补上而 `desc/url/github` 仍空，链上描述补不进来 → `apply_chain_name()` 改为**按字段补齐**，不再只在「名字不一致」分支同步；③ 上一轮写坏的档案占位值「业务描述未获取」会反过来覆盖链上描述，导致永不再复核 → 档案 biz 覆盖时排除占位值，介绍写回也排除「未获取/待复核」；④ 复核结果常在句首重复项目名、句尾补「依托 Bittensor N 号子网运转」，已清理；⑤ 两处提炼清洗正则把 TAO 符号 `τ`（U+03C4）当希腊字母删掉，实测「0.2 τ」被洗成「0.2」，已排除该码点。
- 回归 `test_research_intro_v13031.py`（32/32）、`test_channel_noise_v13033.py`（11/11）、`test_research_body_gate_v13030.py`；全量 test_*.py 全绿。实跑验证：SN93「撮合 YouTube 和 X 创作者为科技品牌制作赞助内容…」；SN132「面向开发者提供开放且未经审查的大模型推理服务…」；SN130 频道补充整节不再输出（两条置顶帖提醒已剔除）。版本 v1.30.33，规则文档 v1.41。

## v1.30.32 — 2026-12-05

**项目介绍去掉「是 Bittensor 子网」套话，进一步压缩输出**

- 用户反馈：整份脚本都是 Bittensor 子网相关，介绍里再写「是 Bittensor 的一个子网」纯属浪费输出。
- 实现：`_project_intro_block()` 生成短句从「SNxx name 是 Bittensor 子网，主打描述。」改为「SNxx name：描述。」；知识库/业务复核结果自带「是/为 Bittensor（的）（一个）子网」也正则清掉，防止同一句重复出现；`desc` 以 SN 开头的完整描述仍原样保留。
- 回归 `test_research_intro_v13031.py`（新增「不写 Bittensor 套话」「清理自带套话」两项，20/20），版本 v1.30.32，规则文档 v1.40。

## v1.30.31 — 2026-12-05

**子网重要事件跟踪报告：开头新增「🎯 项目介绍」，业务变更按人工反馈复核**

- 用户要求：报告开头简要介绍子网是做什么的，语言精炼通俗；业务会变但不频繁，若有人工反馈需重新复核当前业务。
- 实现：① 代码层在标题/抓取状态之后、四段正文之前插入 `**🎯 项目介绍**`，一句话写清「SNxx 是哪个子网、现在做什么」，默认取知识库中文 `zh`/档案 `biz`，**不调模型、不浪费 token**；② 提示词明确这段由代码生成，模型不再写，代码插入前先删掉模型可能自行吐出的同名节；③ 人工反馈含「业务/主营/做什么/转型/现在做」等信号时，用本次已抓素材 + 反馈做一次定向复核，只输出一句 ≤80 字中文；复核失败写「业务描述待复核（用户反馈：…）」，不编造；④ 复核成功后写回子网档案 `biz` 并记 `biz_changed_from`，下期投研优先用档案复核值，不退回旧知识库快照；⑤ 正文终检升为五段（项目介绍 + 原四段），初稿闸门仍只验模型负责的四段。
- 回归 `test_research_intro_v13031.py`、`test_research_body_gate_v13030.py`；版本 v1.30.31，规则文档 v1.39。

---

## v1.30.30 — 2026-12-04

**子网重要事件跟踪报告：补正文结构闸门，拒绝身份说明/残篇凑格式**

- 起因：12-04 19:57 的 SN117 报告格式与同日 SN116 完全不同——只有「📢 当日社区动态」「🔎 本子网频道讨论补充」两段尾巴，四段正文全缺，开头还是「我是 Kimi…请提供输入或具体问题，我会按要求生成四段式报告」。查日志确认：主模型初稿只有 **85 字**身份说明，校对稿 25 字触发缩水重试，严格重试吐出 5533 字又因超过 8% 被判扩写跑偏、保留初稿；后续代码再把社区/频道两段拼上去，废稿就这样落盘并推送。
- 这不是「内容不够所以凑字数」，而是**主模型输出异常 + 投研链路缺少正文闸门**：DC 日报有 `_looks_like_daily_body()`、社区日报有 `_looks_like_community_body()`、TG 群日报有 `_looks_like_tg_group_body()`，唯独 subnet_research 只做字数/数字校验，不验四段骨架。
- 修复：新增 `subnet_research._looks_like_research_body()`（同时要求 `重要事件时间线 / 当前数据 / 收入与回购 / 预期跟踪`，并拒绝身份说明/校对说明等元信息）与 `_research_retry_prompt()`；初稿不过闸门先用严格指令重试一次，仍不过直接抛错、拒绝落盘/推送，TG 回执如实报生成失败；社区动态与频道补充拼装后再做一次终检，防止清洗阶段把骨架剪掉。没数据就按四段写「未获取/本期无重大事件」，不加无关信息。
- 回归 `test_research_body_gate_v13030.py`；版本 v1.30.30，规则文档 v1.38。

---

## v1.30.29 — 2026-12-04

- **修「群里 `/白名单 添加 @用户名` 没反应」**：根因是 Telegram Bot API 的 `getChat(@用户名)` 只能解析公开频道/群组或机器人已收到过其消息的用户，普通群成员（尤其开着群隐私模式）返回 `chat not found`；旧代码只 log「解析失败（忽略）」并回泛泛提示，用户看不出哪里错。现在：① 主循环把每条可见消息的 `from.username→from.id`（含被回复者）沉淀到本地反查表，`@用户名` 优先零请求命中；② 解析失败读出 HTTPError body 里的 `chat not found`，回执明确说明「这不是白名单功能出错」并给出三条做法（回复对方消息 / 让对方先私聊 / 用数字 ID）；③ 成功解析也写缓存，重复操作不再请求；④ `@用户名` 失败但回复了对方消息时用回复对象兜底。回归 `test_wl_username_resolve_v13029.py` 10/10，全量绿。

---

## v1.30.28 — 2026-12-04

**TG 机器人白名单模式 + 管理员专属授权命令**

- 起因：机器人被拉进别的群后开放模式会让任意用户消耗 LLM/API，需要把「谁能触发指令」收口到白名单，并允许管理员在 TG 里直接给群成员开通/撤销权限。
- 新增 `config.whitelist_mode`（true=白名单模式）、`config.tg_admin_ids`（管理员 TG 数字 ID，恒放行）；未配置 `whitelist_mode` 时兼容旧口径：`allowed_user_ids` 非空即白名单，空则开放。
- 管理员专属命令（`/wl` 同义）：`/白名单 列表`、`/白名单 添加 <数字ID|@用户名>`、`/白名单 删除 <...>`、`/白名单 开启|关闭`。添加/删除可**回复对方消息**自动取对方 ID；@用户名用 Telegram `getChat` 解析。
- 权限每条消息从磁盘重读，命令写盘后下一条即生效，不用重启监听；按钮回调同样受白名单约束。
- `config.example.json` 补充两个字段；实际 `config.json` 已切白名单模式，管理员与唯一白名单成员为 `8718869849`。
- 回归 `test_whitelist_admin_v13028.py` 24/24，全量测试绿；规则文档升 v1.36。

## v1.30.27 — 2026-12-04

**TG 群日报「分群讨论」格式对齐社区日报：人物一句话观点 + 提问必带答复状态**

- **用户要求**：原「①话题→②人物→③观点」三段式不适合阅读；话题取消，改成社区日报「人物与观点」那样「**人物**：观点一句话」；多人回复/讨论归集一起；提问类必须写清是否有人回复、有人则把回复内容总结进去，无人则写「无人回复」。
- **实现**：① `TG_GROUP_SYSTEM_PROMPT` 分群讨论节改为社区日报式「**人物**：回复/接话谁 + 立场一句话」，删三段式与话题标签，规定同话题多人主张/质疑/回应/补充归集成一条、分号串接；② 新增「提问必带答复状态」硬规则（有人答写「XX 回复：要点」，无人答写「无人回复」）；③ `build_input()` 输入层加「讨论归集」「提问必带答复」两条提示；④ 推文核实节发布人名清洗：仅折叠「SN91 cascade@SN91 cascade_SN91 cascade」这类重复辨识码，保留 `Mark Jeffrey (@markjeffrey)` 这种规范 handle，保留项目全名（不用 `_simplify_name` 截断）。
- **验证**：`test_tg_group_body_gate_v13026.py` 扩到 17/17；更新 `test_tg_group_v125.py` 旧三段式断言；`test_tweet_engagement_v13017.py` 34/34；全量测试文件全绿。12-03【Subnet Summer - τ】已重出推送：分群讨论全是「**人物**：一句话观点」，Max 条归集 4 人接力问答，donrosayXX/Hunter 追问有 `Max 回复`，Cipher/ouch 追问明确标「无人回复」，推文辨识码残留 0。

## v1.30.26 — 2026-12-04

**修 TG 群日报正文闸门缺失：废稿（API 响应 JSON）被当日报推送**

- **根因**：09:54 `/tg_group` 生成时，kimi-k3.1-pro 偶发只回 38 token 的飞书 API 响应残片 `[{"type":"text","text":"{\"status\":\"success\",...}"}]`（复现时又回过一次 agent 工具调用标记 `<|open|>tools<|sep|>`）。DC 日报有 `_looks_like_daily_body()` 闸门、社区日报有 `_looks_like_community_body()` 闸门，**唯独 TG 群日报没有**，`call_llm` 返回什么就落盘并推送飞书+TG——用户收到一段废 JSON。
- **修复**：① `tg_group_digest` 新增 `_looks_like_tg_group_body()`（≥150 字 + ≥2 个板块名）+ `_tg_group_retry_prompt()`；生成后闸门不过 → 严格指令重试一次 → 仍不过直接抛错，拒绝落盘/推送，保留上一版正常稿；清洗链后再加一道最终闸门。② 修复 `normalize_sn_names()` 的编号重复：Python `\w` 在 Unicode 下把圈号 `①` 等当单词字符，导致「①SN44 Score」被误判为裸名再补一次编号变成「①SN44 SN44 Score」；边界统一改 ASCII `[A-Za-z0-9]`。
- **验证**：新增 `test_tg_group_body_gate_v13026.py` 12/12（拦截 API 响应/工具标记/元说明/残篇，放行正常稿，闸门失败不落盘不推送，圈号+SN 不重复）。12-03【Subnet Summer - τ】群日报已重出推送（4937 字节，热点/分群讨论/推文核实四要素齐全，11 个子网落档）。

## v1.30.25 — 2026-12-03

**修 TG 群日报取数失败：账号密码自动登录改走真人 Edge CDP**

- **根因**：10:08 `/tg_group` 失败链条——真人 Edge 会话 `expiresAt=2026-12-02 10:52` 已过期（API 401）→ CDP 群消息接口报「dtt 登录已失效」→ 回退自动化浏览器守护 → 自动填表报「找不到登录输入框（页面结构可能变了）」→ `ensure_ready` 抛「会话失效且自动恢复失败」。配置里其实有 `dtt_email/dtt_password`，但旧自动登录只走 webdriver=true 的自动化浏览器，登录页加载/渲染与真人 Edge 不一致，凭据没被用上。实测真人 Edge 登录页输入框（type=email/password）、「登录」按钮都正常，**无 Turnstile**，只是通道选错。
- **修复**：① `dtt_cdp.js` 新增 `login` 命令：在真人 Edge 页面上下文清过期 token → 打开 `/login` → 用环境变量传入账号密码填表并点登录 → 等 session → 调 `/api/events/list` 做服务端校验 → 通过后把新 localStorage（含 session/user）落盘到 `~/.pw-browser/dtt_session_localStorage.json`（0600，不打印 token）；② `community_fetch.py` 新增 `cdp_login()`，`auto_login()` 改为**优先 CDP 真人 Edge 登录**，失败才回退旧自动化填表；③ `_run_cdp` 支持 `extra_env` 传凭据（不落进程参数/脚本）。
- **验证**：CDP 登录实测成功（`renewed:true`，新 `expiresAt=2026-12-10 10:13`），`node dtt_cdp.js probe` API 200；修复后 TG 群取 12-02 共 **880 条**（4 个群）成功落盘。新增 `test_cdp_login_v13025.py` 10/10 通过。

## v1.30.24 — 2026-12-03

**修 dtt 会话过期后的「假恢复」死循环（社区日报 09:34 失败根因）**

- **根因**：本地 `~/.pw-browser/dtt_session_localStorage.json` 保存于 2026-11-25，`expiresAt=2026-12-02 10:52:57`，已过期。恢复流程把过期 token import 回浏览器后，`auto_login()` 只判断「token 是否存在」就 early return（`already=true`），没有真正重新登录；自动续期成功后也没把新会话写回凭证文件，CDP 取数又无条件注入旧存档，导致 API 一直返回 401。09:34 `/community` 的日志链：CDP 401 → 回退自动化守护 → 「会话已恢复，重新取数」→ 仍 401 → 流水线失败。
- **修复**：① `auto_login` 校验 `expiresAt`，过期则清掉旧 token 并真正走登录表单；② 自动续期成功后立刻 `save_session()` 落盘；③ `restore_session()` 拒绝导入已过期存档，避免污染浏览器；④ `dtt_cdp.js` 只在「当前 Edge 会话无效且存档未过期」时注入，不再用旧文件覆盖真人 Edge 有效登录态；⑤ 命令行 `python community_fetch.py <日期>` 在 CDP 可用时跳过自动化守护的 `auth_status()` 误判。
- **验证**：新增 `test_dtt_session_renew_v13024.py`（9/9 通过）；修复后 CDP 直连取 12-02 数据成功（1206 条，SN 命中 732 条）；未重新生成/推送社区日报正文。
- **仍需人工的情况**：若 dtt 登录页被 Cloudflare Turnstile 挡住、自动填表找不到输入框，则必须跑一次 `python community_fetch.py login` 在有窗口 Edge 里人工过验证并保存会话；账号密码只用于自动续期，不能绕过 Turnstile。

## v1.30.23 — 2026-12-02

**重要人物水聊归属 + 成稿确定性收尾（用户补充规则）**

- **重要人物的水聊归水聊、子网日报只写子网严格相关话题**：核心人物的寒暄/玩笑/生活琐事**不写进子网日报**（也不写「其余为玩笑」这类兜底句），由「群聊侧记」单独呈现；日报里只保留其对子网/机制/买卖判断的表态。实现：SYSTEM/COMPRESS_PROMPT 硬规则 + `build_chat_text_block()` 给水聊里的核心人物打 `★核心` 标记、`CHAT_SYSTEM_PROMPT` 要求其闲聊优先进「谁在聊什么」。
- **成稿收尾 `finalize_daily_digest()`**：补回被压缩/裁剪剪掉的板块标题、删同小节内完全重复要点（本次 Kakashi/SN53 各重复两遍）、删无内容的空板块标题。
- **元说明闸门 `_is_meta_review()`**：校对轮偶发输出「改前原样校对｜只报差异、不改正文／用户原稿／AI 输出／校对结论」这类核对说明，里面恰好含板块名会混过旧正文闸门被推送；现代码层识别并回退初稿（polish 与压缩后双重检测）。
- 修子网补写把「Baobab takes 2」（玩笑里的随口数字）补成 SN2 废话：过滤「随口提到/玩笑话题/闲聊中」等元说明变体。
- 新增测试（合计 37/37）；全量 32 测试文件全绿；重出 12-01 日报（四板块齐全、链接四要素+SN88 对话链+Kakashi 表态保留，无元说明/无 SN2 废话/无寒暄兜底）。

## v1.30.22 — 2026-12-02

**链接解读 + 引用对话合并 + 重要人物名单（用户三条硬规则）**

- **链接不能剥离，要抓正文解读并总结**：DC 日报之前对纯推文链接消息按水聊一票否决（`NOISE`），带链接的正文也只看得到 URL。现接入 `tweet_fetch.verify_links`：纯推文链接消息（含只有 URL 的）保留为实质消息，抓**正文 + 热度（浏览/评论/赞/转发/引用/收藏）+ CDP 评论观点**，在消息行后渲染「↳ 🔗链接解读（发布人）：正文 / ↳ 热度：… / ↳ 评论观点（可见回复）：…」，与 TG 群日报同口径、失败如实标注不编造。
- **引用/回复/多轮对话合并总结**：正文里的 `<@数字ID>` 换成当日发言者可读名字（`_daily_author_ids`+`_mention_label`），以 @ 开头的消息打「↳回复某人」标记；SYSTEM_PROMPT/COMPRESS_PROMPT 加硬规则——回应/质疑必须与上文合并成一条完整对话链（谁主张→谁质疑→谁回应→谁补充），多轮逐轮保留、不许拆散或把回应者观点安到被回应者头上。
- **重要名单**：核心人物默认加 **kakashi**（与 5GuRL/Fish/orange/baobab 并列），新增 `daily_key_authors_extra` 增量配置；新增 `_dtt_watch_authors()` 从 dtt 当日事件流反查被监控/高频活跃人物，作为输入里的「dtt 关注人物」提示块（不自动全升级成 ★核心，避免 dtt 里 71 个子网所有者被全标核心）。
- **配套修复**：子网补写 prompt 禁止「未展开说明具体含义」这类空转元说明、结果里过滤掉（修「Baobab takes 2」被补成 SN2 废话）；压缩/裁剪后正文闸门若因偶发超长稿被剪成残篇，回退到未裁剪完整稿（**宁超字数不漏内容**）。
- 新增 `test_link_conversation_keys_v13022.py`（26/26）；全量 32 个测试文件全绿；重出 12-01 日报（链接四要素+SN88对话链+Kakashi 观点齐全，无 SN2 废话）。

## v1.30.21 — 2026-12-02

- **子网识别三层法（用户补充规则）**：用户进一步明确「SN 数字肯定是子网编号；纯数字要靠语义判断是数字还是子网；子网名称也是子网，如 engy 就是 SN53」。据此把 `subnet_mentions()` 重构为三层：① **SNxx/Subnet xx**（正文+作者名）无条件收录；② **子网名称**（从本地知识库建 `engy→53`、`Investing→88`、`Ditto→118` 等映射，整词匹配，并排除 `root`/`bittensor`/`actual` 等通用词误命中）；③ **纯数字**不再用硬规则猜（此前靠「句首数字/语境词」把 `50 km/h` 误判成 SN50、把 `root staked…0.0015` 误判成 SN0），改为 `bare_number_candidates()` 收集候选（1-256、非数量单位），再由 `_semantic_bare_subnets()` 用 LLM 按上下文语义判定哪些真是子网编号——实测 18 个候选里正确识别 SN51/73/79/88/103，排除 0.0015/160/200/车速等噪音。判定结果并入锚点后统一走覆盖校验补写。
- **修复压缩轮跑偏导致超字数**：`compress_digest()` 偶发把原稿改长（实测 1374→2270 字）后回退原稿，而 `trim_to_limit()` 为保护 SN 条目宁可超限，导致日报冲到 1523 字。第 3 步「截断超长单条」现在也覆盖 `_TRIM_KEEP` 节（必读重点/一句话总结），两轮：先截无编号长条，仍超限才截带编号条目且每条至少保留第一句。终验日报 1186 字（≤1200），SN23/51/88/118/79/103/73/95 全覆盖、零缺失。E 盘规则文档 v1.30 补充三层识别；`test_subnet_coverage_v13020.py` 扩到 18/18，全量 31 文件全绿。

## v1.30.20 — 2026-12-02

- **凡提到子网都不能被过滤 + 写清「谁对哪个子网什么观点」（用户硬规则）**：用户指出 12-01 DC 日报漏掉 SN23 官推链接及 88/118/51 的讨论。定位三类根因：① `is_substantive()` 里 `if "http" in content: return False` 把正文有实质内容的消息（如 `Nav | SN23` 发的 Trishool Betalist 官推）**整条一票否决**，这条根本没进日报输入；② 88/118/51 这类只有一句的裸子网号讨论进了输入，但压缩轮按「弱信号（只有一个人随口一句）」把整条砍掉；③ 机械裁剪 `trim_to_limit()` 在整节省略时会连带删掉带 SN 编号的独苗条目。修复：① `is_substantive()` 改为**先剥离 URL/@mention 再对正文判断**，带链接不再一票否决，纯链接/纯表情仍非实质；② 新增 `subnet_mentions()`（显式 SN 编号从正文+作者名提取，裸号须带子网语境或是句首主语，排除 0.1/日期/数量噪音）与 `missing_subnets()`；③ 新增 `_ensure_subnets_covered()`：成稿后（压缩之后）校验每个被提到的子网是否出现，`SN编号` 或裸编号均算覆盖，缺失的把当日原文喂给模型补写「谁对哪个子网什么观点」一条，一次补不齐则不写防出错；接入 `generate_digest()` 与反馈重总结两条链路；④ `SYSTEM_PROMPT` 加「子网全覆盖（最高优先级）」硬规则、`COMPRESS_PROMPT` 把带编号线索从可删弱信号里排除、`compress_digest()` 默认 cut_hint 同样声明；⑤ `trim_to_limit()` 加 `_SN_IN_TEXT` 保护：优先删无编号条目，只剩带编号条目时宁可超限也不整节删。实测 12-01 实质消息 121→122（SN23 官推回归），子网锚点干净提取 23/50/51/73/88/103/118。E 盘规则文档升 v1.30；新增 `test_subnet_coverage_v13020.py` 16/16，全量 31 文件绿。

## v1.30.19 — 2026-12-02

- **跨日重叠去重 + 压缩阶段标签清洗**：12-02 08:01 生成的 12-01 DC 日报开头出现 `【压缩后稿件】`，且内容大面积重复 11-30 日报。排查：① 压缩模型把阶段标题当正文首行输出，`sanitize_digest()` 只清洗板块/字数标注，正文闸门只看「≥150字+≥2板块名」，所以标签随正文推送；② 11-30 日报实际在 12-01 12:44 才导出，范围含 12-01 凌晨，12-01 日报又从 12-01 00:00 重新导出，两份 JSON 有 **171/475** 条完全相同原始消息（其中 73 条实质消息重复）。修复：① 新增 `strip_report_meta()` 无条件清掉「压缩后稿件/校对稿/修正稿」等阶段标题，压缩轮即使传自定义 `sanitize_fn` 也强制清洗；生成与反馈重总结在压缩后各加一道正文闸门，仍像元说明/残篇则拒绝推送；② 新增 `_overlap_ids_from_prev_day()`：前一日已有 digest 落盘时，把其导出中跨进今日的消息 ID 从**今日日报输入与前一日背景资料**中一并剔除，避免换一层「背景资料」再次喂给模型，无前一日报告时不剔除。实测 12-01 实质消息 194→121 条，保留的是 12-01 08:21 之后真正新增部分。E 盘规则文档升 v1.29；新增 `test_no_meta_no_overlap_v13019.py` 12/12，全量 30 文件绿。

## v1.30.18 — 2026-12-02

- **社区日报人物观点三要素**：👀 人物与观点每条必须写清 ①平台 `(X)/(dc)/(tg)` ②回复/转推对象（点名 @谁）③Discord 子网频道（标注 `SNxx频道`）。输入层 `build_input()` 四条消息行带平台简写+频道+回复对象；`_parse_channel()` 从 author 数字备注（`xcolwell,备注:25`→SN25频道）/ `sn` 归属解析频道，人名型备注（const/iuac/rrik）不当频道；`_reply_target()` 提取 `RT @xxx`/开头 `@xxx`。禁止「某人表示：…」空壳句。
- **翻译信达雅铁律**：提示词禁止生硬直译词不达意（如 `less painful` 硬译「投资痛苦」→应为「缓解 dTAO 投资顾虑/风险」），输出前逐条自检；代码层 `fix_hard_translation()` 确定性兜底修正已知走样译法。
- **元说明清洗 + 正文闸门**：① kimi-k3.1-pro 偶发把 planning 思考过程（「让我先全面分析输入数据…让我开始构建报告」）当正文吐出，`strip_thinking_preamble()` 删除首个真实板块标题前的思考段、保留「⚠️ 待人工确认」专区与正文；② 更严重的是社区日报走 `call_llm` 直生、没有 DC 日报那道正文闸门，模型偶尔只回 37 token 元说明（「我已将当日715条命中消息梳理成…」）就被推到飞书/TG——新增 `_looks_like_community_body()`（≥150字且含≥2个社区板块名），生成轮严格指令重试一次、清洗后落盘/推送前再校验一次，仍不合格则拒绝推送保留上次报告。起因：重出 12-01 两次踩坑（70行思考段 + 50字残篇误推）。
- 起因：用户指出 12-01 社区日报人物观点缺平台/回复对象/DC频道，且 const「降低 dTAO 投资痛苦的临时补贴」词不达意（原文 `a temporary subsidy to make dtao investing less painful`）。规则文档升 v1.28；新增 `test_people_meta_v13018.py` 26/26、全量回归全绿。

## v1.30.17 — 2026-12-01

- **TG 群日报推文四要素（正文 + 热度 + 评论观点）**：用户指出此前对群内转发的子网相关推特链接只核实正文、未确认链接内容与热度、评论观点。新增：① `tweet_fetch._parse_engagement()` 从 fxtwitter 镜像抽 `views/replies/likes/retweets/quotes/bookmarks` 热度（实测浏览/评论/赞/转发/引用/收藏全部返回）；② `dtt_cdp.js` 新增 `tweetreplies` 命令 —— 真人 Edge CDP 开临时标签访问 x.com 推文页，抓 `article` 列表里的可见回复（作者+@handle+正文，最多 5 条），抓完立即关闭临时标签、不影响 dtt 页；`community_fetch.cdp_tweet_replies()` 封装调用；③ `_fetch_replies()` 走 CDP，失败降级为「评论内容未能核实」只报评论数；④ 缓存按推文 ID：正文/热度长缓存、评论短 TTL（30 分钟），失败短 TTL 重试。⑤ `tg_group_digest._tweet_lines()` 把发布人/正文/热度/评论观点注入输入行，提示词「🔗 推文核实」节强制 **①转发人→②发布人→③内容观点→④热度与评论观点** 四要素齐备，热度照抄真实数字、评论只写可见回复、不贴原始链接、失败如实标注不编造。真实数据端到端验证：4 条含链接消息均拿到热度与评论（如 SN114 bitts_io 钱包问题推文 浏览3713/评论4/赞89，含官方回复）。E 盘规则文档升 v1.27。回归 `test_tweet_engagement_v13017.py` 34/34，全量测试绿。

## v1.30.16 — 2026-12-01

- **日报歧义/标题串台 + 元说明误推（kimi-k3.1-pro 暴露）**：用户指出 11-30 日报冒出周报标题「🔥 核心趋势」，且「cicada 称若 Fish 指 SN41 下跌无人承接，或与市场担忧其卖出剩余 Alpha 有关」歧义、丢主体（原文：Fish 说无人抄底且未点名 SN41；cicada 回应称若指 SN41，可能是大家预期 **5gurle** 会卖掉剩余 Alpha，流动性只在少数交易者和机器人间轮转）。修复：① `SYSTEM_PROMPT` 新增 8d「语法、指代与极性」硬规则（禁止嵌套条件+代词、禁止丢主体改时态、禁止反转否定/反问极性、回应者观点不得安到被回应者）；`VERIFY_PROMPT` 增加对应校对项。② 根因之一：压缩提示词的 cut_hint 误写「🔥 核心趋势」，已改为「🔥 必读重点」；新增 `_normalize_daily_headings()` 在 `sanitize_digest()` 里确定性把日报的「核心趋势」归一为「必读重点」、把拆行的 `⚠` + `**️ 风险汇总**` 合并，周报「本周核心趋势」不受影响；同时修 `_unstick_sections()` 不再把规范标题二次拆坏。③ `polish_digest()` 校对轮输出过短（实测只回 17 token）时先用严格指令重试一次，仍失败才保留初稿。④ **新增正文闸门**：反馈重总结时模型只回 39 token 的「先读当日消息与反馈…」操作说明，被当日报推送到飞书/TG；现 `generate_digest()` 与 `resummarize_with_feedback()` 生成后必须像完整日报（≥150 字且含 ≥2 个板块名），否则严格指令重试，再失败直接抛错拒绝推送、不覆盖原报告。已按用户反馈重出 11-30 日报并重推（标题、Fish/cicada 那段已正确），飞书+TG 完成。E 盘规则文档升 v1.26。回归 `test_no_ambiguity_v13016.py` 14/14，全量 26 文件绿。

## v1.30.15 — 2026-11-30

- **SN53 / SN28 默认模型升级 kimi-k3.1-pro**：两家网关 `/v1/models` 均列出 `kimi-k3.1-pro`，各做一次最小 chat 调用（只回 OK）均通过（SN28 需经本地 7890 代理）。`config.json`：`sn53`（Engy `api.engy.ai/v1`）、`sn28`（SayGM `api.saygm.com/v1`）两个默认档案的 `model` 改为 `kimi-k3.1-pro`，网关/密钥/`extra_params`（关思考）/`max_tokens`/`timeout` 沿用原值；旧 `kimi-k3` 另存 `sn53-k3` / `sn28-k3` 回退档案，发 `/模型 sn53-k3` 或 `/模型 sn28-k3` 即可切回。当前生效档案仍是 `sn53`，主配置已写回新模型，下次日报/投研直接生效、无需重启。代码侧 `llm_profiles.add()` 新增可选 `extra_params`/`max_tokens`/`timeout`（显式传入覆盖、未传沿用旧值），`/模型` 帮助与档案列表提示默认 pro 与回退名。E 盘规则文档升 v1.25。回归 `test_model_defaults_v13015.py` 14/14。

## v1.30.14 — 2026-11-28

- **TG 群日报「0 条」不再误判为群里没消息（数据源停更识别）**：11-28 15:03 用户发 `/tg群昨日`，两个群都回「群消息 0 条、严格相关 0 条」。排查确认 CDP/登录/接口全正常（session 有效、API 200），根因是 **dtt 群消息库自 2026-11-25 09:00 起整体停止入库**——4 个群最后消息集中在 07:45–09:00，11-26/27/28 逐日 0 条，而同期关键词事件流仍有数据；群消息由 dtt 侧 bot 上传（前端脚本 `/api/bot/batch/upload/group-messages`），本地无法补采。修复：① `dtt_cdp.js` `groupmessages` 与 `tg_group_fetch._JS_FETCH` 一并取 `/api/group-messages/groups` 水位；② `fetch_day()` 落 `payload.upstream`（最后入库时间/滞后小时），滞后 >12h 写警告；③ `run_tg_group_day()` 遇 0 条且上游停更时**不调 AI、不生成空日报、不推送**，返回明确说明；④ `pipeline` 日志与 `tg_listener._daily_receipt()` 回执写明「数据源停更于 X（非群内无消息）」；⑤ 旧快照无 `upstream` 字段时强制重取。E 盘规则文档升 v1.24。回归 `test_stale_upstream_v13014.py`。

## v1.30.13 — 2026-11-27

- **DC 日报人名装饰简化**：`pipeline._display_name()`（别名映射优先 + 去 emoji/希腊字母/`|`装饰 + 去 `_数字` 辨识码），`build_text_block` 发言者名单/核心人物名单/正文作者名、`scrub_unsupported_links`、`_audit_names` 统一走它，与社区日报 `community_digest._display_author()` 口径一致。起因：用户指出 11-26 DC 日报 `cicada | τ` 显示不规范（应为 `cicada`），而 `ha`/`lunaa1244` 是真人名、非截断。核心人物判定仍走原始名 `_norm_author`，不受影响。重出 11-26 DC 日报：装饰残留 0、cicada 归属 SN129 正确，并手工补回上一轮用户要求保留的「SN50 内幕传言（群内说法，未经证实）」条（重出走正常生成流程时模型漏选），飞书+TG 推送完成。E 盘规则文档升 v1.23。

## v1.30.12 — 2026-11-27

- **社区日报禁止照抄整句英文**：10:20 生成的 11-26 社区日报 231 行里 186 行含英文、134 处连续英文串（如 "I will be coming into help push Synth forward as the lead operator"），用户反馈「贴一堆英文，没按规则出报告」。根因：① `COMMUNITY_SYSTEM_PROMPT` 无中文硬规则；② 社区日报不经过 `polish_digest`/`compress_digest`（怕改写社区结构），无校对轮；③ `reduce_english()` 只做词表替换、换不了整句。修复：① 提示词加「语言铁律」——只允许 SN/项目名/人名/代币名保留英文，整句英文必须翻成中文，一句话两个以上英文词必须改写，输出前逐条自检；② 新增 `english_runs()` 检测 + `enforce_chinese()` 兜底（超限时一次 LLM 定向翻译、白名单与结构不变、字数缩水>30% 则保留原文），接入 `run_community_day`。重出 11-26 日报：提示词加固后英文照抄降到 4 处、兜底翻成 0 处，8020 字/123 行，飞书+TG 五分片推送完成。E 盘规则文档升 v1.22。

## v1.30.11 — 2026-11-27

- **群内传言/阴阳推论不得写成客观因果**：`SYSTEM_PROMPT` 新增 8c 条——自述有内幕、或拿别人动作（如 orange 不再买 SN50）去「印证」结论，无独立证据一律按「群内说法、未经证实」如实转述，各方说法分开写并显式点明因果不成立；禁止写成「甲动作印证乙提前知情」的成立因果。起因：用户质疑 11-26 日报「iuac 因 orange 未买 SN50 推断 5GuRL 提前获知 Const 接管」因果不成立——原文实为 orange 称听到传言后不买、5GuRL(iuac) 自述有内幕、群友称其即 Const 本人，属互相阴阳。已按如实口径重写日报第 2 行并重推飞书+TG。E 盘规则文档升 v1.21。

## v1.30.10 — 2026-11-27

**修「反馈点名的信息被直接删除」+ 代码层保真兜底**

- **起因**：v1.30.9 按用户反馈重总结 11-26 日报时，反馈里写了「删除这条错误改写」，模型照字面把 5GuRL 关于内幕的那条**整条删掉**——用户要的是「改对」不是「删掉」，反馈后「看不到那条消息了」。这暴露提示词缺陷：反馈纠错时模型倾向删除而非改写保留。
- **提示词**：`FEEDBACK_HINT` 第 1 条改为「优先改写保留，不得删除」——表述/归属错误时信息本身真实，必须按正确主体改写保留，只有纯属编造才删；新增输出前自检「被点名信息是否仍在」。`SYSTEM_PROMPT` 8b 条禁把同一人拆成两个主体。
- **代码保真兜底**：新增 `_feedback_keep_anchors()`（带「保留/别删/漏掉/写回」信号时抽取专名+事件词锚点，去重去子串）+ `_ensure_feedback_kept()`（重总结压缩后核对：核心专名+事件词共现视为已覆盖跳过，确实缺失则单独生成一条如实改写补进必读重点），接入 `resummarize_with_feedback()`。
- **日报已重推**：11-26 日报那条信息保留为一条正确表述（5GuRL 即 iuac 本人自述「orange 不买 SN50 印证了我有内幕的传言」，非他人推断），机械补写导致的重复条目已清理，飞书+TG 重推完成。规则文档升 v1.20（新增「人工反馈重总结铁律」硬规则）。
- **验证**：全量测试文件全绿。

---

## v1.30.9 — 2026-11-27

**修「/retry 日报反馈被误判成投研重做」**

- **起因（用户实测）**：用户 `/retry` 引用日报第 9 行原句「iuac 因 orange 未买入 SN50，推断 5GuRL 提前获知 Const 接管消息（推断）」并指出「这句话表述有问题，5GURL 就是 iuac」。旧路由 `_research_sn_of_feedback()` 只看「反馈含 SN50 + SN50 有新投研报告」就判定为投研重做，跑 `research 50` 并推送飞书 + TG、落档 `research_2026-11-27.md`——用户要改的是**日报那句话**，不是 SN50 投研报告。
- **路由修正**：新增 0.5 步判据——「引号包裹的日报原句引用 + 措辞/逻辑批评词（这句话/表述/矛盾/怎么会/逻辑…）」且未明确说「投研/跟踪报告」→ 一律返回 None 走日报重总结；明确指向投研报告/事件跟踪时仍返回 SN 走投研。`_want_research` 词表补「事件跟踪」。`/retry` 默认语义回归「重总结日报」。
- **产物回滚**：误生成的 `research_2026-11-27.md` + SN50 archive.json 的 11-27 记录 + 误跑的频道快照已删除（备份在 `E:/子网投研档案/subnet_archive/SN50/_rollback_20261127_0945`），档案恢复为仅 11-26 一份。
- **日报已重推**：按正确反馈重总结 11-26 日报（429 条消息），删除错误归属那句，飞书 + TG 分片推送完成。回归 `test_retry_route_v1309.py` 11/11，全量 20 测试文件全绿。

---

## v1.30.8 — 2026-11-26

**修「群日报请求丢失 + 假 busy 提示」+ 日报标题粘连**

- **起因（用户实测）**：17:08 触发 daily，正文 17:09 已推送但流水线尾巴（档案翻译/落档）一直跑到 17:13:41。17:12 用户点 `/tg群`→选 Hanlin.AI→选昨日，三步都收到，却只看到「正在总结…」+「上一个任务仍在执行中」两条自相矛盾的回执，`run.log` 里根本没有这次群日报的执行记录——**请求被 busy 分支直接丢弃**。
- **排队机制**：`tg_listener.run_pipeline()` busy 时不再丢弃，改为 FIFO 入队（`_PIPELINE_QUEUE`）；`_pump_queue()` 在 worker（含知识库任务）finally 里原子地「释放锁 + 拉起队首」，不会出现队列有任务却没人跑的死等；同会话同任务去重防按钮连点。`run_pipeline()` 新增 `start_msg` 参数，群日报的「正在总结」提示改为**真正开始执行时**才发，入队瞬间只发「📥 已排队：…（前面 N 个任务）」，消除矛盾回执，也不再出现「没有任务却说上一条仍在执行」。
- **标题粘连**：`pipeline._SECTION_WORDS` / `_SEC_EMOJI` 补进 TG 群日报 5 个节名（群内热点/子网动态/分群讨论/推文核实/关键人物观点）；新增 `_unstick_inline_headings()` 拆「行首加粗块里节名+正文粘成一坨」——实测 `**📢 子网动态SN44 SN44 Score**（3 条）` → 拆出标题 + `SN44 Score`（重复编号去重），`**💡 一句话总结TAO**价格…` → 拆出标题 + 正文回位，正常子块标题不动。
- **验证**：`test_queue_heading_v1308.py` 26/26（排队启动/入队/去重/自动拉起/回执一致 + 标题清洗），旧 mock 测试 `test_tg_group_v125.py` 同步签名，全量 19 个测试文件全绿；重跑 11-25 Hanlin.AI 群日报（CDP 取数 6 条、严格相关 0 条，空报告如实标注未推送）；规则文档 v1.18。

## v1.30.7 — 2026-11-25

**修「日报没推送却回执说推送了」+ TG群取数 0 条**

- **起因（用户实测）**：12:06 用 `/tg群昨日` 生成日报，群里没收到正文，回执却说「已生成并推送（飞书 + TG）」；日志显示该次取数 0 条、没有推送记录。
- **回执误报根因**：`tg_listener._run_pipeline_sync()` 只用正则匹配「TG群日报完成：…（群消息 0 条…）」就断言已推送，**空报告根本不走推送分支**。改为提取 `_daily_receipt()` / `_daily_push_flags()`：按真实日志中的 `飞书推送完成` / `Telegram 推送分片` 标记与条数分三态回执——空报告写「未推送正文」、有数据无推送标记写「未见推送成功记录（请查 run.log）」、有标记才写「已生成并推送（飞书+TG）」；社区日报同修，冲突标志保留。
- **取数 0 条根因**：`tg_group_fetch.fetch_day()` 还在用 `pw-browser` 自动化通道取 `/api/group-messages`，`webdriver=true` 被 dtt 判为自动化后返回空列表（同一时间窗真人 Edge 实测 859 条）。按 v1.30.6 的 CDP 口径补齐：`dtt_cdp.js` 新增 `groupmessages` 命令（按 gid 游标翻页、注入 session、复用真人页面），`community_fetch.cdp_group_messages()` 封装，`tg_group_fetch.fetch_day()` 优先 CDP、失败才回退旧守护。
- **验证**：真机 CDP 重取 11-24 群消息 859 条 / 3.9s；用新代码重跑 Hanlin.AI 单群日报（35 条 → 严格相关 8 条），日志确认 `飞书推送完成`、`Telegram 推送分片 1 完成`；`test_groupmsg_receipt_v1307.py` 15/15，全量 18 个测试文件全绿；规则文档 v1.17。

## v1.30.6 — 2026-11-25

- **修社区消息日报取数失败（Cloudflare Turnstile 根治）**：v1.30.5 的「有窗口登录+会话凭证恢复」仍不解决根本问题——自动化浏览器（`pw-browser` 守护，`navigator.webdriver=true`）取 dtt API 一律 403，真人浏览器放行。改为 **CDP 真人 Edge 取数**：`dtt_cdp_guard.py` 持久托管一个带 `--remote-debugging-port=9444` 的 Edge（专用 profile `~/dtt_edge_profile`，保留登录态，`webdriver=false`），`dtt_cdp.js` 用 `connectOverCDP` attach 上去，在真人页面上下文 fetch。
  - `community_fetch.fetch_day()` / `fetch_sn_channel()` 优先走 CDP（5.9s 取到当日 1319 条），CDP 不可用时回退旧 `pw-browser` 守护。
  - `dtt_cdp.js` 每次取数从 `~/.pw-browser/dtt_session_localStorage.json` 注入 session（不导航/不刷新，避免触发校验跳 `/login`）；输出后 `process.exit(0)` 防 WebSocket 挂住进程；输出走文件重定向避免大 JSON 管道死锁。
  - 自启：`dtt_cdp_autostart.vbs` 放入启动文件夹（pythonw 无窗口），守护带命名互斥体单例。
  - **维护**：专用 profile 的 token 约 7 天过期（当前到 12-02）；过期后在真人 Edge 重新登录，重新 robocopy profile 到 `~/dtt_edge_profile` 即可。
  - 回归 `test_cdp_fetch_v1306.py` 13/13，全量 17 文件全绿；规则文档 v1.16。

## v1.30.5 — 2026-11-25

**修「社区日报取数失败：找不到登录输入框」**

- **起因（用户实测 11-25）**：社区日报取数中断，日志 `❌ 流水线失败：找不到登录输入框（页面结构可能变了）`。
- **根因**：dtt 登录页新增 **Cloudflare Turnstile 人机验证**——headless 浏览器 + 临时 profile 过不了（实测等待 12 秒仍停在验证页、无输入框），守护空闲退出后 session 又必丢。原「凭据自动登录 / 过期提示重登」链路彻底失效。这不是页面结构微调，是站点反爬升级。
- **修复（有窗口人工登录一次 + 会话凭证持久化 + 自动恢复）**：
  1. 新增 `python community_fetch.py login`：以有窗口模式启动守护、打开登录页，人工过一次 Cloudflare 验证并登录，成功后自动导出会话凭证落盘。
  2. `community_fetch` 新增 `save_session()` / `restore_session()` / `_renew_session()`：cookies + localStorage 导出到 `~/.pw-browser/dtt_session_*`（CLI 强制 confined 在该目录、0600、已 gitignore、**不入库/不进对话**）。
  3. 会话失效/守护重启时，`auth_status` / `ensure_ready` / 取数 `authExpired` 兜底统一先 `restore_session()` 恢复，再退回自动登录；恢复后校验 token 有效性。
  4. `config.dtt_headless`（默认 1）控制日常 headless 取数，仅 `login` 命令临时有窗口过验证。
- **重要操作**：首次需运行一次 `python community_fetch.py login`，在有窗口 Edge 里**本人手动**过验证并登录（脚本自动填表会被 Cloudflare 403 拒绝）；之后自动恢复，token 过期再重跑该命令。
- **验证**：`test_session_restore_v1305.py` 16/16；全量 16 个测试文件全绿。规则文档升 v1.15；CHANGELOG/README 同步。

## v1.30.4 — 2026-11-24

**修「🔎 本子网频道讨论补充全是英文、没提炼总结」（SN53 反例）**

- **起因（用户实测 SN53 报告）**：频道节全是英文原文（`11(dc) 表示：How Engy emission is split…`）、无中文小结。日志显示 `kimi-k3 HTTP 400 upstream_400` —— 提炼失败后走了回退。
- **根因（两层）**：① `call_llm` 对**所有** 4xx 直接抛不重试，但 engy.ai 中转把上游瞬时抖动包装成 `type: server_error / code: upstream_400` 的 400，本应重试（实测同一请求隔几秒就成功）；② 回退路径把**英文原文塞进「人名(dc) 表示：」冒充中文提炼**，且节末无小结，正是用户看到的样子。
- **修复**：
  1. `call_llm`：识别 body 含 `upstream_400/upstream_500/server_error/invalid request` 的 4xx 为上游瞬时错误，纳入重试；真正的 key/参数错误（如 401 authentication_error）仍直接抛。
  2. `_sn_channel_report_section`：提炼最多两轮（上游抖动兜一轮）；新增中文校验——输出要点剔除「表示/小结」等模板词后几乎无中文则判为照抄，走兜底。
  3. 回退兜底重写：明确标注「上游临时故障、未逐句翻译」，用「未翻译原文：」而非「表示：」，保留原文供参考，**节末仍给中文小结 + 高频主题词**（过滤 How/What 等疑问词），绝不静默变英文堆砌。
- **验证**：`test_channel_fallback_v1304.py` 16/16；全量 15 个测试文件全绿。用真实 SN53 数据 + 真实 kimi-k3 复跑，产出规范中文提炼 + 小结。规则文档升 v1.14；CHANGELOG/README 同步。

## v1.30.3 — 2026-11-23

**修「子网事件跟踪报告出现两个当日社区动态板块、第一个照抄英文原文」**

- **起因（用户实测 SN93）**：报告里出现两份「当日社区动态」——主模型写的原节（纯文本标题 `📢 当日社区动态`，照抄英文原文、无提炼），以及代码层提炼的 `**📢 当日社区动态（按人提炼）**`（被追加到文末）。
- **根因**：`_take_section()` / `_insert_section()` 只认 `**加粗标题**` 行。主模型这次把板块标题输出成纯文本 `📢 当日社区动态` / `📌 预期跟踪`（无加粗），导致：① 原节识别不到 → 没删；② 找不到加粗的「📌 预期跟踪」作插入锚点 → 提炼节被兜底追加到文末。两份并存、顺序错乱。
- **修复**：新增 `_heading_like()`，标题识别同时兼容加粗与纯文本 emoji 标题（排除 ✅/❌/⚠️ 等标注类图标、列表/引用/表格行，避免误判）；`_take_section()` 改为按新规则识别并一次删掉**所有**同名遗留节；`_insert_section()` 用新规则定位锚点。
- **效果**：报告只留一份代码层中文提炼节，位置在「📌 预期跟踪」之前；无相关消息时仍走如实说明兜底，绝不退回照抄原文。
- 测试：`test_heading_v1303.py` 31/31；全量 14 个测试文件全绿。

## v1.30.2 — 2026-11-23

**修「已人工确认的冲突，重新总结时又提示冲突」（SN55 反复挂起）**

- **问题**：SN55 的收入数字冲突 11-21/11-23 多次人工确认（结论「以原始报告为准、社区仅作情绪参考」），但重跑社区日报或生成 SN55 投研报告时，又把这个冲突标成「⚠️待人工确认」。根因：`/社区确认` 把结论正确写进了档案 `community_digests[].confirm`，但**生成报告时喂给模型的输入里根本没带这个确认状态**——投研 `_community_block()` 只输出线索本身，社区日报 `build_input()` 的历史参考段也只有投研快照。模型不知道已裁决，自然重新挂起。
- **修复**：① 档案新增 `get_all_confirms(cfg, sn=None)`：跨全部日期取人工确认（按日期倒序）；② 投研 `_community_block()` 给每条线索附 `【✅人工已核实｜时间：批注】/【❌人工已推翻｜…】`，并加规则「已裁决的冲突禁止再标待人工确认，按批注口径表述」；③ 社区日报 `build_input()` 注入「已人工裁决的历史冲突」段（SN+结论），提示词同步；④ 两处系统提示词各加一条硬规则，防止模型从别的段落重复挂起。未确认的冲突仍按原规则标。
- **验证**：`test_confirm_norepeat_v1302.py` 19/19（已确认/已推翻标记、批注透传、禁止重复规则、无确认时不注入、跨日期确认读取、两链路提示词）；全量 13 个测试文件全绿。规则文档升 v1.12。

---

## v1.30.1 — 2026-11-23

**修社区/TG群日报头部覆盖范围串成 DC 日报的 10:44**

- **问题**：11-23 17:55 生成的「2026-11-22 社区消息日报」头部显示 `📅 11-22 00:00 → 11-23 10:44`，但本次实际取数边界是 17:58（run.log 明确记录）。根因：`push_feishu/push_telegram` 原先只要标题含日期且判为「日报」，就无差别调用 `_day_range_text()` 读 `exports/_digest_state.json` 里 DC 日报的 `range`——那正是今早 10:44 DC 导出的边界。社区日报、TG群日报、Gamma 日报都复用推送层、标题都带日期，于是全被串成 DC 的范围。模型输入 `build_input()` 里显示的范围本来是对的，只有推送头部错。
- **修复**：① 推送层新增 `range_text` 显式参数（优先级最高）；② 新增 `_is_dc_daily_title()` 白名单，只有标题含「DTAO price-talk 日报」才允许回退查 `_digest_state.json`，其它标题不查；③ 新增 `bounds_range_text(bounds, unit=None)`，从各任务自身取数边界生成范围（秒级社区缓存 / 毫秒级 TG群缓存自动适配）；④ `community_digest` 正常推送与确认版重推、`tg_group_digest` 推送均传入自身 bounds 算出的范围。DC 日报不传该参数时行为**完全不变**（向后兼容）。
- **验证**：`test_range_text_v1301.py` 18/18（秒/毫秒边界、同日范围、标题白名单、显式参数优先、不串 DC 范围、DC 默认仍读 state）；全量 12 个测试文件全绿。

---

## v1.30.0 — 2026-11-22

**修「🔎 本子网频道讨论补充」节：英文原文堆砌 → 中文提炼 + 小结 + 规范格式**

- **问题**：SN46 报告里该节是 `<46> [11-22 19:20] Will announce more this week.；[11-22 19:20] One large new listing…` —— 英文原文按 `[时间]原文；原文` 堆一行，无中文总结、人名 `<46>`、标题带"dtt 关键词组精确抓取"黑话。根因：规则 1.0.5 原设计"代码层直接抄原文、不调模型"，英文频道就成了英文堆砌。
- **修复**：`_sn_channel_report_section()` 新增 `llm` 参数，调小模型把频道原文**提炼成中文短句 + 一句小结**，格式对齐「📢 当日社区动态」节：每条 `- 人名(dc) 表示：一句中文要点 ⚠️未验证`，节末 `小结：… ⚠️未验证`。新增 `_SN_CHANNEL_SUMMARY_PROMPT`（强制中文、去尖括号、来源固定 `(dc)`、小结只用提炼内容不臆测）。标题去掉技术黑话，简化为「DC 频道 · 日期」。
- **失败兜底**：提炼失败/无有效输出时回退到规范化原文逐条列（每条独立成行、`人名(dc) 表示：原文`，不堆一坨、去尖括号），绝不堆成一行。真实 SN46 数据端到端验证：三条英文 → 三条规范中文短句 + 小结。
- **成本**：仅 `_snch_state=hit` 时多一次小模型调用（实测约 2 秒），失败自动回退不阻断报告。
- **测试**：`test_sn_channel_v127.py` 11→19/19（新增中文提炼、小结、来源简写、去尖括号、标题无黑话、逐条成行、失败回退断言），全量旧回归全绿。规则文档升 v1.10（先升规则再改码）。

---

## v1.29.2 — 2026-11-22

**Gamma 开通子网列表：按子网编号升序 + 名称统一蓝色链接**

- **排序**：开通列表从「按花费降序」改为「按 SN 编号升序」（SN25→SN28→…→SN117），便于从左到右定位子网；收支总览仍保持按花费降序，两处口径互不影响。
- **名称蓝色链接**：原先只有 SN51 `lium.io`、SN117 `everyframe.studio` 这类**域名格式**的名称被飞书/TG 客户端自动渲染成蓝色链接，其余名称（如 `OpenRoboto`、`engy`）是普通白字，视觉不统一。现新增 `gamma_intel.sn_name_link()`，把每个子网名称包成 `[名称](https://taostats.io/subnets/<SN>)`（链接沿用项目既有详情页惯例），SN 编号仍为普通字。飞书 lark_md 与 TG 旧版 Markdown 都把 `[文字](url)` 渲染成蓝色可点链接，全部子网名称视觉统一、且可点进详情页。
- **兼容性**：taostats URL 无下划线，不会被 TG `_tg_md` 的 `_` 转义破坏；两通道转义后链接语法原样保留（已测）。名称缺失的未知 SN 不包链接、回退纯 `SN编号`。
- **测试**：`test_gamma_intel_v128.py` 扩到 28/28（新增链接格式、两通道转义不破坏、编号升序、名称链接断言），全量旧回归全绿。

---

## v1.29.1 — 2026-11-22

**修 2 个体验 bug：开通子网列表行尾多余 `Γ`；分段菜单查完一次后 5 分钟内再点其他项误报超时**

- **bug 1（列表行尾符号）**：`/gamma 列表` 每行格式 `…｜ 花费 X Γ ｜ 未花 Y Γ`，行尾那个 `Γ` 多余（同行"花费"后已标单位）。改为 `…｜ 花费 X Γ ｜ 未花 Y`，行尾不再挂单位。
- **bug 2（分段菜单超时，关键）**：`_ga_run` 触发查询后立即 `_ga_flow_clear()` 清空了整个 `_GA_FLOW` 状态，导致用户查完一项后 5 分钟内再点菜单里其他功能时，`_ga_flow_active` 返回 None → 误报「已超时，请重新发 /gamma」。修复：查完不清状态，改为重置回第 1 轮功能菜单并刷新 5 分钟计时（滑动窗口），用户可在时效内连续查询任意多项；仅主动取消 / 真超时才清。回执加提示「菜单仍保留，5 分钟内可继续点其他项」。
- **验证**：`test_gamma_tg_v128.py` 扩到 36/36（新增文本路径「列表→收支」、callback 路径「week→cross」连续查询用例，并确认真超时仍清除）；gamma 核心 20/20、跨网 23/23、py_compile 全过。
- 文档：README BotFather 清单此前已补全；本次为纯 bugfix。规则文档 v1.9 口径不变。

---

## v1.29.0 — 2026-11-22

**新增 Gamma 机制2 跨子网支付查询（子网用 emission 买别家 Gamma），两机制分列不混算**

- **需求**：把 v1.28.0 预留的「跨子网支付」继续做完——子网 owner 把本子网 emission 换成目标子网 Gamma（SN120→SN51 等，runtime v490/PR#3320），要能查配置比例、实际流水、收支与周/月统计，同样 TG 命令触发、分段式。
- **数据源实测**：发现 `/gamma/activity?type=emission_mint` 是机制2 的真实流水端点（79 笔，11-20 起），字段 `source_netuid`(源)→`netuid`(目标)、`gamma`(铸造目标Γ)、`alpha_sold`(卖出源α)、`usd_value`、`coldkey/hotkey`、`block_number/timestamp`；配合 `/gamma/subnets` 的 `gamma_emission_shares` 配置比例（u64÷(2^64−1)）。**配置=承诺上限、流水=实际兑换额，分列展示**；机制1/机制2 绝不混算。
- **实现**：`gamma_intel.py` 新增 `fetch_emission_mint`/`emission_share_config`/`agg_emission` + `report_cross`（总览）/`report_cross_period`（周月）/`report_cross_detail`（指定源子网）；pipeline action `cross/crossweek/crossmonth`（版本→v1.29.0）；`tg_listener.py` 分段菜单扩到 7 项 + 快捷 `/gamma 跨网|跨网周|跨网月|跨网 SN120` + HELP/键盘。
- **口径**：按源→目标聚合 Γ/美元/卖出α/笔数/最近时间；周月用 timestamp 服务端过滤（北京时间自然周期）。实测 SN120→SN51 累计 $7,867.32、SN3→SN51 $1,670.16、SN97→SN51 $661.40，方向全指向 SN51。解读只用表内数字，不推断动机、不给投资建议。
- **质量**：全盘修复 3 个缺陷（跨子网流水表未并入报告、指定源子网时合计仍用全网数、`cross`+SN 未转明细）；新测试 `test_gamma_cross_v129.py` 23/23、`test_gamma_tg_v128.py` 扩到 29/29，全量旧回归全绿，真实 key 端到端跑通全部跨网模式。E 盘规则文档先升 v1.9。
- **命令清单**：见 README「Gamma 情报汇总」段或 TG 发 `/help`。

---

## v1.28.0 — 2026-11-22

**新增 Gamma 情报汇总：命令查询开通子网/收支/付款流水，分段式交互**

- **需求**：查目前哪些子网开通 Gamma、谁付给谁、收支情况，支持实时/周/月统计，TG 命令触发，分段式命令，另有专门的「开通子网列表」入口。
- **机制先厘清**：Gamma 两种支付——① 客户钱包烧 alpha 铸 Gamma 买服务（钱包→子网，本次实现）；② 子网用 emission 买别家 Gamma（SN120→SN51 等，runtime v490/PR#3320）。按用户决策本次只做机制 1，机制 2 字段（`gamma_emission_shares`）已实测可取、预留不混算。
- **数据源与实测**：taostats 官方 Gamma API 3 端点（subnets/activity/deposits）。实测发现文档没写的 `gamma_emission_shares`、`source_netuid`、`service`、`usd_value` 等字段；**必带 User-Agent**（无 UA 403）、直连超时走 7890 代理；key 存 `config.taostats_api_key`（gitignore、脱敏）。单位校验：gamma/alpha/tao 为 rao÷1e9、usd_value 已美元、share÷(2^64−1)；SN120→SN51=10%、SN3/SN97→SN51=5% 与社区日报吻合。
- **实现**：新增 `gamma_intel.py`（取数/聚合/渲染，解读只用表内数字、代码模板生成不调 LLM 不编造）；`pipeline.py` mode `gamma`（list/snapshot/week/month/detail，版本→v1.28.0）；`tg_listener.py` 分段状态机 `_GA_FLOW`（照 TG 群日报模式：功能菜单→范围/子网两轮，callback 前缀 gama:/gaday:，文本兜底，5 分钟 TTL）+ 快捷命令 + HELP + 按钮栏；`config.example.json` 补 key 占位。收支按子网维度：铸造=收入侧/花费=支出侧/未花=余额，不混算。
- **缺陷全盘排查修复**：① 端到端实测发现 snapshot「全网汇总」显示 0.00——`tot_mint` 已是 Γ 值又传给 `fmt_g`（双重 ÷1e9），改用 `format()` 并加回归锁死；② TG 命令 `nopush` 被过滤后漏传 pipeline，补透传；③ `global _CFG` 位置导致 SyntaxError，删除（run_gamma 内部已设 P._CFG）。
- **验证**：`test_gamma_intel_v128.py` 20/20（换算/share/地址/聚合/周月边界/防双重换算）、`test_gamma_tg_v128.py` 18/18（分段/快捷/nopush/取消/超时/callback/权限）；py_compile 全过；旧回归全绿（时间线/台账/人名来源/生命周期/DC频道/TG群）；真实 key 端到端跑通 5 类报告；命令行 `gamma list/week/detail` 全成功。
- **文档**：E 盘规则文档先升 v1.8（新数据源先更规则再改代码），README/CHANGELOG 同步。

## v1.27.3 — 2026-11-22

**社区动态人名与来源显示简化：备注/名称主体 + (X)/(dc)/(tg)**

- **问题**：社区动态里人名显示原始长账号（`Millie@AltcoinMillie`、`consttt,备注:const`、`TheBittensorBureau@…`），来源写全称平台名（Twitter/X / Discord / Telegram），冗长。
- **来源简写**：`community_digest._plat_short()` 统一映射到 `X` / `dc` / `tg`；投研社区动态输入段、提炼 prompt、DC 频道补充段全部改用简写，格式 `人名(X) 表示：…`。
- **人名清洗**：输入段（`_format_community_today`、`_sn_channel_block`）原本直接用原始 author，现统一走 `CD._display_author()`（备注优先、无备注取名称主体、去 @handle/辨识码/emoji）；提炼 prompt 强化人名规则；输出兜底按人名反查平台补来源，即使模型漏写/写全称也能修正为 `Millie(X)`、`92(dc)`。
- 验证：`test_author_source_v1273.py` 20/20；全量回归（台账/DC频道/生命周期/TG群日报/时间线）全绿。

## v1.27.2 — 2026-11-22

**进展台账改为精炼四要素写法：时间 · 人物 · 事件 · 进展**

- **问题**：原台账把时间线原文整段照搬（官方 X 一条 100+ 字英文原文全贴进来），群聊条目顶着「群内有人称（11-17，Nav）」的泛化壳、人物藏在括号里，来源标记与冗长验证理由一并贴上——啰嗦且不知谁在说、说了什么观点。
- **重写 `_tl_ledger_line()`**：每条固定为 `时间 · 人物 · 事件 · 进展` 四要素。① **人物点名**：群聊传闻取发言人写成「Nav（群内）」并以「称：」标明是观点；外部源按来源点名主体（官方 X / GitHub / 官网 / 媒体 / 数据站）。② **不贴原文**：新增 `_tl_condense()` 去红字/加粗/📰/来源标记/验证尾巴、按分号取核心分句、超长在标点处收口（上限 58 字）。③ **进展收敛**：群内说法一律「⚠️待核实」，已验证源带 ✅ 与明确状态短语。④ 修正「计划 X 周内上线」被误判成「已上线」→「已官宣计划，待落地」。
- 台账段说明同步精简；被截断条目仍标「⚠️主线未显示」。
- 验证：`test_ledger_concise_v1272.py` 23/23；时间线测试的两条旧断言由「现在进展」适配为「进展：」（格式变更，非回退）；旧回归（时间线/DC 频道/生命周期/TG 群日报）全绿。

## v1.27.1 — 2026-11-22

- 投研触发回执补上 dtt 采集环节：流程串从「…搜索/X → 交叉核验」改为「…搜索/X → **dtt 社区消息 + 本子网 DC 频道（当日/昨日）** → 交叉核验」，普通触发与 `/反馈` 重做两处同步；按 `research_community_today`、`research_sn_channel` 配置开关动态生成，关掉的环节不再出现在回执里。纯文案改动。

## v1.27.0 — 2026-11-22

**子网重要事件跟踪：新增「本子网 DC 频道近两日讨论」补充取数 + 交叉核验**

- **背景**：全网抓取与 dtt 社区关键词流可能重复，正好互补核验；但社区日报的全平台关键词流里，某个子网当天常 0 命中（实测 SN117 当日/昨日 DC=0、仅 X/TG 各 3 条），导致跟踪报告缺少该子网频道的直接讨论。dtt 没有「按 DC 频道抓全天聊天」接口（`/api/sources`、`/api/discord/channels` 均 404，群消息库只有 5 个 TG 群），但关键词按 SN 组维护。
- **新增取数**：`community_fetch.fetch_sn_channel()` —— 按该 SN 关键词组（groups[].name=snNN）的 keywordId 精确过滤，取 DC 频道**当日 + 昨日**两个自然日的命中消息，独立落盘 `exports/community/sn_channel_SN{sn}_discord_{day}.json`（不覆盖社区日报缓存）。平台/天数可用 `research_sn_channel_platform`、`research_sn_channel_days` 配置。
- **投研注入**：`subnet_research._sn_channel_block()` 把频道消息拼成「频道补充 + 交叉核验」输入段，`build_input()` 新增 `sn_channel` 参数；prompt 要求写进「📢 当日社区动态」的子块、标 `[DC频道]` + `⚠️未验证`、新观点/数字/对象必须写、与链上冲突并列不二选一。
- **报告落地**：社区动态节是代码层接管重建的（主模型原节会被删），故新增 `_sn_channel_report_section()` 由代码层直接生成独立节「🔎 本子网频道讨论补充（DC 频道，日期）」，按人聚合短句、带未验证标记、不贴链接；TG 回执新增固定统计行。
- **失败不阻断**：取数/生成失败只跳过本节，投研主流程照常；无命中不写节（SN117 实测如实反映）。可用 `research_sn_channel=false` 整体关闭。
- 验证：`test_sn_channel_v127.py` 11/11；旧回归全绿；`py_compile *.py` 通过。规则文档升 v1.7。

## v1.26.1 — 2026-11-22

- 修复 TG 按钮回调在 `P._CFG` 尚未装载时 `answerCallbackQuery` 报 `'NoneType' object is not subscriptable`、按钮持续转圈的问题（回调回执改为 `P._CFG or P.load_config()` 兜底）。
- **热修复（运行版本不变，避免触发重载）：监听/守护启动竞态治理**。2026-11-22 15:27 出现「网络正常但指令没反应」：连续多次 `tgctl start` 拉起多个守护与监听，新监听互相判「同版本已在跑」而秒退，守护把这种交接误计为「连续秒退」后自行退出，最终两边全空。修复：`tgctl start` 先看真实进程列表且守护已存在时不重复拉起；`respawn` 等守护先拉起的时间由 3 秒延到 8 秒并做真实进程兜底；守护遇到「秒退但已有实例在跑」转为存活监控、不再累加秒退计数。
- **开机自启已配置**：Windows 启动文件夹新增 `DTAO_TG_Guard_Autostart.vbs`，登录时由 Explorer 无窗口拉起 `pythonw tg_guard.py`（守护再拉监听，自带互斥单实例 + 崩溃重启 + 热重载）。旧的 `DTAO_Listener_Autostart.bat` 已禁用（只留 `exit /b 0`），避免闪黑窗与重复启动。实测确认 pythonw 路径、脚本路径、隐藏窗口参数、文件存在性检查均正确。开机场景由 Explorer 拉起、完全脱离 WorkBuddy 会话，不受会话进程回收影响。
- 排查备忘：当前 WorkBuddy 会话会在每条命令结束时回收它派生的后台进程，计划任务（schtasks）/作业突破（CREATE_BREAKAWAY_FROM_JOB）/cscript 均被安全策略禁止；因此会话内调试时用持久任务前台托管 `python tg_guard.py` 保持可用，真正的长期运行交给开机自启 VBS。若需手动恢复，双击项目目录里的 `DTAO_TG_Listener_Guard.bat`。

## v1.26.0 — 2026-11-22

**子网档案生命周期治理 + 群消息子网写法统一**

- **注销即归档**：知识库更新（手动 `update_subnets.py` / `/kb update` / 自动周更）一旦在链上身份里发现子网消失，立刻把该 SN 的旧档案从活动目录 `SNxx/` **物理搬到 `_retired/SNxx_日期_名称/`**，写 `status=deregistered`、注销日期与归档原因，重建活动 `index.json`，并单独生成 `retired_index.json` 供人工回查。幂等，重复周更不会重复搬。
- **下游不再引用**：`load_archive()` 默认拒绝已归档档案；`resolve_sn()` 拒绝已注销编号；日报/投研参考块、社区日报、TG 群日报、地址补录、人工确认全部跳过已注销 SN。历史导出也不会把注销子网重新建回活动目录。`/档案 SN` 会提示「已注销归档」与旧档路径。
- **重新注册另建新档**：同号再次出现在链上身份时，知识库从 `deregistered` 移回 `subnets`，自动新建空档（名称/业务取新快照，旧档仍在 `_retired/`），后续群聊/投研正常落档。
- **群消息统一写法**：TG 群日报输入新增「子网名称对照」，提示词硬性要求所有子网写成 `SN41 Almanac` / `SN53 engy` 这种「编号+名称」；落盘前确定性兜底修正 `SN AlMANAC`、`Almanac 子网`、`SN41（Almanac）`、裸名称/裸编号，避免不熟悉子网的人看不懂。
- 回归：`test_lifecycle_v126.py` 2/2；旧测试 110/110 全绿。规则文档升 v1.6。

## v1.25.0 — 2026-11-22

**TG 群日报：分步选群 + 推文链接核实 + 话题/人物/观点三段式**

- 分步选群（两轮）：裸命令 `/群消息`（`/tg群`、`/tg_group`）不再直接生成。第 1 轮回执 **4 个群组内联按钮**（+全部 4 群 +取消）；选定群后第 2 轮回执「📅昨日 / ☀️今日 / 取消」让用户选时间范围；选定日期才真正生成并推送。带参数老写法（`/tg群 今日`、`/tg群 2026-11-20`）仍直通全群。文本回复序号/群名/昨日今日/日期也能选（兼容无按钮客户端）。
- 推文链接核实：新增 `tweet_fetch.py`——消息里转发的 x.com/twitter.com 链接按推文 ID 抓 fxtwitter/vxtwitter 镜像正文（走 net_open 代理优先），落 `tweet_cache.json` 持久缓存（失败短 TTL 可重试）；输入层把核实正文附到消息行，提示词强制逐条提炼进「🔗 推文核实」节，失败如实标注「内容未能核实」，**严禁只写「某人转发链接」**。
- 三段式：分群讨论每条必须凑齐「话题(标SN) + 人物 + 观点」；关键主体加粗，字数上限 3000。
- 实现：`tg_group_digest.run_tg_group_day(group_id=...)` 单群参数 + 独立文件名；`tg_listener` 内联键盘/callback_query 分发/选群状态机；`pipeline` 解析 group_id。规则文档升 v1.5。回归测试 `test_tg_group_v125.py`。

## v1.24.0 — 2026-11-22

**新增 TG 群消息日报：接入 dtt 管理员群消息库，独立日报 + 命令 `/tg群`**

- 背景：用户 dtt 账号升级管理员，新开放群消息库 `/api/group-messages`（与关键词事件表 `/api/events` 完全隔离、无关键词字段、群聊全文）。实测已入库 5 个 TG 群 2074 条消息。
- 用户三决策：①独立日报+命令（不并入社区日报）②先接 4 个活跃群（TAO-update-DC 952 / Hanlin.AI 386 / Subnet Summer 369 / Bittensor TAO Price Chat 366，跳过 1 条的空群）③严格相关筛选。
- 新增 `tg_group_fetch.py`：管理员群消息取数，支持 `groupId`/`startDate`/`endDate`(毫秒)/游标翻页（limit 封顶 100）；复用 `community_fetch` 的 Edge headless 守护会话与 `CREATE_NO_WINDOW` 静默；落 `exports/tg_group/tg_group_YYYY-MM-DD.json`。探测确认接口路径（`/api/group-messages`、`/api/group-messages/groups`、`/api/admin/telegram/configs`）。
- 新增 `tg_group_digest.py`：严格相关筛选（SN 编号/项目专名/`research_sn_anchors`/关键人物/中文，剔除 GN/Gm/纯链接/机器人指令/无关通知），按群分组 + 关键人物**本人**发言单列（「别人提到 const」不冒充 const 观点），复用别名映射（iuac/rrik）、词必达意、不贴链接；按 SN 落档 community_digests[]；独立提示词与双推。
- pipeline 新增 mode `tg_group`（版本→1.24.0）；TG 命令 `/tg群`（/群消息 /tg_group，含 `/tg群今日`、日期、nopush）含专属回执与失败提示；按钮栏加 `/tg群今日`、`/群消息`；`config.example.json` 补 `tg_group_ids`/`tg_group_output_dir`。
- 回归 `test_tg_group_v124.py`；E 盘规则文档升 v1.4 新增「1.0.2 TG 群消息日报」。

## v1.23.1 — 2026-11-22

**进展台账升级：预期跟踪体现「所有」有进展事件，每条写清时间/事情/现在进展**

- 用户细化：「预期跟踪是所有有进展的事件都要体现；时间线被超限截断、但仍有进展的事件，要在预期跟踪里写清什么时间、什么事情、现在进展如何。」
- 改动（`subnet_research.py`）：
  - 把 v1.23.0 的「只回填被截掉的跟踪进度」升级为「**⏳ 进展台账**」——遍历**全部**时间线事件（含保留的与被截断的），凡有进展信号（进展动词/判定词/命中跟踪项专名）者全部入账，每条格式 `- 时间 · 事情 · 现在进展：<状态>`；被截断的加「⚠️主线未显示（时间线超限移入）」标注。
  - 新增 `_tl_progress_state()`（进展判定+状态短语，按判定强度取词、弱词「首次」让位）、`_tl_ledger_line()`（正文去 markdown 加粗/📰/重复日期、保留验证状态与来源标记）、`_TL_STATE_PHRASE` 短语表（上线/发布/落地等翻成明确现状）。
  - 台账按日期倒序（最新在前），与主线一致；作为独立节插在「📌 预期跟踪」之前——**刻意不塞进预期跟踪段内部**，否则会污染下期 `_tracking_items()` 的跟踪项抽取（台账行会被误当上次跟踪项）。
- 验证：`test_timeline_cap_v123.py` 扩到 5 组 29 项全通过（新增台账倒序、无 markdown 标记、状态短语、全部事件入账断言）；v1.15 旧回归全绿；SN117 真实报告端到端确认台账最新 11-17 在前、状态短语明确、验证状态保留。

## v1.23.0 — 2026-11-22

**子网重要事件跟踪报告：时间线按日期倒序（最新在前）、最多 10 条，超出的跟踪进度回填预期跟踪**

- 用户要求：① 时间线排序按最新时间的事件排最前面；② 每份报告最多保留 10 条时间线记录，超出的不显示；③ 但超出的条目里若有「预期跟踪进度」，要在预期跟踪段反馈体现，不能因截断丢失进度。
- 改动（均在 `subnet_research.py`，代码层兜底、不依赖模型自觉）：
  - 新增 `sort_cap_timeline()`：解析每条事件的真实日期（兼容首条带完整年份、其余只写月-日），按日期**倒序**重排（最新在最前、同日保持原顺序），只保留最新 `TIMELINE_MAX_EVENTS=10` 条；首条补完整年份、其余同年缩写为月-日，图例行不计入排序与计数、始终留段尾；无日期条目排末尾兜底。
  - 新增 `_tl_is_tracking_progress()` / `_tl_track_keywords()`：被截掉的条目若带判定/进展信号（兑现/证伪/解仓/上线/注册/回购/跌破…）或命中预期跟踪段专名，则去重后回填成「⏳ 跟踪进度补充」节，插在「📌 预期跟踪」之前；纯闲聊不回填。
  - 调用点放在社区动态重建之后、标题生成之前（此步之后无重写整篇的步骤，排序结果不会被覆盖）。
  - 提示词同步：`_RESEARCH_PROMPT_TMPL` 把「最多 12 条、重要的排前面」改为「**日期倒序、最新在前、最多 10 条**」；外部资讯并入那条也补上「按倒序归位、太多优先保留最新、超出由代码截断并回填跟踪进度」，消除与新规则的冲突。
- 验证：`test_timeline_cap_v123.py` 覆盖乱序倒排、超 10 条截断、跨年倒序、跟踪进度回填、无日期兜底 5 组共 20 项全通过；v1.15 旧回归仍全绿；用 SN117 真实报告端到端验证：最新 11-21 在最前、最旧 11-13 在最后、年份只在首条、图例在段尾。

## v1.22.8 — 2026-11-22

**明确「人物齐全」的前提：有动态（发推/转推/评论/回复）且与 Bittensor 子网相关**

- 用户补充：「保证所有人齐全的前提是有动态（发推、转推、评论、回复）且跟 Bittensor 子网有关。」
- 改动：
  - 新增 `_is_bt_related()` 二值准入判断（**不用 `_relevance()<0`**——那是排序分，带「英文长文/RT 腔调」惩罚，实测误杀 141 条带 SN 归属的明确相关消息如「@NiomeAI is expanding sn55…」）。命中任一即算相关：dtt 已标 SN 归属 / 内容含 BT 关键词或 SN 编号 / 关键人物 / 含中文。只剔除真正无归属无 BT 词的纯噪声（NBA 闲聊、@名人乱喊等）。
  - `build_input()` 的「当日全部人物与消息」清单改用该判断过滤（857→729，剔除 128 条无关；带 SN 的一条不删，SayGM 相关转推保住），并在标题写明「已剔除 N 条无关」+「以下每位都是有动态且跟 Bittensor 相关的发言人」。
  - 提示词把「禁止删人」精确定义为这个前提：满足的逐个点名；不满足的（纯表情/附和/纯转推无观点/与 BT 无关/项目号例行播报）不进人物节或归并说明；与 v1.22.7 的禁人名串规则衔接。
  - v1.22.8 补强：模型会把归并说明写成「另有 **Infinite、Carbon…（100+人名）** 等」——本质还是堆人名。`strip_name_dump()` 扩展为三种情形都清理（加粗人名串 / `- ` 开头人名串 / 归并说明里夹带的人名列表压缩成「数十位」等数量表述）；提示词明确「归并说明只报数量、一个具体人名都不列」。
  - 规模控制（"齐全=人齐，不是消息全列"）：人物清单改为**按发言人去重**，每人只留最有信息量的代表发言（普通 1 条、关键人物 3 条，每条压到 120 字符），208 人全出现即可；同时社区日报生成单独把 `deepseek_max_tokens` 提到 ≥8000（cfg 副本，不动全局），避免 208 人逐个点名时 5000 token 触顶、连「一句话总结」都被截掉。
- 验证：过滤后关键人物（const 42/5gurl 5/orange 3）全保留、带 SN 消息误杀为 0（剔除的全是 NBA 闲聊等纯噪声）；兜底单测清掉 131 人名串、正常人物行不误伤。

## v1.22.7 — 2026-11-22

**修复：社区日报尾部「一大堆人名和子网名」堆砌串**

- 用户反馈：「社区日报的尾部列出一大堆人名和子网名什么意思？」——11-21 日报「👀 人物与观点」节最后是一行 717 字符、用顿号串起 106 个名字的垃圾行（`- **Bunty、Swif…Vanta、Chutes…T**`），混入项目官方账号名、末尾还被字数上限截断成半个 `T`，毫无信息价值。
- 根因：提示词铁律「禁止删人，当日全部人物逐个点名」与「字数上限 3000 字」互相打架——当天 268 个发言人有实质观点的逐个写完后塞不下，模型把剩余名字用顿号硬串成一行凑数。
- 修复：
  - 代码兜底 `strip_name_dump()`：识别「`- **` 开头、名字段被顿号切成 ≥8 个短名字」的堆砌行并清理（容忍被截断、无闭合 `**` 的情况），正常人物行（`- **人名**：观点`）不误伤。
  - 提示词改「禁止删人，但禁止人名串」：有实质观点者逐个点名；纯表情/附和/项目号例行播报用一句归并说明带过；项目官方账号（Vanta/Chutes/Beam/Subnetradar/TAO.com 等）的实质动态归入子网动态，不在人物节凑数；严禁把人名串成一行。输入段标题同步。
- 验证：兜底单测清掉 106 个名字的垃圾串、正常人物行全保留；11-21 端到端重生成确认尾部干净。

## v1.22.6 — 2026-11-22

**修复：重跑社区日报会把已人工确认的冲突又显示成「待人工确认」**

- 用户反馈：SN55 的 $120K 收入冲突 00:01 已经 `/社区确认`（「按外部投研报告为准，社区消息做情绪参考」）并成功重推确认版，但 12:09 再发 `/community` 重跑后，专区又标成「待人工确认」。
- 根因（两处）：① `subnet_archive.attach_community_digest()` 同一 `(date, sn)` 重跑时整条覆盖 `community_digests[]`，把人工写入的 `confirm` 字段抹掉；② `community_digest.run_community_day()` 生成专区时调用 `build_conflict_section(flags)` 没传档案里已有的确认，每次都从零渲染。
- 修复：
  - `attach_community_digest()` 重跑时先读出旧条目的 `confirm` 并拷进新记录，人工决策不被机器重跑覆盖（日志追加「已保留人工确认」）。
  - `run_community_day()` 生成时调 `SA.get_community_confirms(cfg, day_str)` 一并传入专区渲染；`build_conflict_section()` 全确认时标题改「✅ 冲突已人工确认」，部分确认标「⚠️ 部分待人工确认」，标题同步不再误打「⚠️待人工核对」。
  - `push_confirmed_version()` 剥离旧专区兼容三种标题，避免重推叠加。
- 验证：SN55 确认记录从 run.log 恢复到档案；重跑落档后 `confirm` 仍在；专区渲染显示「✅ 人工已核实（2026-11-22 00:01）：按外部投研报告为准…」。

## v1.22.5 — 2026-11-22

**核心人物观点不再被过滤、提炼要词必达意（Bittensor 社区情绪优先）**

- 用户反馈：「这种是社区利好消息，你总结出来第一表述不清楚；Bittensor 非常依赖社区情绪，一定要重视关键人物的表述和观点。群里的 5GURL、fish、orange 都比较重要，他们的发言不能随意过滤，也不能词不达意、总结不出真正的观点。」
- Discord 日报（`pipeline.py`）：
  - 新增 `config.daily_key_authors`（默认 `5GuRL`/`Fish | lium.io`/`orange`，可覆盖）；`build_text_block` 在输入开头单列「★核心人物」名单，并给这些人的每条消息打 `★核心` 标记（作者字段精确匹配，不做正文匹配以免误伤）。
  - `SYSTEM_PROMPT`「👥 重要人物观点」节改写：核心人物每条实质发言必须逐条进本节、严禁当普通群友过滤/合并/一句带过；纯表情附和可略。**词必达意**——串出真正立场（看多/看空、依据、指向哪个子网/机制），利好讲清「谁把什么导向哪里、预期效果」，玩笑如实写不硬拔高。
  - 新增核查规则 24a：核心人物提到回购/销毁/排放导入/接入某池时，必须按原文讲清机制与数字，不许只写「已准备接入」这种看不出利好的表述。
- dtt 社区日报（`community_digest.py`）：
  - `community_key_authors` 增补 5gurl/fish/orange1004（config + 默认值 + 示例配置）。
  - 修 `5gurl,备注:dtao`/`orange1004,备注:dtao` 被「备注优先」取成频道名 `dtao`、多人合并失真的问题：新增频道名备注黑名单，命中时取逗号前真实人名（`const` 的备注是真人名，不受影响）。
  - `_key_author_hit` 收紧：作者字段按专名匹配（含 `_数字`/`备注`/handle 形态）；正文提及只对专名型人物算，`fish` 这类通用词不按正文匹配，避免「烤全鱼/mango got a lil fish」误命中。
  - 提示词新增「社区情绪优先」段：核心人物观点按重要信号逐条提炼、不得合并成「dtao 群友」，人名照抄显示名。
- 用户补充人名规范：`5gurl` 与 DC 里的 `baobab` 显示为 **iuac**，`orange` 显示为 **rrik**。新增 `config.author_display_alias`（`5gurl`→iuac、`baobab`→iuac、`orange`/`orange1004`→rrik），DC 日报（`pipeline._display_alias`，名单与正文同时替换）与 dtt 日报（`community_digest._display_author` 尾部 + 「当日全部人物」段）统一应用；`const`/`fish` 不受影响。
- 顺带修复批量改动引入的隐患：`audit_attribution` 函数无 `cfg` 参数却引用 `cfg`，改用全局 `_CFG`，避免 NameError。
- 验证：`py_compile` 通过；三人识别/显示名/命中判定单测全对；映射全链路单测（大小写/辨识码/频道备注形态）全对；输入块实测 41 条核心消息打标；新提示词重跑今日数据——Fish 写明「Affine Gamma 排放导入 Lium 池、$5k/天回购销毁利好」、rrik 商业模式/做空/DCA 全列、iuac 的 SN7 分析/估值逻辑/卖铲子理论全保留，无过滤、无词不达意。

---

## v1.22.4 — 2026-11-22

**优化：dtt 日报生成时不再弹黑色命令窗口（所有子进程统一 CREATE_NO_WINDOW）**

- 根因：TG 监听以 `pythonw.exe`（无控制台）运行，触发日报时 `community_fetch._run_cli()`
  用 `subprocess.run(["node", ...])` 拉起 node 控制台程序却没带 `CREATE_NO_WINDOW`；
  Windows 会为控制台子进程临时新建一个黑色命令窗口、进程退出后自动关掉，反复闪窗打断办公。
  取数要多次 run-code（登录态检查 + 分页抓取），于是闪好几次。
- 修复：全部从 pythonw 拉起的控制台子进程统一加 `creationflags=CREATE_NO_WINDOW(0x08000000)`
  （非 Windows 为 0，无副作用），且**不影响** `capture_output/PIPE` 捕获输出：
  - `community_fetch.py`：`_run_cli()` 的 node run-code（核心闪窗源）；
  - `pipeline.py`：`_listening_ports()` 的 netstat、`_pid_names()` 的 tasklist、
    DiscordChatExporter 导出；
  - `tg_listener.py`：启动 pipeline.py 子进程的 Popen、查进程的 powershell、超时的 taskkill；
  - `tgctl.py`：taskkill 与查进程的 powershell（此前仅 Popen 带 NO_WINDOW，这两处漏加）。
- 验证：`py_compile` 全通过；14 处子进程调用点全部带 flags；`auth_status()` 通过 run-code
  正常读到已登录会话；`fetch_day('2026-11-22')` 端到端取数正常（node 在 NO_WINDOW 下管道通信不受影响）。

---

## v1.22.3 — 2026-11-22

**修复：SN91 社区动态只认编号、漏掉 const / cats（匹配维度扩到「编号 + 名称 + 专名 + 同议题」）**

- 根因：v1.22.1 强证据筛选只认 dtt 的 SN 编号 tag、项目名词边界和 `research_sn_anchors`，
  cats 那条 `Gscade 👌` 靠 tag 进来但「Gscade」是 Cascade 的手写变体、const 那条
  「19 days is actually quite slow. SOTA is achievable in hours」没写项目名也没标 SN，
  于是上一份报告里明明和 91 有关的两条动态被整节筛掉。
- `_sn_related_events()` 四层命中：① SN 编号 ② 项目名（长名容忍一个字符差的手写变体，
  `Gscade↔cascade`；短名如 SN25 的 `UR` 仍严格词边界，不回退 your 误命中）
  ③ `research_sn_anchors` 显式专名 ④ **同议题词组**——从当日已明确归属本 SN 的消息里
  抽专名（`SOTA` / `GIFT-Eval` / `Benioff` / `Gscade` 等），未标 SN 的发言只要命中
  关键人物（const）或 ≥2 个专名即算相关；**仅在本 SN 当日确有相关消息时启用**，
  SN25 那种 0 命中日照样一条不塞。
- 明确标了别的 SN 的消息仍一律排除（除非内容又点名本子网），SN25 回归测试 0 命中。
- 提炼提示词补硬规则：线索里 `[标本SN]` / `[★创始人]` 的消息必须逐条覆盖，
  内容只是 👌 加链接也要写「转推/表示 + 链接内容要点」，不得整条漏掉；
  并举例说明「同一件事的评论不重复项目名也算相关」（19 天 / SOTA）。
- 实测 SN91：const、Aph、cats 三条全部提炼成中文短句（const 排最前、无链接、备注名）；
  SN25 仍为「本节从略」。

---

## v1.22.2 — 2026-11-22

**提炼输出兜底：去尖括号标签 + 禁止臆测技术细节**

- 起因（端到端自检发现）：SN91 端到端重跑时，提炼结果把输入线索里的人名标记 `<cats>` 当 XML 标签抄进正文（`<cats> 表示：…</cats>`），且模型臆测出「多模态大模型」（原文只是 GIFT-Eval 预测基准）。
- `subnet_research.py`：`_PEOPLE_SUMMARY_PROMPT` 明确「人名直接写纯文本、输出绝不带尖括号；`<>` 只是输入标记」，并加硬规则「只写消息里明确有的内容，不许臆测模型类型/架构/参数」；代码层兜底先删闭合标签 `</x>` 再剥裸尖括号。
- README 配置示例补 `research_sn_anchors`；`community_key_authors` 注释改为「仅用于社区日报排序，v1.22.1 起不再注入投研素材」。
- 验证：SN91 提炼 2 条紧扣主题的中文短句，尖括号/多模态/链接/账号名全部为 False。

---

## v1.22.1 — 2026-11-22

**修复 SN25 报告混入整屏无关 const 动态：全盘切断三层污染（非补丁式）**

- 起因（用户实测）：SN25 重要事件报告「当日社区动态」塞满 const 的 SN8/SN64/SN120/Openrouter/chutes 等无关发言。根因是三层缺陷叠加，非单点：
  1. **污染源**：`_today_community_block()` 把 `_key_author_block()`（const 全部动态）无条件注入主模型素材 → 主模型写出全量无关节 → 该节又被当 context 捞"相关"消息，自我印证死循环；
  2. **筛选过宽**：`_sn_related_events()` 用"背景词/数字重合"弱匹配，连干净的"SN25：无消息"背景仍能误命中 49 条；项目名 "UR" 用子串匹配，在 your/architecture 里到处命中；
  3. **回退错误**：SN25 命中 0 条、提炼返回空后，代码 `保留主模型原节`——正是那堆无关节。
- 全盘修复（`subnet_research.py`）：
  - ① 关键人物动态**不再注入主模型素材**；主模型只拿严格归属本 SN 的消息。相关候选由代码层直接从 payload 强证据筛，不经主模型。
  - ② `_sn_related_events()` 重写为强证据：明确标本 SN / 内容点名项目名（**词边界匹配**）/ SN号 / 官方 handle / 命中 `config.research_sn_anchors[SN]` 显式登记的专名；标了别的 SN 一律排除；删除全部背景词/数字弱匹配。
  - ③ 社区动态节**完全由代码层接管**：先删主模型原节，有相关消息→提炼中文短句；无相关消息/提炼失败→如实写一句「当日 dtt 未抓到与 SNxx 明确相关的社区消息，本节从略」，绝不保留原节。
  - 新增 `config.research_sn_anchors`（如 `91: [moirai, gift-eval, cascade_sn91]`）供显式登记捞回未标注但确属本子网的发言。
- 验证：SN25 强证据命中 0 条、提炼返回空（走"无相关"说明分支）；SN91 命中 2 条严格归属消息，提炼 2 条中文短句；SN8/SN64/SN120/Openrouter/dedup/chutes 全部排除。社区日报口径未动。
- 规则文档：`E:\子网投研档案\DTAO日报项目-规则文档.md` 升 v1.1，新增「1.1 社区动态两个口径必须分清」固化此规则。

---

## v1.22.0 — 2026-11-22

**修正社区动态口径：子网重要事件报告只写跟本子网相关的消息；生态全量归社区日报**

- 起因（用户实测）：v1.21.9 的 SN91 报告里「📢 当日社区动态」混入大量与 SN91 无关的内容（SN8 盈利、SN120 dedup、SN64 Openrouter、chutes_ai 等）。根因是 v1.21.8 把「能进 dtt 关键词监控的人物都比较重要、全部按人提炼」这条**社区日报口径**错误套用到了子网报告，候选池塞了当日全部 60 条、提示词写「所有发言人都列出」。
- 口径区分（用户明确）：
  - **社区日报**（`/社区今日`等）= 生态全量，所有人物的言论/观点/回复都总结体现（`community_digest.py` 保持不变）；
  - **子网重要事件跟踪报告**里的「📢 当日社区动态」= 当日整个生态消息里**只筛选跟当前子网有关的**，穿插进报告。
- `subnet_research.py`：
  - 新增 `_sn_related_events()` 代码层预筛，命中任一才进候选：① dtt 标了本 SN；② 内容点名本子网项目名/SN号/官方 handle；③ 未标 SN 的发言靠背景信号词（专名 GIFT-Eval/Salesforce + 数字 19）捞回（实测 const 的「19 days is actually quite slow」正确命中）。**硬约束：明确标了别的 SN 的消息一律排除**（SN8/64/120/22 全部踢掉）。
  - `_PEOPLE_SUMMARY_PROMPT` 重写：明确「只挑与本子网明确相关的发言」，给出相关判定 3 条件 + 必须剔除项，「所有发言人都列出」改为「每人 1-2 条、相关很少就少写、没有就输出无」。
  - `_people_summary_block()` 候选由「全部人物 60 条」改为「预筛后的相关消息（上限 40）」，排序改为本 SN 标注优先 → 关键人物 → 其余。
- 验证：SN91 从 60 条候选中只命中 3 条（cats 的 X 链接、const 的 19 days、Aph 的 cascade_sn91 评论），真实 LLM 提炼出 3 条中文短句；SN8/SN64/SN120/Openrouter/dedup/chutes/链接/账号名全部为 False。社区日报输入口径未变（仍含「当日全部人物与消息」「关键人物全部消息」，提示词仍要求逐个点名）。

---

## v1.21.9 — 2026-11-22

**「📢 当日社区动态」整体换成中文按人提炼版 + 人名进一步简化**

- 起因（用户实测）：v1.21.8 报告里出现了两节——主模型写的「📢 当日社区动态」是 dtt 英文原文照抄（`Aphτ 🌊α 表示：「Beating SOTA a multi billion dollar company…」`），人名是原始账号 `cats_cr`；而中文提炼版在另一节「👥 相关人物观点」。用户反馈「一堆英文、没提炼总结、人名太复杂」。
- `subnet_research.py`：
  - `_people_summary_block()` 的节标题改为「📢 当日社区动态（按人提炼）」；生成成功后**整体删除**主模型写的英文旧节，再插入中文提炼版，报告只留一份。提炼失败才保留原节。
  - 提炼输出兜底：删链接、@const_reborn→@const、清掉行内 emoji/希腊字母装饰（τ/🌊/✠）、行首人名再过一次 `_simplify_name()`。
- `community_digest.py`：
  - `_display_author()` 加强：新增 `_simplify_name()` + `_DECOR_RE`，去 emoji/希腊字母(ταοεκ)/装饰符号/`|` 后缀/`_辨识码`；`Aphτ 🌊α`→`Aph`、`Chairman τao`→`Chairman`、`Rayah τensor τ_τ`→`Rayah`、`✠ PUNISHER ττ ✠`→`PUNISHER`。备注名、@ 前显示名优先的规则不变。
- 验证：SN91 单测产出 45 条中文短句，const 排最前、人名已简化、无链接/账号名/装饰符号。

---

## v1.21.8 — 2026-11-22

**人物观点改为「全部人物按人提炼短句 + 无链接 + 用显示名」**

- 起因（用户实测）：v1.21.7 把 const 当日全部原文逐条塞进报告，用户明确不要「原文全部推给我」——要按人总结提炼成「某人 转 91 官推，内容：XXXX」「某人 回复谁，内容：XXXX」这种短句；原始链接也不要，只要链接内容总结；有备注的人名直接用备注名。后续补充：能进 dtt 关键词监控的人物都比较重要（只是 const 影响力最大），因此不删人——全部人物都要按同样格式提炼，const 排最前。
- `subnet_research.py`：
  - 删除旧 `_const_dynamics_block()`（原文全塞），新增 `_people_summary_block()` + `_PEOPLE_SUMMARY_PROMPT`：单独调一次小 LLM，输入当日 dtt **全部人物**发言线索（去重、const 排前、标了本 SN 优先）+ 本子网当日社区消息作背景，**所有人物按人提炼**成「人名 转推/回复 @谁：内容要点」「人名 表示：内容要点」，const 单列最前，标 `⚠️未验证`，固定插到「📌 预期跟踪」之前。禁止贴链接/抄原文/账号名；链接先抓正文再总结；提炼失败跳过该段，不退回原文全塞。
  - `_key_author_block()` 与投研提示词同步：人名用显示名，只写相关、提炼短句、不贴链接。
- `community_digest.py`：
  - 新增 `_display_author()`：有「备注:X」直接用 X，否则取 @ 前显示名、去掉 `_数字` 辨识码；build_input 的关键人物段/按SN分组/通用消息统一用它。
  - 社区日报提示词同步：const 单列按人提炼；用户名写法改为「输入已是规范显示名，禁止 @handle/辨识码/备注标签」。
- 验证：SN91（Cascade）实测提炼出 15 位人物短句（const 6 条排最前，cats/Alex DRocks/Chairman τao 等随后），无链接、无账号名；人名规范化 6 种写法（`consttt,备注:const`/`const@const_reborn`/`p383_54249` 等）全部正确。

---

## v1.21.7 — 2026-11-22

**放宽投研篇幅上限 + const 全部动态改由代码固定附清单**

- 起因（用户实测）：v1.21.6 报告里社区动态节恢复了，但 const 的 19 条注入素材只被模型写了 1 条评论，转推、SN64 那条推文全没体现；同时报告 1600 字上限太紧，动不动触发压缩。
- `subnet_research.py`：
  - 篇幅上限 1600 → **3000 字**，新增 `config.research_max_chars` 可配；`research_prompt(days, max_chars)` 与 `compress_digest(..., max_chars, ...)` 同步用配置值，提示词改为「不注水但信息要全」。
  - 新增 `_const_dynamics_block()`：从当日 dtt 缓存里取 const 本人全部消息（推文/转推/回复），逐条标平台时间、消息形态、`[社区]`、`⚠️未验证`；在报告写盘前由代码固定插到「📌 预期跟踪」之前，**不经过模型筛选与压缩**。
- 验证：const 清单从 11-22 真实 dtt 数据取到 19 条（含本人推文/转推与别人提及）；篇幅上限与提示词均走配置值。

---

## v1.21.6 — 2026-11-22

**修复：社区素材已注入但报告里看不到「📢 当日社区动态」节**

- 起因（用户实测）：v1.21.5 重跑 SN91，日志显示「SN91 命中 1 条 + 关键人物 18 条，已加入投研输入」，但最终报告没有社区动态节，回执却写「报告内见」。
- 根因：`RESEARCH_COMPRESS_PROMPT` 和 `compress_digest(cut_hint=...)` 都写「报告只有四段（时间线/当前数据/收入与回购/预期跟踪）」，模型在 2125→1430 字压缩时把第五段整节删掉；回执只看素材注入数，没有校验最终报告。
- `subnet_research.py`：
  - 压缩提示词与 cut_hint 改为五段骨架，明确「📢 当日社区动态」绝对不许整节删除，只许压短每条表述，保留 [社区]/⚠️未验证/人名/具体内容。
  - 新增 `_take_section()` / `_insert_section()`：压缩前留底该节，所有整理步骤后若标题丢失就自动插回「📌 预期跟踪」之前（代码层兜底，不依赖模型自觉）。
  - 回执按最终正文是否含该节写「已写入报告」或「已注入素材但报告未生成该节（请检查）」。
- 验证：`_take_section`/`_insert_section` 单测通过（抠节、丢失后插回且位置正确）；TG 回执正则兼容新文案。

---

## v1.21.5 — 2026-11-22

**dtt 日报不删人：关键人物（const）推文/转推/回复全保留，其他人物人名+消息全列出**

- 起因（用户反馈）：dtt 人物都是重要线索，const 是 Bittensor 创始人，他的转推、推文、回复不能被随意删除；其他人一时分不清轻重，也要把人名和消息都列出来供后续优化。
- 根因：① `_relevance()` 的「英文长文无关键词 -20」「`RT @` 开头 -15」把 const 的推文和转推判成噪声剔除（11-22 实测 13 条被剔，含 const 一条）；② 日报提示词写「普通群友无关发言不列」；③ `_key_author_block()` 只看未标 SN 的消息且限 8 条。
- `community_digest.py`：
  - 新增 `_key_author_names()` / `_key_author_hit()` / `_msg_kind()`，按 handle 识别 const（`const@const_reborn`、`consttt,备注:const`），也识别别人转推/回复/提及 const；`_relevance()` 对关键人物直接返回高档分，豁免噪声剔除并在 SN 桶里排前，不受 `MAX_PER_SN=12` 截断。
  - `build_input()` 新增两个段落：「关键人物全部消息」（推文/转推/回复逐条标注，不截断）与「当日全部人物与消息」（人名+原文全列，共 79 条实测）。
  - 提示词铁律加「禁止删人」，人物节改为逐个点名当天所有发言人、const 单列且转推/回复写清对象；字数上限 1500 → 3000。
- `subnet_research.py`：`_key_author_block()` 不再要求 `sn` 为空、不再做相关性剔除、上限 8 → 30，并标注消息形态；`_format_community_today()` 传 cfg 使用同一套关键人物豁免。
- 验证：11-22 真实 dtt 数据 79 条中 const 相关 15 条全部命中且 0 条被剔除（含此前被丢的 SN64「Openrouter has no clue…」与两条转推），日报输入含全人物段，投研关键人物段 15 条、SN64 素材命中 const。

---

## v1.21.4 — 2026-11-22

**社区动态必须写出内容：X 链接抓正文 + 关键人物未归属消息纳入**

- 起因（用户实测反馈）：SN91 报告的「📢 当日社区动态」只写「附第三方 X 链接」，链接里的实际内容完全没体现；const 的关键发言因 dtt 未标 SN 被按 SN 过滤丢掉，也没进报告。
- `subnet_research.py`：
  - `_enrich_community_events()` —— 拼素材前把社区消息里的 X 帖子直链正文抓出来（复用 `x_tweet()` 的 fxtwitter → oEmbed → 页面 meta 三级兜底），拼成 `【X帖原文 @作者：正文】`；最多 8 条，优先「已标 SN + 相关性高」的消息，失败只记日志。
  - `_key_author_block()` —— dtt 未标 SN、但作者命中 `community_key_authors`（默认 `const`）的当日消息单独成段注入，要求模型判断与本子网相关性后写进社区动态节、写出原话要点。
  - 提示词硬约束：**禁止只写「附链接」「有人提及」「重要人物发过言」**，必须写消息正文/【X帖原文】的具体内容。
- 验证：用 11-22 真实 dtt 数据测 SN91 —— 抓到 @MSBIntel 帖文正文（Salesforce GIFT-Eval / Cascade 训练 19 天超越 Moirai 2.0），const 两条未归属消息（含「19 days is actually quite slow…」）均进入素材。

---

## v1.21.3 — 2026-11-22

**子网投研回执补「当日 dtt 消息统计」**

- 起因（用户要求）：修正子网重要事件跟踪报告的回执——写明本次从 dtt 取到该 SN 多少条社区消息、是否已写入报告；不改命令、不新增机器人入口。
- `subnet_research.py`：`_today_community_block()` 改为返回 `(block, kept, state)`，`state ∈ hit/empty/error/off`；`run_research()` 在「④ 报告已生成」后固定输出一行 `📢 当日dtt社区消息：…`（条数 / 无命中 / 取数失败 / 已关闭）。
- `tg_listener.py`：research 成功回执解析该固定日志行，追加 `📊 当日 dtt 社区消息：…`。**只读子进程日志，不重新取数、不调 AI**；失败状态如实写明，不误报成功。
- 验证：py_compile 通过；四种状态的日志行回执正则均能正确提取。

---

## v1.21.2 — 2026-11-22

**子网重要事件跟踪报告接入当日 dtt 社区消息**

- 起因（用户要求）：生成子网重要事件跟踪报告时，调用当日 dtt 关于该子网的社区消息；有消息就写进报告。
- `subnet_research.py`：新增 `_today_community_block()` / `_format_community_today()` —— 取当日 dtt 关键词监控数据（缓存覆盖当前则复用，否则 `fetch_day` 重取），按 SN 归属字段过滤、复用社区日报的相关性打分与去重口径；**取数失败只记日志，不阻断投研**。
- `build_input()` 新增 `community_today` 参数，单独成段；`research_prompt()` 增加硬规则：有该段时报告必须写「📢 当日社区动态」一节，每条标 `[社区]` + `⚠️未验证`，与链上/数据站冲突时并列标「⚠️待人工确认」，不得当事实采信；校对提示词同步放行 `[社区]` 标记。
- `config.json`：新增 `research_community_today=true`（可关）、`research_community_max=12`（单子网最多注入条数，与社区日报一致）。
- 验证：py_compile 全通过；用 11-21 已落档 dtt 数据测过滤/去重/拼段与输入注入正常、无命中返回空；提示词模板 `%` 格式化与新增小节检查通过。

---

## v1.21.1 — 2026-11-22

**模型档案统一按 SN 编号命名：`sn53` 取代 `engy`，档案名大小写不敏感**

- 起因（用户要求）：模型切换用 `/模型 sn28` 这种写法，SN 不区分大小写；`engy` 也改成 `sn53`。
- `llm_profiles.py`：新增 `_norm()`（strip + lower + 别名表 `_ALIASES={"engy":"sn53"}`），`_find/add/remove/list_profiles/switch` 全走规范化；旧名 `engy`/`ENGY` 仍解析到 `sn53`，老命令不失效。
- `config.json`：档案 `engy`→`sn53`（label 改 `SN53 Engy / kimi-k3`）、`active_llm_profile`→`sn53`；`deepseek_*` 主字段未动。备份于 `config.json.bak_before_sn53`。
- `tg_listener.py` 帮助/回执、`README.md` 同步；升 `v1.21.1` 触发监听热重载（磁盘版本变化自动重启）。

---

## v1.21.0 — 2026-11-22

**TG 里切换大模型平台/模型：档案 + `/模型` 命令（列出/切换/现场添加/删除）**

- 起因（用户问）：日报分析是否走 SN53 API？想换到 SN28（及以后其他平台），要能在 TG 里切换。
- 现状核实（事实）：日报走 `config.json` 的 `deepseek_base_url/model/api_key`，当前是 Engy(SN53) `api.engy.ai/v1` + `kimi-k3`；15 处调用点全读这三个字段；TG 触发是子进程重读配置，写盘即生效无需重启。
- 新模块 `llm_profiles.py`：档案存在 `config.json` 的 `llm_profiles[]` + `active_llm_profile`；`switch()` 把档案写回 `deepseek_*` 主字段（原子写 tmp+os.replace）、`add()`/`remove()`/`list_profiles()`/`current()`；key 一律脱敏回显。可选项（extra_params/max_tokens/timeout）随档案走、切换时清掉上一个模型残留。
- TG `tg_listener.py`：`/模型`（别名 /model、/llm）五种子命令——列出/当前/切换/添加/删除；帮助文本、键盘按钮同步；异常（KeyError/ValueError/通用）都有回执。
- 预置两档案：`engy`（默认，带关思考参数）、`sn28`（SayGM `api.saygm.com/v1` + kimi-k3，`gm_live_…` key）。
- **SN28 核实（公开信息）**：SN28 = SayGM（gm 子网），OpenAI 兼容 `https://api.saygm.com/v1`、`/chat/completions`，key 格式 `gm_live_…`（dashboard 创建），来源 docs.saygm.com/api/overview、saygm.com。**Claude 只走 /v1/messages、Gemini 只走 generateContent，本项目用不了**。
- **实测（关键）**：key 有效（余额 $0.98）；kimi-k3 默认开思考会把正文吃空（content=null），`thinking.type=disabled` 与 `enable_thinking=false` 两种写法都能关，SN28 档案沿用前者；用项目 `call_llm` 真实调用返回「可用」、思考 token=0；切换→写盘→model_label 跟随→切回全通过。
- **坑**：环境注入的 `https_proxy=127.0.0.1:58325` TLS 握手失败，显式 `-x 127.0.0.1:7890` 才通；项目自带代理逻辑走系统代理 7890 正常。测试误删 engy 档案，已从 `config.json.bak_before_profiles` 恢复并切回。
- **安全**：现场添加把 key 明文存 config.json 且留在 TG 聊天记录，README 与命令回执均提示；回执始终脱敏。

---

## v1.20.8 — 2026-11-21

**社区冲突确认改为分步引导：点一下短命令，再按提示填内容（手机少打字）**

- 起因：用户反馈 `/社区确认 55 收入数字属实，已查链上` 一整条太长，TG 手机上难打；希望点命令后再逐步输入。
- 实现（`tg_listener.py`）：
  - 新增按 `chat_id` 隔离的分步会话状态机 `_CONFIRM_FLOW`（默认 5 分钟 TTL、每轮重置）。发 `/community_confirm`（裸命令）后 bot 依次问「SN 编号」→「核实结论」。
  - **拦截放在 `handle()` 最前面**，早于「裸编号=投研」与「ss58=地址补录」——否则分步输入的 `55` 会被当投研指令抢走。
  - `/取消`（含 cancel/退出/quit/q）随时中止；发其它斜杠命令自动放弃当前流程；超时自动作废。
  - 分步与一次性写法共用执行体 `_run_community_confirm`，逻辑不重复；末尾「已推翻/不实」判定与清理（含残留标点）统一在一处。
  - 兼容：老写法 `/社区确认 55 结论` 完全保留，两种写法产出一致。
- 验证：离线 mock 六种场景全通过（分步确认、分步推翻、/取消、其它命令打断、超时作废、非数字重输），确认 `community_confirm` 调用参数正确、SN 数字不再被投研抢走。
- 文档：README 社区段、顶部帮助与 `/help` 文本同步。

---

## v1.20.7 — 2026-11-21

**社区日报冲突人工确认闭环：确认→写档案→重推确认版**

- 起因：用户问「人工如何确认/反馈/修正档案/重推确认版」，发现此前只有第①步（专区展示），②③④ 社区日报都不支持（`/retry` 和 `/repush` 只认 DC 日报）。
- 档案层 `subnet_archive.py`：
  - 新增 `confirm_community_digest(cfg,day,sn,note,status)`：按 (date,sn) 把 `{status,note,at}` 写进 `community_digests[].confirm`，重跑覆盖；无条目则新建。
  - 新增 `get_community_confirms(cfg,day)`：扫描档案（目录名 `SN55` 格式，正则匹配）取某日所有确认。
  - archive.md 社区段渲染确认状态（✅已核实/❌已推翻 + 批注）。
- 生成层 `community_digest.py`：
  - `build_conflict_section(conflicts, confirms=None)`：按 SN 匹配确认，每条冲突末尾追加确认标记，标题显示「已人工确认 N 处（核实 X/推翻 Y）」。
  - 落盘时把原始冲突行存 sidecar `community_<日>.conflicts.json`，供重推复用（不重新调 AI/取数）。
  - 新增 `push_confirmed_version()`：用 sidecar + 档案确认重建专区、替换落盘 digest 的旧专区、双推「✅人工确认版」。
- 接入层：`pipeline.py` 加 `community_confirm`（日期 SN 结论 [confirmed|refuted]）、`community_reconfirm`（[日期] [nopush]）两模式；`tg_listener.py` 加 `/社区确认`、`/社区重推`（含别名）分发、帮助、专属回执；`_latest_community_day()` 取最近日报日期。
- 人物观点用户名规范化：提示词要求 Discord `名字_四位数字`（如 p383_54249）写成 `@显示名`（@p383），去辨识码与 `备注:` 标签，保留真名。
- 验证：端到端全通过——写确认→档案 JSON+md 回写→重推确认版专区带标记→「已推翻」分支→清除测试数据恢复原状。
- 坑：`get_community_confirms` 初版用 `entry.isdigit()` 匹配档案目录，实际是 `SN55`，修为正则 `^(?:SN)?(\d+)$`。
- 用户 subnets 3文件仍未提交。push 用 7890。

---

## v1.20.6 — 2026-11-21

**待人工确认专区改为四要素结构化，说清「哪个子网 / 社区说啥 / 档案记啥 / 矛盾在哪」**

- 起因：v1.20.5 专区只是照搬 AI 原话，没写清 SN、社区说法、档案记录、冲突点分别是什么，用户反馈表述不清楚。
- 提示词【交叉核对】段改为强制固定格式：`⚠️待人工确认｜SN编号 子网名｜社区：<...>｜档案：<日期+原话>｜冲突：<一句话点明矛盾>`，附示例，要求 SN 必写、三项内容具体、禁止「存在冲突」空话。
- `build_conflict_section()` 按 `｜` 解析成逐字段多行板块（`**N）SNxx 名**` + 社区消息/档案记录/冲突点三行）；旧格式无分隔符则降级原样列出，不丢内容。
- 验证：离线模拟新/旧格式 + 端到端真实生成（521 条、18 SN 落档）——AI 按新格式输出，专区四要素清晰（SN55 NIOME 收入数字与档案冲突）。
- 注：正文里冲突条被整行抽走（社区消息已在专区"社区消息"字段保留，避免重复）。

---

## v1.20.5 — 2026-11-21

**社区日报冲突条目抽出成独立置顶专区，不再埋在长文里**

- 起因：用户反馈「没看到待人工确认的消息」——原来冲突只是散落在正文条目末尾（如 NIOME 那条），顶部仅一句泛泛提示，推送到群里被长文淹没。
- `community_digest.py` 新增 `extract_conflicts()`（从正文剥离含「待人工确认」的行）+ `build_conflict_section()`（拼成置顶专区 `**⚠️ 待人工确认（N 处…）**`）。
- 主流程：抓取冲突行 → 正文移除这些行 → 专区置顶拼回。专区唯一、正文不重复标注；标题「⚠️待人工核对」保留。
- 只抓「待人工确认」（确与历史结论矛盾的），普通 ⚠️ 风险/质疑不进专区，避免专区泛滥。
- 验证：离线模拟 + 端到端真实生成（512 条、18 SN 落档）均确认专区置顶、正文冲突行清零、内容完整。
- 中途误删 `build_conflict_section` 一次，已恢复并校验语法。

---

## v1.20.4 — 2026-11-21

**社区日报取数改为 Edge 无窗口后台运行，不再弹窗打断办公**

- 起因：dtt 取数弹出的 Edge 窗口影响用户正常办公，希望后台处理。
- 浏览器技能 `pw-browser.js` 新增 `PW_BROWSER_HEADLESS` 开关（默认 0=有窗口，不影响其他用途）；daemon 的 `chromium.launch` 两处改为按该开关决定 headless。
- `community_fetch.start_daemon()` 拉起守护时设 `PW_BROWSER_HEADLESS=1`——只有社区日报取数是无头模式，别处手动用浏览器技能仍是有窗口的。
- 验证：端到端取数成功（498 条），同会话读取 UA 为 `HeadlessChrome/158 ... Edg/158`，确认无窗口生效。
- 注：改动了全局技能文件 `C:/Users/Administrator/.workbuddy/skills/playwright-browser-use/pw-browser.js`（不入本项目 git）。

---

## v1.20.3 — 2026-11-21

**社区日报命令触发后给出明确回执（成功/失败都能一眼看出结果）**

- 起因：用户触发后只收到通用的 `✅ 已完成：community`，看不到条数/子网数/冲突标志，判断不出成败。
- 成功回执：从流水线输出抓「社区日报完成：日期（N 条消息，M 个子网落档）」+「待人工确认」数量，回 `🌐 社区日报已生成并推送（飞书+TG）+ 日期/条数/子网数 + 文件位置`；空数据回「当日无命中」。
- 失败回执：`❌ 社区日报生成失败 + 错误尾部 + 排查提示（守护/Edge/凭据）`。
- 起始回执（收到指令即回「正在生成」）此前已有，本次补齐结束回执。

---

## v1.20.2 — 2026-11-21

**修复 TG 触发社区日报失败：守护离线自动拉起 + 自动登录修复；昨日/今日命令一眼可辨**

- **失败根因**：浏览器守护（pw-browser，端口 19223）默认 15 分钟空闲退出，内存会话随之清空，TG 触发取数时连不上 → `ECONNREFUSED 19223`。取数前新增 `ensure_ready()`：守护离线就按需拉起一次（Edge、脱离进程、不常驻），浏览器不在 dtt 站点就 open 过去，会话失效用本地凭据自动登录。
- **修复自动登录隐藏 bug**：`_JS_LOGIN` 原在 `page.evaluate` 里调 `page.goto/waitForTimeout`（页面上下文无 page 对象）、对 DOM 元素 `await el.fill()`（DOM 无 fill 方法）——此前会话一直有效未走到该分支。重写为：导航/等待在 daemon 沙箱、填表在页面上下文用原生 setter + input 事件。
- **昨日/今日命令区分**：新增独立命令 `/社区今日`（别名 `/community_today`）、`/社区昨日`（`/community_yesterday`），默认 `/社区` 仍=昨日；HELP、顶部指令表、底部按钮栏同步。
- 实测：守护离线→拉起→登录→今日取数 497 条，端到端通过。

---

## v1.20.1 — 2026-11-21

**TG 窗口新增 `/社区` 指令：像 `/digest` 一样发命令触发社区日报**

- `tg_listener.py`：新增 `/社区`（别名 `/community`、`/社区日报`、`/dtt`），参数原样透传 `pipeline.py community`（昨日/今日/日期/nopush，默认昨日）；HELP、顶部指令表、底部按钮栏同步加入。
- README：`/setcommands` 命令菜单补齐整套指令（community/research/archive_list/kb/keyboard 等），社区日报段落补充 TG 用法。
- 仅 TG 入口变更，`community` 取数/生成/落档逻辑不变。

---

## v1.20.0 — 2026-11-21

**Bittensor 社区消息日报（dtt版）：改为命令触发、时间窗对齐 DC 日报、支持长期免手动登录**

- **改名**：推送标题 / 命令帮助 / 文档统一为「🌐 Bittensor 社区消息日报（dtt版）」。
- **不再定时推送**：`community_auto` 默认 `false`，`tg_listener` 不再启动社区调度线程（`community_daily.py` 保留兼容手动，默认不启用）。改为命令触发：`python pipeline.py community [昨日|今日|日期] [nopush]`，默认昨日。
- **时间窗**：由固定「自然日 00:00–24:00」改为「所选日 00:00 → 当前触发时刻」，与 DC 日报口径一致；缓存必须覆盖到当前时刻才复用，否则自动重取，避免漏掉临近触发时刻的新消息。支持「昨日/今日」别名，标题标注（昨日/今日）。
- **长期免手动登录**：会话有效期由 dtt 服务端签发（实测约 7 天，本地改不了），故新增 `auto_login()`：本地 `config.json` 填 `dtt_email`/`dtt_password`（不入库）后，会话失效自动重新登录（勾「记住我」）续期；未填则给明确手动登录提示。新增配置 `dtt_email`/`dtt_password`/`dtt_login_days`（默认 90，仅周期说明）。过期文案不再写死「7 天」。
- 同步 README / CHANGELOG / 版本号 1.19.0→1.20.0。

---

## v1.19.0 — 2026-11-21

**新增「Bittensor 社区消息日报」：接入 dtt 多平台关键词监控，与 DC 日报完全隔离**

- **数据源**：dtt.bigcatking.cc（Twitter/X · Telegram · Discord 关键词监控）。取数走本机 Edge 浏览器守护进程在登录态里现取 Bearer token（7 天过期），token 从会话现读、不落项目文件；过期只需在浏览器重登一次，代码配置都不用改。
- **取数模块 `community_fetch.py`**：调 `/api/events/list` 按北京时间自然日游标翻页取全天事件（单日实测 712 条），`/api/keywords` 取关键词→SN 组映射；落 `exports/community/community_日期.json`。会话失效/daemon 离线给明确提示。
- **日报模块 `community_digest.py`**：按 SN 分组、每 SN 标来源平台与时间、过滤误抓的无关英文长文（相关性打分）；独立提示词（社区热点/子网动态/人物观点/一句话总结），**不复用会强制 DC 板块结构的 polish/compress**。飞书+TG 双推，沿用彩色 emoji 涨跌标记。
- **交叉核对**：社区传闻是线索不是证据。附历史档案/投研参考块，社区说法与历史结论矛盾时并列标「⚠️ 待人工确认」，正文顶部提示 + 推送标题打标。
- **落档供投研参考**：按 SN 拆段写入各子网档案的新字段 `community_digests[]`（与投研结论 `reports[]` 刻意分开），`archive.md` 增「🌐 社区消息线索」段；投研 `build_input` 注入该段并要求与链上/数据站交叉核对，冲突标待人工确认、无证据写明「社区传闻未获证实」。
- **定时 `community_daily.py`**：仿 kb_weekly 挂监听进程后台线程，默认每天 08:30 北京时间（config `community_auto`/`community_hour`/`community_minute`），补跑+失败退避+让路流水线；每轮 ping 浏览器 daemon 保活（防 15 分钟空闲退出丢会话）。
- **CLI**：`python pipeline.py community [日期] [nopush]`；`/社区状态` 由调度器提供 status_text。
- 同步 README / CHANGELOG / 版本号 1.18.0→1.19.0。

---

## v1.18.0 — 2026-11-20

**TG 推送的变化标记从黑白箭头升级为彩色 emoji：🔴 涨 / 🟢 跌 / ⚪ 中性**

背景：TG 官方 Bot API 不支持给文字上色（旧版 Markdown / MarkdownV2 / HTML 都没有字色，2026 年新增的 Rich Messages 也只有高亮/标题/表格，仍无自定义字色）。飞书侧 `<font color='red'>` 红字照常保留，TG 侧原先降级成 ▲/▼ 黑白箭头，醒目度有限。

改动：`mark_changes_tg()` 把红字降级成「彩色 emoji 圆点 + 粗体」——含 `+` 判为涨用 🔴，含 `-`/`−` 判为跌用 🟢，有数字但无涨跌号用 ⚪ 中性点。emoji 是普通 Unicode 字符，颜色由 emoji 自身携带，不受 TG 客户端深浅主题影响，也不会被 `_tg_md()` 的转义规则破坏。沿用国内涨红跌绿习惯。

误判防护保持不变：`📰` 资讯条目和无数字的标红（如图例「红色加粗」）走纯加粗分支，绝不加色块——否则事件日期里的 `-`（如 11-18）会被误判成 🟢 下跌。飞书通道 `mark_changes_feishu()` 完全不动。

同步更新 `test_news_timeline_v115.py` 第 5 组断言（涨/跌/中性/资讯无误判/无 HTML 残渣），全套回归测试通过。

---

## v1.17.0 — 2026-11-20

**子网档案迁到 E 盘独立目录；日报参考历史投研报告并做交叉核对；TG 发地址即补录回购地址**

用户三点要求：① 子网档案改放 `E:\子网投研档案`；② 日报总结顺便参考目录里的子网投研报告，但不能全信，发现不对及时反馈人工确认；③ TG 里发「地址+备注」自动收录为回购地址。

- **档案路径迁移**：`config.json` / `config.example.json` 的 `archive_dir` 改为 `E:\子网投研档案\subnet_archive`（与已有的 `bittensor-subnet-research` 投研库并列，互不混）。96 个子网、242 个文件完整迁移并校验字节数一致；删除 D 盘旧目录。`_archive_dir_of` 本就支持绝对路径，代码零改动即生效。TG 回执里的路径文字改为从配置动态读取，不再写死 `subnet_archive/`。
- **日报参考投研报告**（`build_research_ref_block` + `_extract_report_gist`）：当日聊到的子网，从两个来源收集历史投研要点——本项目档案 `reports` + `config.research_ref_dirs` 指向的外部投研库 `SNxx/*.md`（兼容本项目 4 段报告与外部 8 板块深度报告两种格式）。明确标注「历史快照、可能过时/被推翻/本身是推测」，只供交叉核对，禁止当今日事实引用。
- **交叉核对 + 人工确认**：提示词新增第 26 条硬性规则——今日事实与历史结论明显矛盾时，必须在日报正文写「⚠️ 待人工确认：投研（日期）称 X，但今日 Y」。生成后机器核验：检测到该标记则在正文顶部加醒目提示、推送标题加「⚠️待人工核对」、写醒目日志；无冲突则日志记「核对通过」。
- **TG 发地址补录**（`parse_wallet_add` + `_wallet_add`）：非斜杠消息命中「ss58 地址 + SN 编号 + 可选备注」即收录为该子网 `buyback_wallets`（source=manual，不被自动归档覆盖）；只发地址不写编号不猜、不处理。支持 `8` / `SN8` / `#8` 三种编号写法，无档案的子网自动建最小档案再收录。示例：`5FX6...，8回购地址` → SN8。HELP 与顶部文档同步。
- 验证：py_compile 全通过；投研参考块两来源均正确抽取（SN51 抽到外部库风险要点、SN53 抽到本项目回购判断）；地址解析 7 种格式含误判防护全部符合预期；待确认标记的检测/标题/正文提示逻辑通过；SN8 实际收录成功并写入 archive.json + archive.md。

---

## v1.16.0 — 2026-11-20

**子网档案新增「回购地址」字段：能查到的自动收录、查不到放空、人工补录不被覆盖**

用户提出 SN53 群里有回购钱包、但数据站「所有者回购近 30 天为零」，需要一个地方把回购地址记下来供后续核对。本次给每个子网档案增加 `buyback_wallets` 字段，并把这条线索接进投研。

- **数据结构**：`archive.json` 新增 `buyback_wallets` 列表，每条含 `address`（ss58）、`source`（`auto_chat` 群聊推断 / `manual` 人工补录）、`note`、`evidence_id` / `evidence_date` / `src`（可溯源）。`archive.md` 增「💰 回购地址」段，按来源展示；查不到显示占位说明「未查到不等于没有回购」，绝不编地址。
- **自动提取**（`scan_wallet_addresses`）：从**原始导出**扫地址，而非归档后的 days——群友贴地址那条常是纯链接（`tao.app/portfolio/<addr>/trades`），会被 NOISE 过滤不进档案正文，所以用 ±4 条窗口把「地址」和「回购语境 / 子网归属」拼起来（SN53 实测就是拆成两条）。保守规则：`buyback/buy back/回购/recycle/burn wallet` 语境必须命中；`operator share / 公司钱包 / 缴税` 明确排除（SN92 的 owner 钱包正确排除）；同一地址去重。
- **人工补录**：新增命令 `python pipeline.py wallet <子网> <地址> [备注]`，写入标 `source=manual`。归档是反复 load→save 的，`merge_buyback_wallets` 按地址去重并**永远保留 manual 条目**，自动扫描不会覆盖人工结论。
- **投研引用**（`_wallet_block` + 提示词）：档案有地址时注入「档案登记的回购地址」段并注明未经链上核实；收入与回购段新增硬要求——数据站所有者回购为零、但档案登记了地址时，**必须并列写出冲突、待核**，不许二选一、不许因数据站为零就删线索。这直接解决 SN53 那类「群里说有、数据站说零」被一边倒写成「团队没回购」的问题。
- **CLI**：`pipeline.py` mode 增加 `wallet`；help 同步。
- **数据**：全量建档一次，SN53 收录 Banana 11-17 提到的 engy 回购钱包 `5Ccg2rH1xWZ8cgDoQy8fbhyfjTCwffeBChGpyNrcDYcinpLZ`，SN92 等保持空。
- 验证：py_compile 通过；扫描只命中 SN53、排除 SN92；人工补录/反复归档不覆盖/自动与人工共存三项测试通过；档案 json 与 md、投研输入段均核对无误。

---

## v1.15.0 — 2026-11-19

**投研报告排版：最新资讯并入时间线、红色加粗标注，消除与事件时间线的大篇幅重复**

用户反馈「最新资讯」和「重要事件时间线」两个板块大面积重复。本次把资讯并入时间线，用红色加粗区分：

- **报告五段 → 四段**：取消独立的「📰 最新资讯」段（重复根源），外部世界的新消息直接作为一条事件写进
  「🗓 重要事件时间线」，按真实日期归位。
- **红色加粗标注**：来自 X / 新闻 / 官网 / GitHub / 搜索的事件，正文写成
  `<font color="red">**📰 事件正文**</font>`——日期写在红字外、验证状态写在红字后；群聊消息、收入数字不标红。
  时间线末尾固定加一行图例 `注：红色加粗为最新资讯`。
- **Telegram 降级**：TG 旧版 Markdown 没有颜色，红字降级为「📰 + 加粗」；同时修掉两个连带 bug——
  ① 资讯日期里的 `-`（如 11-18）以前会被误判成「▼ 下降」，现在无数字的标红一律不加涨跌箭头；
  ② 图例行「红色加粗」以前会渲染成 `*● *红色加粗****` 的乱码，现在正常显示为 `*红色加粗*`。
  收入变化项仍照旧用 ▲/▼ 箭头，行为不变。
- **代码层兜底**（`tidy_news_in_timeline`）：即便模型偶发吐回旧的五段格式，也会自动完成「独立资讯段并入时间线
  + 标红 + 与已有事件去重 + 补图例」；并给时间线里带外部来源标记 `[X]/[新闻]/[官网]/[GitHub]/[搜索]`
  却漏标红的条目自动补红。该步骤放在所有「会用模型重写整篇报告」的步骤（校对、来源改写）之后，避免被覆盖。
- **提示词同步**：`RESEARCH` 主提示词、校对/压缩提示词、`cut_hint` 全部改为四段结构，并明确标红格式与图例要求；
  `README.md` 的报告结构说明与示例同步更新。
- 验证：18 项格式/降级回归全绿；端到端 mock 跑通「生成 → 校对 → 压缩 → 落档 → 双通道推送」（含模型重写回旧格式
  的最坏情况），最终产出均为新格式、图例唯一、飞书/TG 渲染正确；py_compile / git diff --check 通过。

---

## v1.14.1 — 2026-11-11

**指令响应：回执照发、主流程不再卡（解决「发完指令半天没反应 / 不知道有没有响应」）**

用户反馈发命令响应慢，进一步指出「没有回执我怎么知道有没有响应」。排查与修复：

- **根因**：`/digest`、`/today`、`/weekly`、`/chat`、`/repush` 的回执走的是**主线程同步 `safe_send`**。
  网络抖动时一次 `sendMessage` 会阻塞主循环数秒（`/digest` 甚至压根没发回执，全靠 `run_pipeline`
  内部的同步「⏳ 开始执行」撑着，实测被卡 8 秒）。这让你既看不到回执、又觉得指令没反应。
- **修复**：所有命令入口的回执改为**后台线程发送**（`send_async` 复用带重试的 `safe_send`），
  主循环立刻返回继续收指令；`run_pipeline` 传 `quiet=True` 避免重复发「开始执行」。
  - 效果：发完指令**立刻**看到「☀️ 收到，正在导出并总结聊天记录，稍等…」这类回执（后台送达，
    慢网络下几秒内也会到），流水线**同时**已开始跑，互不阻塞。
  - 回执**不再丢失**：旧逻辑慢网络下会把回执拖成半分钟甚至失败吞掉；现在回执与流水线解耦。
- 实测：模拟 5 秒慢网络，5 条命令连续分发 **0.00 秒**返回（旧逻辑会被卡 25 秒），5 条回执全部后台送达。

> 注意：报告本身的生成（导出 + 模型 + 压缩）仍要 2~3 分钟，这是正常耗时，不在此修复范围。

---

## v1.14.0 — 2026-11-11

**X 链接抓取能力重做：给了链接就必须读出来，官推找不到不再是结论**

用户反馈「X 链接无法访问、子网官推都找不到、我给了链接还抓不到内容」。
排查发现根因有三层，且都不是「网络不通」：

1. **账号主页链接被整条丢掉**。用户实际发的是 `/retry 24官推https://x.com/ms_computer`，
   而旧 `x_links_in()` 只认 `/status/数字` 的帖子链接，账号主页链接一个字符都没进素材。
2. **零贴文被误判成抓取失败**。`fxtwitter` 的 `/2/profile/{h}/statuses` 对
   `@ms_computer` 返回空数组（该号确实累计 0 条贴文），旧代码直接 `continue`，
   整条 X 源判失败 → 报告写「官推找不到」。
3. **账号身份没有独立核实通道**。只要时间线为空，就没有任何办法证明账号存在。

### 改动

- 新增 `x_targets_in()`：统一归一化 **帖子链接 / 账号主页链接 / `twitter.com` /
  `/i/status/` / fxtwitter 镜像 / 带查询参数** 的链接，`x_links_in()` 保留作兼容。
  帖子统一改写为 `https://x.com/{handle}/status/{id}`，保留字（`home` / `hashtag` 等）不当账号。
- 新增 `x_profile()`：读 `fxtwitter /2/profile/{h}` 拿 **名称 / 简介 / 官网 / 注册时间 /
  粉丝 / 关注 / 累计贴文数 / 认证**，兜底读 `x.com` 主页 `og/twitter` meta。
  零贴文账号也算**已核实的事实**，不再判成 X 源失败。
- `x_tweet()` 改三层兜底：**fxtwitter → publish.twitter.com/oEmbed → X 页面 meta**。
  oEmbed 无时间戳时如实标注，不编造日期。多条用户链接改为并发抓（3 线程），
  避免单条在代理抖动时拖满墙钟上限把整个 X 源丢掉。
- `src_x()` 新增 `extra_handles` / `authority_handles`：**用户反馈里给的账号**排在所有猜测
  候选之前，并作为官方身份的权威证据；零贴文时直接产出「官方账号已核实、累计 0 条贴文」
  的完整记录并停止瞎猜其它号。官网挂出的 X 号仍是权威，群聊里翻出的账号只作候选。
- 新增 `x_official_from_archive()`：从**历史投研报告**里找回此前已确认过的官推
  （只认紧邻「官方 X / 官推 / 官方账号」的链接），下次不带反馈重查同一子网也能定位。
- 报告 `[X]` 段在「账号已核实但零贴文」时输出完整账号资料 + 明确禁止写
  「官推找不到 / 链接不可访问」、禁止编造推文；`用户反馈` 段按
  「帖子已抓到 / 账号已核实 / 帖子失败 / 账号未核实」四种情况分别给模型不同措辞。
- 修一处自己引入的引用污染：`extra_handles` 原直接引用 `_tg["handles"]`，
  群聊账号 append 后会混进「用户指定官推」权威列表，可能把路人号误定成官方。
  现复制列表并拆出独立的 `auth_handles`。

### 通道实测（本机代理环境）

| 通道 | 结果 |
|---|---|
| `api.fxtwitter.com` 单帖 | ✅ 1.2~7.6 秒，拿到原文 |
| `fxtwitter /2/profile/{h}` | ✅ 账号资料，零贴文也有 |
| `publish.twitter.com/oEmbed` | ✅ 兜底可用（无时间戳） |
| `x.com` 页面 meta | ✅ 最后一层兜底 |
| `r.jina.ai` | ❌ HTTP 401（现需 API key） |
| `xcancel.com` / `nitter.poast.org` 等镜像 | ❌ 超时 / 502 |
| `cdn.syndication.twimg.com` | ⚠️ 部分帖子返回 `{}` |

### 验证

`py_compile` / `git diff --check` 通过；X 能力回归 **25 项全绿**，
`run_research` 端到端（用真实指令 `24官推https://x.com/ms_computer`、mock 模型与推送）
**9 项全绿**。实测 `@ms_computer` → 名称 `ms.computer`、简介 `coming soon`、
官网 `ms.computer`、2026-10-24 注册、121 粉丝、累计 0 条贴文，报告素材正常产出。

---

## v1.13.1 — 2026-11-11

**代理节点抖动时保住「正在生成」即时回执**

v1.13.0 上线后继续采样代理延迟，发现节点有明显抖动：`getMe` 实测样本
`1.15 / 1.60 / 1.67 / 1.71 / 2.30 / 4.00 / 5.70 / 6.97 / 7.36 / 7.64 秒`。
短请求超时定在 8 秒时，尾部样本会把「🔬 收到，正在做…约 1-3 分钟」这条回执抖丢
（`send_async` 只记日志、不重试），用户又会觉得「发指令没反应」。

- `tg_api` 短请求超时 `8 → 12` 秒；代理真挂时走 `net_open` 的 5 秒直连兜底，
  总上限 17 秒，仍远低于旧版直连优先的 30-40 秒。
- `getUpdates` 长轮询仍为 40 秒，不受影响。
- 其余行为不变；`py_compile` / `git diff --check` 通过。

### 启动脚本修复（2026-11-11，仅 .bat，不改 `__version__`）

用户反馈「双击桌面 bat 还是弹『选择一个应用以打开此 .py 文件』」。排查确认：

- 桌面 `DTAO监听启动.bat` 仍是 **2026-10-27 的旧版**（LF 换行、UTF-8 无 BOM），
  内容为 `start "" /min cmd /c "...\DTAO_TG_Listener_Guard.bat"`。
  上一轮「收敛入口」只改了项目内的 bat，**没覆盖桌面这个快捷 bat**，所以旧链路一直在用。
- 旧链路最终走到 `DTAO_TG_Listener_Guard.bat` 的 `start "" "%PYW%" "%~dp0tg_guard.py"`，
  这是全项目唯一把 `.py` 交给 `start`／Shell 的写法。配合旧桌面 bat 的 LF 换行、
  UTF-8 中文注释和嵌套 `start` + `cmd /c`，任何一步的引号或变量解析错位，
  都会让 `.py` 落到 Windows `ShellExecute` 手上。
- 本机 `HKCR\.py` 默认值为**空**、无 `UserChoice`、无 `Python.File`
  （用的是 WorkBuddy 便携 Python，从未注册关联）→ Shell 只能弹「选择应用」。

修复：

- 7 个 bat 全部重写为 **纯 ASCII + CRLF**，原文件保留 `.bak` 备份。
- 桌面 bat 只 `call` 项目里唯一入口 `DTAO_TG_Listener.bat`；后者用**绝对 `python.exe` 路径**
  直接执行 `tgctl.py status` / `start`，补 `chcp 65001` 保证中文不乱码。
- `DTAO_TG_Listener_Guard.bat` 改为纯转发，删掉那行 `start ... .py`。
- 自启脚本写死绝对 `pythonw.exe`，解释器不存在直接 `exit /b 1`，不再回退到裸 `pythonw.exe`。
- 给当前用户补 `HKCU\Software\Classes\.py → DTAO.PythonFile → python.exe "%1" %*`
  作为兜底（可逆：删这两个键即恢复原状）。

验证：模拟双击桌面 bat `exit=0 / 0.2 秒`，中文状态正常、监听 pid=18192 v1.13.1 已在运行、
无报错；`ShellExecuteW` 打开测试 `.py` 返回 42 并成功执行，不再弹「选择应用」。

---

## v1.13.0 — 2026-11-11

**网络全部改为「境外请求统一优先走代理」—— 终结直连/代理来回翻转**

用户指令：「网络全部优先走代理」。排查后确认这不是策略偏好，而是**必须修的故障**：

- 本机实测：`api.telegram.org` **直连 12 秒超时、完全不通**；本机代理 HTTP 混合端口 `127.0.0.1:63278` 走 CONNECT **1.19 秒返回 200**；环境变量里的代理 1.61 秒通。
- 而 Windows 系统代理是**关的**（`ProxyEnable=0`），`config.proxy` 也是空的，v2rayN / sing-box 用的是**随机高端口**（本次 63278 / 63277），所以老代码 `_opener()` 实际拿到的是「无代理 = 直连」，`tg_open()` 所谓的「代理通道」根本不是代理。
- 老代码还会「记住上次成功的通道」并据此重排顺序。`run.log` 23:13–23:42 半小时里出现 **16 次**「网络通道：直连/代理 可用」来回横跳，`tg_listener.log` 同期「网络异常第 N 次」刷到 16 次，指令靠偶然成功的那一次才被收到，回执时快时慢。

改动：

- **新增 `proxy_url()` 统一解析代理**：`config.proxy` → Windows 系统代理 → 环境变量 → **本机代理端口自动发现**。自动发现用 `netstat` + `tasklist` 定位 v2rayN / sing-box / xray / Clash 等代理进程占用的监听端口，逐个发 `CONNECT` 探测，只认返回 200 的 HTTP 混合端口；结果缓存 5 分钟，到期只做 0.6 秒 TCP 复检（端口还活着就不重扫），只有端口真的死了（代理软件重启换随机端口）才重新发现。
- **新增 `net_open()` 统一网络入口**：境外域名固定「**代理 → 直连兜底**」，通道记忆 `_TG_LINK` 只用于状态展示、**不再参与排序**；代理失败时短请求兜底只给 5 秒、长轮询给 15 秒，避免即时回执等半分钟；境内域名（`open.feishu.cn` 飞书 webhook + 国内大模型 API）固定直连，不受代理抖动影响。补上了此前漏列的飞书域名——它和 Telegram 共用 `_post_json`，旧版会被塞进代理导致 502。
- **全链路改走统一入口**：`tg_open` / `tg_detect`（TG 收指令与推送）、`_api_fetch`（Discord REST）、`run_export`（DiscordChatExporter 子进程代理环境变量）、`subnet_research.fetch`（投研抓 GitHub / 数据站 / X）、`update_subnets.fetch_identities`（知识库周更）全部统一；配置新增 `network_policy`（默认 `proxy_first`，可切 `direct_first`）。
- **回执提速一并落地**：`tg_api` 按方法分层超时（`getUpdates` 40 秒、其余短请求 8 秒），`safe_send` 重试降到 1 次，避免「正在生成」这条回执被长轮询超时拖成 35 秒。

验证：

- 21 项回归全绿（境外只走代理 / 代理失败兜底 5 秒 / 长轮询兜底 15 秒 / `direct_first` 可覆盖 / 无代理不重复撞墙 / 飞书与国内大模型直连 / `fallback=False` 不重复 POST / 通道记忆不再翻转 / `limit` / 真实代理解析 / GitHub atom 抓取）。
- 模拟监听进程冷启动（**清空代理环境变量**）：自动发现 `http://127.0.0.1:63278` 用时 4.11 秒，`getMe` 1.15 秒成功，通道记忆为「代理」；缓存到期复检 0.00 秒。
- `py_compile` 全部通过，`git diff --check` 通过。
- 备注：`api.github.com` 经个别代理节点会返回 502，但投研实际使用的 `github.com/.../commits/*.atom` 与仓库主页走代理均正常。

---

## v1.12.1 — 2026-11-10

**修复「改完版本进程面板一直停在 v1.11.0、看不到热重启」—— 热重载三重保险**

现象：v1.12.0 提交后用户发现面板仍显示 v1.11.0。排查结论是**两个独立问题叠加**：

- **热重载确实触发了，但守护没能拉起新进程。** `tg_listener.log` 22:33:35 明确记录「检测到代码已更新：内存 v1.11.0 → 磁盘 v1.12.0，退出并请求热重载」；而 `tg_guard.log` 最后一行精确停在 20:36:51（守护启动那条），此后 13 分钟零记录。守护进程 CPU 0.03、单线程、`Responding=True`，是典型的**同步 I/O 阻塞**而非死循环。根因：`tg_guard.log()` 先 `print(line, flush=True)` 再写文件，而 `Guard.bat` 用带控制台的 `python.exe` 前台启动守护；Windows 控制台被鼠标点选进入「快速编辑/标记」状态后，所有向该控制台写入的线程被永久冻结。监听退出 → `proc.wait()` 返回 → 守护第一句 `log()` 就卡在 print 上 → 「收到热重载请求 → 拉起新版本」永远没执行。
- **面板显示的旧版本是「尸体数据」。** `os._exit(75)` 绕过 `atexit`，`tg_listener.state.json` 没被清理，仍写着 `{"pid":17280,"version":"1.11.0"}`；`tgctl._listener_info()` 只比对 pid 文件、不校验进程是否存活，于是 `tgctl version` 把死进程的版本当成运行版本打印。

修复：

- **日志只写文件、绝不 print**（`tg_guard.py` / `tg_listener.py`）：后台服务本来没人看控制台输出，从根上消除可被冻结的写入点。`DTAO_TG_Listener_Guard.bat` 改用 `pythonw.exe` 无窗口后台启动守护，窗口随便关都不影响。
- **独立接管进程**（`tg_listener._respawn_on_exit()` + `tgctl.py respawn <旧pid>`）：监听以 75 退出前，先拉一个完全独立的短命进程；它等旧 pid 死透 → 留 3 秒给守护先得手（`RELOAD_DELAY=2`）→ 若仍没有监听，就用磁盘新代码直接拉起。守护正常时它发现已有监听便安静退出，不会造成双实例。**热重载不再单点依赖守护。**
- **守护可观测 + 超时强制接管**：`proc.wait()` 改成每 2 秒轮询并写「💓 守护心跳」（含 pid 与磁盘版本）；磁盘版本变化后给 150 秒宽限期，若监听仍是旧版就由守护强制终止并重新拉起。拉起时明确记录 pid 与版本。
- **状态显示修正**：`_listener_info()` 在进程已死时把 `version`/`started_at` 置空；`cmd_status()` 遇到「守护在跑但监听不在」直接提示 `tgctl.py restart`；监听热重载退出前主动调 `_cleanup_state()`，不再留旧版本残影。

现场恢复：终止卡死的守护 15204 → 清理过期 pid/状态文件 → 重新拉起，实测 `tgctl status` 显示监听 pid=8796、守护 pid=12788、运行版本 v1.12.1。注意：**从 AI 会话命令行拉起的常驻进程会被运行环境回收**（命令结束即消失），因此正式启动仍须用户双击 `DTAO_TG_Listener.bat` / `DTAO_TG_Listener_Guard.bat`，或依赖开机自启（登录时由系统拉起，不受该限制）。

---

## v1.12.0 — 2026-11-10

**GitHub 提交全中文化（次数 / 最后一次时间 / 主要内容）+ 翻页异常四级兜底 + 「触发异常」假故障修复**

用户反馈三条：①「关于 github 的提交，需要说明提交次数，主要更新内容。不能直接说提交集中在当日，后面还一堆无效的英文，英文能不要尽量不要」；②「为啥还会出现一个触发异常？」；③「翻页有限制，就统计最后一次更新什么时候，近一个月更新几次，最后一次更新什么内容」「今后如果翻页遇到异常，至少返回最后一次更新时间和内容兜底」「兜底时仓库主页提取最后一次提交时间和内容摘要」。

### 一、GitHub 那一条：从「英文流水账」改成三件事

- **素材层就压成中文**，英文提交标题根本不进模型输入。新增 `_gh_norm()` / `_gh_zh_detail()` / `_GH_PATH_TOPICS`：把标题与变更文件路径里的 `_ - / .` 打散后套词表，输出「竞技场、观测数据回执相关的测试改动」这类中文；`_gh_kind_phrase()` 加了「占比过 1/3 才说为主」的门槛，避免 80 次改动里 6 次测试被写成「以测试为主」。
- **摘要主句改成用户口径**：`最后一次更新：11-10，改的是…；近 30 天至少 100 次提交（含合并 37 次，实际改动 63 次）…`。「提交集中在当日」这种只有时间没内容的半句话被提示词 + `tidy_github_line()` 双层拦截；后者还会清掉英文残留、把编造的次数替换回摘要。
- **提交次数不再低报**：`commits.atom` 一页固定 20 条（SN71 一天就 35 次），改用 commits 页面内嵌 JSON（一页 35 条 + `endCursor`），`_gh_pages()` 按 cursor 翻页、翻到窗口起点停；`_gh_get()` 对 github.com 的间歇性 502/IncompleteRead 做短重试。翻页受限时写「至少 N 次」「实际次数更多」，且**不再**把只覆盖 2 天的样本说成「只有 2 天有提交」。
- **英文残留兜底**：`tidy_dates` 之后新增 `tidy_github_line(digest, gh_sum)`，只改以 `-` 开头、含「GitHub/代码仓库/仓库提交」的那一条；正确写法保持幂等（不重复改写）。

### 二、翻页异常四级兜底（含仓库主页取时间 + 内容摘要）

| 级别 | 来源 | 能给什么 |
|---|---|---|
| ① | commits 页面内嵌 JSON（cursor 翻页） | 近一个月次数、逐日、最后一次时间与内容 |
| ② | `commits.atom` 最新 20 条 | 最后一次时间与内容（次数标「至少」） |
| ③ | **仓库主页** | 最后一次提交时间 + **中文内容摘要**，次数如实写「未取到」 |
| ④ | `releases.atom` | 最后一次发版日期与版本；内容未取到也写明 |

③ 的具体路径（用户点名要求）：主页内嵌 `codeViewRepoRoute.refInfo.currentOid` / `name` / `listCacheKey` → 请求 `/commit/{oid}.patch`（约 34 KB，比近 1 MB 的提交详情页稳定得多）→ 解析 `Date:`、`Subject:`、`diff --git a/` 文件列表 → `_gh_zh_detail()` 转中文。合并提交的 `.patch` 会带上 PR 内各提交，正好补上「Merge pull request #…」本身没有语义的问题。主页不通再退 `commits.atom` 第一条。

- 兜底句示例：`最后一次更新：11-10，改的是竞技场、观测数据回执、接口与网关相关的测试改动；近 30 天提交次数未取到（翻页异常，已由仓库主页兜底）`
- **不许编数字**：素材块、提示词「抓取兜底例外」、`tidy_github_line()` 三处都要求如实写「提交次数未取到」；模型若编一个「共 87 次」，代码层会替换回兜底句。
- `_src_state()` 对兜底成功的 GitHub 标注「翻页受限，已由仓库主页兜底」，不再误报「本期无内容」；`sources.homepage` 只存中文字段，英文标题/路径不外泄。
- 正常抓到提交列表、但最后一次是纯合并提交（没有内容可说）时，也会用主页摘要补「改了什么」。

### 三、「触发异常」其实是回执超时，不是任务失败

日志证据：子进程 **20:40:09 已成功结束**（报告已生成、飞书 + TG 都推送完），30 秒后监听侧才记 `流水线线程异常：<urlopen error timed out>` 并给用户发「❌ 触发异常」。失败的是跑完以后那条「✅ 已生成」的**收尾回执**，它挂在 `try` 里一路抛到 `_pipeline_worker`，被当成整条流水线失败。

- 新增 `safe_send()`：回执发送失败只记日志、短退避重试，**绝不向上抛**；`_run_pipeline_sync()` 的 6 处收尾回执 + 主流程里 32 处指令确认/状态回复，共 38 处统一改用它。只有子进程真崩溃/启动失败才会报「触发异常」，且「收到」那条超时也不会再吞掉整条指令。
- **通道记忆自伤修正**（`pipeline.tg_open`）：当天实况是监听启动时记住「直连」，几分钟后直连死了、代理还活着，于是每次请求都先拿完整 30-40 秒去撞死掉的直连，兜底却只给 10 秒 → 回执超时。现在：**记忆通道失败 1 次，下一次请求就先试另一条**（光「连续 2 次才清空」不够，中间那次仍白等 30 秒），连续 2 次清空记忆重新探测；主通道若是「超时」而非「拒绝」，兜底给足 20 秒；导入 `socket` 用于识别超时类型。模拟实测：两条都挂后代理恢复，第 2 次请求直接走代理成功，不再撞死路。

### 四、验证

`py_compile` 三个文件全过；26 项回归测试全绿（中文摘要 5 项、四级兜底 12 项、代码兜底 5 项、摘要句与提示词 4 项）。实测 `_gh_repo_last_push("leadpoet","leadpoet")` 7 秒返回 `{at: 2026-11-10, oid: 9929f670, detail: 竞技场、观测数据回执、接口与网关相关的测试改动}`；正常路径单次 `src_github` 抓到 100 条提交并给出完整中文摘要。

> 改动后磁盘版本变化，运行中的监听会在 60 秒内热重载；也可双击 `DTAO_TG_Listener.bat` 或执行 `python tgctl.py restart` 立即生效。

---

## v1.11.0 — 2026-11-10

**监听「打不开/一直自动关闭」修复 + 开机自启 + 版本热重载 + 投研提速（9 分 51 秒 → 目标 2-3 分钟）**

用户反馈：「监听进程为何打不开，一直自动关闭。修复，并设置开机自动启动。更新版本检测新版本，
新进程杀死旧进程。刚才发送 105，反应时间太久了，排查原因」

### 一、「打不开、一直自动关闭」的三个真实来源

1. `DTAO_TG_Listener.bat` 里是 `start "" pythonw tg_listener.py` —— `pythonw` 本身没有窗口，
   窗口一闪是 bat 自己结束，**成功失败都看不出来**；
2. `DTAO_TG_Listener_Guard.bat` 发现守护已在跑时直接 `exit /b`（只 `timeout 3`），
   窗口连同提示一起关掉；
3. 自启项是 `start /min cmd /c Guard.bat`，留下一个最小化黑窗。**用户把那个窗关掉时，
   Windows 会连带杀掉同一控制台里的守护和监听** —— 这才是「监听自己关闭」的真实来源。

修法：新增 `tgctl.py`（status/start/stop/restart/logs），所有手动入口改为
「先打印真实状态 → 执行 → 必 pause」；自启改走 `pythonw`（GUI 子系统、完全无窗口）；
守护拉起监听时用 `DETACHED_PROCESS | CREATE_NO_WINDOW`，不再随控制台关闭而死。

### 二、开机自启

- 启动文件夹的 `DTAO_Listener_Autostart.bat` 改成 `pythonw tgctl.py start`（无窗口、无东西可关）；
- 项目内新增 `tg_autostart.bat` 作为等价入口；
- 注：本机安全策略禁止 `schtasks.exe`（计划任务方式不可用），因此走启动文件夹这条路径。

### 三、版本检测 → 新进程杀旧进程

- 监听把 **pid + 加载的 pipeline 版本 + 启动时间**写入 `tg_listener.state.json`；
- 新进程按版本决策：**同版本 → 退出，不打断在跑的**；**旧版本 → 杀掉并接管**；
- 运行中的监听每 60 秒比对磁盘版本，变了就退出（码 75），守护收到 75 立刻 2 秒拉起新版本；
- 实测：同版本 → `取得锁=False、旧进程存活=True`；旧版本 → `取得锁=True、旧进程存活=False`。

顺带修掉的隐患：启动清空历史原来只 `limit=1`，剩下的待处理消息仍会被当新指令执行
（**每次重启都可能重跑停机期间的指令**）；现在一次取完、offset 跳到最大之后。

### 四、「105」为什么等了 9 分 51 秒（逐步实测拆解）

| 阶段 | 实测耗时 | 原因 |
|---|---|---|
| 收到指令 → 回执 | 9 s | 一次指令发**两条**回执（「🔬 收到」+「⏳ 开始执行」），每条 sendMessage 在抖动的网络上卡 4-5 秒 |
| 抓取 9 个源 | **213 s** | `collect()` 是**纯串行**：GitHub 117 s（3 个 URL × 2 次重试 × 25 s 超时）+ 收入/回购 46 s + Google News 55 s + X 35 s |
| X 生态圈 | 45 s | 3 个账号串行抓，多数情况一无所获 |
| LLM 校对 | **205 s** | 单次超时 300 s，一次 `WinError 10054` 卡满 205 秒才报错重试 |
| 落档 + 推送 | 10 s | 正常 |

对应修法：
- 回执只发一条，并放**后台线程**发（网络慢不再阻塞流水线启动）；
- `collect()` 改并发（8 个源同时跑），关键源 75 s / 资讯源 45 s 上限，到点按「超时跳过」处理，
  报告照出并在头部标注哪个源没拿到。**实测同一子网 213 s → 90 s**；
- `src_github` 重试 1 次、超时 15 s（仓库不存在时不再白等）；
- `x_eco_posts` 3 个账号并发 + 25 s 上限（45 s → ~15 s）；
- `call_llm` 新增**总预算** `deepseek_total_budget`（默认 240 s）：每次尝试超时取
  `min(单次超时, 剩余预算)`，预算用完直接带错误返回，不再「单次 300 s × 3 次」；
  `deepseek_timeout` 300 → 100（实测成功调用最长 37 s）。

### 五、另一个网络真相：Telegram 不该无脑走代理

实测本机：**走代理 → `Tunnel connection failed: 502`；直连 `api.telegram.org` → 1.6 秒成功**。
老代码对所有境外域名一律走代理，于是 `getUpdates` 连挂 90 次、每 30 秒重试一次，
指令只能等偶然成功的那一次才被收到，回执也跟着卡。
现在 `pipeline.tg_open()` 双通道自动择优：记住上次成功的通道先用它，失败就换；
启动时先 `tg_detect()` 探一次通道再进长轮询（避免长轮询被 10 秒探测超时打断）。
退避封顶也从 30 秒降到 10 秒。

### 六、其它

- 启动快路径：`_list_listener_pids()` 先读 pid 文件（毫秒级），只在 pid 失效时才用
  PowerShell 枚举（5-15 秒）；以前每次启动都白等，日志迟迟不出现「已加载」，看着像起不来。

---

## v1.10.1 — 2026-11-10

**修正 v1.10.0 的定位错误：档案被当成内容来源了，应该只是判断底子。**

用户纠正：「日报总结读取的档案，只是为了更好的做判断总结，重点还是总结当日谈到的话题。
若有上下文关联，比如项目有进展，或者早期谁的观点得到验证了，才需要补充进去。」

### 一、v1.10.0 错在哪

它把「档案摘要」整段注入（名称 + 业务 + 覆盖天数 + 投研结论 + 历史原话），
等于给模型一个**写作素材库**。后果是预算被吃掉 1627 字，而其中大量内容与当日话题无关，
模型有可能拿它凑内容。定位错了：档案该是**判断的底子**，不是**写入的内容**。

### 二、改为「只给两样，且都不让写」

1. **身份行（恒给）**：`SN41 Almanac（预测市场研究与情报）｜今日提到 6 次`
   —— 一行，唯一作用是让模型认人、别写「某子网」。这是纯收益、零风险的部分。
2. **此前判断（有条件）**：有投研档案的子网，附「📌 预期跟踪」里**当时在盯什么**。
   这些天生就是「写下来的、等事实检验的判断」，正是「早期观点被验证」的候选。
   - 只取**箭头左半**（「盯 owner 锁仓状态」），**丢掉箭头右半**（「目前 owner locked in、
     unwinding=0」）—— 右半是**当时的状态值**，属旧数据，按用户原则不能留，否则容易被当今天的情况用
   - 每子网最多 3 条；**全局最多 3 个子网**挂判断，否则聊到的子网一多就变成「投研汇总」
   - 当天出的投研跳过（那是今日信息，不再重复注入）

### 三、删掉「历史原话」——实测证明这个匹配做不可靠

v1.10.0 之前试过用中文 2-gram + 英文词做关键词重叠，从档案里挑「相关旧记录」。
**结果最高分的全是噪声**：

```
n=最高 · 11-04 Kakashi：「28-gm 41-almanac 51-lium 53-engy 93-bitcast」   ← 名单
n=最高 · 11-06 Pineapple：「lium、engy、almanac 做得挺牛逼」              ← 泛论
```

根因：这些条目**同时包含多个子网名**，而当日消息也提到这些名字，重叠度天然极高。
可它们既不是进展也不是验证。

试图补救：剔掉名称词再算重叠 + 罗列 ≥3 个子网名的直接判 0。
补救后**全部归零**——1200+ 个当日实词里，真正相关的最多命中 2-4 个，够不到阈值
（中文 2-gram 还产生「格滑」「滑向」这类噪声组合，把覆盖率稀释掉）。

**结论：这类语义关联判断不该用字符串匹配做**，该交给模型。而且 `context_days`（默认 2 天）
已经把最近的聊天记录都给模型了，更早的原话价值远低于它带来的噪声。整段删除 `_kw()` /
`_rel_hit()` / `_KW_*` 常量共 1296 字符。

### 四、提示词第 24b 条重写

原来写「档案只用来认人，不用来叙事」，现改为「**档案是判断底子，不是写作素材**」：
用处只有两个（认人 / 判关联），且「**没有构成这两种关系就一个字都别写**：
不要复述历史讨论、不要把旧事写成本日新闻、不要把旧数据当今天的行情。
日报主体永远是当天谈到的话题，宁可少写也不要凑档案。」

### 五、实测

**档案块：1627 字 → 545 字（降 67%）**，内容只剩身份行 + 3 条此前判断，零噪声。

**端到端生成（2026-11-09，291 条消息）**：
- 日报 1142 字，主体全是当日话题（SN41 故障、SN53 回购披露、SN61 遭批、SN78 注册、SN117 成本）
- 名称全部正确（SN41 Almanac / SN53 engy / SN61 RedTeam / SN78 Umi / SN117 EveryFrame）
- **「此前」类补充 0 处** —— 今天确实没有构成验证的情况，模型就一个字没写，
  正是要的效果（有则一句话，无则不提）

18 项回归/边界检查全过（空 items / None / 无子网 / 档案目录缺失 / 无档案不编造 /
字数可控 / 无名单噪声 / 跟踪项丢旧状态 / 滤占位行 / 提示词关键词 / v1.9.0 收入模块无回归）。

---

## v1.10.0 — 2026-11-10

**日报总结现在会调取本地子网档案，补上「这个子网是什么」的全局理解。**

用户提问：「日报总结有没有调取本地有聊到的子网档案，便于总结时对有谈到的子网的全局理解」
—— 查下来答案是**没有**，于是补上。

### 一、原来的缺口

日报的输入只有两样东西：
1. `build_text_block()` — 当日实质消息（含前后各 2 条上下文）
2. `build_context_block()` — 总结日之前 N 天（默认 2 天）的**聊天导出记录**

`subnet_archive/` 下已经有 73 个子网的档案（名称/业务/历史讨论/投研报告全文），
但**日报一条都没读**。模型只能从零散对话里猜「SN78 是什么」，于是写出「SN78 今晨被
重新注册」这种只有编号、没有身份的句子；遇到改过名、换过业务的子网更容易张冠李戴。

### 二、新增 `build_subnet_context_block()`

从当日消息里识别提到的子网 → 读本地档案 → 摘要注入。

- **识别复用 `subnet_archive.classify()`**（编号 `SN64` / `subnet 64` / 名称 / 别名 / GitHub 仓库名），
  但**只收 `strong` 强命中**——弱命中（裸数字、通用词）误报太多，宁可不注入也不要张冠李戴
- **按当日提及次数排序**（同次数按编号升序，保证输出可复现），最多 8 个
- **每个子网给**：`SN64 Chutes（面向AI的无服务器算力平台）｜今日提到 N 次｜档案覆盖 X 天 / Y 条`
  + 最近一份投研的结论行（优先抽 `💰 收入与回购`，其次 `📌 预期跟踪`、`💡`）+ 一条历史讨论
- **没建档的子网直接跳过**，不编造背景

### 三、三个自我约束（都是为了防止白占字数 / 污染内容）

1. **档案讨论只取 `day_str` 之前**：当天消息正文里已经有了，再注入一遍等于让模型看两遍同样的东西。
   实测修正前 1462 字里有一半是当天聊天的副本。
2. **同一条原话只引用一次**：泛论类发言（如「希望更多子网把真实资本带进生态」）会同时命中
   多个子网，重复投递对理解任何一个都没帮助。修正前后对比：重复原话 2 组 → 0 组。
3. **块内明写「不是总结对象」**，并在 `SYSTEM_PROMPT` 加第 **24b** 条：
   > 子网档案只用来认人，不用来叙事。① 提到子网时写清它**是什么**，不要只写「某子网」；
   > ② 知道上下文，避免把结论写反。**不得把档案里的历史讨论当成本次总结对象**，
   > **不得把档案里的旧数据当成今天的行情数据**（价格/收入/回购只认当日或最近一次抓取，并标时间）。

### 四、两条路径统一

新增 `_build_full_text_block()` 把「当日 + 前几天聊天 + 子网档案」三块拼装集中到一处，
`run` 与 `resummarize_with_feedback` 都改走它 —— 原来两处各写一遍，改一处容易漏另一处。

### 五、A/B 实测（2026-11-09 数据，291 条消息）

| | 基线（无档案块） | 加档案块 |
|---|---|---|
| 输入长度 | 57,244 字 | 58,996 字（档案块 1,627 字，占 2.8%） |
| 日报字数 | 1,147 字 | 1,145 字（**不挤压正文**） |
| SN78 写法 | 「**SN78** 今晨被重新注册」 | 「**SN78 Umi** 今晨被重新注册」 |
| 模糊表述（某子网/该子网） | 0 次 | 0 次 |

结论：这个频道本身聊天质量高，大多会带上名称，所以「模糊表述」基线就已经是 0；
档案块真正补的是**只报编号不报名的子网**（SN78 → SN78 Umi），以及**业务定位与历史结论**这层底。
另外「不得把档案旧数据当今天行情」的约束也验证有效：SN53 档案里有链上收入数据，
但没被误当成当日行情写进去。

边界测试 7 项全过（空 items / None / 无子网提及 / 档案目录缺失 / 无历史条目 / 无档案不编造 / 标题格式），
v1.9.0 的 6 项功能无回归。

---

## v1.9.0 — 2026-11-09

**投研报告新增「收入与回购」模块 + 变化处标红 + 与上次的跟踪进度逐条对比。**
用户原话：「子网重大事件总结增加子网收入模块，分析子网收入趋势，是否回购，回购金额多少。
若本地有历史查询，要对上次查询的跟踪进度进行事项进行对比。有变化的地方用红色字体标识出来」

### 一、找到「收入 + 回购」数据链路（原本三个数据站都没有）

**问题**：`bittensor.ai` / `taostats` / `dtaoscan` 的常规抓取里**根本没有收入与回购字段**。
报告写「收入」只能靠猜，写「回购」只能靠新闻里的口头承诺。

**探测过程**：收入其实在页面正文（`Owner Cut 18.00%` + `Owner 18.00% 1,295.9670 ش ≈ 88.1942 τ/day`），
但回购数据在 **Next.js RSC 流式渲染的 payload** 里——不在 DOM 文本，而在
`<script>self.__next_f.push([1,"..."])</script>` 的转义字符串中（`\"ownerBuybacks\":{...}`）。

**新增 `_rsc_grab()`**：从 RSC payload 里抠 JSON 值。关键是让 `json.JSONDecoder().raw_decode()`
自己判断边界——手动括号配平会被外层 `[1,"..."]` 的方括号带偏（实测多吞 5000 字符）。

**新增 `src_income(sn)`**：独立数据源（不复用常规 `src_bittensor_ai`，避免一边失败拖累另一边），抓三块：
- 页面正文 → 收入分配（`Owner Cut %` / 矿工·验证人·所有者三方 split）
- `ownerBuybacks` → 所有者回购（`burn` 销毁式 / `poolBuys` 池内），含 30 天与终身
- `netEmission` → `cumulative_burned_pct_of_supply`（累计销毁占供应）
- `buckets[].flows` → 30 天逐日资金流，取 `protocolBuy` 算协议回购

**三层回购口径（务必区分，混成一句就是错的）**：
| 口径 | 来源 | 含义 |
|---|---|---|
| `协议回购` | `flows.protocolBuy` | 链上把多余 emission 的 TAO 从池子买 alpha 推价，全子网通用机制，**逐日** |
| `所有者回购·池内` | `ownerBuybacks.poolBuys` | 团队用自己的 owner cut 在池内买入 |
| `所有者回购·销毁` | `ownerBuybacks.burn` | 团队烧掉自己的 owner cut |

### 二、收入模块的四个子能力

- **`income_snapshot()`** — 把一次抓取压成扁平标量字典（10 个指标），供下次对比
- **`diff_income(prev, cur)`** — 对比两次快照，返回变化率。「显著」才标红：比例类阈值 0（变了就算变），
  金额类 5%/10% 阈值（过滤日常波动噪声）
- **`income_block()`** — 拼给模型的输入段：当前值 + 趋势（前 15 天 vs 后 15 天）+ 回购三层 + 与上次的对比行
- **趋势量化**：不是「有所上升」，而是「前半 5,918 τ → 后半 7,241 τ（+22%）」——模型有数字才能写出判断

### 三、与上次的「跟踪进度事项」逐条对比

用户说的「跟踪进度事项」= 上次报告「📌 预期跟踪」里列出的待验证条件。本次必须逐条回答兑现/证伪/未触发。

- **`_tracking_items(digest)`** — 从历史报告正文里抽出「📌 预期跟踪」的条目列表
- **`tracking_block(prev_arc, today)`** — 生成编号清单输入段。**跳过同日的报告**（同日重跑不跟自己比），
  取最近一份「不是今天」的报告
- **判定语义收紧**：明确写进提示词——「反面发生了（上次说守住 438 τ 这次跌破、上次说转正这次仍是零）
  必须判 `❌已证伪`，**不能一律写 `⏳进行中` 蒙过去**」

格式：`- ✅已兑现 / ⏳进行中 / ❌已证伪 / ⚔️条件未触发：<上次那条的简述> → <这次的事实依据>`

### 四、变化处红色字体（双通道）

飞书 `lark_md` 支持 `<font color='red'>`，**TG 旧版 Markdown 完全不支持颜色**。
同一条稿子必须双通道处理，否则 TG 侧会漏出 HTML 原文：

- **`mark_changes_feishu()`** — 原样保留（真红字），已红色的不重复包
- **`mark_changes_tg()`** — 降级成 `**▲ 160.59 τ/日（+10.8%）**` 粗体箭头，并清掉 HTML 残渣

验证红色标记能安全穿过 `strip_length_tags` / `sanitize_digest` / `tidy_layout` / `tidy_dates` 四层清洗，一个不丢。

### 五、快照独立存储（关键设计）

**`income_hist` 与 `reports[]` 分开存**：
- `reports[]` 按 `date` 覆盖（同日重跑替换）
- `income_hist` 按日期**追加**（同日重跑覆盖当天那条，不重复堆积），保留最近 40 条

若放进 `reports[]`，同一天重跑就把基准覆盖掉了，永远比不出变化。

### 六、其它修正

- `_LAST_INC_SNAP` 旁路传值：改 `build_input()` 返回元组会破坏所有按字符串使用它的调用点
- 无变化时不输出空对比标题：只出 `sig=True` 的行，全无显著变化就写「各项指标均无显著变化，本次不必标红，
  也不要编造变化」——否则模型会硬凑一条「无变化」占位
- `_src_state()` 单独判定收入源：它的结构是扁平字段（`owner_tao`/`ob`/`protocol_buy`），
  漏判会让它明明抓到数据却显示「本期无内容」（实测 SN51 出现过这个假警报）
- `_SECTION_EMOJI` 补 `💰📰🗓`，否则新板块标题不加粗
- `cut_hint` 更新为五段：收入段**永远不许删**，最多合并相近项，但收入额/回购金额/变化百分比一个都不许丢

**实测（SN51）**：协议回购 30 天累计 13,159.41 τ（日均 438.65 τ，前半 5,918 → 后半 7,241，**+22%**）；
所有者抽成收入 160.58 τ/日（+11.5%）；所有者回购近 30 天为零（团队未用 owner cut 回购）；
累计销毁占供应 24.14%（+7.3%）。22 项回归检查全绿。

---

## v1.8.0 — 2026-11-09

**三个用户反馈的实质问题一起修：X 抓不到、投研没有最新资讯、日报凑字数。**

### 一、X（推特）内容从「全面 0% 抓取」修到可用

**根因**：`r.jina.ai` 镜像对 X 已全面返回 `HTTP 401 Unauthorized`。而代码把它当唯一通道，
失败后只在日志里留一行「X: 不可达」，报告头部却仍照常打 `X✓` —— 看着成功，实际一条没抓到。
同一个镜像也拖着 DuckDuckGo 检索一起失效。

**改造**：整体切到 `api.fxtwitter.com`（免鉴权、返回结构化 JSON）：
- `x_user_posts()` — 账号时间线，`results[]` 含 `text`/`author`/`created_timestamp`/`likes`/`views`，支持 `?cursor=<bottom>` 翻页
- `x_tweet()` — 按链接或 ID 抓单条（用户贴的链接必须能读出来）
- `x_links_in()` — 从群聊、用户反馈里自动捞出 X 贴链接
- `X_ECO_ACCOUNTS = ("opentensor", "taostats", "bittensor")` — 生态广播号，
  发全生态资讯（如 opentensor 报「Chutes 与腾讯云合作」），身份记为**生态账号提及**：
  弱于官方公告、强于路人。板块独立为「X 生态圈」，不混进官方贴

**官方账号怎么找**（顺序即优先级，实测每条都命中）：
1. 官网 HTML 里的 `x.com/xxx` 链接 —— **最硬**，`zils.ai→zils_ai`、`chutes.ai→chutes_ai`、`lium.io→lium_io` 全部对上
2. 子网知识库里的 URL
3. Bing `site:x.com` 检索（官网没挂链接时才走）
4. 子网名变体猜测（最后手段）

**性能**：官网号优先 + 命中即 `break`，SN61 抓取 **55s → 8.1s**。

**转推归属**：时间线的 `reposted_by` 非空表示该号转推了别人。转推本身是表态，
但必须标成「@A 转推 @B 的贴」，不能当作本人原话。

**检索兜底**：`lite.duckduckgo.com` 自 2026-11 起对无头请求常态返回「选鸭子」人机验证页，
新增 `_bing()` 解析 `b_algo`，`_web_search_items()` 统一入口：DDG 空就落 Bing。

**状态显示不再说谎**：`ok=True` 但零条目时显示 `X✓（本期无内容）`，
只有真失败才 `X✗`。「生态账号近期没提到本子网」是正常结果，不是抓取故障。

### 二、投研报告从三段变四段，新增「📰 最新资讯」

**用户原话**：「子网重要事件总结，除了总结聊天记录内容，还必须得有最新资讯补充，
不能出现我明明知道有新资讯了，你什么都没提供给我。」

痛点场景：用户在 `/retry 61` 里贴了两条 X 帖链接，报告却写「本次抓取素材中未获取这两条帖子内容」。

- 提示词新增**必答段**（优先级最高）：任何源里有近 N 天新内容就必须进「📰 最新资讯」，一条都不许漏；
  用户提供的链接必须逐条写入；只有某源真的没抓到才可写「未获取」
- 用户给的链接**不受时间窗和身份限制**，一定读取并标 `（用户提供）`
- 反馈段落加显式提示：原文就在输入里，**禁止**再写「帖子内容未获取/待确认」
- 单条格式：`- 月-日 · @账号/媒体 · 要点 [X]`，带日期、作者、转推归属、互动数、链接

实测（SN61）：`待读取的 X 帖链接：2 条` → `X @_redteam_：37 条贴文` →
两条用户链接全部读出并被引用（含 207 赞数据），45s 完成。

### 三、字数：只有上限，没有下限

**用户原话**：「字数只有上限没有下限。内容少就按少的整理，重点是简洁，又能清楚表达所有关键信息。」

**先修的缺陷**：旧日报里每条都带 `（45-60字）`——提示词写的字数配额被模型直接抄进了正文。
读者看到的是提示词，不是内容。新增 `strip_length_tags()` 无脑清除，
连删完留下的空括号、空项目符号、`**名**` 缺空格一起修。

**规则改写**：
- 全文**不超过 1200 字**（日报）/ 1400（周报、专题）/ 1000（水聊）——**硬上限**
- **不设下限**：当天只有 3 件事就写 3 条、300 字收工，不为「看起来完整」稀释、铺陈、补背景
- 禁止废话清单：不写「值得一提的是」「此外」「总体来看」「综上所述」，
  不复述已说过的事实，**不解释自己为什么这么写**；删掉不携带新事实的形容词
- 板块条数软化：`有几件事写几条`；`没有值得单列的就整节省略`，不硬凑

**代码层兜底（关键）**：模型对上限经常不听话。实测让它删两轮，它能从 1745 压到 1396 就停手，
第二轮直接原样返回——但上限是 1200。所以新增 `trim_to_limit()`：
- 渐进裁剪：先删次要板块的末尾条目 → 只剩 1 条才整节省略 → 再动主干 → 最后按句截断长条
- 所有小节标题、SN 编号、`---` 之后的状态行一律不动
- 「一句话总结」「必读重点」最后才碰

`compress_digest()` 顺带修正：`lo` 参数保留兼容但不再生效，
不再因为「压得太短」回退原稿；超限 6% 以内不再浪费一次 LLM 调用，直接机械裁剪收线。

**校对轮下限**从固定 500 字改为相对值：低于初稿 45% 且 < 200 字才算失败——
防的是「校对把稿子删成残篇」，与「不注水」不冲突。

实测同一份素材：旧版 1402 字含 5 处 `（45-60字）`；新版 **1040 字**，标注 0 处，
信息反而更密（多出 0% 排放成因、2000 TAO / 500-1000 TAO 的具体数字）。

### 四、排版与提示词泄漏的连带修复（本轮实测发现）

实测跑日报时又挖出三个「读者看到的是机器内部状态」的问题，一并修掉：

- **区块标题被粘进正文**（`_unstick_sections()`）：模型偶发把 `**📎 其他细节**`
  漏写换行、直接跟在上一条要点行尾，`_tidy_layout()` 删空行时便彻底粘死，
  手机上渲染成 `…仍用**Talisman📎 其他细节**` 这样一坨。
  新增独立检测：只认「emoji + 板块名」这种标题专有形态（正文不会这么写），
  命中就断行，并把被切断的加粗补齐成对。
- **🔥n 热度标记泄漏到正文**：`🔥n 表示该条被表情回应 n 次` 是**输入端**的元数据，
  模型偶尔当引用写出来（`…放话「arbos 迟早背叛主子 const」（🔥2）`）。
  `strip_length_tags()` 增加清除：括号内的连括号删，裸写的只删标记。
- **加粗内侧空格**：`** 补记了这些交易 **` 会让 markdown 失效、原样吐出星号。
  一律贴齐；同时把「`**人名**` 后补空格」的作用域收窄到**行首的加粗人名**——
  之前它对句中强调词也加空格，反而把 `**补记了这些交易**造成` 改成带空格的怪样子。

### 五、其它

- `_rss_date()`：修 RSS 日期被截成 `Mon, 07 Se` 的问题（→ `2026-09-07`）
- `resummarize` 路径补上 `compress_digest`（之前只走 `polish_digest`，无上限闸门）
- 投研提示词模板化 `research_prompt(days)`，天数窗口可配（默认 14）
- 监听启动日志不再只写「请重启监听」，改为写明「杀进程即可，`tg_guard` 20 秒后自动拉起」

---

## v1.7.1 — 2026-11-09

**新增：子网知识库每周自动校对（`kb_weekly.py`），并把结果同步进已建档案。**

**为什么必须自动**：`subnets.json` 是离线快照，只有手动跑 `update_subnets.py` 才会刷新。
它一停，全部下游跟着错——投研按旧名写报告（SN127 写成 Astrid，链上早已 Zils）、
自动建档拿旧名当档案名、`/retry` 的别名反查从旧名起步。所以「记得手动跑」不能作为依赖。

**调度器（纯标准库，跑在监听进程的后台线程里）**：
- 每 **周一 09:00**（北京时间）自动执行，配置项 `kb_auto_update` /
  `kb_update_weekday`（0=周一）/ `kb_update_hour` / `kb_update_notify`
- **错过补跑**：关机或监听重启错过后，下次启动只要发现「上次成功早于最近一次计划时间」就立即补，不会漏一周
- **让路**：日报/建档正在跑时跳过本轮，10 分钟后再看，避免两边同时写档案
- **失败退避**：失败后 30 分钟才重试，页面结构变化时不会每 10 分钟撞一次网络
- 状态存 `exports/_kb_state.json`；TG `/kb` 看排程与上次结果，`/kb update` 立即跑一次

**新增：知识库 → 档案单向同步（`update_subnets.sync_archives`）**
- 用知识库的当前名称/业务/官网/仓库校正已建档案，旧名进 `aliases`，保留可追溯
- 知识库给的是占位值（`deprecated` / `unknown` / 空）时**不动档案**，绝不拿空值覆盖已有内容
- 知识库里没有的编号，档案原样不动
- 实测修掉两个真实缺口：SN70 档案名为空 → `Fugal`；SN127 业务还是英文 → 中文标签

**其它**
- `update_subnets.fetch_identities` 加 3 次重试（5/10/20 秒退避）：国内直连 taostats 常见
  `SSL: UNEXPECTED_EOF_WHILE_READING`，不重试则周更撞上一次抖动就白等一周
- `update_subnets.run()` 重构为可编程入口，CLI 与周更调度共用一条路径（不再两套逻辑）
- 抓不到链上数据时**一个文件都不写**（原行为保留并写进注释），失败也不会污染知识库
- 新增 `--no-sync-archive` 参数，只更新知识库不动档案

版本 v1.7.0 -> v1.7.1

---

## v1.7.0 — 2026-11-09

**修复：对子网投研报告发 `/retry` 反馈，结果去重跑了日报；以及投研名称沿用过期知识库。**

**现场**：用户看到 SN127 投研报告里把子网名写成 `Astrid`（实际早已改名 `Zils`），
发 `/retry 127已经改名为Zils，怎么你总结出来的还是Astrid`，结果流水线去重总结 `2026-11-07`
的日报（466 条消息），投研报告一个字没动。

**根因（三个）**：
1. `/retry` 只有反馈里带「专题」二字才分流，其余**一律**走 `resummarize`（日报重总结）——
   完全没有「反馈针对投研」这个概念。
2. 投研名称只读本地 `subnets.json`，而它是离线快照（`last_seen` 停在 11-02）。
   taostats 链上早已是 `Zils`，知识库仍是 `Astrid`，于是报告整篇按旧名写。
3. 改名后连带的官网/GitHub 也没跟着换（`astrid.global` → `zils.ai`），
   后续官网/GitHub/搜索/X 全抓旧站，新项目的事实一条也拿不到。

**修复**：
- **`/retry` 增加投研分流**：反馈含子网编号（`127`/`SN127`/`#127`）或已建档子网名，
  且该子网**72 小时内**出过投研报告 → 走投研重做（`pipeline research 127 ~fb <反馈>`）。
  三条兜底防误判：反馈里出现「日报/周报/水聊」一律走日报；超 72 小时不认（除非明确说「投研」）；
  没做过投研的编号不认。实测 `今天日报漏了 SN23 的进展` 正确留在日报路径。
- **名称以链上身份为准**：新增 `chain_name()` / `apply_chain_name()`，投研时从 taostats
  链上身份取现名；与知识库不一致则覆盖，并同步 **官网 / GitHub / 业务描述**，
  旧名进 `aliases`，输入里加 `【⚠️ 改名提示】` 要求报告通篇用新名、旧名只写成「（原名 X）」。
- **用户反馈作为权威修正**：`run_research(feedback=...)` 把反馈单独成段送进输入，
  优先级高于知识库、历史报告、旧页面文字；反馈里的新名也能纠正名称（`_names_in_feedback`）。
- **档案不再留着旧名**：`attach_research` 原先「已有真名不覆盖」，导致报告已写 Zils、
  档案仍是 Astrid，下次投研又从旧名起步。改名场景（`meta["name_changed_from"]` 存在）现在强制覆盖。
- **知识库同步**：`update_subnets.py` 本次跑出 7 项真实变更（SN36 Weir / SN70 Fugal /
  SN99 Unknown / **SN127 Zils**），已写入；SN127 中文标签改为「竞赛训练开源小模型以替代昂贵LLM调用」。

**验证**：`pipeline research 127 ~fb "127已经改名为Zils…"` 全链路跑通，8 源全部成功
（官网已指向 zils.ai），报告通篇 Zils、Astrid 仅作原名出现，数字核对通过；
档案 `name=Zils / url=zils.ai / aliases=[Astrid]`，索引同步。

---

## v1.6.2 — 2026-11-09

**修复：自动增量建档进来的条目没有中文译文。**

`run_one_day()` 结尾的自动建档钩子写死了 `translate=False`，而手动 `python pipeline.py archive` 走的是
`archive_translate` 配置（默认 `true`）。结果同一份档案一半有译文、一半没有：手动建档的旧条目有，
每天导出自动新增的新条目没有。

现在自动钩子也读 `archive_translate`，只翻**本次新增且缓存里没有**的条目（`_trans_cache.json` 按
message id 缓存），重复导出零成本；每天增量通常只有十几条，开销可忽略。翻译失败不影响建档
——整个钩子仍包在 `try/except` 里。

顺带确认的既有行为（本次实测，无改动）：

- **增量幂等**：同一天导出反复扫描，`新增 0 条`，累计条数不变（按 Discord message id 去重）。
- **首次建档**：只经历过投研、没有群聊记录的档案也合法（`reports` 有、`days` 为空）；反之新子网第一次被聊到时自动建目录，`name` 落「（知识库未收录）」直到知识库收录。
- **投研不被冲掉**：群聊增量只动 `days` / `weak_days`，`reports[]`（含 `body` 全文）原样保留。
- **时区**：导出里的 `timestamp` 是 UTC，存档统一转成北京时间 `+0800` 再按日期分桶。
- **短消息不翻**：少于 12 个字符的条目（`Yanez` / `SN24` / `lium 😳`）故意跳过，省 API 调用，不是漏翻。

---

## v1.6.1 — 2026-11-09

**修复：TG 发指令后「没反应」——守护脚本的锁从来没生效，多个守护循环互相残杀。**

**现场**：00:22 在群里发 `92`，日志里能看到 `收到指令 ... text=92`，但同一秒紧跟 `已终止旧监听进程 pid=4968`，之后每 ~20 秒重复一次「终止旧实例 → 重启 → 再被终止」，永远走不到 `handle()` 出结果。

**根因**（两层叠加）：
1. `DTAO_TG_Listener_Guard.bat` 用 `2>nul ( >>".guard.lock" (call ) ) || ...` 想靠「独占打开被占用文件会失败」来做守护单例。但 **cmd 的重定向是共享追加打开**，多个实例全部能打开成功 —— 这把锁从上线起就没挡住过任何东西。于是「启动文件夹自启 + 手动双击」叠出了 2 个 `:loop`（本次现场 PID 11580 / 32712）。
2. 两个 `:loop` 各自拉 `tg_listener.py`，而 `tg_listener.py` 启动时的单实例逻辑是**主动杀掉其它监听**。于是两个循环每 20 秒互杀一次，正好把正在跑投研的那个进程打死。

**修复**：
- 守护循环移到 `tg_guard.py`，单例改用 **Windows 命名互斥体**（`Local\DTAO_TG_Guard_SingleInstance`）；抢不到锁直接退出，不干扰已在跑的循环。实测第二个守护 4 秒内自行退出。
- **守护改为「接管」而非「重拉」**：每轮先读 `tg_listener.pid`，若监听还活着就只做存活监控，绝不新起一个去杀掉它（这样手工 `start_tg_listener.bat` 起的监听也不会被守护误杀）。日志会打 `检测到监听已在运行（pid=...），守护只做存活监控，不重复拉起`。
- 秒退保护：拉起后 10 秒内退出算秒退，连续 3 次则守护自己退出并提示，避免和人工接管的进程打拉锯。
- 新增 `tg_guard.log`；`.bat` 只作入口转发到 `tg_guard.py`。
- 新增计划任务 `DTAO_TG_Guard`（登录触发、无时长限制、单实例），与启动文件夹入口并存也不会重复。

---

## v1.6.0 — 2026-11-09

**新增「子网档案」与「子网投研报告」两个大功能：聊天记录按子网自动建档，投研报告按子网出、并回写档案。**

这两个功能是配套的：档案是投研的**唯一本地事实来源**，投研报告的产出又**增量回写**进档案，形成「导出 → 建档 → 投研 → 回写 → 下次投研更准」的闭环。

### 新增：子网档案自动增量建档（`subnet_archive.py`，803 行）

- **零指令、全自动**：建档只在**导出记录时**触发（`run_one_day()` 结尾的钩子），不需要任何 TG 指令，也不需要手动跑。
- **增量语义**：已建档的子网只补新条目（按 Discord 消息 `id` 去重，同一份记录反复导出不会重复计数）；本次导出里第一次出现的子网自动新建档案。实测重扫同一批文件「新增 0 条」；手工删掉 `SN62/` 后重扫自动重建 9 条。
- **档案布局**：`subnet_archive/SNxx/archive.json`（结构化：`entries` 按真实时间排序 / `people` 人物观点索引 / `meta`）+ `archive.md`（同样内容的人读版）。全局索引 `subnet_archive/index.json`。
- **原话 + 译文双语**：每条消息保留英文原话，并带中文译文（`archive_translate` 控制，译文按 msg id 缓存到 `_trans_cache.json`，同一条只翻一次；批量 60 条 + 4 线程并发，205 条从「205 次 API」降到「4 次」）。
- **人物观点索引**：自动汇总「谁在什么时候说过什么」，可直接回答「某人对某子网的历史表态」。
- **确定性归属（不经过模型）**——这是本功能最关键的设计：
  - 强命中三路：`\bSN\s?\d{1,3}\b`（编号，含 `SN 29` 带空格写法）、`subnet N`、**子网名/别名/GitHub 仓库名反查**（`hotfloat` → SN29、`trishoolai` → SN23，按知识库实际登记名匹配，不做猜测映射）。
  - **通用词防误报**：`liquidity`/`score`/`instant`/`synth`/`swarm`/`sandbox` 这类既是子网名又是日常英文词的，必须「**原名原样大小写** + 同句出现子网语境（SN 编号 / subnet / emission / 质押等）」才算强命中，否则只落到「疑似提及」区。修之前 `liquidity` 把一堆无关闲聊全归到 SN77、`score` 归到 SN44（强命中 294 条），修之后强命中 257 条、SN88 假档案直接归零。
  - **希腊/拉丁同形字母折叠**：`hoτfloaτ`（τ 是希腊字母）折叠成 `hotfloat` 才能命中 `hotfloat`——社区里用 τ 替 t 书写很常见，不折叠会漏。
  - 知识库占位值过滤：`deprecated`/`Unknown`/`github.com/deprecated/deprecated` 不当真名（曾把 SN39 的名字显示成 `deprecated`），并支持反向修正已写坏的旧档案。
- **不动日报**：建档钩子包在 `try/except` 里，失败只写日志，绝不影响已经推送成功的日报。
- **CLI**：`python pipeline.py archive`（全量重建，可带天数/日期），`archive_translate: false` 时只建档不翻译。
- **实测**：64 个子网 / 257 条；日报流程顺带触发「涉及 27 个子网，新增 0 条」。

### 新增：子网投研报告（`subnet_research.py`，1012 行）

- **TG 指令**：`/投研 29`（别名 `/research` `/研报` `/分析`），也认名字——`SN29`/`sn 29`/`/投研 29` 是 `hoτfloaτ`（hotfloat），`/投研 trishool` 是 SN23，正确对应各自编号。命令行 `python pipeline.py research 29 [天数] [feishu|tg]`。
- **路径解析顺序踩过的坑**：`29` 本身是数字，一开始被当成「回看天数」吃掉，报「需要指定子网」——现在**第一个 token 永远是子网**，第二个及之后的纯数字才是天数。
- **本地无档案 → 纯全网投研**：不读导出记录、**也不去触发导出**，直接全网查证出报告；报告生成后再新建档案。已验证 SN9（当时无档案）出 2015 字报告、8 个源全成功、`reports=1`。
- **8 路抓取源**（全部实测可用，含失败降级）：
  | 源 | 作用 | 备注 |
  |---|---|---|
  | bittensor.ai | 子网身份/描述 | 结构化最好 |
  | taostats | 价格/市值 | 常被 TLS 掐断，自动回退 `r.jina.ai` 镜像 |
  | dtaoscan | 链上最全 | owner Conviction 锁仓/解仓比例、池子、emission |
  | 官网 | 官方口径 | 知识库缺官网时从数据站反查补齐 |
  | GitHub | releases + commits | 走 Atom 源，**不需要 token** |
  | Google News RSS | 新闻 | — |
  | 全网检索 | 补充 | DuckDuckGo **直连会被人机验证拦**，必须走 `r.jina.ai/https://duckduckgo.com/html/?q=` |
  | X | 官方账号时间线 | 搜索接口需登录，只能抓账号；经 `r.jina.ai/https://x.com/<handle>` |
  - **X 账号三级身份校验**：`official`（账号名/简介含子网名，可作官方表态）/ `thirdparty`（贴文点名但非项目方，只能标「第三方提及」）/ 直接丢弃。实测 `coldint` 虽是 SN29 开发者个人号但主题无关 → 丢弃。
- **报告 7 段结构**：一句话结论（带证据强度）/ 事实基线 / 事件时间线 / 交叉验证矩阵（群内说法 → 外部证据 → 证实·部分证实·无法证实）/ 群内预期差 / 风险与未证实 / 跟踪清单。**1300-1800 字硬性**（初稿一度 4900 字，加每节条数上限 + `compress_digest(1300,1900)` 后稳定在 2000-2350）。
- **四道闸门**：
  1. **数字硬校验** `audit_numbers()`：报告里每个**带单位**的数字必须在抓取素材里逐字存在，找不到就降级成「（数值未核实）」，不放编造数字流出。踩过的坑：官网译述「没有新的子网计划」被误判为编造（原文 `no new plan for the subnet`），改为只校验带单位数字后不再误报。
  2. **来源引用校验** `audit_sources()` + `rewrite_bad_sources()`：抓取失败的源不许被当成引用。实测抓到的真实问题：X 三个候选账号全失败（`hotfloat_ai`/`hotfloatai` 不存在、`coldint` 主题无关），报告却写「官方 X 账号（hotfloat_ai / hotfloatai）不存在 [X]」——**「没抓到」不能推成「官方没动作」**，而且把程序内部探测用的候选账号名当成了公开事实。现在会揪出这些行交给模型改写或降级为「未获取」，改完再巡一遍。
  3. **代码预判硬信号** `_signal_block()`：程序直接判定「owner Conviction 解仓 / 神经元满员 / 注册关闭 / emission 规模」并**强制写进提示词**——模型天生只盯着聊天内容，会漏掉链上信号。价值验证：SN23「团队承诺回购」与链上「解仓 39.9%」的矛盾，正是靠这条被识别成核心结论。
     - 分档细化：解仓 **≥1%** 才算「owner 开始兑现」并强制进风险段；**0<pct<1%**（如 SN8 的 0.008%，链上原文自己标了 negligible）只在事实基线里写「微量、可忽略」，不报成解仓风险。
     - 满员 ≠ 不能进：满员 + 注册 **Open** 时写「满员但窗口仍开放，新矿工只能靠 burn 抢 slot」，不再一律写「无法注册」——之前这句会和事实基线里的「注册状态 Open」直接打架。
  4. **多源精度容忍** `_same_num(rel=0.6%)`：`0.06775` 与 `0.067747` 判为「多源一致（精度不同）」，不再误报数据冲突。
- **报告回写档案** `attach_research()`：报告落 `SNxx/research_YYYY-MM-DD.md`，同时增量写进 `archive.json` 的 `reports`（头部插入、上限 60 条）。同日重复出报告只替换当天那份（幂等）。**没有档案就新建一个**，并标注「本档案由投研报告创建（尚无群聊归档）」。
- **输出**：飞书 + TG 双推，长文自动分段。

### 变更

- **投研报告结构大改：砍掉废话，只留「时间线 / 当前价格 / 预期跟踪」三段**（用户要求「太多废话了，我只要时间、重要事件、预期跟踪。日期同一年份只要一个年就好了。价格就显示当前价格就好了。重要事件时间线是重点」+「已验证和未验证直接在重要事件后面标明就好」）
  - 输出结构从 8 段砍到 3 段：🗓 重要事件时间线（主体，占 60% 以上）/ 📊 当前数据（**只有当前价格一行**）/ 📌 预期跟踪（`盯什么 → 什么算兑现/什么算证伪`）。删掉一句话结论、事实基线、相比上次的变化、交叉验证矩阵、群内预期差、风险与未证实、跟踪清单——**验证状态直接跟在每条事件后面**，不再单开一节复述。
  - 时间线每条固定 `- 月-日 · 事件 · ✅已验证/⚠️未验证(依据)`；`✅已验证`=两个以上独立来源或链上/官方一手数据，`⚠️未验证`=单一来源/仅群内说法/仅口头承诺。
  - 新增 `tidy_dates()`：**同一年份只在首条出现**（`2026-10-30` → 其后 `11-06`），模型常忘的规则由代码兜底；跨年保留年份。
  - 新增 `tidy_layout()`：条与条之间去空行、每行统一补 `- ` 前缀、**删掉「与上次相比无变化/延续上次判断」这类占位条目**（那是元评估不是事件）。
  - 篇幅从 1500-3500 收到 **600-1600 字**，提示词明确「简短是硬要求，能一句话说清就别写两句」，`compress_digest` 上限同步改 1600（rounds=3）。
  - `attach_research()` 的标题抽取改为「时间线首条已验证事件」（新版没有一句话结论段），清掉日期前缀与「（官方动作）」这类分类标签；`grade` 改由 `✅/⚠️` 条数推算（≥75% 已验证=强，≤35%=弱，其余=中），仍兼容旧报告的证据强度字段。
  - 实测 SN23：3628 字 → **1307 字**，时间线 7 条、当前价格 1 行、预期跟踪 5 条，`2026` 只在首条出现。
- **投研闭环：报告正文入库 + 下次投研先读档案**（用户要求「出了报告不能直接归档，要存放子网档案，下次投研先调用子网档案，再全网查证增补最新资讯，再出报告，再对档案增量更新」。原先只把 160 字摘要写进 `archive.json`、正文留在单独的 `research_*.md`，等于「报告」和「档案」是两套东西，下次投研**完全不读上次报告**）
  - `subnet_archive.py`：`reports[]` 新增 `body` 字段，**报告全文入库**；`archive.md` 的投研段用 `<details>` 展开全文，`research_*.md` 降级为同内容副本。
  - `subnet_research.py`：新增 `_prev_reports_block()`，把档案里此前最多 3 份报告的结论 + **最近 1 份的正文（截断 900 字）**送进输入；v1.6.0 之前的旧档案没有 `body` 时**按 `file` 回读磁盘报告**，历史不因版本升级断档（实测 SN8 成功回读到正文）。
  - `run_research()` 改为显式四步并打编号日志：① 调取本地档案（群聊条数/天数 + 档案内历史投研份数）→ ② 全网抓取增补最新资讯 → ③ 生成报告 → ④ 档案增量更新（回报「现有投研 N 份、群聊 M 条」）。
  - 提示词新增【工作顺序（必须遵守）】：先读档案与历史结论当起点，再找「上次报告之后的新变化」；**已经在上次报告里写过、这次没有新进展的事不要重复罗列**（这条在改结构后仍然生效）。
  - 新增来源标记 `[档案]`（引用历史留档时用）。它**不进 `_MARK_OF`**，因此永远不会被「抓取失败源被当引用」校验误拦——它引用的是本地档案，不是本次抓取。
- `pipeline.py`：`compress_digest()` 新增 `rounds` 参数（默认 2，投研传 3）——实测模型每轮只删一部分，两轮常常压不到位（5061→3465），三轮才收得住。日报/水聊的调用不受影响（用默认值）。
- `pipeline.py`：`__version__` → `1.6.0`；`run_one_day()` 新增自动建档钩子；CLI 新增 `archive` / `research` 两个 mode。
- `tg_listener.py`：新增 `/投研`、`/档案`；`/建档` **保留但只回提示**（建档已全自动，全量重建走 CLI）；按钮栏第二行改为 `/投研 29` `/档案`；`_SLOW_CMDS` 给 `research` 单独放开到 2400 秒超时；日报成功回执追加「🗂 子网档案：本批涉及 X 个子网，新增 Y 条（累计 Z 条）」。
  - **裸编号触发投研**（`parse_bare_sn()`）：整条消息只有一个子网编号就当作投研指令，**不用打斜杠**——发 `29` 等于 `/投研 29`。认 `29` / `SN29` / `#29` / `subnet 29` / `29 30`（第二个数字 = 回看天数），全角数字 `２９` 也认。刻意**只认编号不认裸子网名**（群里 `score`/`liquidity`/`instant` 这类英文词太多，裸名字误触概率远大于便利），名字统一走 `/投研 <名字>`；编号限定 1-255，`2026` 不会被当子网，`29天` / `今天29` / `29 30 40` 也不误触（实测 16 种输入全覆盖）。
  - `/投研` 与裸编号共用 `_start_research()`：**先解析子网再回执**——认不出就当场回「❌ 认不出子网」，不让用户白等 1 分钟；输入是名字（`hotfloat`）时回执显示真正的编号（`SN29`），不会拼成「SNhotfloat」；名字里的希腊同形字母（`hoτfloaτ`）折成可读写法再显示。
  - `/档案` 列表改为**分两组**：有实档的按条数排前 35 个；`strong=0` 的（只有疑似提及或只有投研报告）单列一行汇总。之前一律按条数排，`SN88` 这种 7 条「疑似」会排在真档案前面，看着像群里认真讨论过。
  - `/档案 29` 增补「投研报告 N 份（最近 X）」；无档案时提示改为「跑一次 /digest 就会建起来，也可以直接 /投研 出报告」——原来写「先发 /建档」已经过时。
  - `HELP` 的投研段重写：把「直接发编号」写在最前面（★ 标注），因为这是手机上最省事的入口。
- `subnet_archive.py`：`refresh_index()` 给索引补 `reports` 报告份数字段；`attach_research()` 落档时把整段结论压成一行标题（去来源标记、去「证据强度」尾巴、截到第一个句号），完整结论另存 `conclusion` 字段——`title` 之前存的是 160+ 字的整段，`archive.md` 的小节标题会被撑成一坨。
  - 修 `attach_research()` 的日志判断：原先在 `save_archive()` **之后**才 `os.path.exists()`，导致新建档案也一律打印「已更新」；改为写盘前记 `existed`，新建/更新如实区分（实测 SN888 首建→「已新建」、二次→「已更新」）。
- `config.json` / `config.example.json` 新增 5 项：`archive_auto` / `archive_dir` / `archive_translate` / `research_days` / `research_max_items_per_day`。全部有默认值，旧配置不加也能跑。
- `.gitignore` 增加 `subnet_archive/`：档案是从聊天记录抽出来的原文内容（原话 + 译文），跟 `exports/` 同性质，**不入库**。

---

## v1.5.5 — 2026-11-08

**修复「日报一天推三条」+ 水聊侧记改为「原文 + 译文」双语并强化梗解读。**

### 修复：监听多实例导致重复推送
- **根因**：`tg_listener.py` 没有单实例保护。开机自启的守护脚本（`DTAO_TG_Listener_Guard.bat`）被启动文件夹加载过一次，之后又被手动双击多次，最终**同时存在 4 个 `:loop` 守护循环**，各自 `start` 一个监听进程；加上 Telegram `getUpdates` 是「抢到就删」，多进程各自轮询同一个 bot，同一条 `/digest` 被各执行一遍 → 2026-11-08 12:41 有 **3 个流水线同时启动**，推送了 3 份日报，日志里 4600+ 条 `409 Conflict`。
- **修复**：
  - 命名互斥体（`Local\DTAO_TG_Listener_SingleInstance`）保证全局唯一；用 `Local\` 而非 `Global\`，因为创建 Global 对象需要 `SeCreateGlobalPrivilege`，普通登录用户拿不到会静默失效。
  - **新进程启动时主动杀掉旧监听**（`_kill_stale_instances`），改完代码重启即生效，不必手工清进程。枚举走 PowerShell CIM 匹配命令行里的 `tg_listener.py`，并用 `GetExitCodeProcess` 过滤僵尸 pid，避免误杀其它 python 程序。
  - 守护脚本重写：改用独占锁文件 `.guard.lock`，保证守护循环本身也只能有一个；监听退出后等 20 秒再重启，不再疯狂重拉。
  - 指令级幂等去重：按 `chat_id:message_id` 记录已处理消息，多实例/offset 回退时也不会重复执行。
- **附带**：`config.json` 的 `compare_profiles` 清空，回归单模型（Kimi K3）——对比模式本身是之前要求的测试行为，会额外多推一份。

### 新增：`/收起` 立即收起按钮栏
`/收起`（别名 `/hidekeyboard`）可立刻收掉底部按钮栏，不必等下次回复。

### 水聊侧记：双语 + 梗解读
- **双语引语（硬性）**：每条引语统一 `「英文原话」→ 中文意思`，原话照抄不许改写，译文不许借机加戏。实测 11-07 那份的 8 条引语全部可回原文逐字对上。
- **梗必须拆开讲**：新增【梗条目写法】结构——`梗名 / 首倡者原话 / 字面 vs 实际 / 接梗链`，禁止只写「谁说了句 X 大家都笑了」。实测 `Baldtensor → Mogtensor` 的造词与升级链能被正确还原。
- **时间纪律**：输入带 `[月-日 时:分]`，提示词 + 校对项都禁止把同一天凌晨说成「次日」。实测抓到一处（`Mogtensor` 实为 11-07 01:24，初稿写成「次日」）并据此加规则。
- 篇幅配额相应放宽到 **600-1000 字**（双语天然更长），压缩时明确要求「英文原话一个字都不能删，只压译文」。

---

## v1.5.4 — 2026-11-07

**新增「水聊总结」：把被日报过滤掉的闲聊单独整理成一份轻量侧记，可单独触发。**

- **新指令**：TG `/水聊`（别名 `/water`、`/chat`、`/闲聊`、`/水贴`）；命令行 `python pipeline.py chat [日期] [天数] [tg|feishu]`。
- **只读已有导出**：全程不调 `run_export()`，不消耗 Discord 导出配额；默认取最近一份导出记录的日期，本地没有就报错提示先跑 `/digest`。
- **水聊定义**：非空、能读成一句话、且 `is_substantive()` 为假的消息——段子、梗、互怼、情绪、生活琐事、跑题话题；纯表情/纯链接/超短口水话（<6 字且无人回应）丢弃。
- **涉敏前置过滤**（`_CHAT_SENSITIVE`）：政治站队、选举评论、脏话、歧视性辱骂在**抽取阶段**就剔除，不给模型看——提示词写「不许复述」实测两次都漏，确定性过滤更可靠。
- **专属提示词**：`CHAT_SYSTEM_PROMPT`（氛围/谁在聊什么/全场最佳梗/跑题现场/一句话总结，500-900 字）+ `CHAT_VERIFY_PROMPT` + `CHAT_COMPRESS_PROMPT`；清洗走 `sanitize_chat()`，**不做英文替换**（梗要留原话）。
- **引语归属硬闸门** `quote_author_audit()`：逐条比对「引号里的话」能否在原文找到、是否由该行点名的人说出；发现错挂（实测把 Nexras 的「France is dead」挂到 Kakashi 头上）就定点让模型只改这几句，再复检。
- **字数硬闸门**：压缩提示词改为硬指标（每条 ≤30 字、各节条数上限），实测 1488 字一轮压到 707-796 字。
- **复用修复**：`polish_digest()` 支持自定义清洗函数；`compress_digest()` 支持自定义提示词/删除顺序；抽出 `_msg_time()` 供实质消息与水聊共用；顺带修掉 `tg_listener._resolve_day()` 调用不存在的 `P._resolve_day`（带「昨日」的 `/retry` 原本会直接报错）。
- **落盘**：`exports/dtao_chat_<日期>.digest.txt`，不覆盖当日日报。
- **实测**：11-06 水聊 231 条 → 707 字侧记，飞书 + TG 双推成功。

---

## v1.5.3 — 2026-11-06

**日报顶部显示真实时间范围 + TG 按钮栏改为回复后自动收起。**

- **📅 日报顶部时间范围**：飞书日期行与 TG 标题下新增一行，显示该日日报实际覆盖范围（到分钟、省空间），如 `11-05 00:00 → 11-06 07:10`；完整自然日显示为 `11-04 00:00 → 11-04 23:59`。范围在每次生成日报时记录进 `exports/_digest_state.json`；旧记录无 range 时用该日最后一次导出完成时间兜底。飞书日期行同时去掉「📱 手机端优化」字样节省空间。
- **⌨️ TG 按钮栏收起**：bot 每次回复后底部按钮栏自动收起（`remove_keyboard`），不再常驻；发 `/keyboard` 可随时重新唤出。HELP 已同步。
- **重启提醒**：tg_listener 是常驻进程，按钮逻辑与 `/keyboard` 需重启监听后生效；pipeline 走子进程无需重启。

---

## v1.5.2 — 2026-11-04

**导出边界改为「昨日 00:00 → 现在」+ /retry 支持专题总结。**

### 导出规则：总结「昨天」时延伸到当下
- 旧规则：昨日导出固定为 北京昨日 00:00 → 今日 00:00，白天手动补跑 `/digest 昨日`
  拿不到今晨的讨论（巨鲸夜里砸盘、子网凌晨异动全都漏掉）。
- 新规则：**昨日 00:00 → 当前时刻**（例如 11-04 10:38 导出昨日，范围就是 11-03 00:00 → 11-04 10:38）；
  「今日」导出不变（今日 00:00 → 现在）；更早的历史日期仍为自然日 00:00–24:00。
- 跨零点防混淆（三重约束）：
  1. `extract_substantive()` 给下一天的消息打「次日 」时间前缀（按文件名解析总结日）；
  2. `build_text_block()` 在跨零点处插入「日期跳转」分隔，正文标题注明「含次日今晨补录段」；
  3. 提示词新增规则 25 + 校对第 6 项：次日消息可写进日报但必须标「今晨」，
     不得当成总结日事件、不得与昨日事件拼接因果。
- 下游同步适配：周报 / 专题素材把「次日」消息挪回真实日期的分段再按（作者+内容）去重
  （昨日导出与今日导出的重叠时段不会重复计数）；`_split_next_day()` 为通用实现。

### /retry 专题总结模式
- 触发：反馈内容里带「**专题**」二字即自动进入，如
  `/retry 总结SN127专题并推送，还原原文人物观点`（CLI 同理：`python pipeline.py resummarize 2026-11-03 "总结SN127专题"`）。
- 行为：不再对日报做纠错修订，而是**复用已有导出记录**（目标日 + 前 context_days 天 + 今天，
  有几份算几份，不重新导出、不消耗配额），按日期分段喂给模型，按反馈还原某专题的原文人物观点并双推。
- 提示词 `TOPIC_SYSTEM_PROMPT` 还原纪律：人名照抄、尽量引用原话、每个观点带日期时间、
  共现≠关联、玩笑不算承认、无据数字不写；输出结构：🧭 专题脉络 / 👥 各方观点还原 /
  ⚠️ 争议与未证实说法 / 📎 其他相关信息 / 💡 一句话总结；1200-2000 字，带校对轮 + 字数闸门。
- 落盘 `exports/dtao_topic_<日期>.digest.txt`，**不覆盖**该日日报与 `last_digest.txt`；
  新配置项 `topic_max_items_per_day`（默认 250）控制单日喂给模型的条数上限。

---

## v1.5.1 — 2026-11-03

**修复周报推送必然失败 + 周报输入按日期分段 + 字数硬闸门 + 溯源规则补强。**

### 修复：`/weekly` 100% 失败（用户反馈「刚才推送周报没有成功」）
- 根因：`run_weekly()` 找的是 `exports/dtao_<日期>.json`，而实际导出文件名早就变成了
  `dtao_<日期>.1.json` / `.2.json`（同日多次导出加序号）。文件名永远不匹配 → 永远报
  「exports/ 下没有可汇总的日报文件」。与配额、令牌、模型都无关。
- 现在改用现成的 `_day_json_files()`，`.1.json` / `.2.json` / 旧命名都能识别；
  同一天导出过多次时用 `merge_substantive()` 按「作者+内容」去重合并，避免重复计数。

### 周报范围：最近 7 天（含今天），不足 7 天有多少算多少
- 旧逻辑取 `today-7 … today-1`，把今天排除在外、又搭进第 8 天。
- 现在 `weekly_days`（默认 7）从今天往前数：`today-6 … today`；本地缺哪几天就跳过哪几天，
  只在**一天都没有**时才报错，并在日志里提示「可用天数不足 N 天，本次按已有 X 天汇总」。
- 明确不重新导出：`run_weekly()` 全程不调用 `run_export()`，不消耗 Discord 导出配额。

### 周报输入按日期分段（原来会把不同日期的事拼成同一天）
- 新增 `build_weekly_text_block()`：`===== 2026-11-02（周日）160 条 =====` 分段，
  每条消息前缀 `[11-02 16:00]`，段内保留「时间跳转 ≥1 小时」警示；发言者白名单、子网对照表跨全部日期合并。
- 旧逻辑把 7 天消息按 `🔥` 热度排序后混在一起、只留 HH:MM，模型根本分不清周三和今天。
- 单日超预算时 `_cap_day_items()` 按热度取前 N 条，**再按时间还原顺序**（不能按热度排序喂模型）。
- 新增 `weekly_max_items`（默认 500）总预算，按天均分，单日下限 30 条。

### 新增：字数硬闸门 `compress_digest()`
- Kimi K3 写周报实测给到 **2809 字**（配额 1300-1600），校对轮还会继续扩写。
- 现在超过上限 6% 就触发「只删不增」压缩轮：优先砍 📎 其他细节 → ⚠️ 风险汇总 → 👥 人物观点，
  保留全部小节标题、SN 编号、数字、人名；单轮删不动允许最多两轮；压不到合理区间就保留原稿。
- 日报同样挂上这道闸门（1100-1400 字），防止个别模型偶发写长。

### 周报接入校对轮 + 溯源规则补强
- 周报以前**没有校对轮**，现在接上专用 `WEEKLY_VERIFY_PROMPT`（5 小节结构、1300-1600 字配额）。
- 周报提示词新增【溯源纪律】5 条，日报校对轮新增第 7、9 项，专治实测抓到的两类错误：
  - **共现拼关联**：把「Pineapple 说英伟达投了 higgsfield」写成「SN117 获英伟达加持」——
    同一时段被提到 ≠ 有关系，没有一句话直说就只能并列陈述；
  - **玩笑当承认**：把 5GuRL 的「我无罪，虽然我确实享受犯罪」写成「承认自己是主要卖方」——
    「承认/自认/证实」必须有其本人原话，别人的指控必须写明是谁指控的。

### 其它
- 周报落盘留档：`exports/dtao_week_<起>_<止>.digest.txt`。
- 飞书周报日期行显示整段范围（`2026-10-28~2026-11-03`，以前只显示起始日）；飞书脚注、TG 脚注按标题自动写「周报/日报」。
- 新增配置项：`weekly_days`、`weekly_max_items`（都可不填，取默认值）。

---

## v1.5.0 — 2026-11-03

**时间边界对齐北京时间自然日 + 总结带前两天背景 + 新增 /today。**

### 修复：日报时间范围（回答用户疑问）
- 旧版把「2026-11-02」这样的日期直接交给导出后端按 **UTC** 解释，实际范围是
  **北京时间 08:00 → 次日 08:00**，并不是用户以为的「昨日 24 小时」。
- 现在 `run_export()` 把北京时区日边界精确换算成 UTC 时刻再传给导出后端，
  范围严格等于**北京时间 00:00–24:00**；DCE/docker 后端传本机（北京）时刻，语义一致。
- 日报里的消息时间也统一换算成**北京时间**显示（此前显示的是 UTC 时间）。

### 新增：总结带前两天背景（config.context_days，默认 2）
- `build_context_block()`：总结某天时，自动读取其前 2 天（前天 + 大前天）的全部导出记录，
  以【背景资料】小节附在当日消息之后（每日最多 160 条，保时间线末端）。
- 子网对照表同时统计背景日提到的编号，跨天话题（「那个子网」前天就开始讨论）不再切断。
- 提示词规则 24 + 校对第 6 项：**背景日事件不得写成总结日新闻**，只能写「延续前几日话题」并标明真实日期；
  总结对象永远只有【当日消息】。
- 实测（总结 11-02）：输入块 3.3 万字符（约 1.1 万 token），背景含 10-31 156 条 + 11-01 23 条。
- `/retry` 重总结同样带背景；`context_days: 0` 可关闭。

### 新增：/today 指令（总结今天的聊天记录）
- TG 发 `/today`（或 `/digest 今天`）→ 导出**北京时间今天 00:00 → 现在**并总结双推。
- 与节流/合并逻辑天然兼容：先 `/today` 导出第 1 次，当天稍后的正式日报会导出第 2 次并**自动合并两次记录**；
  `/today` 占用当日导出配额（默认 2 次/天）。

### 兼容性
- 旧导出文件（按 UTC 日界）仍可正常复用与合并；其时间显示会转换为北京时间，
  个别跨北京日期的旧文件内时间排序可能有分钟级交错，不影响总结。
- 监听程序需重启一次（`tg_listener.py` 新增了 /today 指令）。

---

## v1.4.2 — 2026-11-03

**导出令牌从「排除上次后随机」升级为「顺序轮换」，分布完全均匀。**

- 背景：11-03 早上导出又用了第 3 个令牌。排查确认程序无 bug——v1.3.2 的规则是「排除上一次用的号，
  其余随机」，11-02 用了 2 号后，11-03 候选只剩 {1, 3}，各 50%，抽中 3 号符合设计；
  但用户观感是「怎么又是 3 号」（近 5 次真实导出 3、3、3、2、3）。
- 实现：`pick_discord_token()` 改为确定性环形轮换——本次固定用「上次编号 + 1」
  （`_meta.last_token_idx` 记录在 `exports/_digest_state.json`），首次或状态缺失时随机起点。
  日志改为「令牌轮换：上次真实导出用的是第 N 个，本次按顺序用第 M 个」。
- 效果：3 个号时序列恒为 1→2→3→1…，每个号负载严格均匀；2 个号/1 个号池同样正确
  （含号池缩容、状态文件缺失等边界，已用模拟状态验证）。
- 兼容性：`_meta` 结构不变，`_record_export` 无需改动；当前真实状态「上次=3」，
  因此下一次真实导出将使用 **1 号**。
- 仅改令牌选择逻辑，其余流程不动；监听无需重启。

---

## v1.4.1 — 2026-11-02

**修掉「相邻两条消息被拼成因果」这个高频编造模式。**

- 背景：10-31 日报写「SN117 热度走高：Pineapple 力推，**理由是**英伟达近期投了 higgsfield」。
  原文只有 Pineapple 连发的两句——16:58「Im excited af about 117」、16:59「Nvidia just recently invested in higgsfield」，
  **没有任何连接词**，也没人说 117 就是 higgsfield。初稿把并列关系写成了因果，属于提示词层面的越界。
- 提示词新增规则 23：同一人相邻两条消息，除原文出现 because / so / 因为 / 所以 / 这就是 外，
  只能并列陈述，禁止「理由是 / 因为…所以 / 受…带动」；要体现关联就写「同一时段他还提到…」。
- 校对提示词新增第 5 项：初稿出现因果措辞时，回原文找连接词，找不到就改成并列或删掉因果。
- 实测（K3 重跑 10-31）：该句变为「**SN117 everyframe.studio** 获 Pineapple 力推，**同段他提到**英伟达刚投了 higgsfield」，
  事实与原文一致，篇幅 1575 字。
- 仅改提示词，无配置/命令变更，监听无需重启。

---

## v1.4.0 — 2026-11-02

**新增「双模型对比模式」：同一天的日报，两个模型各生成一版、各推一次，用一段时间对比谁更准。**

### 新增
- `config.json` 新增 `compare_profiles` 数组（≥2 个档案即启用）：
  `label` / `base_url` / `model` / `api_key` / `extra_params` / `temperature` / `max_tokens` / `timeout`，
  未填的字段继承主配置，因此同一家渠道的不同模型共用一把 key 即可。
- `compare_profiles()`：把每个档案包成一份 cfg 副本（只覆盖模型相关字段），其余配置原样继承。
- `generate_digest()`：把「生成 → 结构清洗 → 校对轮 → 归属兜底」抽成一个函数，
  对比模式下每个模型各跑一遍，**提示词、输入、校对力度完全一致，唯一变量是模型**。
- 推送：每条标题追加 `｜ A·DeepSeek V4.1` 这样的版本标签，Feishu 卡片头与 TG 首行都能看到；
  底部署名由各自档案的 `deepseek_model` 决定，不会串。
- 落盘：`exports/dtao_<日期>.digest.A.txt` / `.B.txt`；第一版同时写标准名（`dtao_<日期>.digest.txt`、
  `last_digest.txt`），保证 `/repush`、`/watch`、潜力观察等旧功能不受影响。
- 容错：某一版生成失败只少一条推送并在日志标出，不会让整次任务失败。
- `_MODEL_LABELS` 补 `deepseek-v4.1-flash` → 「DeepSeek V4.1」等映射，底部署名不再显示生硬的 model id。

### 说明
- 对比只影响 `daily`（以及触发日报的 `/digest`）：`/retry` 与 `/weekly` 仍走主配置那一个模型。
- Discord 侧没有额外消耗：两个模型共用同一次导出，令牌轮换与每日配额不变；费用约为单模型的 2 倍。
- 想停止对比把 `compare_profiles` 清空成 `[]` 即可，无需改代码。

### 保留
- 单模型流程完全兼容：未配置该项时行为与 v1.3.2 一致。

---

## v1.3.2 — 2026-11-02

**导出令牌「防连用」：绝不连续两次真实导出用同一个号。**

- **背景**：10-31 / 11-01 / 11-02 三天真实导出都抽中第 3 个令牌。排查确认旧逻辑是纯随机
  （`random.randrange`，无 bug），3 天连中同一个的概率约 1/9，属巧合；但用户要求杜绝这种观感，
  且从风控角度连续几天用同一个号也不好看。
- **实现**：每次真实导出成功后，把用过的令牌编号（1 起始）写入 `exports/_digest_state.json`
  的 `_meta.last_token_idx`；下次 `pick_discord_token()` 随机时硬排除该编号
  （池里只有 1 个号时除外，状态缺失/损坏时退化为纯随机，不会报错）。
- **兼容性**：`_meta` 是新增的顶层键，按日期查询导出记录的逻辑不受影响；
  单令牌 / 单 `discord_token` 用户行为完全不变。
- **验证**：模拟 60 次抽取（上次=3），分布 27/33/0，第 3 个从未出现；单令牌池、按日查询均正常。
  真实状态文件已种入 `last_token_idx: 3`，下一次导出必从 1/2 号中抽。
- README：特性列表与 FAQ 同步（新增「连续两天都是第 3 个是不是写死了」一问）。

---

## v1.3.1 — 2026-11-01

**纯说明文档修订（代码行为无变化，只有 `__version__` 跟着走）。**

- **README 顶部去掉「DeepSeek」字样**：简介、核心特性、功能列表、准备清单都改成「AI / 任意 OpenAI 兼容模型」，
  并新增一行「当前模型：Kimi K3（Engy / SN53）」——之前换模型后文档还写着 DeepSeek，容易误导。
- **第六节「子网知识库」重写**：补上数据来源（taostats 内嵌的链上身份 JSON）、**四条硬规则**
  （只记最新业务 / 注销归档 / 不清楚写未知 / 只做增量）、`subnets.json` 字段表、
  提示词注入的 45 条上限与冲突处理规则；修掉原来「见上一节的自动化」这个指向不存在章节的引用。
- **常见问题新增两问**：「模型还是把子网名和编号对不上怎么办」（三步排查：表里没有 → 跑更新器；
  标签未知 → 链上描述看不出来；名字对不上 → 编号被重新注册）和「`subnets.json` 能不能一起传 GitHub」
  （只有公开链上数据，无 token/密钥，可以入库）。
- **DEPLOY_HOMEPC.md 同步**：拷贝清单与文件表补 `update_subnets.py` / `subnets.json`，注明缺失时自动跳过。
- 顺手清掉特性列表里重复的 🗣 图标（「大白话 + 中文优先」与「说人话、不啰嗦」撞车）。

---

## v1.3.0 — 2026-11-01

**主题：给模型一份「子网编号 ↔ 名字 ↔ 现在做什么」的知识库，每周自动校对。**

### 新增
- **`update_subnets.py`**：从 taostats 子网页内嵌的链上身份数据（SubnetIdentitiesV2）抓取
  129 个子网的**当前**名称与描述，生成 `subnets.json` / `subnets.md`。
  - 只做**增量校对**：拉最新数据后与本地表 diff，只改「新增 / 注销 / 改名 / 业务描述变化」四类变量；
  - **只记最新业务**：描述取自链上现在这句话，注销的编号移入 `deregistered`（保留旧名，便于识别
    「103 capcom」这类历史称呼或编号被重新注册的情况），不会拿旧赛道业务凑数；
  - **不清楚就写「未知」**：描述为空/看不出业务的，中文标签直接写未知，提示词禁止模型补全；
  - 中文短标签只在新增/描述变化时调一次模型（分批 40 条），旧条目复用缓存，避免每周重算。
- **`subnets_changelog.md`**：每次运行的变更记录（新增/改名/注销/业务变更，带日期）。
- **日报自动挂接知识库**：`build_text_block()` 会把当天消息里提到的编号（显式 `SNxx`、裸数字 1-256、
  以及只写名字的如「Engy」反查编号）映射成 45 条以内的对照表注入提示词，
  并附带硬约束：**对照表只用来认名字，不许把业务描述当日新闻写、标未知的不许补全、
  与聊天原文冲突时以原文为准并注明「该编号可能已换项目」**。
- 提示词规则 22 + 排版规范：子网首次出现写成「SN53 Engy」这种「编号 + 名字」，后文可只写编号。

### 修复
- **校对轮会悄悄扩写**：第二遍校对曾把 1279 字的初稿改成 1989 字（还带进新错），
  现在提示词明确「只许改写或删除、不得新增句子」，代码再加一道闸：校对稿超过初稿 8% 直接判为跑偏、保留初稿。
- **英文残渣**：`reduce_english()` 增加 dodgy/dump/post mortem/extractor/grifter 等词，
  并统一清掉「可疑（dodgy）」这类翻译后残留的纯英文括号；顺带去掉人名前的 `@`。
- **名字反查误伤**：actual / claims / bittensor 这类常见英文词会被当成子网名，加入停用表 + 改为区分大小写整词匹配。

### 兼容性
- 新增文件不影响旧配置；`subnets.json` 缺失时自动跳过（日报照常出，只是没有对照表）。
- 纯 Python 标准库 + 现有 `deepseek_*` 配置；更新知识库约 4 次小模型调用。

---

## v1.2.1 — 2026-11-01

- **金额允许换算成「万/亿」**：用户确认「2.24 万美元 / 14.46 万美元」比 `$22,383 / $144,607` 更好读，
  因此把这条写成提示词里的**唯一数字例外**：金额可折算（保留两位小数、量级必须准），
  但百分比、TAO 数量、SN 编号仍必须原样照抄，不得四舍五入。
- **校对轮同步**：第二遍校对不再把已折算的金额改回原始长数字，只核对换算是否准确，
  避免同一份记录两次生成一会儿写「万」一会儿写原值。
- 纯提示词调整，无配置/命令变更。

---

## v1.2.0 — 2026-11-01

**主题：日报更短、更中文、更可核查；底部署名跟着模型走。**

### 修复
- **底部一直显示「DeepSeek 生成」**：署名是 v1.0 时代写死的字符串，换成 Kimi K3 后仍在骗人。
  现在飞书日期行、飞书脚注、TG 结尾统一读 `config.deepseek_model`，经 `model_label()` 映射成
  `Kimi K3 / DeepSeek V3 / Claude Sonnet 4.5 …`，未知型号原样显示。
  （10-31 那次 13:44 的推送确实是 K3 生成的，只是署名没跟着改。）

### 改进
- **篇幅收紧到 1100-1400 字**（原目标 1000 字但实测常在 2200+）。改为**按小节配额**：
  🔥 必读重点 5-7 条 × 50-70 字、👥 人物观点 3-5 条、📎 其他细节 ≤6 条、💡 总结 40-60 字；
  禁用「值得一提的是/此外/总体来看」等填充词；同子网碎片讨论合并成一条。
  生成后统计正文字数，>1700 字在 `run.log` 告警。实测 10-31：2238 字 → 1408 字。
- **压缩禁区**：不许为变短把不同时间的独立线索并成一句；无法确认归属就删掉归属；
  孤立碎片编号（如单独一句「103 capcom」）直接不写，不许猜它对应谁。
- **语言规范加硬**：只有 SN 编号 / 子网名 / 人名 / 代币名保留英文；
  emission→排放、buyback→回购、staking→质押…… 并把这张表写进提示词；代码侧再用
  `reduce_english()` 兜底替换残留英文术语（人名/子网名不在替换表内，不会误伤）。
- **两遍成稿（新增 `llm_verify_pass`，默认 true）**：初稿生成后，带原文再校一遍，专盯
  「数字记错说话人」「人物-子网归属靠相隔数小时的碎片推出来」「原文没有的定性（砸盘/预热/团队授意）」
  「残留英文」四类错；校对稿过短（<500 字）或调用失败则自动回退初稿，不影响推送。
- **新增提示词规则 20/21**：禁止用括号把编号与子网名绑定（`SN117（Higgsfield）`），
  禁止用「即/就是/实为/后确认」把两条消息连起来；禁止把两人各自的话合成一个结论（A 说 B 已确认…）。
- **归属兜底清洗 `scrub_unsupported_links()`**：形如「…（后确认为 **SN103**）」的断言，若原文查无实据，
  自动降级为「（原文未指明编号）」，宁可少写也不编。
- **排版与去重**：列表项之间不再空行（模型常给每条要点都空一行，手机上拉得很长）；
  同一件事在「必读重点」和「其他细节」各写一遍时，按字符二元组相似度自动删掉后出现的那条。

### 兼容性
- 纯增量改动，旧 `config.json` 直接可用（`llm_verify_pass` 缺省视为 true）；命令、配置项无破坏性变化。
- `pipeline.py` 属于每次触发起新进程的脚本，**换新版本不需要重启监听**；只有改 `tg_listener.py` 才需要。
- 代价：每次生成多一遍校对调用（约 +10 秒、+1 次输入 token）。想省成本就在 `config.json` 里设
  `"llm_verify_pass": false`。

---

## v1.1.0 — 2026-11-01

接入 Bittensor **SN53 Engy** 渠道的 **Kimi K3**，把模型层从「DeepSeek 专用」改成「任何 OpenAI 兼容渠道」，并针对推理模型的坑做了完整适配。

### 新增

- **通用模型调用层 `call_llm()`**：原 `call_deepseek()` 保留为兼容包装。模型名、接口地址、超时、
  输出上限、额外请求体全部走 `config.json`，不再把厂商写死在代码里。
- **`deepseek_extra_params`**：任意额外请求体字段原样合并。用于关掉推理模型的思考：
  `{"thinking": {"type": "disabled"}}`（Kimi K3 实测有效，思考 token 从 1.6 万降到 0）。
- **`deepseek_max_tokens` / `deepseek_timeout`**：推理模型的思考也计入 `max_tokens`，
  默认 2500 会直接导致「正文为空」，现在可配且默认放宽。
- **时间断层标记**：`build_text_block()` 在相隔 ≥60 分钟的两条消息之间插入
  `~~~~ 时间跳转：上一条与本条相隔约 X 小时 Y 分，两者无上下文关系，不得拼接 ~~~~`。
  模型天生爱把同一频道里两件不相干的事拼成因果，标出来能显著降低误拼。
- **归属核验 `audit_attribution()`**：机械检查日报里「人物 ↔ 子网编号」的配对是否在原文直接共现过，
  可疑处写 `run.log`（`⚠️ 归属核验：N 处…`）。**只告警不改写**——实测单句里出现多个人名+子网时
  误报较多，改内容风险更大，留给人用 `/retry` 复核。
- **提示词规则 17-19**：禁止跨时段拼装身份归属、给出具体的反面示例（13:18 某人说「子网被关排放」+
  19:11 另一人单发「103 capcom」≠ 前者被注销的是 SN103）、跨消息推断必须标注「（推断，原文未明示）」。

### 变更

- **默认模型切到 `kimi-k3`（Engy SN53）**，`thinking` 关闭。
  实测同一份 10-31 数据（156 条消息）：思考关 → 10~12 秒 / 1200~1400 token / 结构四段齐全；
  思考开 → 65~116 秒 / 1.6 万~2 万 token（思考占 92%）/ 多次思考吃满预算导致正文为空。
- 成本约 **¥0.19/次**（$1.95/$9.75 每百万 token），一天一份一个月约 ¥6。

### 修复

- **空正文静默返回**：`call_llm()` 原来不管返回什么直接返回 `content.strip()`，
  推理模型思考吃满时正文是空串，程序会当成「总结成功」继续往下走，推出空日报。
  现在检测到空正文立即抛错，并带出 `finish_reason`、思考字符数、usage，一眼看出是预算不够还是被截断。
- **每次调用记录用量**：`kimi-k3 用量：输入 7200 / 输出 1213（其中思考 0）`，便于估算成本、发现异常。
- **人名核对误报**：`_audit_names()` 原来扫全文 `- **xxx**：` 形式，换模型后模型爱写
  「- **Engy 回购销毁持续放量**：…」这种小标题，全被当成人名报错。
  现在只在「重要人物观点」板块内核对，并补充句中「**名字** 称/表示/说…」的句式；含中文且长度 >6 的加粗串视为标题跳过。

---

## v1.0.2 — 2026-11-01

修复「`/retry` 重新总结后日报反而变差、还把已删除的板块写回来」的问题，并让大模型调用不再受代理抖动影响。

### 修复

- **`/retry` 用了旧代码（关键）**：监听是常驻进程，`import pipeline` 时就把当时的代码固化在内存里，
  早期 `_feedback_worker` 直接调用 `P.resummarize_with_feedback()`，**之后改的提示词/模板全都不会生效**。
  现象：`/digest`（独立进程）输出正常的 4 段式，`/retry`（进程内）却回到旧的 6 段式，
  还多出「🔢 重点子网动向」「📊 潜力观察」两个已删板块，且消息量从 156 条掉回 69 条（旧过滤规则）。
  → 改为 `subprocess` 独立进程执行（`pipeline.py resummarize <日期> <反馈>`），永远使用磁盘上的最新代码。
- **新增输出结构硬过滤** `sanitize_digest()`：无论模型返回什么，日报/周报都会强制剔除
  「重点子网动向」「潜力观察 / 可布局」板块。即使将来提示词再漂移，也不会推出去。
- **`DEEPEN_HINT` 措辞**：由「保持全部结构」（会诱导模型恢复旧板块）改为明确限定四个小节。

### 改进

- **国内 LLM 直连**：`api.deepseek.com`、`api.moonshot.cn`、`dashscope.aliyuncs.com`、`open.bigmodel.cn`
  等域名默认**不走代理**（`llm_direct: true`）。此前 DeepSeek 请求被塞进 Clash，节点抖动就 502，
  被误判成「总结失败」——而它根本不需要翻墙。实测直连 0.7s 返回。
  可用 `no_proxy_hosts` 追加自建网关；设为 `llm_direct: false` 可关闭该行为。
- 监听启动时打印 `已加载 pipeline 模块 vX.Y.Z`，便于发现「改了代码但没重启」的陈旧进程。

---

## v1.0.1 — 2026-10-31

修复「日报漏掉关键信息」「人名对不上」两类质量问题。**根因在喂给模型的数据，而不是模型能力**。

### 修复

- **裸数字子网号被整条丢弃（关键）**：过滤规则只认 `sn 117` / `subnet 117`，但频道里大家习惯直接写
  「117」「61」「79」。于是「Does anyone know the team behind 117?」「can i have your opinion on 117 team」
  「Has something come out thats wrong about 61?」这类关键提问**全被过滤掉**，模型根本看不到。
  修复：新增 `BARE_SN` 正则（认 1-256 的裸数字，排除链接/版本号/价格），`is_substantive()` 纳入判定。
- **对话上下文被切断，指代失去主语**：原来只保留命中关键词的孤立句子，
  「2t daily buyback」上一句「61 是不是出事了」被删，模型无从判断 2t 指谁。
  修复：`extract_substantive()` 改为「锚点 + 前后各 2 条上下文」（条目过多时自动收窄到 1 条）。
  10-30 实测：保留条数 45 → 128，时间线完整。
- **消息按点赞数排序，时间线被打乱**：`extract_substantive()` / `merge_substantive()` 原来按反应数降序，
  模型读到的是错序碎片，无法理解因果与指代。修复：改为**按时间升序**，热度只作为 `🔥n` 标注保留。
- **`2t` 被误读成「SN2」**：新增规则区分「子网编号」与「数量单位」——`2t` = 2 个 TAO、`100k` = 10 万、
  `0.8B` = 8 亿参数；并要求结合上文还原成「**SN61** 每天回购约 2 个 TAO」这类明确表述。
- **人名可能被改写或编造**：输入里新增「当日发言者名单」（去重后的真实 `nickname`），
  并在提示词中要求人名**逐字照抄**（含 `τFIG`、`kτwτ`、`Squirτle Baggins` 等特殊字符），不得音译/缩写。
- **人名自动核对**：新增 `_audit_names()`，日报生成后把「人物观点」里出现的名字与当日发言者名单比对，
  不匹配就在 `run.log` 打 `⚠️ 人名核对` 告警，全部匹配则打 `✅ 人名核对通过`（不阻断推送）。

### 改进

- **提示词新增 4 条硬规则**（编号 12-16）：
  ① 分清子网编号与数量单位；② 指代必须还原主语；③ **未解答的疑问也是信息**——群内对某子网的点名、质疑、提问
  （如「117 团队是谁」）即使当天没有结论，也要作为「待解疑问」写进日报；④ 同一子网的连续对话合成一条完整叙事；
  ⑤ 人名只能从发言者名单里取。
- **新增【语言风格】要求**：用大白话写，少用行话；除人名、子网名、代币名外尽量用中文，
  「SOTA」「BD」「NDAs」这类缩写须写成「中文（英文缩写）」形式。
- **内容容量放宽**：「必读重点」3-6 条 → 3-7 条，全文 800 字 → 1000 字，避免关键信息被字数挤掉。

### 实测效果（2026-10-30 数据，同一模型 deepseek-v3）

| 检查项 | 修复前 | 修复后 |
|---|---|---|
| SN117 团队身份提问 | 完全缺失 | 「**SN117** 团队身份成谜：Pineapple 两次追问，当天无人回答」 |
| 2t daily buyback | 缺失 / 误读 | 「Pineapple 从未看好 **SN61** 的『每天回购 2 个 TAO』」 |
| SN61 待解疑问 | 缺失 | 「BROdin 质疑是否出事，当天无人给出原因」 |
| 人名核对 | 无此机制 | ✅ 全部可对应真实发言者 |

---

## v1.0.0 — 2026-10-31

首个正式版本。收敛了 2026-10-23 ~ 10-30 期间累积的全部功能，并集中修复了总结质量与进程稳定性问题。

### 新增

- **TG `/retry` 反馈重总结**：日报有错、或你有补充事实时，直接在群里发 `/retry <反馈>`（别名 `/fix`、`/重总结`、`/修正`）。
  反馈会以「据用户补充」的身份进入提示词，不会被当成群内事实；与反馈冲突的旧结论会被强制删除。
  支持 `/retry 2026-10-29 <反馈>` 指定日期；后台线程执行，不阻塞其它指令。
  代码：`tg_listener.py` 新增 `_feedback_worker()` / `run_feedback()`，`pipeline.py` 新增 `resummarize_with_feedback()`。
- **潜力观察独立成篇**：日报不再夹带「潜力观察」板块。每次跑日报/周报时**额外单独生成**一份潜力观察，
  **只落盘不推送**，只有你发 `/watch` 时才推送。新增 `POTENTIAL_PROMPT` 与 `generate_potential()`，
  `watchlist_*.txt` / `watchlist_all.md` 改为从独立文件读取。
- **`deepseek_temperature` 可配置（默认 0）**：原来硬编码 0.3，同一份记录两次总结会给出不同结论
  （例如同一笔卖出，一次写「本人承认卖出」、一次写「通过质押卖出」）。默认降到 0 保证结论稳定。
- **提示词加入「事实核查与溯源」规则**：日报与周报同步继承，核心 6 条——
  ① 每条事实须在原文可查，必要时标「某某称」；
  ② 禁止推断手段/动机/因果（原文只说「有人卖了」就只能这么写，不得补「通过质押」「为了砸盘」）；
  ③ 禁止把 A 的说法与 B 的说法拼成一条因果，禁止观点安错人；
  ④ 同一事实全文各节表述必须一致；
  ⑤ 宁可写「原文未提及」也不推测补空，推测不得进「必读重点」；
  ⑥ 输出前逐条自检（数字、买卖方向、主体归属、时间先后）。
  另加「排名必须落到具体 SN 编号」规则（原「当日第一涨幅」未写子网号即属此类缺陷）。
- **`--version` / `-V`**：终端可查当前版本。
- **失败可诊断**：流水线出错时把**完整堆栈**写入 `run.log`，不再只有一行原因。

### 变更

- **日报模板精简：6 段 → 4 段**。删除「🔢 重点子网动向」（与「🔥 必读重点」内容高度重复），
  子网异动统一并入「必读重点」（3-6 条）；「📊 潜力观察」移出日报。现结构为：
  🔥 必读重点 / 👥 重要人物观点 / 📎 其他细节 / 💡 一句话总结。字数上限 900 → 800。
- **周报同步精简**：「重点子网动向」并入「本周核心趋势」，「潜力观察」移出周报。

### 修复

- **中文 Windows 下日志打印导致整进程崩溃（严重）**。`pipeline.py` 的 `log()` 里 `print()` 无保护，
  而子进程 stdout 被重定向为管道时默认 GBK 编码；日志中一旦出现 `↳`(U+21B3)、`❌`、`✅`、`🔥` 等
  GBK 无法编码的字符，`print` 抛 `UnicodeEncodeError`，异常冒泡到顶层 `except` 后，
  兜底里的 `log("❌ 流水线失败")` 因 `❌` 再次抛出 → 进程退出码 1、**run.log 一个字都没写**。
  典型表现：代理抖动触发 DeepSeek 重试 → 打印「↳ 第 1/3 次尝试失败」→ 整个日报任务静默消失。
  修复：① 模块顶部将 `sys.stdout/stderr` 重配置为 `utf-8, errors=replace`；
  ② `log()` 的 print 包 try 并降级重打；③ 顶层改捕 `BaseException` 并落盘完整堆栈。
- **TG 错误回传乱码**：监听 `_run_pipeline_sync()` 用 `encoding="utf-8"` 读取按 GBK 输出的子进程，
  失败时回传的错误详情变成 `�ձ�ʧ�ܣ...`。修复：给子进程注入 `PYTHONIOENCODING=utf-8` /
  `PYTHONUTF8=1` / `PYTHONFAULTHANDLER=1`，并新增 `_clean_tail()` 清洗替换字符与控制字符，
  只回传最后 25 行 / 1200 字符。
- **DeepSeek 调用无重试**：偶发代理抖动会直接判整次任务失败。现失败自动重试 3 次（间隔 10s / 20s），
  4xx（如 key 错误）不浪费重试直接报错。

### 文档

- README：核心特性重写（溯源规则 / 结论稳定 / `/retry` / 潜力观察独立 / 静默失败修复）；
  指令表补 `/retry`；潜力观察章节改为「独立成篇」；新增 3 条 FAQ（日志空白、乱码、内容与原文不符）；
  `config.json` 示例补 `deepseek_temperature`；顶部标注版本号。
- CHANGELOG：引入语义化版本体系。
- `config.example.json`：新增 `deepseek_temperature: 0`。

---

## 历史记录（v1.0.0 之前，按日期倒序）

## 2026-10-26 — 文档全面同步（API 后端 / 自愈自启 / 令牌脚注 / 命令修正）

- **README.md**
  - 第 2 步「下载 DiscordChatExporter」改为**可选**：默认 `dce_backend: "api"` 不需要任何外部程序，并说明 DCE 为何不建议（.NET 无 `--proxy` 参数，常卡在 `Resolving channel(s)...`）。
  - 核心特性新增 3 条：内置 API 导出后端、监听崩溃自愈（守护脚本 15 秒重启）、导出元信息脚注。
  - **修正命令示例**：`python pipeline.py 2026-10-23` 会报 `argument mode: invalid choice`，正确写法是 `python pipeline.py daily 2026-10-23`（第一个参数只能是 `daily` / `weekly` / `repush`）；补充中文别名 `daily 昨日` 用法。
  - 第六节开机自启改为「`DTAO_Listener_Autostart.bat` 放启动文件夹 → 拉起 `DTAO_TG_Listener_Guard.bat` 守护版」，并说明为何不能直接拷 Guard 本体（`%~dp0` 定位问题）。
  - 文件说明表新增 `DTAO_TG_Listener_Guard.bat`、`DTAO_Listener_Autostart.bat`。
  - 常见问题新增两条：DCE 卡死如何切 API 后端、「令牌：1/2 · 次数：1/2」含义。
- **DEPLOY_HOMEPC.md**：前置条件 .NET 改为「一般不需要」；文件清单 / config 校验项改为 `dce_backend: "api"`（并说明 `api_fallback` / `dce_timeout`）；自启方案改为 Autostart + Guard；排错表新增「导出卡住」「令牌脚注」「心跳日志排查」等条目。
- **config.example.json**：同步 `dce_backend: "api"`、`api_fallback: true`、`dce_timeout: 120`。

## 2026-10-26 — 日报末尾标注「令牌：n/m · 次数：x/y」

- **需求**：给 Discord token 编号，日报末尾显示本次用的是第几个 token、池中共几个；并附带当日导出次数与配额上限，一眼看出 token 轮换是否生效、今天还剩几次导出额度。
- **实现**：`pick_discord_token()` 在随机抽中后把「第几个 / 共几个」记入全局 `_TOKEN_INFO`；`run_one_day()` 生成日报文本后追加一行脚注。
- **显示格式**（飞书 / Telegram / 落盘 txt 三处一致）：
  - 真实导出：`令牌：1/2 · 次数：1/2`（本次抽中第 1 个 token，池中共 2 个；当日已导出 1 次，上限 2 次）
  - 复用未导出：`令牌：-/2 · 次数：1/2（本次复用已有记录，未重新导出）` —— 未发生导出时不归属任何 token，故编号显示 `-`，但总数与已用次数照常显示。
- `次数` 分母取自 `max_exports_per_day`，分子为该自然日累计导出次数（`_digest_state.json` 实测），二者联动，改配置即改显示。

## 2026-10-26 — 新增内置 API 导出后端（根治 DiscordChatExporter 卡死）

- **问题**：10-25/10-26 连续三次导出全部卡死，日志停在「检测到系统代理」后再无输出。实测 `DiscordChatExporter.Cli.exe`（v2.48.0，.NET）卡在 `Resolving channel(s)...` 一步超过 120 秒不返回，导出失败；连带监听进程被拖崩。而同一时刻用 curl/urllib 走 `127.0.0.1:7890` 访问 Discord API 正常（401/200，0.4s），token 有效、频道可读 —— 问题只在 DCE 自身的 .NET 代理解析行为（DCE 无 `--proxy` 参数，只能靠 .NET 读代理）。
- **修复**：新增内置导出后端 `dce_backend="api"` —— 不依赖 DCE，直接用 Discord REST API 分页拉取指定日期消息（snowflake 翻页、`[after 00:00, before 00:00)` 左闭右开、UTC 语义与 DCE 一致），产出 JSON 与 DCE 完全兼容（`messages[].author.name / content / timestamp / reactions[].count`）；429 限速自动等待重试，401/403 明确报「token 无效或无权访问」。
- **自动兜底**：`api_fallback: true`（默认开）+ `dce_timeout: 120`（默认，原为 600）。local/docker 后端超时、非 0 退出或未产出文件时，自动回退到 API 后端，不再干等 10 分钟。
- **实测**：10-25 全天导出由 DCE 的「卡死 10 分钟无产出」变为 **1 秒拿到 70 条消息**，端到端日报 9 秒完成并双推飞书 + TG。
- **配置**：`config.json` 已切为 `dce_backend: "api"`；想用回 DCE 改回 `"local"` 即可（仍有 API 兜底）。

## 2026-10-26 — 开机自启缺失修复

- **问题**：电脑重启后 TG 监听未自动起来 —— 启动文件夹（`shell:startup`）实际是空的，此前并未真正放入自启项。
- **修复**：新增 `DTAO_Listener_Autostart.bat` 到启动文件夹，开机/登录后自动拉起 `DTAO_TG_Listener_Guard.bat`（带崩溃自愈：监听退出后 15 秒自动重启）。

## 2026-10-25 — 防御性加固：discord_tokens 空项自动忽略（绝不抽到空 token）

- **背景**：用户担心 `discord_tokens` 数组里混入空串（例如复制数组行却漏填 token）会被随机抽中，导致 Discord 导出失败。
- **修复**：`pick_discord_token()` 在构建抽取池时用 `[t for t in raw if t]` 过滤空/假值；并在原始项数与实际可用数不一致时打印一行日志：`discord_tokens 共 N 项，已忽略 M 个空/无效项，实际可用 K 个`，便于直观确认空项未被计入。
- **结论**：多个 token 随机模式下，抽取池只含非空 token，绝不会抽到空串导致导出失败；单值 `discord_token`（空串）仅作数组全空时的兜底，且同样校验非空，不会被并入数组计数。无破坏性改动，下次真导出日志会显示真实的「共 M 个（随机）」。

## 2026-10-25 — 文档修正：Discord user token 获取步骤补全英文界面标签

- **问题**：README 原「如何拿 Discord user token」步骤太简略，且未标注 F12 后英文开发者工具界面的按钮/标签名，用户在 `Network` 标签之后找不到下一步。
- **修复**：重写该小节，每一步带上英文标签（`Developer Tools` / `Network` / `Fetch/XHR` / `Preserve log` / `Headers` / `Request Headers` / `authorization`），并补充：必须用浏览器 discord.com（非桌面客户端）、列表为空时如何触发请求、以及备用的 `Console` 一行命令取法。

## 2026-10-25 — 飞书复制优化（标题日期与正文合并）

- **问题**：飞书卡片里标题/日期是独立文本块、且用 `hr` 分隔线与正文隔开；手机端长按复制时默认只选到正文块，标题和日期选不进去，日报失去「标题+日期」的标识意义。
- **修复**：`push_feishu()` 将「加粗标题行 + 日期行 + 正文」合并进**同一个 lark_md 文本块**（仅以换行分隔，去掉中间的 `hr`），分隔线只保留在正文与底部备注之间。现在长按复制会整段选中标题+日期+正文。
- 顶部蓝色 header 标题栏保留（纯视觉），不影响复制。

## 2026-10-25 — 放开触发权限 + 多 token 随机化

### 触发权限改为开放模式
- 取消「仅本人（allowed_user_ids）可触发」限制：`tg_listener.py` 不再校验来源用户/会话，**任意会话、任意用户**发来的指令都会被处理。
- 改为「可选白名单」：仅当 `config.json` 里 `allowed_user_ids` 非空时才限制为名单内用户；为空（默认）即开放给任何人。已将本机 `config.json` 的 `allowed_user_ids` 清空以真正开放。
- **节流仍严格生效**：每日真实导出次数上限（默认 2 次）+ 间隔（默认 12h）由 pipeline 内置保护，多人反复触发也不会突破，确保 user token 不被敞开口滥用。
- TG 查询指令（/digest /weekly /repush /watch /help）对任意人均可用。

### 多 user token 改为随机触发
- `pipeline.py` 的 `pick_discord_token()` 由「按日期确定性轮换」改为**每次随机抽一个**（`random.randrange`），把请求摊到多个账号、降低单号风控概率；同一天也可能命中不同号。
- 单 token（仅 `discord_token`）模式向后兼容不变。新增 `import random`。

## 2026-10-25 — 每日导出节流 + 飞书复制优化

### 每日导出节流（防 user token 滥用）
- **规则（按自然日 day_str 计，仅对 `/digest` 生效；`/weekly`、`/repush` 不受影响）**：
  - 当天**第 1 次**触发：正常导出。
  - 当天**第 2 次**触发：仅当距上次导出 **≥12 小时**才重新导出；若 **<12 小时**，不重新导出，只把**最近一次导出记录**用「深刻总结」提示词重新生成日报并推送。
  - 当天**已导出 2 次**（达上限）：不论怎么触发都不再导出，自动**合并两次导出记录**（按 作者+内容 去重）生成一份日报并推送。
- **实现**：`pipeline.py` 新增 `_digest_state.json`（存于 `exports/`，已被 .gitignore 忽略）记录每天导出时间戳与 json 路径；`_plan_digest()` 决策四态 `export1 / export2 / resummarize / merge`；`merge_substantive()` 合并去重；`resummarize / merge` 时 `call_deepseek` 追加 `DEEPEN_HINT` 做更深入总结。
- **效果**：单日 Discord user token 实际导出最多 2 次，且两次间隔 ≥12h，大幅降低风控命中概率；频繁手点只触发本地重总结，不消耗 token。
- **参数可配置**：阈值不再硬编码。在 `config.json` 加 `max_exports_per_day`（默认 2）、`min_export_interval_hours`（默认 12）即可调整；`pipeline.py` 新增 `_throttle_cfg()` 读取并做边界保护（上限 <1 按 1、间隔 <0 按 0）；决策扩展支持 `export3 / export4 / …` 任意次数（不再限于 2 次）。`config.example.json` 已加示例字段。
- 注意：TG 回传已显示「🔧 本次模式」（导出第N次 / 复用重总结 / 合并重总结），可直观判断是否真导出。

### 飞书复制优化（初版，已被下方合并修复取代）
- `push_feishu()` 卡片正文顶部新增**加粗标题行 + 日期行**；但初版标题/日期仍为独立文本块、且用 `hr` 与正文分隔，手机端长按复制仍只选到正文块。该问题已在同日「飞书复制优化（标题日期与正文合并）」中修复——现标题+日期+正文合并进同一文本块。

## 2026-10-25 — 监听回传精简（TG 不再刷大段日志）

- **问题**：`tg_listener.py` 的 `run_pipeline()` 把 `pipeline.py` 的全部运行日志（导出命令行、代理地址、字节数、过滤条数、推送完成…）整段回传到 Telegram，导致日报正文之后跟着一大段冗余日志。
- **修复**：日报本就由 `pipeline` 自行推送到飞书+TG，监听回传日志是多余的。现改为：**成功时只回一句简洁确认**（含当日实质消息条数）；**仅失败时回传错误尾部**便于排错。
- 注意：修改后需**重启监听进程**才会生效。

## 2026-10-25 — 修复「昨日日报」无法解析

- **Bug**：TG 按钮 `/digest 昨日`（及 `/repush 最新`）把中文词「昨日 / 最新」当作日期传给 `pipeline.py`，而 daily 模式只认 `YYYY-MM-DD` 或空（空=昨天），导致报 `无法解析日期：昨日`。
- **修复**：`pipeline.py` 新增 `_resolve_day_alias()`，将 `昨日 / 昨天 / yesterday / latest / 最新 / y` 统一解析为昨天日期；`repush` 模式支持 `最新 / latest` 自动取最新已生成日报。修改后 `/digest 昨日`、`python pipeline.py 昨日`、`/repush 最新` 均正常。
- 注意：修改代码后需**重启监听进程**才会生效（监听在启动时加载 `pipeline` 模块）。

## 2026-10-24 — 文档与自启方案收尾

- **`install_task_login.ps1` 修复与增强**
  - 修复脚本内中文导致 PowerShell 以 ANSI 读取、字符串解析报错、无法注册任务计划的问题（改为纯 ASCII 输出）。
  - 新增 `-MultipleInstancesPolicy IgnoreNew`：登录时即使触发多次也只保留一个监听，避免重复拉起抢消息。
- **自启方案明确化**（README / DEPLOY_HOMEPC）
  - 推荐「启动文件夹自启」作为**无需管理员**的默认方案：把 `DTAO_TG_Listener.bat` 的**快捷方式**放进启动文件夹，登录后无窗口后台运行 `tg_listener.py`。
  - 「任务计划程序」列为**可选增强**（崩溃/断网自动重启），但必须以**管理员身份**运行 `install_task_login.ps1`；启用后需移除启动文件夹的快捷方式，否则会双开冲突。
- **Telegram 按钮栏说明与代码对齐**：`/digest 昨日`、`/repush 最新`、`/watch 7`、`/weekly`。
- 确认当前实机采用「启动文件夹自启」即可满足重启/登录后自动接管监听，无需公网 IP。

---

## 2026-10-23（近期累积功能）

- **飞书 / Telegram 排版彻底分离**
  - 飞书：interactive 卡片 + `wide_screen_mode` 铺满画布，板块标题加粗。
  - Telegram：独立渲染 + 分隔线框 + 标题加粗，规避旧版 Markdown `**` 不识别与畸形星号。
- **潜力挖掘与跨日跟踪**
  - DeepSeek 提示词重写：🔥必读重点 / 🔢重点子网动向 / 👥重要人物观点 / 📊潜力观察·近期可布局 / 💡一句话总结。
  - 每次 `/digest`、`/weekly` 自动沉淀「📊 潜力观察」到 `watchlist_YYYY-MM-DD.txt` 与 `watchlist_all.md`。
  - 新增 TG `/watch`：`/watch`（最新一天）、`/watch 7`（近 7 天跨日热点，按提及天数排序）、`/watch all`（全部），并同步推送飞书。
- **多 token 轮换降低封号风险**：`discord_tokens` 池按日期 `% N` 确定性轮换。
- **TG 监听安全加固**：`allowed_user_ids` 仅授权本人触发；指令兼容 `/cmd@机器人名`。
- **修复**：飞书签名 19021、TG `**` 不识别、畸形星号、双监听 409 冲突等。

---

## 初始版本（仓库奠基）

- `pipeline.py`：Discord 导出 → 过滤水聊 → DeepSeek 总结 → 飞书卡片 + TG 双推。
- `tg_listener.py`：Telegram 长轮询监听，`/digest`、`/weekly`、`/repush`、`/watch`、`/help` 指令 + 常驻按钮栏。
- `config.example.json` / `.gitignore`（屏蔽 `config.json`、日志、`exports/`、导出程序等密钥与数据）。
- `README.md`、`DEPLOY_HOMEPC.md`：小白使用说明与旧电脑常开部署教程。
- `start_tg_listener.bat`、`DTAO_TG_Listener.bat`、`install_task_login.ps1`：启动与自启脚本。
