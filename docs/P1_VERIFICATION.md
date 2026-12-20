# P1 报告：WorkBuddy Hub 分模型记账与只读可用性查询

日期：2026-12-20 · 状态：**P1 实现与脱敏样例验收通过（未切换 Pi 实际加载来源，真实账号池未动）**

改动仓：`plugins/pi-workbuddy-hub`，本地提交 `aa9f2d8`（未推送）。

## 一、交付内容

| 需求 | 实现 |
|---|---|
| 分开记账 | `pool-store.ts`：`pool.json` 保持 `version: 1` 并追加 `modelProbes`（账号×模型）与 `claims`（恢复候补短租约）；`probes` 只放账号整体限制；记录带 `scope`（`account`/`model`/`unknown`）、`retryBasis`（`upstream`/`fallback`/`unknown`）、`atMs`、`retryAtMs`。跨进程文件锁 + 原子写防并发覆盖。 |
| 选号带目标模型 | `resolvePoolCredential(region, modelId?)`、`failoverProviderFor(region, modelId?)`、`applyPoolSelection(region, now?, modelId?)`；先排除账号整体限制（额度耗尽/登录失效/受限/网络等），再排除当前模型限制；剩余账号沿用原排序与请求内换号。模型成功只清该账号×该模型（`onAttemptSucceeded` → `recordProbeSuccess`）。 |
| 只读查询 | `src/pool-query.ts`：`queryModelAvailability(providerId, modelId, now?)` 返回 `status`（`available`/`unavailable`/`unknown`）、`tryableAccounts`、`totalAccounts`、`reasons[{category,count}]`、`earliestRetryAtMs?`、`updatedAtMs?`；只读本地记录，不含账号/凭据/原始错误正文。CLI：`bin/pool-status.mjs`（`wb-pool-status <providerId> <modelId>`，JSON 输出）。 |
| 派活模式 | `WORKBUDDY_DISPATCH_MODE=1` 时，目标模型已知全池不可用直接抛 `PoolUnavailableError`（`code=POOL_UNAVAILABLE`，消息仅含聚合原因/可重试时间），不回退到已知不可用的默认账号；不触发任何聊天补全请求。 |
| 恢复与证据 | 优先上游 `Retry-After` / 错误体重置时间（`retryBasis=upstream`）；无明确时间按有限退避（`model-busy` 2 分钟、传输失败 60 秒、429 无时间默认 2 分钟、其余兜底 30 分钟，可用 `WORKBUDDY_POOL_AMBIGUOUS_BACKOFF_MS` / `WORKBUDDY_POOL_FALLBACK_COOLDOWN_MS` 覆盖）；正余额只解除账号级 `out-of-credit`，不解除登录失效与模型限制；恢复候补到点用 `claims` 租约只放一个请求先试。 |
| 旧数据兼容 | 旧 `probes` 缺 `scope` 按 `unknown` 处理；带旧 `modelId` 的记录只影响该模型；查询在存在未知范围记录时返回 `unknown`，不把旧单账号记录扩大为整池额度耗尽；文档仍是 `version: 1` + `probes`，旧代码回退仍可读账号整体记录（模型级记录被旧代码忽略）。 |

## 二、验收证据（全部在 `/tmp` 沙盒、脱敏样例，不触碰真实账号池）

运行目录：`plugins/pi-workbuddy-hub`

| 检查项 | 命令 | 结果 |
|---|---|---|
| 单元测试（含新增 P1 用例） | `npm run unittest` | 22 通过 / 0 失败（原 17 条更新 1 条口径 + 新增 5 条） |
| bin 语法 | `npm run checkbins` | 通过（含新 `bin/pool-status.mjs`） |
| 类型检查 | 隔离副本（无 `node_modules`，链入 Pi 1.10.0 的 `@earendil-works/pi-ai`、`pi-coding-agent` 与 `@types/node`）执行 `npx -p typescript@5 tsc -p tsconfig.check.json --noEmit` | 退出码 0（补充了仓库原本引用但缺失的 `tsconfig.check.json`） |
| 真实账号池 | 测试全部使用 `WORKBUDDY_PLUGIN_DATA_DIR` / `PI_CODING_AGENT_DIR` 临时沙盒 | 未改 `~/.pi/agent/workbuddy/pool.json` |

新增用例（`test/pool-model-scope.test.mjs`）：

1. **必测样例**：Global 三个账号；1 号账号级 `out-of-credit` 明天恢复，2 号 Flash `rate-limited` 到 15:30，3 号 Flash 到 16:00（2/3 号 HY 正常）。14:00 查询 Flash：`status=unavailable`、可尝试 0/3、原因 `model_rate_limited×2 + quota_exhausted×1`、最早 15:30；派活模式 `resolvePoolCredential` 抛 `POOL_UNAVAILABLE` 且无任何 `/v2/chat/completions` 请求；HY 查询可用（2/3 号）且选号不选 1 号。15:30 前仍不可用（零探测）；15:30 查询可尝试 1 个（2 号），首笔选中 2 号，并发第二笔被 `claims` 租约挡住；模拟 2 号再次失败更新记录后 15:31 重新变为不可用；16:00 恢复选中 3 号。
2. **模型互不误伤**：Flash 被限时 HY 成功不清 Flash 记录；Flash 成功只清 Flash；正余额只解除账号级 `out-of-credit`，不解除 `credential-rejected` 与模型级限制。
3. **旧数据兼容与回退**：3 个账号均为缺 `scope` 的旧 `out-of-credit` 记录 → 查询返回 `unknown` + 原因 `unknown`（非 `unavailable`/非整池额度耗尽）；带 `modelId` 的旧记录只影响该模型；新写入后文档仍为 `version: 1`，`probes` 仅账号整体、`modelProbes` 放模型级，旧代码可继续读 `probes`。
4. **失败记账口径**：`noteProviderFailure` 对 bare 429/6004 无明确时间写模型级 `fallback` 短暂退避（查询为 `unknown` 而非确定不可用/额度耗尽）；`model_busy` 模型级 2 分钟；`hard_credit` 写账号级并带 `upstream` 重置时间与 `retryBasis`。
5. **并发 / 重启 / 回退 / CLI**：6 个独立 Node 进程并发写同一 `pool.json` 的 6 条模型记录全部保留（文件锁生效）；新进程通过 `bin/pool-status.mjs` 读取同一状态目录得到正确 JSON 且不含账号/原始错误正文；查询不调用网络。

## 三、未验证项与交接备注

- **未切换 Pi 实际加载来源**：`~/.pi/agent` 当前加载的 `pi-workbuddy-hub` 安装副本未改动；按 PLAN「测试通过后再按授权切换加载来源，保留回退方式」，切换到自维护仓需要用户明确授权，切换后需再跑一次真实（或隔离）Pi 会话冒烟并保留回退副本。因此真实运行时行为（`streamSimple` 传 `model.id`、实际账号池记账）尚未在 Pi 进程内实测，只做了模块级与沙盒测试。
- 真实账号池未试改；`~/.pi/agent/workbuddy/pool.json` 仅由正常运行中的 Pi 会话写入（15:31），非本测试写入。
- `pool.ts`/`pool-store.ts`/`auto-failover.ts` 行数已超过 400 行门禁线（原有大文件继续增长；插件仓不在 Workspace governance 范围内，后续如需要可拆分 `pool-store` 的解析/锁模块）。
