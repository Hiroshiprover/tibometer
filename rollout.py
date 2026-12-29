"""Read ordered rollout metadata only. Never serialize a source object to SQLite."""
from datetime import datetime
import json
import re

from store import TOKENS, digest, identity, integer, label, snapshots

# Fast path for Codex's JSONL envelope. Fall back to parsing other key orders.
HEADER = re.compile(rb'^\s*\{\s*(?:"(?:timestamp|ordinal)"\s*:\s*(?:"[^"]*"|\d+|null)\s*,\s*){0,2}"type"\s*:\s*"(\w+)"')
EVENT = re.compile(rb'"payload"\s*:\s*\{\s*"type"\s*:\s*"(\w+)"')
KINDS = {b'session_meta', b'turn_context', b'event_msg', b'token_usage_record', b'compacted'}
EVENTS = {b'task_started', b'turn_started', b'thread_settings_applied', b'token_count',
          b'model_reroute', b'account_rate_limits_updated'}
COMPACTION_ID = re.compile(rb'"compaction_response_id"\s*:\s*"([A-Za-z0-9_-]+)"')


def millis(text):
    stamp = datetime.fromisoformat(text.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        raise ValueError('timestamp lacks zone')
    return round(stamp.timestamp() * 1000)


def tokens(raw):
    return [integer(raw.get(k)) for k in TOKENS]


def agent_type(meta):
    source = meta.get('source')
    child = source.get('subagent') if isinstance(source, dict) else None
    kind = meta.get('thread_source')
    if kind == 'guardian_review' or isinstance(child, dict) and child.get('other') == 'guardian':
        return 'auto_review'
    if kind == 'subagent' or child:
        return 'subagent'
    if kind in ('user', 'chatgpt_handoff') or source in ('cli', 'exec', 'vscode'):
        return 'main'
    return 'unknown'


def begin(meta):
    source = meta.get('source')
    child = source.get('subagent') if isinstance(source, dict) else None
    spawn = child.get('thread_spawn') if isinstance(child, dict) else None
    parent = (meta.get('parent_thread_id') or (spawn or {}).get('parent_thread_id')
              or meta.get('forked_from_id'))
    handoff = meta.get('thread_source') == 'chatgpt_handoff'
    work = handoff or meta.get('originator') == 'codex_work_desktop'
    return dict(sid=digest(meta.get('id') or meta.get('session_id')), parent=digest(parent),
                root=digest(meta.get('session_id')), handoff=int(handoff), agent=agent_type(meta),
                source='work_mode' if work else 'codex_rollout',
                start=integer(meta.get('subagent_history_start_ordinal')) or
                integer(meta.get('forked_from_ordinal_exclusive')) or 0)


def event_key(sid, response):
    return identity('response-v1', sid, digest(response))


def emit(db, device, state, timestamp, usage, record, ordinal, quality):
    total = usage[-1]
    if total == 0 or not any(usage):
        return
    sid = state.get('sid') or digest(record.get('thread_id') or record.get('session_id'))
    turn = digest(record.get('turn_id')) or state.get('turn')
    model = label(record.get('model')) or state.get('model')
    tier = label(record.get('service_tier')) or state.get('tier')
    effort = label(record.get('reasoning_effort')) or state.get('effort')
    agent = 'auto_review' if model == 'codex-auto-review' else state.get('agent', 'unknown')
    if None in (sid, turn, model, tier, effort) or agent == 'unknown' or None in usage:
        quality = 'partial'
    if digest(record.get('response_id')):
        eid = event_key(sid, record['response_id'])
    else:
        eid = identity('usage-v1', sid, turn, timestamp, ordinal, usage)
    db.execute('''INSERT INTO usage_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                  ON CONFLICT(event_id) DO NOTHING''',
               (eid, device, timestamp, sid, state.get('parent'), turn,
                state.get('source', 'codex_rollout'), agent, model, tier, effort, *usage,
                int(agent == 'auto_review'), quality))


def count_event(db, device, state, timestamp, info, ordinal):
    # token_count has its own counter, which often excludes compaction. Its
    # cumulative value cannot be compared to thread_token_usage in the ledger.
    if not info:
        return
    cumulative = tokens(info.get('total_token_usage') or {})
    previous = state.get('counter')
    if cumulative[-1] is not None:
        state['counter'] = cumulative
    if state.pop('pending_record', False):
        return
    last = tokens(info.get('last_token_usage') or {})
    quality = 'exact'
    if cumulative[-1] is not None and previous and cumulative[-1] <= previous[-1]:
        # Zero change is a repeated snapshot. A reset establishes a new baseline.
        return
    if cumulative[-1] == 0:
        return
    if not any(last):
        if not previous or cumulative[-1] is None:
            return
        last = [integer(b - a) if a is not None and b is not None else None
                for a, b in zip(previous, cumulative)]
        quality = 'derived'
    elif cumulative[-1] is None:
        if last == state.get('last_only'):
            return
        state['last_only'] = last
        quality = 'partial'
    if quality != 'derived' and info.get('last_usage_includes_reasoning') is False and last[4]:
        if last[3] is not None:
            last[3] += last[4]
            if last[0] is not None:
                last[5] = last[0] + last[3]
            quality = 'derived'
    emit(db, device, state, timestamp, last, {}, ordinal, quality)


def relevant(line):
    header = HEADER.match(line, 0, 256)
    if header and header[1] not in KINDS:
        return False
    if header and header[1] == b'event_msg':
        event = EVENT.search(line, header.end(), 360)
        if event and event[1] not in EVENTS:
            return False
    return True


def consume(db, device, state, line):
    if not relevant(line):
        return
    # Compacted histories can contain tens of megabytes of embedded media.
    # Only a structural (unescaped) response ID is needed for this reference.
    header = HEADER.match(line, 0, 256)
    if header and header[1] == b'compacted':
        match = COMPACTION_ID.search(line)
        if match and state.get('sid') and not state.get('start'):
            db.execute('INSERT OR IGNORE INTO local_compactions VALUES (?)',
                       (event_key(state['sid'], match[1].decode('ascii')),))
        return
    row = json.loads(line)
    kind, data = row.get('type'), row.get('payload') or {}
    ordinal = integer(row.get('ordinal'))
    if kind == 'session_meta':
        # A fork may contain the original session_meta again in its prefix.
        if not state.get('sid'):
            state.update(begin(data))
            if state['sid']:
                db.execute('INSERT OR IGNORE INTO local_sessions VALUES (?,?,?)',
                           (state['sid'], state['root'], state['handoff']))
        return
    if kind == 'event_msg':
        kind = data.get('type')
    owner = digest(data.get('thread_id'))
    if owner and state.get('sid') and owner != state['sid']:
        return
    if state.get('start'):
        # Some migrated ordinals are stale. An explicit child record or child
        # settings take precedence over that boundary.
        if (ordinal is not None and ordinal >= state['start']) or (
                owner and kind in ('thread_settings_applied', 'token_usage_record')):
            state['start'] = 0
        else:
            return
    if kind in ('task_started', 'turn_started'):
        state['turn'] = digest(data.get('turn_id'))
    elif kind == 'turn_context':
        state.update(turn=digest(data.get('turn_id')) or state.get('turn'),
                     model=label(data.get('model')), effort=label(data.get('effort')))
        if 'service_tier' in data:
            state['tier'] = label(data.get('service_tier'))
    elif kind == 'thread_settings_applied':
        settings = data.get('thread_settings') or {}
        for name, key in (('model', 'model'), ('service_tier', 'tier'), ('reasoning_effort', 'effort')):
            if name in settings:
                state[key] = label(settings[name])
    elif kind == 'model_reroute':
        state['model'] = label(data.get('to_model')) or state.get('model')
    elif kind == 'token_usage_record':
        usage = tokens(data.get('usage') or {})
        emit(db, device, state, millis(row['timestamp']), usage, data, ordinal, 'exact')
        state['pending_record'] = True
    elif kind in ('token_count', 'account_rate_limits_updated'):
        timestamp = millis(row['timestamp'])
        snapshots(db, device, timestamp, state.get('source', 'codex_rollout'), data.get('rate_limits'))
        if kind == 'token_count':
            count_event(db, device, state, timestamp, data.get('info'), ordinal)
