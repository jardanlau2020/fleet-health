# 反向心跳：让外部盯着这台巡检

抓停跑的东西自己会停跑。GitHub 的 hourly cron 实测 9–15h 才跑一次，被
`disabled_inactivity` 关掉也不会通知任何人。所以 **fleet-health 自己需要外部监视**。

## 判据（VPS 侧，159.13.38.22）

任取其一，超过 **24 小时**没更新 → 发一条「GitHub 巡检失联」：

**A. 读本仓 state 文件（首选，精确）**

```
https://raw.githubusercontent.com/jardanlau2020/fleet-health/main/.fleet-state.json
```

JSON 路径 `_meta.last_heartbeat_utc`，格式 `2026-12-11T08:41:07Z`（UTC，秒级）。

**B. 看最近一次 run（备用，免解析）**

```
GET https://api.github.com/repos/jardanlau2020/fleet-health/actions/runs?per_page=1
```

取 `workflow_runs[0].created_at`，同样按 24h 判。

## 附带字段（不用来判活，用来判它是不是在瞎跑）

| 字段 | 含义 |
|---|---|
| `_meta.checked` | 本轮实际检查的 workflow 条数 |
| `_meta.hit` | 命中告警条数 |
| `_meta.auth_errors` | PAT 401/403 次数，**>0 说明巡检自瞎** |
| `_meta.last_scan_utc` | 上轮扫描开始时刻 |

`auth_errors > 0` 值得单独报一次，那是「跑着但看不见」。

## 边界

- 本仓只读，state 文件是唯一写入物。
- 巡检正常时每天至少更新一次；一天没更新即可怀疑，24h 是硬线。
- VPS 侧脚本不在本仓，本文件只给约定。
