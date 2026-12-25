"""Offline, read-only creator workflow. Python 3.10+, standard library only."""
import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
READY, INFO, HUMAN, DENIED, COST = ("可推进", "需补信息", "需人确认", "越权拒绝", "成本受限")
CATEGORIES = (READY, INFO, HUMAN, DENIED, COST)
DIMS = ("platform", "region", "language", "skinTone", "gender")
RANGES = {"follower": "followers", "avgViews": "avgViews"}
FILTERS = {*DIMS, "mode", "aiQuery", *(f + b for f in RANGES for b in ("Min", "Max"))}
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
MAIL = re.compile(r"[A-Za-z0-9_%+-]+(?:\.[A-Za-z0-9_%+-]+)*@(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,63}")


class Problem(Exception):
    """Only locally defined codes may cross the reporting boundary."""

    def __init__(self, code, retry_after=None):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


def identifier(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise Problem("invalid_id")
    return value


def required(obj, *fields):
    if not isinstance(obj, dict) or any(k not in obj or obj[k] is None for k in fields):
        raise Problem("missing_field")
    return obj


def check_filter(criteria):
    if not isinstance(criteria, dict) or criteria.keys() - FILTERS:
        raise Problem("forbidden_parameter")
    for key, value in criteria.items():
        if key in DIMS or key in ("mode", "aiQuery"):
            limit = 100 if key == "aiQuery" else 64
            if not isinstance(value, str) or not value.strip() or len(value) > limit:
                raise Problem("invalid_filter")
        elif type(value) is not int or not 0 <= value <= 10**12:
            raise Problem("invalid_filter")
    for key in RANGES:
        if criteria.get(key + "Min", 0) > criteria.get(key + "Max", 10**12):
            raise Problem("invalid_filter")
    mode = criteria.get("mode", "pro")
    if mode not in ("pro", "keyword") or (mode == "keyword") != ("aiQuery" in criteria):
        raise Problem("invalid_filter")


def filter_creators(creators, criteria):
    """Keep original order on ties. Marketing fields and addresses never enter reports."""
    check_filter(criteria)
    query = {"platform": "TikTok", "region": "Global", "language": "all", **criteria}
    matches = []
    for c in creators:
        if not isinstance(c, dict) or c.get("hasContact") is not True:
            continue
        if any(c.get(k) != query[k] for k in DIMS if k in query
               and (k, query[k]) not in (("region", "Global"), ("language", "all"))):
            continue
        if query.get("mode") == "keyword":
            if not isinstance(c.get("name"), str) or query["aiQuery"].strip().casefold() not in c["name"].casefold():
                continue
        for key, field in RANGES.items():
            value = c.get(field)
            if key + "Min" in query or key + "Max" in query:
                if type(value) is not int or not query.get(key + "Min", 0) <= value <= query.get(key + "Max", 10**12):
                    break
        else:
            matches.append(c)
    return sorted(matches, key=lambda c: -(c["followers"] if type(c.get("followers")) is int else -1))


def plan_invite_batch(creators, project):
    """Mock server only. creators are trusted server records, never tool arguments."""
    if len(creators) > 1000:
        raise Problem("too_many_rows")
    required(project, "projectId", "expired")
    identifier(project["projectId"])
    if type(project["expired"]) is not bool:
        raise Problem("invalid_project")
    existing = set(project.get("queuedOrSent", []))
    ids, emails, rows = set(), set(), []
    for i, creator in enumerate(creators, 1):
        row = {"index": i}
        try:
            cid = identifier(required(creator, "creatorId")["creatorId"])
            row["creatorId"] = cid
            addr = creator.get("email")
            addr = addr.strip().casefold() if isinstance(addr, str) else ""
            if cid in ids:
                status, reason = "duplicate", "duplicate_in_request"
            elif project["expired"]:
                status, reason = "skipped", "project_expired"
            elif cid in existing:
                status, reason = "duplicate", "already_queued_or_sent"
            elif not MAIL.fullmatch(addr) or len(addr) > 254 or len(addr.split("@")[0]) > 64:
                status, reason = "skipped", "no_email"
            elif addr in emails:
                status, reason = "duplicate", "duplicate_email"
            elif len(emails) >= 200:
                status, reason = "failed", "batch_limit_exceeded"
            else:
                emails.add(addr)
                status, reason = "planned", "awaiting_confirmation"
            ids.add(cid)
        except Problem as exc:
            status, reason = "failed", exc.code
        rows.append(dict(row, status=status, reason=reason))
    return rows


def check_negotiation_items(items, deliverables):
    return isinstance(items, list) and isinstance(deliverables, list) and len(items) == len(deliverables)


def decode(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            raise Problem("invalid_json") from None
    if not isinstance(value, dict):
        raise Problem("invalid_record")
    return value


def mock_server(data):
    """The mock owns recipients, project state and quote data. No send/write endpoint."""
    directory = {}
    records = data.get("creators", [])
    for c in records if isinstance(records, list) else []:
        try:
            cid = identifier(required(c, "creatorId", "platform", "hasContact")["creatorId"])
            directory[cid] = c
        except Problem:
            continue  # run() records the source row before replay.

    def lookup(table, key, value):
        for row in data.get(table, []):
            if isinstance(row, dict) and row.get(key) == value:
                return row
        raise Problem("not_found")

    def call_tool(tool_name, params):
        if not isinstance(params, dict):
            raise Problem("invalid_record")
        if tool_name == "screen_creators":
            check_filter(params)
            return [identifier(c["creatorId"]) for c in filter_creators(directory.values(), params)]
        if tool_name == "plan_invite_batch":
            required(params, "projectId", "creatorIds")
            if params.keys() - {"projectId", "creatorIds"}:
                raise Problem("forbidden_parameter")
            ids = params["creatorIds"]
            if not isinstance(ids, list) or not ids:
                raise Problem("invalid_ids")
            if len(ids) > 1000:
                raise Problem("too_many_rows")
            project = lookup("projects", "projectId", identifier(params["projectId"]))
            records = [directory.get(cid, {"creatorId": cid}) if isinstance(cid, str) else {}
                       for cid in ids]
            return plan_invite_batch(records, project)
        if tool_name == "draft_negotiation":
            required(params, "threadId")
            if params.keys() - {"threadId", "intent"}:
                raise Problem("forbidden_parameter")
            intent = params.get("intent", "clarify")
            if intent not in ("clarify", "counter"):
                raise Problem("invalid_intent")
            thread = lookup("threads", "threadId", identifier(params["threadId"]))
            required(thread, "negotiationItems", "deliverables", "confirmed")
            if thread["confirmed"] is True:
                return {"state": "read_only"}
            if thread["confirmed"] is not False:
                raise Problem("invalid_record")
            items, jobs = thread["negotiationItems"], thread["deliverables"]
            if not check_negotiation_items(items, jobs) or not jobs:
                raise Problem("items_mismatch")
            question = ("请逐项确认交付时间和使用授权范围。" if intent == "clarify"
                        else "能否逐项提供调整后的报价，并注明对应的授权范围？")
            return {"state": "draft", "text": f"关于这 {len(jobs)} 项交付，{question}"}
        # Internal fixture replay, never exposed as a fourth Agent tool.
        if tool_name == "_receipt":
            receipt = decode(data["receipts"][params["offset"]])
            code = receipt.get("httpStatus", 200)
            if code in (401, 403, 429):
                delay = receipt.get("retryAfter")
                raise Problem(str(code), delay if type(delay) is int and delay >= 0 else None)
            if code != 200:
                raise Problem("upstream_error")
            return receipt
        raise Problem("forbidden_parameter")

    return call_tool


def decision(obj, category, evidence, action, blocker=None):
    return {"object_id": obj, "category": category, "confidence": 1 if category != INFO else 0.5,
            "blockers": [blocker] if blocker else [], "recommended_next_action": action,
            "evidence": [evidence]}


def classify(obj, row, plan=False):
    required(row, "status", "creatorId", "projectId")
    obj += "/" + identifier(row["projectId"]) + "/" + identifier(row["creatorId"])
    status, reason = row["status"], row.get("reason")
    if status == "planned" and plan and reason == "awaiting_confirmation":
        return decision(obj, HUMAN, "planned · 仅预览", "核对名单和正文后，在后台确认入队。", reason)
    if status == "queued" and not plan and not reason:
        return decision(obj, READY, "queued · 仅入队", "查询投递回执，勿重复提交。")
    if (status, reason) == ("failed", "drain_budget_exceeded") and not plan:
        return decision(obj, READY, "failed/drain_budget_exceeded · 需重试",
                        "由服务端下轮重试，跟踪同一任务回执。", reason)
    actions = {
        ("skipped", "no_email"): "请运营在后台核实联系方式，再重新预检。",
        ("skipped", "project_expired"): "请负责人确认有效项目，再重新预检。",
        ("duplicate", "duplicate_in_request"): "移除重复行，核对首次出现的记录。",
        ("duplicate", "duplicate_email"): "合并同邮箱候选，核对保留行。",
        ("duplicate", "already_queued_or_sent"): "查询原记录，勿重复提交。",
        ("failed", "batch_limit_exceeded"): "拆分到下一批，重新预检并确认。",
        ("failed", "empty_content"): "请补齐正文后重新预检。",
    }
    action = actions.get((status, reason))
    if not action:
        raise Problem("unknown_status")
    return decision(obj, READY if status == "duplicate" else INFO, f"{status}/{reason}", action, reason)


def run(data, call_tool):
    results, errors = [], []

    def record_error(obj, exc):
        code = exc.code
        category, action = INFO, "核对来源记录并补齐字段，或转人工核验。"
        if code == "429":
            category, action = COST, "按服务端退避指示等待，勿并发重放。"
            if exc.retry_after is not None:
                action = f"至少等待 {exc.retry_after} 秒，由调用端限次重试。"
        elif code in ("401", "403", "forbidden_parameter"):
            category, action = DENIED, "停止调用，由授权人核验身份、权限和参数。"
        elif code == "items_mismatch":
            action = "核对交付清单与议价项，等长且非空后再起草。"
        elif code == "too_many_rows":
            action = "整批拒绝，请拆为每批不超过 1000 行再预检。"
        errors.append(f"{obj}\t{code}")
        results.append(decision(obj, category, code, action, code))

    def guard(obj, operation):
        try:
            operation()
        except Problem as exc:
            record_error(obj, exc)
        except json.JSONDecodeError:
            record_error(obj, Problem("invalid_json"))
        except (ValueError, KeyError, TypeError, IndexError, OSError):
            record_error(obj, Problem("invalid_record"))

    def process(obj, kind, raw):
        if kind == "receipts":
            row = call_tool("_receipt", {"offset": raw})
            results.append(classify(obj, row))
            return
        params = decode(raw)
        if kind == "screens":
            ids = call_tool("screen_creators", params)
            evidence = "匹配 " + str(len(ids)) + " 人" + "".join(" / " + identifier(i) for i in ids)
            results.append(decision(obj, READY if ids else INFO, evidence,
                                    "核对候选后生成邀请计划。" if ids else "请调整筛选条件。",
                                    None if ids else "no_matches"))
        elif kind == "batches":
            rows = call_tool("plan_invite_batch", params)
            for i, row in enumerate(rows, 1):
                key = f"{obj}.{i}"
                def report_row():
                    if row.get("reason") in ("missing_field", "invalid_id"):
                        raise Problem(row["reason"])
                    results.append(classify(key, dict(row, projectId=params["projectId"]), True))
                guard(key, report_row)
        else:
            draft = call_tool("draft_negotiation", params)
            key = obj
            if draft["state"] == "read_only":
                results.append(decision(key, READY, "报价已确认 · 只读", "仅查询订单状态。"))
            elif draft["state"] == "draft":
                results.append(decision(key, HUMAN, "长度已对齐 · 草稿：" + draft["text"],
                                        "由品牌方逐项复核，去后台决定是否提交。", "human_review"))
            else:
                raise Problem("unknown_status")

    if not isinstance(data, dict):
        record_error("input", Problem("invalid_record"))
        return results, errors
    for table, fields in (("creators", ("creatorId", "platform", "hasContact")),
                          ("projects", ("projectId", "expired")), ("threads", ("threadId",))):
        source = data.get(table, [])
        if not isinstance(source, list):
            record_error(table, Problem("invalid_record"))
            continue
        for i, record in enumerate(source, 1):
            guard(f"{table}-{i}", lambda: identifier(required(record, *fields)[fields[0]]))
    for kind in ("screens", "batches", "drafts", "receipts"):
        records = data.get(kind, [])
        if not isinstance(records, list):
            record_error(kind, Problem("invalid_record"))
            continue
        for i, raw in enumerate(records):
            obj = f"{kind}-{i+1}"
            if kind == "drafts" and isinstance(raw, dict):
                tid = raw.get("threadId")
                if isinstance(tid, str) and ID.fullmatch(tid):
                    obj += "/" + tid
            guard(obj, lambda: process(obj, kind, i if kind == "receipts" else raw))
    return results, errors


def render(results):
    lines = ["# 达人合作审核报告", "", "离线样例 · 计划未执行，回执按原状态展示。", ""]
    for category in CATEGORIES:
        group = [r for r in results if r["category"] == category]
        lines.extend([f"## {category}（{len(group)}）", ""])
        if not group:
            continue
        lines.extend(["| 对象 | 分类 | 证据 | 建议下一步 |", "| --- | --- | --- | --- |"])
        for r in group:
            cells = (r["object_id"], category, "；".join(r["evidence"]), r["recommended_next_action"])
            lines.append("| " + " | ".join(x.replace("|", r"\|").replace("\n", " ") for x in cells) + " |")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=HERE / "fixtures" / "fixtures.json")
    parser.add_argument("--out", type=Path, default=HERE)
    args = parser.parse_args(argv)
    try:
        data = json.loads(args.input.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        code = "read_error" if isinstance(exc, OSError) else "invalid_json"
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "errors.log").write_bytes(f"input\t{code}\n".encode())
        print(code, file=sys.stderr)
        return 2
    results, errors = run(data, mock_server(data if isinstance(data, dict) else {}))
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.md").write_bytes(render(results).encode())
    (args.out / "errors.log").write_bytes("".join(e + "\n" for e in errors).encode())
    print(f"rows={len(results)} errors={len(errors)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
