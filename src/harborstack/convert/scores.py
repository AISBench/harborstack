"""判分回填：走 Langfuse Public API，只依赖标准库。

``POST {host}/api/public/scores``，body 见 ``score_items``。
CATEGORICAL 分值（如 phenotype）若未在 UI 预先创建同名 score config，
部分版本会拒绝写入。
"""

from __future__ import annotations

import base64
import hashlib
import json
import urllib.error
import urllib.request
from typing import Any

REWARD_SCORE = "reward"
PHENOTYPE_SCORE = "phenotype"


def score_id(trace_id: str, name: str) -> str:
    """由 trace 与得分名推导稳定 id，使重复导入覆盖而非追加。"""
    return hashlib.sha256(f"{trace_id}:{name}".encode("utf-8")).hexdigest()[:32]


def _segment_comment(
    entry: dict[str, Any],
    total_s: float,
    *,
    note: str = "",
    max_len: int = 480,
) -> str:
    secs = float(entry.get("duration_ms", 0.0)) / 1000.0
    segs = [str(s["range"]) for s in (entry.get("segments") or []) if isinstance(s, dict) and s.get("range")]
    prefix = f"{secs:.2f}s / {total_s:.2f}s ({len(segs)}段)"
    if note:
        prefix = f"{prefix} [{note}]"
    if not segs:
        return prefix
    body = f"{prefix}: "
    kept: list[str] = []
    for idx, seg in enumerate(segs):
        candidate = (", " if kept else "") + seg
        remaining = len(segs) - idx - 1
        suffix = f" ... (+{remaining}段)" if remaining > 0 else ""
        if kept and len(body) + len(candidate) + len(suffix) > max_len:
            kept_remaining = len(segs) - idx
            return body + ", ".join(kept) + f" ... (+{kept_remaining}段)"
        kept.append(seg)
        body_so_far = body + ", ".join(kept)
        if len(body_so_far) > max_len:
            return body_so_far[: max_len - 3] + "..."
    return body + ", ".join(kept)


def score_items(
    trial,
    breakdown: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if trial.reward is not None:
        items.append({"name": REWARD_SCORE, "value": float(trial.reward),
                      "dataType": "NUMERIC"})
    for name, value in (trial.reward_details or {}).items():
        try:
            items.append({"name": f"{REWARD_SCORE}.{name}",
                          "value": float(value), "dataType": "NUMERIC"})
        except (TypeError, ValueError):
            continue
    for tag in trial.phenotypes or []:
        items.append({"name": PHENOTYPE_SCORE, "value": str(tag),
                      "dataType": "CATEGORICAL"})

    if isinstance(breakdown, dict) and float(breakdown.get("total_s") or 0.0) > 0:
        total_s = float(breakdown["total_s"])
        by_role = breakdown.get("by_role") or {}
        for role in ("llm", "tool", "interrupt", "overhead"):
            entry = by_role.get(role)
            if isinstance(entry, dict) and float(entry.get("duration_ms", 0.0)) > 0:
                items.append({
                    "name": f"time_pct.{role}",
                    "value": float(entry["pct"]),
                    "dataType": "NUMERIC",
                    "comment": _segment_comment(entry, total_s),
                })
        categories = breakdown.get("categories") or {}
        for cat_name, entry in categories.items():
            if not (cat_name.startswith("tool.") or cat_name.startswith("interrupt.")):
                continue
            if isinstance(entry, dict) and float(entry.get("duration_ms", 0.0)) > 0:
                items.append({
                    "name": f"time_pct.{cat_name}",
                    "value": float(entry["pct"]),
                    "dataType": "NUMERIC",
                    "comment": _segment_comment(entry, total_s),
                })
        reasoning = (breakdown.get("sub_categories") or {}).get("reasoning")
        if isinstance(reasoning, dict) and float(reasoning.get("duration_ms", 0.0)) > 0:
            pct_llm = reasoning.get("pct_of_llm")
            note = f"llm内部子项, 占llm {pct_llm:.1f}%" if pct_llm is not None else "llm内部子项"
            items.append({
                "name": "time_pct.reasoning",
                "value": float(reasoning["pct_of_total"]),
                "dataType": "NUMERIC",
                "comment": _segment_comment(reasoning, total_s, note=note),
            })
    return items


def _post_score(url: str, auth: str, payload: dict[str, Any],
                timeout: float) -> tuple[int | None, str]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Basic {auth}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.status, "ok" if resp.status < 300 else resp.read()[:160].decode(
                "utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:160].decode("utf-8", "replace")
        return exc.code, detail
    except urllib.error.URLError as exc:
        return None, str(exc.reason)[:160]


def backfill(host: str, public_key: str, secret_key: str,
             ids: dict[str, str], trial, timestamp: str | None = None,
             timeout: float = 15.0,
             breakdown: dict[str, Any] | None = None,
             ) -> list[tuple[str, int | None, str]]:
    """逐条写入判分；返回 [(score 名, HTTP 状态, 详情)]。

    ``timestamp`` 用 trace 的起始时间，保证得分与 trace 落在同一时间窗口；
    缺省时 Langfuse 会记为写入时刻，导致按时间过滤时两者不一致。
    """
    url = host.rstrip("/") + "/api/public/scores"
    auth = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()
    results: list[tuple[str, int | None, str]] = []
    for item in score_items(trial, breakdown=breakdown):
        payload = {"id": score_id(ids["trace_id"], str(item["name"])),
                   "traceId": ids["trace_id"],
                   "observationId": ids["observation_id"], **item}
        if timestamp:
            payload["timestamp"] = timestamp
        status, info = _post_score(url, auth, payload, timeout)
        results.append((str(item["name"]), status, info))
    return results
