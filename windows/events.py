"""Protocol v1 normalization. State contains digests, safe enums and counters only."""
import hashlib
import json
import math
import re
from datetime import datetime

FIELDS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
          "output_tokens", "reasoning_output_tokens", "total_tokens")


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest() if isinstance(value, str) and value else None


def identity(*parts):
    return digest(json.dumps(parts, ensure_ascii=False, separators=(",", ":"), allow_nan=False))


def label(value):
    if (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", value)
            and not value.startswith(("sk-", "sess-"))):
        return value


def millis(value):
    if isinstance(value, str):
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo:
            return int(dt.timestamp() * 1000)
    raise ValueError("timestamp")


def number(value):
    if type(value) in (int, float, str):
        try:
            n = float(value)
            if math.isfinite(n):
                return n
        except (ValueError, OverflowError):
            pass


def integer(value):
    n = number(value)
    if n is not None and n.is_integer() and 0 <= n < 2**63:
        return int(n)


def snapshots(db, device, ts, source, limits):
    """Normalize the v2 multi-bucket response and legacy rollout snapshots."""
    groups = dict(limits.get("rateLimitsByLimitId") or {})
    single = limits.get("rateLimits") if source == "codex_app_server" else limits
    if single:
        groups.setdefault(single.get("limitId") or single.get("limit_id"), single)
    valid = 0
    for key, bucket in groups.items():
        if not bucket:
            continue
        lid = label(bucket.get("limitId") or bucket.get("limit_id") or key)
        plan = label(bucket.get("planType") or bucket.get("plan_type"))
        balance = number((bucket.get("credits") or {}).get("balance"))
        windows = [bucket.get(k) for k in ("primary", "secondary", "individualLimit", "individual_limit")]
        windows.extend(bucket.get("windows") or [])
        rows = []
        for w in windows:
            if not isinstance(w, dict):
                continue
            minutes = integer(w.get("windowDurationMins", w.get("window_minutes")))
            used = number(w.get("usedPercent", w.get("used_percent")))
            reset = integer(w.get("resetsAt", w.get("resets_at")))
            if reset is not None and reset < 10**11:
                reset *= 1000
            if any(v is not None for v in (minutes, used, reset)):
                rows.append((minutes, used, reset))
        if not rows and balance is not None:
            rows.append((None, None, None))
        for minutes, used, reset in rows:
            values = (ts, source, lid, minutes, used, reset, plan, balance)
            sid = identity("quota-v1", *values)
            quality = "exact" if None not in (lid, minutes, used, reset) else "partial"
            db.execute("INSERT OR IGNORE INTO quota_snapshots VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (sid, device, *values, quality))
            valid += int(used is not None or balance is not None)
    return valid


def normalize(usage, includes=None):
    values = [integer(usage.get(k)) for k in FIELDS]
    i, _, _, o, r, t = values
    if r and o is not None:
        if (i is not None and t == i + o + r) or (includes is False and t is None):
            values[3] += r
    return values


def agent(meta):
    source = meta.get("source")
    sub = source.get("subagent") if isinstance(source, dict) else None
    kind = meta.get("thread_source")
    if kind == "guardian_review" or (isinstance(sub, dict) and sub.get("other") == "guardian"):
        return "auto_review"
    if kind == "subagent" or sub is not None:
        return "subagent"
    if kind in ("user", "chatgpt_handoff") or source in ("cli", "exec", "vscode", "appServer"):
        return "main"
    return "unknown"


def set_meta(s, p):
    if s.get("meta"):  # a fork can contain a complete second (parent) session_meta
        return
    s["meta"] = True
    s["sid"] = digest(p.get("id") or p.get("thread_id") or p.get("session_id")) or s.get("sid")
    src = p.get("source")
    sub = src.get("subagent") if isinstance(src, dict) else None
    spawn = sub.get("thread_spawn") if isinstance(sub, dict) else None
    s["parent"] = digest(p.get("parent_thread_id") or (spawn or {}).get("parent_thread_id")
                         or p.get("forked_from_id"))
    s["agent"] = agent(p)
    work = p.get("originator") == "codex_work_desktop" or p.get("thread_source") == "chatgpt_handoff"
    s["source"] = "work_mode" if work else "codex_rollout"
    s["boundary"] = integer(p.get("subagent_history_start_ordinal"))
    if p.get("forked_from_id") and p.get("timestamp"):
        s["fork_ms"] = millis(p["timestamp"])


def put(db, device, s, ts, p, values, quality, ordinal, *, mirror=False):
    if not any(values):
        return
    guardian = p.get("guardian") or {}
    model = label(guardian.get("model") if mirror else p.get("model"))
    if not model and not mirror:
        model = s.get("context_model") or s.get("model")
    auto = mirror or model == "codex-auto-review" or s.get("agent") == "auto_review"
    kind = "auto_review" if auto else s.get("agent", "unknown")
    sid = None if mirror else digest(p.get("thread_id")) or s.get("sid")
    parent = s.get("sid") if mirror else s.get("parent")
    turn = None if mirror else digest(p.get("turn_id")) or s.get("turn")
    tier = label(p.get("service_tier")) or (None if mirror else s.get("tier"))
    effort = label(p.get("reasoning_effort")) or (None if mirror else s.get("effort"))
    response = digest(p.get("response_id") or p.get("event_id"))
    if response:
        eid = identity("response-v1", sid, response)
        if mirror:
            if db.execute("SELECT 1 FROM review_responses WHERE response_hash=?", (response,)).fetchone():
                return
        elif auto and sid:
            db.execute("INSERT OR IGNORE INTO review_responses VALUES(?)", (response,))
            db.execute("DELETE FROM usage_events WHERE event_id=? AND session_id IS NULL",
                       (identity("response-v1", None, response),))
    else:
        eid = identity("usage-v1", sid, turn, ts, ordinal, values)
        if quality == "exact":
            quality = "derived"
    if (None in (sid, turn, tier, model, values[0], values[1], values[3], values[5])
            or kind == "unknown" or (not p.get("model") and s.get("conflict"))):
        quality = "partial"
    # A parent mirror may arrive first. A real child response has the authoritative
    # timestamp, thread and turn. Never let a later mirror undo that upgrade.
    db.execute("INSERT OR IGNORE INTO usage_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (eid, device, ts, sid, parent, turn, s.get("source", "codex_rollout"), kind,
         model, tier, effort, *values, int(auto), quality))


def legacy(db, device, s, ts, p, ordinal):
    info = p.get("info") or {}
    total = info.get("total_token_usage")
    last = info.get("last_token_usage")
    prev = s.get("total")
    if total:
        current = normalize(total)
        s["total"] = current
        if (prev and (prev == current or
                      (current[5] is not None and prev[5] == current[5]))):
            return
        if not prev and s.get("agent") == "auto_review" and not p.get("rate_limits") and not s.get("turn"):
            return  # inherited opening balance
        if prev:
            if any(a is not None and b is not None and b < a for a, b in zip(prev, current)):
                return  # counter reset, never emit a stale last_token_usage
            delta = [b-a if a is not None and b is not None else None for a, b in zip(prev, current)]
            if any(delta):
                put(db, device, s, ts, p, delta, "derived", ordinal)
            return
    if last:
        values = normalize(last, info.get("last_usage_includes_reasoning"))
        if not total:
            mark = identity(ts, s.get("turn"), values)
            if s.get("last_only") == mark:
                return
            s["last_only"] = mark
        put(db, device, s, ts, p, values, "partial" if not total else "derived", ordinal)


def consume(db, device, s, line):
    # Skip large content-bearing lines without decoding their text.
    head = line[:192]
    if b'"response_item"' in head or b'"item_completed"' in head or b'"world_state"' in head:
        return
    e = json.loads(line)
    p = e.get("payload") or {}
    kind = p.get("type") if e.get("type") == "event_msg" else e.get("type")
    if kind == "session_meta":
        set_meta(s, p)
        return
    if kind not in ("task_started", "turn_started", "turn_context", "thread_settings_applied",
                    "model_reroute", "token_usage_record", "raw_response_completed", "token_count"):
        return
    ts = millis(e["timestamp"])
    seq = integer(e.get("ordinal"))
    if (kind in ("token_usage_record", "thread_settings_applied")
            and p.get("thread_id") and digest(p["thread_id"]) == s.get("sid")):
        s["boundary"] = None
    if ((s.get("boundary") is not None and seq is not None and seq < s["boundary"])
            or ts < s.get("fork_ms", 0)):
        return
    if kind in ("task_started", "turn_started", "turn_context"):
        turn = digest(p.get("turn_id"))
        if turn != s.get("turn") or kind != "turn_context":
            s.update(turn=turn, context_model=None, conflict=False)
        if kind == "turn_context":
            s.update(context_model=label(p.get("model")), effort=label(p.get("effort") or p.get("reasoning_effort")))
            if "service_tier" in p:
                s["tier"] = label(p["service_tier"])
    elif kind == "thread_settings_applied":
        settings = p.get("thread_settings") or {}
        for key, name in (("model", "model"), ("service_tier", "tier"), ("reasoning_effort", "effort")):
            if key in settings:
                s[name] = label(settings[key])
        s["conflict"] = bool(s.get("context_model") and s["context_model"] != s.get("model"))
    elif kind == "model_reroute":
        s["context_model"] = label(p.get("to_model"))
    elif kind == "token_usage_record":
        if p.get("thread_id") and s.get("sid") and digest(p["thread_id"]) != s["sid"]:
            return
        s["records"] = True
        values = normalize(p["usage"])
        quality = "derived" if values[3] != p["usage"].get("output_tokens") else "exact"
        put(db, device, s, ts, p, values, quality, seq)
    elif kind == "raw_response_completed" and p.get("guardian") and p.get("token_usage"):
        if p.get("response_id"):
            put(db, device, s, ts, p, normalize(p["token_usage"]), "partial", seq, mirror=True)
    elif kind == "token_count":
        if p.get("rate_limits"):
            snapshots(db, device, ts, s.get("source", "codex_rollout"), p["rate_limits"])
        if not s.get("records"):
            legacy(db, device, s, ts, p, seq)
