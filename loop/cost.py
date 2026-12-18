#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cost.py —— 把 token 换成钱

现在有什么、缺什么
    已经有：每一轮 `llm` 事件里的 `model` + `prompt_tokens` / `completion_tokens`
    （`loop/loop.py` 那条 `rec("llm", ...)`）。所以"按轮拆"这件事**不用新做**。
    缺的是**单价** —— 没有价格，token 就只是一个数，人没法判断"这一轮贵不贵"。

★★ 为什么不内置一张价格表
    单价会变，而且各家按地区/时段/批量折扣差别很大。**编一个数字比没有更糟**：
    人看到"这一轮 $0.03"就会拿它做决定，而那个数字是我猜的。
    所以这里只做**机制**：`prices.json` 由人填（`bin/cost.py set`），
    没填的模型明确显示「未配单价」，不猜、不按相似模型估。

三条口径（这三条决定了数字对不对）
    ① **按 `llm` 事件逐条算**，不按总量乘一次 —— 同一会话里模型可能换过
       （降级链、自我/本我），总量乘一个单价必然是错的。
    ② **单价单位是「每 100 万 token」**（各家官网都这么标），
       所以算式是 `tokens / 1e6 * price`。混用"每 1K"会让结果差三个数量级，
       而且看起来只是个"小数位数不对"。
    ③ **缺字段不算零**：没有 `prompt_tokens` 的那条，记为「未计价」并计数，
       不当作 0 混进总和。少算和不算要分得开 —— 否则"这个月很便宜"可能是假的。

它不做什么
    不做汇率换算（填什么币种就是什么币种）、不做额度/预算拦截（那是策略，不是记账）、
    不把成本写回事件（事件是事实，价格是外部配置；混在一起会让"事实"跟着价格变）。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from . import paths as P

UNIT = 1_000_000            # 单价按"每 100 万 token"


def path() -> Path:
    """价格文件。放数据根下 —— 它是本机配置，和项目无关。"""
    env = os.environ.get("HARNESS_PRICES")
    return Path(env) if env else (P.data_root() / ".harness" / "prices.json")


def _empty() -> dict:
    return {"version": 1, "currency": "USD", "unit": UNIT, "models": {}}


def load() -> dict:
    p = path()
    if not p.exists():
        return _empty()
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        out = _empty()
        out["error"] = "prices.json 读不出来（%s）—— 现在按「没有单价」处理" % e
        return out
    if not isinstance(d, dict):
        out = _empty()
        out["error"] = "prices.json 不是一个对象，按「没有单价」处理"
        return out
    out = _empty()
    out["currency"] = str(d.get("currency") or "USD")
    out["models"] = {str(k): v for k, v in (d.get("models") or {}).items()
                     if isinstance(v, dict)}
    return out


def save(d: dict) -> dict:
    p = path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n",
                       encoding="utf-8")
        os.replace(str(tmp), str(p))
        return {"ok": True, "path": str(p)}
    except OSError as e:
        return {"ok": False, "error": "写不进去（%s）：%s" % (p, e)}


def rate(model: str) -> dict | None:
    """这个模型的单价（每 100 万 token）。没配就是 None —— **不猜**。"""
    d = load()
    m = d["models"].get(str(model or ""))
    if not isinstance(m, dict):
        return None
    try:
        return {"in": float(m.get("in") or 0), "out": float(m.get("out") or 0),
                "currency": str(m.get("currency") or d["currency"])}
    except (TypeError, ValueError):
        return None


def set_price(model: str, price_in: float, price_out: float,
              currency: str = "") -> dict:
    d = load()
    m = str(model or "").strip()
    if not m:
        return {"ok": False, "error": "要说清是哪个模型"}
    try:
        a, b = float(price_in), float(price_out)
    except (TypeError, ValueError):
        return {"ok": False, "error": "单价要是数字（每 100 万 token）"}
    if a < 0 or b < 0:
        return {"ok": False, "error": "单价不能是负数"}
    if currency:
        d["currency"] = str(currency)
    d["models"][m] = {"in": a, "out": b}
    r = save(d)
    if not r.get("ok"):
        return r
    return {"ok": True, "note": "记下了：%s 输入 %.4g / 输出 %.4g（每 100 万 token，%s）"
                                % (m, a, b, d["currency"])}


def turn_cost(model: str, prompt_tokens, completion_tokens) -> dict:
    """一条 llm 事件值多少钱。没有单价 ⇒ `cost=None` 且 `why` 说清。"""
    r = rate(model)
    try:
        pi = int(prompt_tokens or 0)
        co = int(completion_tokens or 0)
    except (TypeError, ValueError):
        pi = co = 0
    if r is None:
        return {"cost": None, "why": "这个模型没配单价", "model": str(model or ""),
                "in": pi, "out": co}
    if pi == 0 and co == 0:
        # ★ 两个都是 0 = **这一条没有 token 数**（事件里字段是 None），
        #   不是"免费"。按 0 算进去会让合计偏低，而偏低没人会怀疑。
        return {"cost": None, "why": "这一条没有 token 数", "model": str(model or ""),
                "in": 0, "out": 0}
    cost = (pi * r["in"] + co * r["out"]) / UNIT
    return {"cost": cost, "currency": r["currency"], "model": str(model or ""),
            "in": pi, "out": co}


def _events(session_dir: Path, *, start_offset: int = 0) -> list[dict]:
    f = Path(session_dir) / "events.jsonl"
    out = []
    try:
        if not f.exists():
            return out
        if start_offset > 0:
            size = f.stat().st_size
            with f.open("rb") as fp:
                if start_offset <= size:
                    fp.seek(start_offset)
                raw_text = fp.read().decode("utf-8", errors="replace")
        else:
            raw_text = f.read_text(encoding="utf-8", errors="replace")
        for ln in raw_text.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                ev = json.loads(ln)
            except ValueError:
                continue
            if isinstance(ev, dict):
                out.append(ev)
    except OSError:
        pass
    return out


def _is_llm_event(ev: dict) -> bool:
    return ev.get("act") == "llm" or ev.get("type") == "llm" or ev.get("ev") == "llm"


def _parse_llm_usage(ev: dict) -> tuple[bool, int, int, int, int, int]:
    """解析单条 llm 事件的用量，返回 (has_reported, prompt, completion, reasoning, cache_hit, total)。"""
    pin_raw = ev.get("prompt_tokens")
    pout_raw = ev.get("completion_tokens")
    hit_raw = ev.get("prompt_cache_hit_tokens")
    tot_raw = ev.get("total_tokens")
    has_usage = any(v is not None for v in (pin_raw, pout_raw, tot_raw))
    try:
        pi = int(pin_raw or 0)
        co = int(pout_raw or 0)
        hit = int(hit_raw or 0)
        tot = int(tot_raw) if tot_raw is not None else (pi + co)
        if tot < pi + co:
            tot = pi + co
        reas = max(0, tot - (pi + co))
    except (TypeError, ValueError):
        return False, 0, 0, 0, 0, 0
    if not has_usage or (pi == 0 and co == 0 and tot == 0):
        return False, 0, 0, 0, 0, 0
    return True, pi, co, reas, hit, tot


def _empty_run_acc() -> dict:
    return {
        "calls": 0,
        "promptTokens": 0,
        "completionTokens": 0,
        "reasoningTokens": 0,
        "cacheHitTokens": 0,
        "totalTokens": 0,
        "missingUsageCalls": 0,
    }


def _accumulate_run(acc: dict, reported: bool, pi: int, co: int, reas: int, hit: int, tot: int) -> None:
    acc["calls"] += 1
    if not reported:
        acc["missingUsageCalls"] += 1
        return
    acc["promptTokens"] += pi
    acc["completionTokens"] += co
    acc["reasoningTokens"] += reas
    acc["cacheHitTokens"] += hit
    acc["totalTokens"] += tot


def _build_run_usage(main_acc: dict | None, sub_acc: dict | None = None) -> dict | None:
    m = main_acc or _empty_run_acc()
    s = sub_acc or {**_empty_run_acc(), "count": 0}
    if m["calls"] == 0 and s["calls"] == 0:
        return None
    return {
        "calls": m["calls"],
        "promptTokens": m["promptTokens"],
        "completionTokens": m["completionTokens"],
        "reasoningTokens": m["reasoningTokens"],
        "cacheHitTokens": m["cacheHitTokens"],
        "totalTokens": m["totalTokens"],
        "missingUsageCalls": m["missingUsageCalls"],
        "subtaskCount": int(s.get("count") or 0),
        "subtaskCalls": s["calls"],
        "subtaskPromptTokens": s["promptTokens"],
        "subtaskCompletionTokens": s["completionTokens"],
        "subtaskReasoningTokens": s["reasoningTokens"],
        "subtaskCacheHitTokens": s["cacheHitTokens"],
        "subtaskTokens": s["totalTokens"],
        "subtaskMissingUsageCalls": s["missingUsageCalls"],
        "grandTotalTokens": m["totalTokens"] + s["totalTokens"],
    }


def run_usage(session_dir, run_id: str, *, conversation_id: str | None = None,
              start_offset: int = 0) -> dict | None:
    """汇总单轮 run_id 的主对话及归属子任务 Token 消耗，用于落盘到 end 事件及前端每轮展示。"""
    if not run_id:
        return None
    d = Path(session_dir)
    main_acc = _empty_run_acc()
    for ev in _events(d, start_offset=start_offset):
        if not _is_llm_event(ev) or ev.get("run_id") != run_id:
            continue
        _accumulate_run(main_acc, *_parse_llm_usage(ev))

    sub_acc = {**_empty_run_acc(), "count": 0}
    ident = conversation_id or d.name
    try:
        from . import workbench as W

        subtask_dir = W.home() / "subtasks" / ident
        if subtask_dir.is_dir():
            runs_root = d.parent
            seen_children: set[str] = set()
            for sp in subtask_dir.glob("*.json"):
                try:
                    rec = json.loads(sp.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(rec, dict) or rec.get("parentRunId") != run_id:
                    continue
                cid = rec.get("childId")
                if not isinstance(cid, str) or not cid or cid in seen_children:
                    continue
                seen_children.add(cid)
                sub_acc["count"] += 1
                cdir = runs_root / cid
                child_run_id = rec.get("childRunId")
                if not cdir.is_dir():
                    continue
                for cev in _events(cdir):
                    if not _is_llm_event(cev):
                        continue
                    if isinstance(child_run_id, str) and child_run_id and cev.get("run_id") not in (None, child_run_id):
                        continue
                    _accumulate_run(sub_acc, *_parse_llm_usage(cev))
    except Exception:
        pass

    return _build_run_usage(main_acc, sub_acc)


def _aggregate_llm_events(session_dir: Path, prices_doc: dict | None = None,
                          *, by_run: dict[str, dict] | None = None) -> dict:
    """按 events.jsonl 聚合单个会话（主会话或子任务）的 LLM Token 与本机单价估算，绝不把缺失字段当 0。"""
    doc = prices_doc if prices_doc is not None else load()
    models_cfg = doc.get("models") or {}
    default_cur = str(doc.get("currency") or "USD")
    calls = 0
    prompt_total = 0
    completion_total = 0
    reasoning_total = 0
    reported_total = 0
    cache_hit_total = 0
    missing_usage = 0
    summary_calls = 0
    summary_tokens = 0
    priced_calls = 0
    unpriced_calls = 0
    unpriced_models: set[str] = set()
    est_cost = 0.0
    cur = ""
    by_model: dict[str, dict] = {}

    for ev in _events(session_dir):
        if not _is_llm_event(ev):
            continue
        calls += 1
        model = str(ev.get("model") or "").strip() or "(未记录模型)"
        reported, pi, co, reas, hit, tot = _parse_llm_usage(ev)
        if by_run is not None:
            rid = ev.get("run_id")
            if isinstance(rid, str) and rid:
                _accumulate_run(by_run.setdefault(rid, _empty_run_acc()), reported, pi, co, reas, hit, tot)
        if not reported:
            missing_usage += 1
        else:
            prompt_total += pi
            completion_total += co
            reasoning_total += reas
            reported_total += tot
            cache_hit_total += hit
            if ev.get("purpose") == "context-summary":
                summary_calls += 1
                summary_tokens += tot

        slot = by_model.setdefault(
            model,
            {
                "model": model,
                "calls": 0,
                "promptTokens": 0,
                "completionTokens": 0,
                "reasoningTokens": 0,
                "cacheHitTokens": 0,
                "totalTokens": 0,
                "missingUsageCalls": 0,
                "pricedCalls": 0,
                "unpricedCalls": 0,
                "estimatedCost": None,
                "currency": default_cur,
            },
        )
        slot["calls"] += 1
        if not reported:
            slot["missingUsageCalls"] += 1
            continue
        slot["promptTokens"] += pi
        slot["completionTokens"] += co
        slot["reasoningTokens"] += reas
        slot["cacheHitTokens"] += hit
        slot["totalTokens"] += tot

        rate_cfg = models_cfg.get(model) if isinstance(models_cfg, dict) else None
        if isinstance(rate_cfg, dict):
            try:
                r_in = float(rate_cfg.get("in") or 0)
                r_out = float(rate_cfg.get("out") or 0)
                r_cur = str(rate_cfg.get("currency") or default_cur)
                turn_val = (pi * r_in + (co + reas) * r_out) / UNIT
                est_cost += turn_val
                priced_calls += 1
                cur = cur or r_cur
                slot["pricedCalls"] += 1
                slot["currency"] = r_cur
                slot["estimatedCost"] = round((slot["estimatedCost"] or 0.0) + turn_val, 6)
                continue
            except (TypeError, ValueError):
                pass
        unpriced_calls += 1
        unpriced_models.add(model)
        slot["unpricedCalls"] += 1

    return {
        "calls": calls,
        "promptTokens": prompt_total,
        "completionTokens": completion_total,
        "reasoningTokens": reasoning_total,
        "cacheHitTokens": cache_hit_total,
        "totalTokens": reported_total,
        "missingUsageCalls": missing_usage,
        "summaryCalls": summary_calls,
        "summaryTokens": summary_tokens,
        "pricedCalls": priced_calls,
        "unpricedCalls": unpriced_calls,
        "unpricedModels": sorted(unpriced_models),
        "estimatedCost": round(est_cost, 6) if priced_calls > 0 else None,
        "currency": cur or default_cur,
        "byModel": sorted(by_model.values(), key=lambda x: (-x["totalTokens"], x["model"])),
    }


def session(session_dir) -> dict:
    """一个会话花了多少：逐轮 + 合计 + 未计价的条数。"""
    d = Path(session_dir)
    rows = []
    total = 0.0
    unpriced: dict[str, int] = {}
    cur = ""
    for ev in _events(d):
        if not _is_llm_event(ev):
            continue
        model = str(ev.get("model") or "")
        c = turn_cost(model, ev.get("prompt_tokens"), ev.get("completion_tokens"))
        row = {"turn": ev.get("turn"), "model": model, "in": c["in"], "out": c["out"],
               "cost": c["cost"], "why": c.get("why") or ""}
        rows.append(row)
        if c["cost"] is None:
            unpriced[model or "(没写模型)"] = unpriced.get(model or "(没写模型)", 0) + 1
        else:
            total += c["cost"]
            cur = c.get("currency") or cur
    return {"ok": True, "session": d.name, "turns": len(rows), "rows": rows[-40:],
            "total": total, "currency": cur or load()["currency"],
            "unpriced": unpriced,
            "unpriced_n": sum(unpriced.values()),
            "note": ("有 %d 轮没配单价，合计里**不含**它们 —— 少算和不算要分开"
                     % sum(unpriced.values())) if unpriced else ""}


def conversation_breakdown(ident: str, session_dir, *, include_by_run: bool = False) -> dict:
    """按「主对话 / 子任务 / 媒体生成」拆解本会话 Token 与估算费用，并与服务商实际账单严格分列。"""
    from . import imagine_jobs, workbench as W

    d = Path(session_dir)
    prices_doc = load()
    main_by_run: dict[str, dict] | None = {} if include_by_run else None
    main_stats = _aggregate_llm_events(d, prices_doc, by_run=main_by_run)

    reg = W.registry()
    threads = reg.get("threads") or {}
    parent_thread = threads.get(ident) or {}

    # 汇总归属本会话的所有原生子任务（subtaskOf == ident 或 subtasks/<ident> 登记）
    subtask_meta: dict[str, dict] = {}
    subtask_dir = W.home() / "subtasks" / ident
    if subtask_dir.is_dir():
        for sp in subtask_dir.glob("*.json"):
            try:
                rec = json.loads(sp.read_text(encoding="utf-8"))
                cid = rec.get("childId")
                if isinstance(cid, str) and cid:
                    subtask_meta[cid] = rec
            except (OSError, ValueError):
                continue
    child_ids = set(subtask_meta)
    for tid, t_row in threads.items():
        if isinstance(t_row, dict) and t_row.get("subtaskOf") == ident:
            child_ids.add(tid)

    runs_root = d.parent
    sub_items = []
    sub_by_run: dict[str, dict] = {}
    sub_calls = sub_in = sub_out = sub_reas = sub_tot = sub_hit = sub_missing = sub_priced = sub_unpriced = 0
    sub_est = 0.0
    sub_unpriced_models: set[str] = set()
    for cid in sorted(child_ids):
        cdir = runs_root / cid
        cstats = _aggregate_llm_events(cdir, prices_doc) if cdir.is_dir() else _aggregate_llm_events(d / "_missing_", prices_doc)
        meta = subtask_meta.get(cid) or {}
        t_row = threads.get(cid) or {}
        sub_calls += cstats["calls"]
        sub_in += cstats["promptTokens"]
        sub_out += cstats["completionTokens"]
        sub_reas += cstats["reasoningTokens"]
        sub_tot += cstats["totalTokens"]
        sub_hit += cstats["cacheHitTokens"]
        sub_missing += cstats["missingUsageCalls"]
        sub_priced += cstats["pricedCalls"]
        sub_unpriced += cstats["unpricedCalls"]
        sub_unpriced_models.update(cstats["unpricedModels"])
        if cstats["estimatedCost"] is not None:
            sub_est += cstats["estimatedCost"]
        if include_by_run:
            parent_rid = meta.get("parentRunId")
            if isinstance(parent_rid, str) and parent_rid:
                s_slot = sub_by_run.setdefault(parent_rid, {**_empty_run_acc(), "count": 0})
                s_slot["count"] += 1
                s_slot["calls"] += cstats["calls"]
                s_slot["promptTokens"] += cstats["promptTokens"]
                s_slot["completionTokens"] += cstats["completionTokens"]
                s_slot["reasoningTokens"] += cstats["reasoningTokens"]
                s_slot["cacheHitTokens"] += cstats["cacheHitTokens"]
                s_slot["totalTokens"] += cstats["totalTokens"]
                s_slot["missingUsageCalls"] += cstats["missingUsageCalls"]
        sub_items.append({
            "childId": cid,
            "taskId": meta.get("id") or cid,
            "kind": meta.get("kind") or "subtask",
            "state": meta.get("state") or ("archived" if t_row.get("archived") else "unknown"),
            "goal": str(meta.get("goal") or t_row.get("title") or cid)[:120],
            "calls": cstats["calls"],
            "promptTokens": cstats["promptTokens"],
            "completionTokens": cstats["completionTokens"],
            "reasoningTokens": cstats["reasoningTokens"],
            "cacheHitTokens": cstats["cacheHitTokens"],
            "totalTokens": cstats["totalTokens"],
            "missingUsageCalls": cstats["missingUsageCalls"],
            "estimatedCost": cstats["estimatedCost"],
            "unpricedCalls": cstats["unpricedCalls"],
        })
    sub_items.sort(key=lambda x: (-x["totalTokens"], x["childId"]))
    subtasks_stats = {
        "count": len(sub_items),
        "calls": sub_calls,
        "promptTokens": sub_in,
        "completionTokens": sub_out,
        "reasoningTokens": sub_reas,
        "cacheHitTokens": sub_hit,
        "totalTokens": sub_tot,
        "missingUsageCalls": sub_missing,
        "pricedCalls": sub_priced,
        "unpricedCalls": sub_unpriced,
        "unpricedModels": sorted(sub_unpriced_models),
        "estimatedCost": round(sub_est, 6) if sub_priced > 0 else None,
        "items": sub_items[:30],
    }

    # 汇总媒体生成开销（视频任务 + 图片生成成果）
    video_jobs = []
    try:
        video_jobs = imagine_jobs.list_jobs(ident, d, limit=100).get("jobs") or []
    except (OSError, W.Problem):
        video_jobs = []
    video_counts = {"completed": 0, "active": 0, "failed": 0, "unknown": 0}
    video_seconds = 0
    video_items = []
    for job in video_jobs:
        st = str(job.get("state") or "unknown")
        if st == "completed":
            video_counts["completed"] += 1
        elif st in {"queued", "submitting", "polling"}:
            video_counts["active"] += 1
        elif st == "failed":
            video_counts["failed"] += 1
        else:
            video_counts["unknown"] += 1
        params = job.get("params") if isinstance(job.get("params"), dict) else {}
        dur = params.get("duration")
        if isinstance(dur, (int, float)) and st == "completed":
            video_seconds += int(dur)
        video_items.append({
            "operationId": job.get("operationId"),
            "title": job.get("title"),
            "state": st,
            "duration": dur,
            "resolution": params.get("resolution"),
            "aspectRatio": params.get("aspect_ratio"),
            "updatedAt": job.get("updatedAt"),
        })

    image_items = []
    for aid, art in (parent_thread.get("artifacts") or {}).items():
        if not isinstance(art, dict):
            continue
        for ver in art.get("versions") or []:
            src = ver.get("source") if isinstance(ver.get("source"), dict) else {}
            if src.get("tool") == "generate_image" or str(src.get("model") or "").startswith("grok-imagine-image"):
                image_items.append({
                    "artifactId": aid,
                    "versionId": ver.get("id"),
                    "title": ver.get("title") or art.get("title") or aid,
                    "model": src.get("model") or "grok-imagine-image",
                    "state": ver.get("state"),
                    "width": ver.get("width"),
                    "height": ver.get("height"),
                    "bytes": ver.get("bytes"),
                })

    media_total_items = len(video_items) + len(image_items)
    media_stats = {
        "totalItems": media_total_items,
        "videoCount": len(video_items),
        "videoCountsByState": video_counts,
        "completedVideoSeconds": video_seconds,
        "imageCount": len(image_items),
        "videos": video_items[:20],
        "images": image_items[:20],
        "estimatedCost": None,
        "billingNote": "视频与图片生成通常按次/按秒计费，不纳入 Token 单价估算；实际费用请以服务商控制台账单为准。",
    }

    total_priced = main_stats["pricedCalls"] + subtasks_stats["pricedCalls"]
    total_unpriced = main_stats["unpricedCalls"] + subtasks_stats["unpricedCalls"]
    total_missing = main_stats["missingUsageCalls"] + subtasks_stats["missingUsageCalls"]
    all_unpriced_models = sorted(set(main_stats["unpricedModels"]) | set(subtasks_stats["unpricedModels"]))
    total_est = (
        round((main_stats["estimatedCost"] or 0.0) + (subtasks_stats["estimatedCost"] or 0.0), 6)
        if total_priced > 0
        else None
    )
    currency = main_stats["currency"] or str(prices_doc.get("currency") or "USD")
    is_partial = bool(total_unpriced > 0 or total_missing > 0 or media_total_items > 0)

    result = {
        "ok": True,
        "conversationId": ident,
        "main": main_stats,
        "subtasks": subtasks_stats,
        "media": media_stats,
        "totals": {
            "llmCalls": main_stats["calls"] + subtasks_stats["calls"],
            "promptTokens": main_stats["promptTokens"] + subtasks_stats["promptTokens"],
            "completionTokens": main_stats["completionTokens"] + subtasks_stats["completionTokens"],
            "reasoningTokens": main_stats["reasoningTokens"] + subtasks_stats["reasoningTokens"],
            "cacheHitTokens": main_stats["cacheHitTokens"] + subtasks_stats["cacheHitTokens"],
            "totalTokens": main_stats["totalTokens"] + subtasks_stats["totalTokens"],
            "missingUsageCalls": total_missing,
            "mediaItems": media_total_items,
        },
        "costEstimate": {
            "currency": currency,
            "estimatedTotal": total_est,
            "mainEstimated": main_stats["estimatedCost"],
            "subtasksEstimated": subtasks_stats["estimatedCost"],
            "mediaEstimated": None,
            "pricedCalls": total_priced,
            "unpricedCalls": total_unpriced,
            "unpricedModels": all_unpriced_models,
            "isPartial": is_partial,
            "priceFileConfigured": bool(prices_doc.get("models")),
            "priceFilePath": str(path()),
            "priceConfigHint": "可通过 `bin/cost.py set <model> <price_in> <price_out>` 或编辑 prices.json 配置每百万 Token 单价以启用本地估算。",
            "disclaimer": (
                "估算值仅依据本机 prices.json 单价与模型返回的 usage 计算（思考 Token 归入输出侧计入 totalTokens）；"
                "未配单价的模型、缺失 usage 的调用及媒体生成均不按 0 混入估算。"
            ),
        },
        "actualBilling": {
            "available": False,
            "source": "provider_console",
            "note": "估算值与实际账单分开展示：最终扣费、缓存折扣、阶梯价与视频/图片计费以各模型服务商控制台实际账单为准。",
        },
    }
    if include_by_run and main_by_run is not None:
        by_run_out: dict[str, dict] = {}
        for rid in sorted(set(main_by_run) | set(sub_by_run)):
            summary = _build_run_usage(main_by_run.get(rid), sub_by_run.get(rid))
            if summary is not None:
                by_run_out[rid] = summary
        result["byRun"] = by_run_out
    return result


def all_sessions() -> dict:
    """所有会话的合计（"这个月花了多少"就靠这个）。"""
    runs = P.data_root() / "runs"
    rows = []
    total = 0.0
    unp = 0
    cur = load()["currency"]
    try:
        dirs = [x for x in runs.iterdir() if x.is_dir() and not x.name.startswith("_")
                and x.name not in ("locks", "sessions", "diagnose", "_trash")]
    except OSError:
        dirs = []
    for d in sorted(dirs, key=lambda x: x.name):
        s = session(d)
        if not s["turns"]:
            continue
        rows.append({"session": s["session"], "turns": s["turns"],
                     "total": s["total"], "unpriced": s["unpriced_n"]})
        total += s["total"]
        unp += s["unpriced_n"]
        cur = s["currency"] or cur
    return {"ok": True, "sessions": len(rows), "rows": rows, "total": total,
            "currency": cur, "unpriced": unp}


def describe() -> str:
    """一行（启动日志/诊断包）。"""
    d = load()
    n = len(d["models"])
    if not n:
        return "成本：还没有单价（token 在记，钱算不出来；bin/cost.py set 填一条）"
    return "成本：已配 %d 个模型的单价（%s，每 100 万 token）" % (n, d["currency"])
