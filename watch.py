#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fleet-health · 只读巡检器

cron 解析与「应触发」判定移植自 abhishekshree/cronkeeper (MIT License)
  https://github.com/abhishekshree/cronkeeper  src/watch.py
  原始函数: parse_cron_field / cron_matches / expected_fire
本文件相对上游改了六处（其余判据逻辑未动）：
  1. main() 由「只扫本仓 .github/workflows/*.yml」改为「按 GitHub API 遍历仓清单」
  2. 补 Telegram 分支 send_telegram()（上游只有 Slack / Discord）
  3. 新增 state 持久化去重（上游注释自认 "alerts repeat every run while broken"）
  4. 窗口改用自校准周期：max(声明 cron, 实测间隔中位数)——GitHub 对 sub-daily cron 压缩执行
  5. GH_PAT 401/403 → 「巡检自瞎」告警 + 本轮 fail，不许当无事发生
  6. state 记 last_scan_utc / last_heartbeat_utc，供外部反向心跳；>24h 未扫先报自己
  7. 2026-12-18 三色分级：🔴 真故障要人处理 / 🟡 要留意但还没坏 / 🟢 正常
     · 判据②「定时连败 ≥2 轮」若最后一趟失败 schedule run 之后已有任意 event 的
       success run（如手动 workflow_dispatch）→ 降 🟡「等下一趟定时验证」，不再假红
     · 告警从红/黄 → 正常：发 🟢 已恢复（带依据 run）；全绿时每天一条 🟢 摘要

判据三条（2026-12-11 定案），命中任一即告警：
  ① state != active
  ② 最近连续 2 轮 conclusion == failure
  ③ now - 最后一次 run > 1.5 × 有效周期   （只算 schedule，手动 dispatch 不算）
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

API = "https://api.github.com"
UA = "fleet-health/1.1"
FAIL_CONCLUSIONS = ("failure", "timed_out", "startup_failure")

_AUTH_ERRORS = []          # PAT 401/403 的记录，用来判「巡检自瞎」
_PERIOD_CACHE = {}
_LAST_CALL = [0.0]
THROTTLE_S = 0.12          # 次级限流靠节流躲，不靠重试硬撞
SUBDAILY_FLOOR_MIN = 720   # sub-daily 且样本不足时的宽限地板（12h）：不拿声明周期当宽限


def iso_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


# ───────────────────────── 上游内核（cronkeeper, MIT） ─────────────────────────
def parse_cron_field(field, lo, hi):
    out = set()
    for part in field.split(","):
        part = part.strip()
        step = 1
        if "/" in part:
            base, _, s = part.partition("/")
            step = int(s)
            part = base
        if part == "*":
            start, end = lo, hi
        elif "-" in part:
            a, _, b = part.partition("-")
            start, end = int(a), int(b)
        else:
            out.add(int(part))
            continue
        out.update(range(start, end + 1, step))
    return out


def cron_matches(cron, dt):
    f = cron.split()
    if len(f) != 5:
        return False
    mins = parse_cron_field(f[0], 0, 59)
    hours = parse_cron_field(f[1], 0, 23)
    doms = parse_cron_field(f[2], 1, 31)
    mons = parse_cron_field(f[3], 1, 12)
    dows = parse_cron_field(f[4], 0, 6)
    if dt.minute not in mins or dt.hour not in hours or dt.month not in mons:
        return False
    dom_ok = dt.day in doms
    dow_ok = ((dt.weekday() + 1) % 7) in dows or 7 in dows
    if f[2] == "*" and f[4] == "*":
        return True
    if f[2] == "*":
        return dow_ok
    if f[4] == "*":
        return dom_ok
    return dom_ok or dow_ok


def cron_period_minutes(cron, horizon_days=400):
    """相邻两次触发的间隔（分钟）。年为周期也能算（horizon 400 天）。"""
    if cron in _PERIOD_CACHE:
        return _PERIOD_CACHE[cron]
    t = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    first, res = None, None
    end = t + timedelta(days=horizon_days)
    while t <= end:
        if cron_matches(cron, t):
            if first is None:
                first = t
            else:
                res = int((t - first).total_seconds() // 60)
                break
        t += timedelta(minutes=1)
    _PERIOD_CACHE[cron] = res
    return res
# ───────────────────────── 上游内核结束 ─────────────────────────


def api(url, token, retries=2):
    for i in range(retries):
        gap = time.time() - _LAST_CALL[0]
        if gap < THROTTLE_S:
            time.sleep(THROTTLE_S - gap)
        _LAST_CALL[0] = time.time()
        req = urllib.request.Request(url, headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "User-Agent": UA,
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8")), dict(r.headers)
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
            if e.code in (401, 403):
                _AUTH_ERRORS.append(f"HTTP {e.code} {url.split('?')[0]} {body[:120]}")
            lvl = e.headers.get("X-RateLimit-Remaining")
            if e.code == 429 or (e.code == 403 and lvl == "0"):
                if i < retries - 1:
                    time.sleep(8 * (i + 1))
                    continue
            if e.code in (401, 403, 404):
                return None, {"error": f"HTTP {e.code} {body}"}
            raise
    return None, {}


def raw(url, retries=2):
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", "replace")
        except Exception:
            if i < retries - 1:
                time.sleep(2)
    return None


def self_last_run_at(token):
    """本巡检 workflow 最近一次 run 的 created_at —— 自检对账用。

    state 只有巡检自己写，测试脚本 plant 一个旧时间就能造出「已 N 小时没跑」的假自检。
    GitHub 侧的 run 记录骗不了人：先看它，矛盾时只打印不告警。
    """
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    wf = os.environ.get("FLEET_WF_FILE", "fleet-health.yml")
    if not repo:
        return None
    data, _ = api(f'{API}/repos/{repo}/actions/workflows/{wf}/runs?per_page=1', token)
    runs = (data or {}).get("workflow_runs", [])
    return runs[0]["created_at"] if runs else None


def list_repos(token):
    out, page = [], 1
    while True:
        data, _ = api(f"{API}/user/repos?per_page=100&page={page}"
                      f"&affiliation=owner&sort=updated", token)
        if not data:
            break
        out.extend(data)
        if len(data) < 100:
            break
        page += 1
    return out


def extract_crons(text):
    """只认 on.schedule 段里的 cron，别把注释里的样例算进来。"""
    crons, in_sched = [], False
    for line in text.splitlines():
        if re.match(r"^\s*on\s*:", line):
            in_sched = False
            continue
        if re.match(r"^\s*schedule\s*:", line):
            in_sched = True
            continue
        if in_sched:
            m = re.match(r"^\s*-\s*cron\s*:\s*['\"]?([^'\"#\n]+)", line)
            if m:
                crons.append(m.group(1).strip())
            elif re.match(r"^\s*\w+\s*:", line):
                in_sched = False
    return crons


def newest_schedule_runs(runs, n=20):
    return [r for r in runs if r.get("event") == "schedule"][:n]


def check_workflow(repo, wf, token, now):
    detail = {"repo": repo["full_name"], "workflow": wf["name"], "id": wf["id"],
              "state": wf.get("state"), "crons": [], "period_min": None,
              "effective_period_min": None, "observed_median_min": None,
              "last_run_at": None, "last_conclusion": None, "fail_streak": 0,
              "missed_periods": None, "last_any_at": None, "last_any_event": None,
              "last_any_conclusion": None, "last_any_id": None,
              "last_fail_at": None, "downgraded_2": False, "fact2": None,
              "warn3": False, "severity": None}
    verdicts = []

    if wf.get("state") != "active":
        verdicts.append("1")

    text = raw(f"https://raw.githubusercontent.com/{repo['full_name']}/"
               f"{repo['default_branch']}/{wf['path']}")
    detail["crons"] = extract_crons(text) if text else []
    periods = [p for p in (cron_period_minutes(c) for c in detail["crons"]) if p]
    detail["period_min"] = min(periods) if periods else None

    # 判单个 workflow 必须打 /actions/workflows/{id}/runs。
    # 打 /repos/{r}/actions/runs 会把旁边 workflow 的绿勾借给红的。
    # 2026-12-11：原来 per_page=20 混所有 event —— 有外部 dispatch 补触发的 workflow
    # （1cehost 每小时一发）会把 20 条窗口占满，schedule 样本被挤到 <3 个，
    # 自校准中位失效 → 回落到声明周期 → 假警。改成按 event 各自拉。
    sched, _ = api(f"{API}/repos/{repo['full_name']}/actions/workflows/{wf['id']}"
                   f"/runs?event=schedule&per_page=100", token)
    sched = (sched or {}).get("workflow_runs", [])
    anyruns, _ = api(f"{API}/repos/{repo['full_name']}/actions/workflows/{wf['id']}"
                     f"/runs?per_page=1", token)
    anyruns = (anyruns or {}).get("workflow_runs", [])
    detail["last_any_at"] = anyruns[0]["created_at"] if anyruns else None
    detail["last_any_event"] = anyruns[0]["event"] if anyruns else None
    detail["last_any_conclusion"] = anyruns[0].get("conclusion") if anyruns else None
    detail["last_any_id"] = anyruns[0].get("id") if anyruns else None

    streak = 0
    for r in sched:
        if r.get("conclusion") in FAIL_CONCLUSIONS:
            streak += 1
        else:
            break
    detail["fail_streak"] = streak
    if streak >= 2:
        verdicts.append("2")
        last_fail_at = sched[0]["created_at"]
        detail["last_fail_at"] = last_fail_at
        na = anyruns[0] if anyruns else None
        # 2026-12-18 消假红：最后一趟失败 schedule run 之后，只要有任意 event（含
        # workflow_dispatch）的 run 已经 success，说明故障可能已修掉、只是定时还没轮到
        # → 降 🟡「等下一趟定时验证」，不喊人。
        if (na and na.get("conclusion") == "success"
                and parse_iso(na["created_at"]) > parse_iso(last_fail_at)):
            detail["downgraded_2"] = True
            detail["fact2"] = (f'定时连败 {streak} 轮（最后 {last_fail_at}），但之后 '
                               f'{na.get("event")} 已于 {na["created_at"]} 成功'
                               f'（run {na.get("id")}），等下一趟定时验证')

    if sched:
        last = sched[0]
        detail["last_run_at"] = last["created_at"]
        detail["last_conclusion"] = last.get("conclusion")
        last_dt = parse_iso(last["created_at"])
        # GitHub 对 sub-daily cron 是压缩执行的（实测 17 * * * * 约 9–11h 才跑一次）。
        # 宽限不能用声明周期，要用这条 workflow 自己的历史间隔中位数自校准。
        gaps = []
        for i in range(len(sched) - 1):
            a = parse_iso(sched[i]["created_at"])
            b = parse_iso(sched[i + 1]["created_at"])
            gaps.append((a - b).total_seconds() / 60)
        gaps = [g for g in gaps if g > 0][:20]      # 只取最新 20 个间隔，别让半年历史拉偏中位
        detail["observed_median_min"] = int(sorted(gaps)[len(gaps) // 2]) if len(gaps) >= 3 else None
        eff = detail["period_min"]
        if detail["observed_median_min"]:
            eff = max(eff or 0, detail["observed_median_min"])
        elif eff and eff < 1440:
            # 样本不足（<3 个间隔）且是 sub-daily：用 12h 地板，不拿声明周期当宽限。
            # GitHub 对 sub-daily 是压缩执行，声明 60m 实测 10–15h，按 60m 判必假警。
            eff = max(eff, SUBDAILY_FLOOR_MIN)
        detail["effective_period_min"] = eff
        if eff:
            age_min = (now - last_dt).total_seconds() / 60
            ratio = age_min / eff
            detail["missed_periods"] = round(ratio, 2)
            if ratio > 1.5:
                verdicts.append("3")
    else:
        if detail["crons"]:
            verdicts.append("3")
            detail["missed_periods"] = "NEVER_SCHEDULED"

    # ③ 单独命中，但还有别的触发方式在跑 → 降级 WARN 并带上事实（不判生死）
    any_grace = detail["effective_period_min"] or detail["period_min"] or 0
    if verdicts == ["3"] and detail.get("last_any_at") and any_grace:
        la = parse_iso(detail["last_any_at"])
        if (now - la).total_seconds() / 60 <= 1.5 * any_grace:
            detail["warn3"] = True
            detail["fact"] = (f'schedule 触发已停，但 {detail["last_any_event"]} '
                              f'在 {detail["last_any_at"]} 仍在跑')

    # ── 三色分级（2026-12-18 定案）──────────────────────────────────────────
    # 🔴 RED  = 真故障，要人处理：state 非 active / 连败且其后无成功 run / 超周期没跑
    # 🟡 WARN = 要留意但还没坏：连败后已有新成功 run 等定时验证 / schedule 停了但别的触发在跑
    # 🟢 正常不产生告警条目，只在恢复通知和每日全绿摘要里出现
    red = False
    if "1" in verdicts:
        red = True
    if "2" in verdicts and not detail["downgraded_2"]:
        red = True
    if "3" in verdicts and not detail["warn3"]:
        red = True
    if verdicts:
        detail["severity"] = "RED" if red else "WARN"
    return verdicts, detail


def format_alert(d):
    v = d["verdicts"]
    bits = []
    if "1" in v:
        bits.append(f'state={d["state"]}')
    if "2" in v:
        bits.append(d["fact2"] if d.get("downgraded_2") and d.get("fact2")
                    else f'连败{d["fail_streak"]}轮')
    if "3" in v:
        mp = d["missed_periods"]
        if mp == "NEVER_SCHEDULED":
            bits.append("有 cron 但 0 次 schedule run")
        else:
            bits.append(f'超 {mp}× 周期没跑（有效周期 {d["effective_period_min"] or d["period_min"]}m）')
    cron = ",".join(d["crons"]) or "?"
    last = d["last_run_at"] or "从未"
    icon = {"WARN": "🟡", "RED": "🔴"}.get(d.get("severity"), "🔴")
    fact = ("\n   ↳ " + d["fact"]) if d.get("fact") else ""
    return (f'{icon} {d["repo"]} / {d["workflow"]}\n'
            f'   {" · ".join(bits)}\n'
            f'   cron={cron}  最后 schedule run={last} ({d["last_conclusion"]})\n'
            f'   https://github.com/{d["repo"]}/actions/workflows/{d["id"]}{fact}')


def _sig_parts(sig):
    """state 里的签名 → (颜色码, 判据串)。旧 state 无颜色前缀 → 颜色码 None。"""
    if isinstance(sig, str) and ":" in sig:
        c, v = sig.split(":", 1)
        if c in ("R", "W"):
            return c, v
    return None, (sig if isinstance(sig, str) else "")


def sig_of(d):
    return ("W:" if d.get("severity") == "WARN" else "R:") + ",".join(sorted(d["verdicts"]))


def describe_sig(sig):
    _, v = _sig_parts(sig)
    names = {"1": "state 非 active", "2": "定时连败", "3": "超周期没跑"}
    return "、".join(names.get(c, c) for c in v.split(",") if c) or "告警"


def format_recovery(key, prev_sig, d):
    repo = d.get("repo") or key.split("::")[0]
    wf = d.get("workflow") or key.split("::", 1)[-1]
    runs = []
    if d.get("last_run_at"):
        runs.append(f'schedule run {d["last_run_at"]} {d["last_conclusion"]}')
    if d.get("last_any_at") and d.get("last_any_event") != "schedule":
        runs.append(f'{d.get("last_any_event")} run {d["last_any_at"]} '
                    f'{d.get("last_any_conclusion")}（run {d.get("last_any_id")}）')
    if not runs and d.get("last_any_at"):
        runs.append(f'{d.get("last_any_event")} run {d["last_any_at"]} '
                    f'{d.get("last_any_conclusion")}')
    basis = (("；".join(runs) + f' · state={d.get("state")}') if runs
             else f'state={d.get("state")}，本轮无新 run')
    return (f'🟢 已恢复 · {repo} / {wf}\n'
            f'   上一轮告警：{describe_sig(prev_sig)} → 本轮判据全过\n'
            f'   依据：{basis}\n'
            f'   https://github.com/{repo}/actions/workflows/{d.get("id")}')


def format_green_summary(day, started, checked, repos_n):
    return (f'🟢 fleet-health 每日全绿 · {day}（北京时间）\n'
            f'   检查 {checked} 条 workflow / {repos_n} 个仓 · 0 告警 · 0 自检异常\n'
            f'   本轮巡检 {started}')


def build_digest(prev_alerts, prev_meta, alerts, seen, self_alerts, auth_blind,
                 blind, checked, repos_n, started, now):
    """上轮 state + 本轮扫描结果 → 要推什么、要写什么。纯函数，可离线回放测试。"""
    cur_sig = {}
    for d in alerts:
        cur_sig[f'{d["repo"]}::{d["workflow"]}'] = sig_of(d)

    # 上轮告警里本轮没扫到的（盲区/鉴权失败）→ 原样保留，不能当成已恢复
    if auth_blind or blind:
        for key, psig in prev_alerts.items():
            if key not in cur_sig and key not in seen:
                cur_sig[key] = psig

    flipped = []
    for d in alerts:
        key = f'{d["repo"]}::{d["workflow"]}'
        pc, pv = _sig_parts(prev_alerts.get(key))
        cc, cv = _sig_parts(cur_sig[key])
        # 旧 state 没有颜色码：判据没变就不重推；有颜色码后，红↔黄也要推
        if pv != cv or (pc is not None and pc != cc):
            flipped.append(d)

    recoveries = []
    for key, psig in prev_alerts.items():
        if key in cur_sig:
            continue
        d = seen.get(key)
        if not d:
            continue                    # 没扫到 / 已 ignore：不算恢复，不出声
        recoveries.append(format_recovery(key, psig, d))

    day = (now + timedelta(hours=8)).strftime("%Y-%m-%d")
    green_due = (not alerts and not self_alerts and not auth_blind and checked > 0
                 and prev_meta.get("last_green_summary_date") != day)
    green_text = format_green_summary(day, started, checked, repos_n) if green_due else ""
    return {"cur_sig": cur_sig, "flipped": flipped, "recoveries": recoveries,
            "green_due": green_due, "green_text": green_text, "day": day}


def send_telegram_chunks(token, chat_id, text, limit=3900):
    """按段落切块发，躲开 TG 单条 4096 上限。返回 [(ok, message_id)]。"""
    parts, cur = [], ""
    for para in text.split("\n\n"):
        cand = (cur + "\n\n" + para) if cur else para
        if len(cand) > limit and cur:
            parts.append(cur)
            cur = para
        else:
            cur = cand
    if cur:
        parts.append(cur)
    out = []
    for p in parts:
        r = send_telegram(token, chat_id, p)
        out.append((bool(r.get("ok")), (r.get("result") or {}).get("message_id")))
        if not r.get("ok"):
            break
    return out


def send_telegram(token, chat_id, text):
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": chat_id, "text": text, "disable_web_page_preview": "true"
    }).encode()
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def load_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def main():
    dry = "--dry-run" in sys.argv
    started = iso_now()
    print(f"HEARTBEAT:{started}")          # 固定格式，外部反向心跳认这一行
    token = os.environ.get("GH_PAT") or os.environ.get("GITHUB_TOKEN") or ""
    if not token:
        print("FATAL: GH_PAT / GITHUB_TOKEN 未设置", file=sys.stderr)
        return 2

    ws = os.path.dirname(os.path.abspath(__file__))
    cfg_path = os.path.join(ws, "repos.json")
    cfg = {}
    if os.path.exists(cfg_path):
        with open(cfg_path, encoding="utf-8") as f:
            cfg = json.load(f)
    ignore = {x.lower() for x in cfg.get("ignore", [])}
    manual_only = {x.lower() for x in cfg.get("manual_only", [])}
    scope = {x.lower() for x in cfg.get("repos", [])}

    def norm(full, name):
        """忽略表按短仓名比对，避免 full_name 前缀写错就整条 ignore 失效。"""
        return f'{full.split("/")[-1]}::{name}'.lower()

    now = datetime.now(timezone.utc)
    state_path = os.path.join(ws, ".fleet-state.json")
    prev_raw = load_state(state_path)
    prev_meta = prev_raw.get("_meta", {}) if isinstance(prev_raw, dict) else {}
    prev_alerts = (prev_raw.get("alerts", {}) if "_meta" in prev_raw
                   else prev_raw) if isinstance(prev_raw, dict) else {}

    # ③-自检：上一轮到现在超过 24h → 本轮第一条就是「巡检自己没跑」
    # 2026-12-11：只用 state 里的 last_scan_utc 单点判自杀 —— 测试脚本 plant 一个旧时间
    # 就造出「已 31.2 小时没跑」的假自检。改为先与 GitHub 对账：
    #   本 workflow 最近一次 run 也在 24h 内 → state 陈旧，只打印 SELF_CHECK_OK，不告警；
    #   只有 GitHub 侧同样 >24h（或拿不到、无法对账）才真告警。
    self_alerts = []
    gap_h = None
    if prev_meta.get("last_scan_utc"):
        gap_h = round((now - parse_iso(prev_meta["last_scan_utc"])).total_seconds() / 3600, 1)
        if gap_h > 24:
            gh_last = self_last_run_at(token)
            gh_gap_h = (round((now - parse_iso(gh_last)).total_seconds() / 3600, 1)
                        if gh_last else None)
            if gh_gap_h is not None and gh_gap_h <= 24:
                print(f"SELF_CHECK_OK: state 说已 {gap_h}h 没跑，但 GitHub 侧最近一次 run "
                      f"{gh_last}（{gh_gap_h}h 前）→ state 陈旧，不告警")
            else:
                side = (f"GitHub 侧最近一次 run {gh_last}（{gh_gap_h}h 前）" if gh_last
                        else "GitHub 侧拿不到本次 workflow 的 run 记录，无法对账")
                self_alerts.append(f"🔴 巡检自己已 {gap_h} 小时没跑\n"
                                   f"   上轮扫描 {prev_meta['last_scan_utc']}，本轮 {started}\n"
                                   f"   {side}\n"
                                   f"   原因：GitHub schedule 压缩执行，hourly 实测 9–15h 才跑一次")

    repos = list_repos(token)
    print(f"[{started}] 仓 {len(repos)} 个 · dry_run={dry}")

    alerts, checked, skipped, blind, seen = [], 0, [], [], {}
    for repo in repos:
        short = repo["full_name"].split("/")[-1].lower()
        if scope and short not in scope:
            continue
        if repo.get("archived") and f'{repo["full_name"]}/*'.lower() in ignore:
            skipped.append(repo["full_name"] + " (archived, ignored)")
            continue
        try:
            wfs, meta = api(f'{API}/repos/{repo["full_name"]}/actions/workflows?per_page=100', token)
        except Exception as e:
            blind.append(f'{repo["full_name"]}: {type(e).__name__}')
            continue
        if not wfs:
            err = (meta or {}).get("error", "")
            if "40" in err[:6]:
                blind.append(f'{repo["full_name"]}: {err}')
            continue
        for wf in wfs.get("workflows", []):
            key = f'{repo["full_name"]}::{wf["name"]}'
            nkey = norm(repo["full_name"], wf["name"])
            if nkey in ignore:
                continue
            if nkey in manual_only:
                skipped.append(key + " (manual_only)")
                continue
            try:
                if repo.get("archived"):
                    d = {"repo": repo["full_name"], "workflow": wf["name"], "id": wf["id"],
                         "state": wf.get("state"), "crons": [], "period_min": None,
                         "effective_period_min": None, "last_run_at": None,
                         "last_conclusion": None, "fail_streak": 0,
                         "missed_periods": None, "verdicts": ["1"], "severity": "RED"}
                    seen[key] = d
                    alerts.append(d)
                    checked += 1
                    continue
                v, d = check_workflow(repo, wf, token, now)
            except Exception as e:
                blind.append(f'{key}: {type(e).__name__} {e}')
                continue
            checked += 1
            seen[key] = d
            if v:
                d["verdicts"] = v
                alerts.append(d)

    # ① 巡检自瞎：PAT 401/403，本轮必须报警并 fail，不许当无事发生
    auth_blind = bool(_AUTH_ERRORS)
    if auth_blind or (checked == 0 and len(repos) > 0):
        msg = (f"🔴 巡检自瞎\n"
               f"   PAT 鉴权失败 {len(_AUTH_ERRORS)} 次，本轮扫到 0 条线。\n"
               f"   首个错误：{_AUTH_ERRORS[0] if _AUTH_ERRORS else '未知'}")
        self_alerts.insert(0, msg)

    print(f"检查 {checked} 条 workflow · 命中 {len(alerts)} 条 · 看不见 {len(blind)} 条")
    print("=" * 78)
    for s in self_alerts:
        print(s)
        print("-" * 78)
    for d in alerts:
        print(format_alert(d))
        print("-" * 78)

    dig = build_digest(prev_alerts, prev_meta, alerts, seen, self_alerts, auth_blind,
                       blind, checked, len(repos), started, now)
    cur_sig, flipped, recoveries = dig["cur_sig"], dig["flipped"], dig["recoveries"]
    print(f"状态翻转(需推送) {len(flipped)} 条 · 恢复(需推送) {len(recoveries)} 条 · "
          f"自检告警 {len(self_alerts)} 条 · 每日全绿摘要 {'待发' if dig['green_due'] else '不发'}")
    for d in flipped:
        print(f'  ↻ {d.get("severity")} {d["repo"]}::{d["workflow"]}')
    for t in recoveries:
        print(t)
        print("-" * 78)
    if dig["green_due"]:
        print(dig["green_text"])
        print("-" * 78)

    if dry:
        print("[dry-run] 不推送、不写 state")
        return 0

    tg_token = os.environ.get("TG_BOT_TOKEN", "")
    tg_chat = os.environ.get("TG_CHAT_ID", "")
    payload = self_alerts + [format_alert(d) for d in flipped] + recoveries
    if dig["green_due"]:
        payload.append(dig["green_text"])
    tg_result = "no_alerts"
    tg_msg_ids = []
    if payload:
        if not tg_chat:
            print("TG_SKIPPED: no chat_id")     # 跳过发送，本轮照样成功
            tg_result = "skipped_no_chat"
        elif not tg_token:
            print("TG_SKIPPED: no bot_token")
            tg_result = "skipped_no_token"
        else:
            res = send_telegram_chunks(tg_token, tg_chat,
                                       "🩺 fleet-health\n\n" + "\n\n".join(payload))
            tg_msg_ids = [m for ok, m in res if ok]
            all_ok = bool(res) and all(ok for ok, _ in res)
            print("tg:", all_ok, tg_msg_ids)
            tg_result = "sent" if all_ok else "send_failed"
    green_recorded = bool(dig["green_due"] and tg_result == "sent")
    print(f"tg_result={tg_result} flipped={len(flipped)} recoveries={len(recoveries)} "
          f"self_alerts={len(self_alerts)} green_summary={green_recorded}")

    new_state = {
        "_meta": {
            "last_scan_utc": started,
            "last_heartbeat_utc": iso_now(),
            "repos": len(repos),
            "checked": checked,
            "hit": len(alerts),
            "blind": len(blind),
            "auth_errors": len(_AUTH_ERRORS),
            "prev_gap_hours": gap_h,
            "tg_result": tg_result,
            "flipped": len(flipped),
            "recovered": len(recoveries),
            "green_summary": green_recorded,
            "last_green_summary_date": (dig["day"] if green_recorded
                                        else prev_meta.get("last_green_summary_date")),
            "last_green_summary_utc": (started if green_recorded
                                       else prev_meta.get("last_green_summary_utc")),
            "tg_msg_ids": tg_msg_ids,
        },
        "alerts": cur_sig,
    }
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump(new_state, f, ensure_ascii=False, indent=1, sort_keys=True)

    if auth_blind:
        print("FAIL: 巡检自瞎，本轮判失败", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
