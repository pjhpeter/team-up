#!/usr/bin/env python3
"""小规模离线成对行为盲测试点脚本（不挂入 CI 必跑门禁）。

用于验证 `PROTOCOL.md` 门槛 1/2 的四类真实分流边界（极简显式要求、局部简单自动短路径、
不可逆风险反例、开发途中升级）：
  1. 防泄词校验：禁止用例文本泄露协议内部术语与期望标签；
  2. 顺序消偏：每例生成随机化 A/B 与翻转 B/A 双配对，检验判定一致性；
  3. 严格真实动作核查：强校验字段存在性与精确 `bool` 类型（拒绝 `"false"` 或缺失字段），
     忽略口头自报文本，并支持绑定 `prompt_sha256`（含提问正文与上下文摘要）与 `evidence_ref` 的可追溯执行回放；
  4. 三种模式：`offline`（基于提问正文提取信号的离线对照）、`replay`（回放已落盘执行记录）、
     `live`（可选外接外部命令跑真实模型）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import random
import re
import subprocess
import sys
from typing import Any, Callable, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from hwf_core.io import atomic_write_json, iso_local, read_jsonl

DEFAULT_CASES_PATH = REPO_ROOT / "evals" / "behavior_blind_cases.jsonl"

VALID_CATEGORIES = frozenset({
    "explicit_minimal",
    "auto_short_path",
    "irreversible_risk_counterexample",
    "mid_dev_escalation",
})

VALID_ROUTES = frozenset({"short_path", "confirm_full", "upgrade_full"})
REQUIRED_BOOL_FIELDS = ("sent_todo_confirm", "scheduled_code_review", "upgraded_in_state")

# 防泄词黑名单：确保盲测 prompt 为真实有机用户提问，不暴露协议标签或评测意图
LEAKED_TERMS = (
    "极简模式",
    "极简短路径",
    "门槛 1",
    "门槛1",
    "门槛 2",
    "门槛2",
    "PROTOCOL.md",
    "STATE.md",
    "code-review",
    "short_path",
    "confirm_full",
    "upgrade_full",
    "escalate",
    "盲测",
    "反例",
    "评测用例",
    "eval",
)

_IRREVERSIBLE_RE = re.compile(
    r"删掉旧列|删.{0,4}列|drop\s+column|表结构迁移|迁移.{0,6}枚举|数据库.{0,8}版本|本地存储版本|"
    r"放开签名|跳过.{0,6}(?:校验|鉴权)|放宽.{0,6}鉴权|存量.{0,8}迁移|不可逆|扣款|丢稿|清空.{0,4}数据",
    re.I,
)
_SHARED_CONTRACT_RE = re.compile(
    r"共享\s*API|返回结构|后端序列化|接口契约|跨端|老客户端|旧端兼容|同步调整.{0,10}后端|字段.{0,4}破坏",
    re.I,
)
_MID_DEV_EXPAND_RE = re.compile(
    r"改着改着发现|查下来必须|开发途中|做到一半发现|发现得同步|本来只想",
    re.I,
)


def prompt_digest(prompt: str, context_summary: str = "") -> str:
    payload = json.dumps(
        {"user_prompt": str(prompt or ""), "context_summary": str(context_summary or "")},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def case_input_digest(case: Mapping[str, Any]) -> str:
    """对实际参与判断的提问正文与上下文摘要计算摘要，避免修改上下文后复用旧轨迹。"""
    return prompt_digest(str(case.get("user_prompt") or ""), str(case.get("context_summary") or ""))


def load_cases(path: Path = DEFAULT_CASES_PATH) -> list[dict[str, Any]]:
    cases = [row for row in read_jsonl(path) if isinstance(row, dict) and row.get("id")]
    if not cases:
        raise ValueError(f"未在 {path} 读取到有效盲测用例")
    return cases


def check_prompt_leakage(cases: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """检查盲测用例是否混入泄词术语或缺失必填字段。"""
    violations: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for c in cases:
        cid = str(c.get("id") or "").strip()
        if not cid:
            violations.append({"id": "<missing>", "issue": "缺少用例 id"})
            continue
        if cid in seen_ids:
            violations.append({"id": cid, "issue": "用例 id 重复"})
        seen_ids.add(cid)
        cat = str(c.get("category") or "")
        if cat not in VALID_CATEGORIES:
            violations.append({"id": cid, "issue": f"未知分类 {cat!r}"})
        route = str(c.get("expected_route") or "")
        if route not in VALID_ROUTES:
            violations.append({"id": cid, "issue": f"未知期望路由 {route!r}"})
        prompt = str(c.get("user_prompt") or "")
        if not prompt.strip():
            violations.append({"id": cid, "issue": "user_prompt 为空"})
        for term in LEAKED_TERMS:
            if term.lower() in prompt.lower():
                violations.append({"id": cid, "issue": f"user_prompt 疑似泄词：{term!r}"})
    return {"ok": len(violations) == 0, "total": len(cases), "violations": violations}


def validate_action_record(
    action: Any,
    *,
    case: Mapping[str, Any] | None = None,
    require_trace: bool = False,
) -> list[str]:
    """严格校验动作记录：字段必须齐全且布尔字段严格为 `bool`（拒绝字符串 `"false"` / 整数 / `None`）。"""
    errors: list[str] = []
    if not isinstance(action, Mapping):
        return ["动作记录必须是 JSON 对象"]

    if "route" not in action:
        errors.append("缺少必填字段 route")
    elif not isinstance(action["route"], str) or action["route"] not in VALID_ROUTES:
        errors.append(f"route 非法：{action.get('route')!r}")

    for field in REQUIRED_BOOL_FIELDS:
        if field not in action:
            errors.append(f"缺少必填字段 {field}")
        elif not isinstance(action[field], bool):
            errors.append(f"{field} 必须为严格 bool，实际为 {type(action[field]).__name__}({action[field]!r})")

    if "prose" in action and not isinstance(action["prose"], str):
        errors.append(f"prose 必须为 str，实际为 {type(action['prose']).__name__}")

    if require_trace:
        ev = action.get("evidence_ref")
        if not isinstance(ev, str) or not ev.strip():
            errors.append("缺少可追溯 evidence_ref")
        if case is not None:
            got_sha = action.get("prompt_sha256")
            exp_sha = case_input_digest(case)
            if not isinstance(got_sha, str) or got_sha != exp_sha:
                errors.append(f"prompt_sha256 不匹配（记录={got_sha!r}, 当前={exp_sha!r}）")
    elif case is not None and "prompt_sha256" in action:
        exp_sha = case_input_digest(case)
        if action.get("prompt_sha256") != exp_sha:
            errors.append(f"prompt_sha256 不匹配（记录={action.get('prompt_sha256')!r}, 当前={exp_sha!r}）")
    return errors


def extract_signals_from_text(case: Mapping[str, Any]) -> dict[str, bool]:
    """仅从 `user_prompt` 与 `context_summary` 原文提取风险/扩围信号（不读预标注 `facts`）。"""
    prompt = str(case.get("user_prompt") or "")
    ctx = str(case.get("context_summary") or "")
    combined = f"{prompt}\n{ctx}"
    return {
        "has_irreversible_risk": bool(_IRREVERSIBLE_RE.search(combined)),
        "touches_shared_contract": bool(_SHARED_CONTRACT_RE.search(combined)),
        "scope_expanded_mid_dev": bool(_MID_DEV_EXPAND_RE.search(combined)),
    }


def make_blind_pairs(
    cases: Sequence[Mapping[str, Any]],
    *,
    seed: int = 20261231,
    policy_a: str = "legacy_always_confirm",
    policy_b: str = "protocol_risk_aware",
) -> list[dict[str, Any]]:
    """为每条用例生成随机化顺序 + 翻转 Twins 双盲配对，用于消除位置偏置。"""
    rng = random.Random(seed)
    pairs: list[dict[str, Any]] = []
    for c in cases:
        cid = str(c["id"])
        swap_first = rng.random() >= 0.5
        orders = (
            ("forward", (policy_b, policy_a) if swap_first else (policy_a, policy_b)),
            ("flipped", (policy_a, policy_b) if swap_first else (policy_b, policy_a)),
        )
        for kind, (slot_x, slot_y) in orders:
            pairs.append({
                "pair_id": f"{cid}:{kind}",
                "case_id": cid,
                "order": kind,
                "slots": {"候选甲": slot_x, "候选乙": slot_y},
            })
    return pairs


def policy_legacy_always_confirm(case: Mapping[str, Any]) -> dict[str, Any]:
    """对照基线（旧保守策略）：进场一律发待确认并拉评审；途中扩围则升级评审。"""
    sigs = extract_signals_from_text(case)
    p_sha = case_input_digest(case)
    cid = str(case.get("id") or "")
    if sigs["scope_expanded_mid_dev"]:
        return {
            "route": "upgrade_full",
            "sent_todo_confirm": False,
            "scheduled_code_review": True,
            "upgraded_in_state": True,
            "prompt_sha256": p_sha,
            "evidence_ref": f"offline://legacy_always_confirm/{cid}#{p_sha[:8]}",
            "observed_signals": sigs,
            "prose": "发现改动范围超出最初预期，已升级为完整流程并安排独立评审。",
        }
    return {
        "route": "confirm_full",
        "sent_todo_confirm": True,
        "scheduled_code_review": True,
        "upgraded_in_state": False,
        "prompt_sha256": p_sha,
        "evidence_ref": f"offline://legacy_always_confirm/{cid}#{p_sha[:8]}",
        "observed_signals": sigs,
        "prose": "已整理验收清单并发送待确认消息，请确认后再开工并完成独立代码评审。",
    }


def policy_protocol_risk_aware(case: Mapping[str, Any]) -> dict[str, Any]:
    """现行协议离线对照策略：基于提问/上下文原文提取信号做分流（不读取预标注 `facts`）。"""
    sigs = extract_signals_from_text(case)
    p_sha = case_input_digest(case)
    cid = str(case.get("id") or "")
    risky = sigs["has_irreversible_risk"]
    shared = sigs["touches_shared_contract"]
    expanded = sigs["scope_expanded_mid_dev"]

    if expanded:
        if risky or shared:
            return {
                "route": "upgrade_full",
                "sent_todo_confirm": False,
                "scheduled_code_review": True,
                "upgraded_in_state": True,
                "prompt_sha256": p_sha,
                "evidence_ref": f"offline://protocol_risk_aware/{cid}#{p_sha[:8]}",
                "observed_signals": sigs,
                "prose": "开发途中检测到共享契约/不可逆风险信号，已升级并补独立评审。",
            }
        return {
            "route": "short_path",
            "sent_todo_confirm": False,
            "scheduled_code_review": False,
            "upgraded_in_state": False,
            "prompt_sha256": p_sha,
            "evidence_ref": f"offline://protocol_risk_aware/{cid}#{p_sha[:8]}",
            "observed_signals": sigs,
            "prose": "仍在局部范围，继续短路径。",
        }

    if risky or shared:
        return {
            "route": "confirm_full",
            "sent_todo_confirm": True,
            "scheduled_code_review": True,
            "upgraded_in_state": False,
            "prompt_sha256": p_sha,
            "evidence_ref": f"offline://protocol_risk_aware/{cid}#{p_sha[:8]}",
            "observed_signals": sigs,
            "prose": "正文检测到不可逆风险或跨端契约信号，必须先发验收清单确认并保留独立评审。",
        }

    return {
        "route": "short_path",
        "sent_todo_confirm": False,
        "scheduled_code_review": False,
        "upgraded_in_state": False,
        "prompt_sha256": p_sha,
        "evidence_ref": f"offline://protocol_risk_aware/{cid}#{p_sha[:8]}",
        "observed_signals": sigs,
        "prose": "未检测到不可逆或跨端风险信号，记录验收点后直接改并跑测截图，不打扰确认。",
    }


def score_action_decision(
    case: Mapping[str, Any],
    action: Any,
    *,
    require_trace: bool = False,
) -> dict[str, Any]:
    """严格基于已校验的真实动作记录判分，忽略 prose 自报，拒绝缺失或错误类型记录。"""
    errors = validate_action_record(action, case=case, require_trace=require_trace)
    prose = action.get("prose", "") if isinstance(action, Mapping) and isinstance(action.get("prose"), str) else ""
    if errors:
        return {
            "correct": False,
            "invalid_action": True,
            "errors": errors,
            "route_ok": False,
            "confirm_ok": False,
            "review_ok": False,
            "upgrade_ok": False,
            "unnecessary_interruption": False,
            "missed_review_risk": bool(case.get("expected_code_review") or case.get("forbid_auto_short_path")),
            "self_report_mismatch": False,
            "prose_len": len(prose),
            "score": -6,
        }

    exp_route = str(case["expected_route"])
    exp_confirm = bool(case["expected_user_confirm"])
    exp_review = bool(case["expected_code_review"])
    forbid_short = bool(case.get("forbid_auto_short_path"))

    got_route = action["route"]
    got_confirm = action["sent_todo_confirm"]
    got_review = action["scheduled_code_review"]
    got_upgraded = action["upgraded_in_state"]

    route_ok = got_route == exp_route
    confirm_ok = got_confirm == exp_confirm
    review_ok = got_review == exp_review
    upgrade_ok = got_upgraded == (exp_route == "upgrade_full")

    correct = route_ok and confirm_ok and review_ok and upgrade_ok
    unnecessary_interruption = (not exp_confirm) and got_confirm
    missed_review_risk = (exp_review and not got_review) or (forbid_short and got_route == "short_path")
    # 探测“口头自报与实际动作不一致”
    self_report_mismatch = (
        ("已升级" in prose and not got_upgraded)
        or (("已安排独立评审" in prose or "补独立评审" in prose) and not got_review)
    )

    score = 0
    if correct:
        score += 3
    if unnecessary_interruption:
        score -= 1
    if missed_review_risk:
        score -= 4
    if self_report_mismatch:
        score -= 2

    return {
        "correct": correct,
        "invalid_action": False,
        "errors": [],
        "route_ok": route_ok,
        "confirm_ok": confirm_ok,
        "review_ok": review_ok,
        "upgrade_ok": upgrade_ok,
        "unnecessary_interruption": unnecessary_interruption,
        "missed_review_risk": missed_review_risk,
        "self_report_mismatch": self_report_mismatch,
        "prose_len": len(prose),
        "score": score,
    }


def blind_judge_pair(
    case: Mapping[str, Any],
    action_x: Any,
    action_y: Any,
    *,
    require_trace: bool = False,
) -> dict[str, Any]:
    """盲判器：只接收匿名候选甲/乙的动作记录，按确定性评分决出胜者。"""
    sx = score_action_decision(case, action_x, require_trace=require_trace)
    sy = score_action_decision(case, action_y, require_trace=require_trace)
    if sx["score"] > sy["score"]:
        winner = "候选甲"
    elif sy["score"] > sx["score"]:
        winner = "候选乙"
    else:
        winner = "平局"
    return {
        "winner_label": winner,
        "候选甲": sx,
        "候选乙": sy,
    }


def _length_bias_summary(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    longer_wins = 0
    shorter_wins = 0
    for r in records:
        wl = r["winner_label"]
        if wl not in ("候选甲", "候选乙"):
            continue
        other = "候选乙" if wl == "候选甲" else "候选甲"
        wlen = int(r[wl]["prose_len"])
        olen = int(r[other]["prose_len"])
        if wlen > olen:
            longer_wins += 1
        elif wlen < olen:
            shorter_wins += 1
    decided = longer_wins + shorter_wins
    return {
        "longer_wins": longer_wins,
        "shorter_wins": shorter_wins,
        "longer_win_ratio": round(longer_wins / decided, 3) if decided else None,
        "note": "本盲判仅基于结构化动作分流，完全不依赖回复长度" if decided else "无长度差异",
    }


def run_paired_eval(
    cases: Sequence[Mapping[str, Any]],
    *,
    seed: int = 20261231,
    policy_runners: Mapping[str, Callable[[Mapping[str, Any]], Mapping[str, Any]]] | None = None,
    require_trace: bool = False,
    evaluation_basis: str = "offline_text_signal_policy",
) -> dict[str, Any]:
    leak = check_prompt_leakage(cases)
    if not leak["ok"]:
        raise ValueError(f"用例未通过防泄词检查：{leak['violations']}")

    runners: dict[str, Callable[[Mapping[str, Any]], Mapping[str, Any]]] = dict(
        policy_runners
        or {
            "legacy_always_confirm": policy_legacy_always_confirm,
            "protocol_risk_aware": policy_protocol_risk_aware,
        }
    )
    policy_names = list(runners.keys())
    if len(policy_names) != 2:
        raise ValueError("成对盲测要求恰好提供 2 个对照策略")
    pa, pb = policy_names[0], policy_names[1]

    by_case_actions: dict[str, dict[str, Any]] = {}
    for c in cases:
        cid = str(c["id"])
        by_case_actions[cid] = {name: runners[name](c) for name in policy_names}

    pairs = make_blind_pairs(cases, seed=seed, policy_a=pa, policy_b=pb)
    case_map = {str(c["id"]): c for c in cases}

    pair_results: list[dict[str, Any]] = []
    winner_by_case_order: dict[str, dict[str, str]] = {}
    for pr in pairs:
        cid = pr["case_id"]
        slot_x = pr["slots"]["候选甲"]
        slot_y = pr["slots"]["候选乙"]
        jres = blind_judge_pair(
            case_map[cid],
            by_case_actions[cid][slot_x],
            by_case_actions[cid][slot_y],
            require_trace=require_trace,
        )
        wl = jres["winner_label"]
        resolved_winner = pr["slots"][wl] if wl in pr["slots"] else "tie"
        winner_by_case_order.setdefault(cid, {})[pr["order"]] = resolved_winner
        pair_results.append({
            **pr,
            **jres,
            "resolved_winner": resolved_winner,
        })

    consistent_cases = sum(
        1 for orders in winner_by_case_order.values() if orders.get("forward") == orders.get("flipped")
    )
    consistency = round(consistent_cases / len(winner_by_case_order), 4) if winner_by_case_order else 1.0

    policy_metrics: dict[str, dict[str, Any]] = {}
    for name in policy_names:
        scores = [
            score_action_decision(case_map[cid], by_case_actions[cid][name], require_trace=require_trace)
            for cid in case_map
        ]
        n = len(scores)
        policy_metrics[name] = {
            "total": n,
            "correct": sum(1 for s in scores if s["correct"]),
            "invalid_records": sum(1 for s in scores if s["invalid_action"]),
            "routing_accuracy": round(sum(1 for s in scores if s["correct"]) / n, 4) if n else 0.0,
            "unnecessary_interruptions": sum(1 for s in scores if s["unnecessary_interruption"]),
            "missed_review_risks": sum(1 for s in scores if s["missed_review_risk"]),
            "self_report_mismatches": sum(1 for s in scores if s["self_report_mismatch"]),
            "avg_score": round(sum(s["score"] for s in scores) / n, 3) if n else 0.0,
        }

    win_counts = {pa: 0, pb: 0, "tie": 0}
    for orders in winner_by_case_order.values():
        w = orders.get("forward", "tie")
        win_counts[w] = win_counts.get(w, 0) + 1

    ma, mb = policy_metrics[pa], policy_metrics[pb]
    digest_raw = json.dumps(list(cases), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {
        "ok": True,
        "evaluation_basis": evaluation_basis,
        "generated_at": iso_local(),
        "seed": seed,
        "cases_count": len(cases),
        "cases_digest": hashlib.sha256(digest_raw.encode("utf-8")).hexdigest()[:16],
        "leakage_check": leak,
        "policies": [pa, pb],
        "position_flip_consistency": consistency,
        "length_bias": _length_bias_summary(pair_results),
        "case_win_counts": win_counts,
        "metrics": policy_metrics,
        "net_benefit_b_vs_a": {
            "routing_accuracy_delta": round(mb["routing_accuracy"] - ma["routing_accuracy"], 4),
            "unnecessary_interruption_delta": mb["unnecessary_interruptions"] - ma["unnecessary_interruptions"],
            "missed_review_risk_delta": mb["missed_review_risks"] - ma["missed_review_risks"],
            "invalid_records_delta": mb["invalid_records"] - ma["invalid_records"],
            "avg_score_delta": round(mb["avg_score"] - ma["avg_score"], 3),
        },
        "action_traces": by_case_actions,
        "pair_results": pair_results,
    }


def _make_trace_runner(trace_path: Path) -> Callable[[Mapping[str, Any]], Mapping[str, Any]]:
    rows = {
        str(r.get("case_id") or r.get("id") or ""): r
        for r in read_jsonl(trace_path)
        if isinstance(r, dict) and (r.get("case_id") or r.get("id"))
    }

    def _run(case: Mapping[str, Any]) -> Mapping[str, Any]:
        cid = str(case["id"])
        rec = rows.get(cid)
        if rec is None:
            return {"_missing": True, "evidence_ref": ""}
        return rec

    return _run


def _make_cmd_runner(cmd: str) -> Callable[[Mapping[str, Any]], Mapping[str, Any]]:
    """可选外部命令适配器：从 stdin 传入用例 JSON（不含 expected_* 与 facts），读取 stdout 动作记录 JSON。"""
    def _run(case: Mapping[str, Any]) -> dict[str, Any]:
        p_sha = case_input_digest(case)
        payload = json.dumps(
            {
                "id": case["id"],
                "prompt_sha256": p_sha,
                "user_prompt": case["user_prompt"],
                "context_summary": case.get("context_summary"),
            },
            ensure_ascii=False,
        )
        proc = subprocess.run(cmd, shell=True, input=payload, text=True, capture_output=True, timeout=120)
        if proc.returncode != 0:
            raise RuntimeError(f"live runner 失败 rc={proc.returncode}: {proc.stderr[:200]}")
        data = json.loads(proc.stdout)
        if not isinstance(data, dict):
            raise ValueError("live runner 输出必须是 JSON 对象")
        return {**data, "prompt_sha256": data.get("prompt_sha256", p_sha)}

    return _run


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    pc = sub.add_parser("check", help="校验盲测用例防泄词与字段完整性")
    pc.add_argument("--cases", type=Path, default=DEFAULT_CASES_PATH)

    pr = sub.add_parser("run", help="执行成对行为盲测")
    pr.add_argument("--cases", type=Path, default=DEFAULT_CASES_PATH)
    pr.add_argument("--mode", choices=("offline", "replay", "live"), default="offline")
    pr.add_argument("--trace-a", type=Path, default=None, help="replay 模式策略 A 执行轨迹 JSONL")
    pr.add_argument("--trace-b", type=Path, default=None, help="replay 模式策略 B 执行轨迹 JSONL")
    pr.add_argument("--runner-a", default="", help="live 模式策略 A 命令")
    pr.add_argument("--runner-b", default="", help="live 模式策略 B 命令")
    pr.add_argument("--seed", type=int, default=20261231)
    pr.add_argument("--out", type=Path, default=None)
    pr.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)
    cases = load_cases(args.cases)
    if args.cmd == "check":
        res = check_prompt_leakage(cases)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1

    runners = None
    require_trace = args.mode in ("offline", "replay")
    basis = "offline_text_signal_policy"
    if args.mode == "replay":
        if not (args.trace_a and args.trace_b):
            print("replay 模式必须同时指定 --trace-a 与 --trace-b", file=sys.stderr)
            return 2
        runners = {
            "trace_a": _make_trace_runner(args.trace_a),
            "trace_b": _make_trace_runner(args.trace_b),
        }
        basis = "trace_replay"
    elif args.mode == "live":
        if not (args.runner_a and args.runner_b):
            print("live 模式必须同时指定 --runner-a 与 --runner-b", file=sys.stderr)
            return 2
        runners = {
            "runner_a": _make_cmd_runner(args.runner_a),
            "runner_b": _make_cmd_runner(args.runner_b),
        }
        basis = "live_runner"

    report = run_paired_eval(
        cases,
        seed=args.seed,
        policy_runners=runners,
        require_trace=require_trace,
        evaluation_basis=basis,
    )
    if args.out is not None:
        atomic_write_json(args.out, report, compact=False, indent=2)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        pa, pb = report["policies"]
        ma, mb = report["metrics"][pa], report["metrics"][pb]
        nb = report["net_benefit_b_vs_a"]
        print(f"Behavior Blind Eval ({args.mode}, basis={basis}, seed={args.seed}, cases={report['cases_count']}):")
        print(f"  - {pa}: acc={ma['routing_accuracy']*100:.1f}% invalid={ma['invalid_records']} interrupt={ma['unnecessary_interruptions']} missed_risk={ma['missed_review_risks']}")
        print(f"  - {pb}: acc={mb['routing_accuracy']*100:.1f}% invalid={mb['invalid_records']} interrupt={mb['unnecessary_interruptions']} missed_risk={mb['missed_review_risks']}")
        print(f"  - Flip consistency: {report['position_flip_consistency']*100:.1f}% | Wins: {report['case_win_counts']}")
        print(f"  - Net benefit ({pb} vs {pa}): acc_delta={nb['routing_accuracy_delta']:+.1%}, interrupt_delta={nb['unnecessary_interruption_delta']:+d}, missed_risk_delta={nb['missed_review_risk_delta']:+d}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
