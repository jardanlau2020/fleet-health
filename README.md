# fleet-health

只读巡检器。**不写任何生产仓、不改任何生产 workflow、不碰任何 secret。**

## 目的

抓三类「静默死亡」——它们的共同点是：**都不会自己发出任何通知**。

| 类型 | 表现 | 为什么不响 |
|---|---|---|
| 跑挂 | run 列表一个红 ✗ | 只有点进那个仓才看得到 |
| **不跑了** | 连 run 都没有 | 比红更隐蔽，没有错误可看 |
| 被关 | `state=disabled_*` | 状态字段悄悄改掉，零通知 |

## 判据（三条，命中任一即告警）

1. `state != active`
2. 最近**连续 2 轮** `conclusion ∈ {failure, timed_out, startup_failure}`
3. `now - 最后一次 schedule run > 1.5 × 周期` —— **只算 schedule，手动 dispatch 不算**

### 周期怎么取（关键）

**不用声明周期，用这条 workflow 自己的历史间隔中位数自校准。**

GitHub 对 sub-daily cron 是压缩执行的：实测 `17 * * * *` 约 9–11 小时才跑一次，
`0 */6 * * *` 约 9.7–12.6 小时。按声明周期算 1.5×，每条 hourly workflow 都会天天假警。

所以 `有效周期 = max(声明 cron 周期, 最近若干次 schedule run 的间隔中位数)`，
样本少于 3 个间隔时退回声明周期。

## 移植出处

cron 解析与「应触发」判定移植自 **abhishekshree/cronkeeper**（MIT）：
`parse_cron_field` / `cron_matches` / `expected_fire`。

对上游改了四处，其余判据逻辑未动：

| # | 改动 |
|---|---|
| 1 | `main()` 由「只扫本仓 `.github/workflows/*.yml`」改为「按 GitHub API 遍历仓清单」 |
| 2 | 补 `sendTelegram()`（上游只有 Slack / Discord） |
| 3 | 新增 `.fleet-state.json` 去重（上游注释自认 `alerts repeat every run while broken`） |
| 4 | 窗口判定改为「1.5 × 自校准周期」 |

## 配置

`repos.json`：

- `repos` — 巡检范围（按短仓名）
- `manual_only` — **有意没有 schedule 的 workflow**，不能按 cron 窗口判，永不告警
- `ignore` — 已知退役 / 一次性 / 纯诊断，永不告警

## 三级输出

| 级 | 含义 |
|---|---|
| 🔴 | 真停 / 真红 |
| 🟡 | schedule 触发已停，但另有 `workflow_dispatch` 在跑 —— 报事实，不判生死 |
| （无） | 正常，只在日志里留一行 |

## 已知边界

- 只读 GitHub Actions 层。**面板上的到期日、output 文件的最后更新时间，本仓一律不拉**——
  那是台账的活。需要时在告警里附注，不自己判断。
- 判单个 workflow 必须打 `/actions/workflows/{id}/runs`。
  打 `/repos/{r}/actions/runs` 拿全仓混排列表，会把旁边 workflow 的绿勾借给红的。

## 验收口径（2026-12-11 改日级）

**「每天至少扫到一次」，不再承诺每小时。** GitHub 对 hourly cron 压缩执行，实测中位 9.1–15.2h；
写「每小时」等于埋一条必然违背的承诺。判断它活着看 .fleet-state.json 的 _meta.last_scan_utc。

外部反向心跳约定见 HEARTBEAT.md：VPS 侧读 _meta.last_heartbeat_utc（或最近 run 的
created_at），超过 24h 未更新即报「GitHub 巡检失联」。

_meta.tg_result 记录本轮通知去向：sent / skipped_no_chat / skipped_no_token / 
o_alerts。
缺 TG_CHAT_ID 时跳过发送，**run 仍然成功**——巡检本身有价值（state 落盘），不该被通知端拖垮。
