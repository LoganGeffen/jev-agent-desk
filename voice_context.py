"""Read-only local context for the voice connector: full Claude Code and Codex transcripts,
home-directory files and raw monitor source events."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time

HOME = Path('/home/logan')
CLAUDE_ROOT = HOME / '.claude' / 'projects'
CODEX_ROOTS = (HOME / '.codex' / 'sessions', HOME / '.codex' / 'archived_sessions')
CODEX_INDEX = HOME / '.codex' / 'session_index.jsonl'
ID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')

# The connector is reachable from the internet (behind Cloudflare Access), so credential stores stay unreadable.
SECRET_DIRS = {'.ssh', '.aws', '.gnupg', '.kube', '.docker', '.password-store', 'keyrings', '.pki', 'gcloud', 'gh',
               'google-chrome', 'microsoft-edge', 'chromium', '.mozilla', 'mcp-oauth-locks', 'Cookies'}
SECRET_NAME = re.compile(r'(^\.env($|\.)|secret|token|credential|passw|\.pem$|\.key$|\.p12$|\.pfx$|\.kdbx$|^id_(rsa|ed25519|ecdsa)|'
                         r'^auth\.json$|^\.netrc$|^\.pgpass$|cookies|^\.git-credentials$|oauth)', re.I)
TEXT_LIMIT = 40000


def age(seconds):
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f'{seconds}s'
    if seconds < 5400:
        return f'{seconds // 60}m'
    if seconds < 172800:
        return f'{seconds / 3600:.1f}h'
    return f'{seconds / 86400:.1f}d'


def clip(text, limit):
    text = (text or '').strip()
    return text if len(text) <= limit else text[:limit].rstrip() + ' …(shortened)'


def flat(text):
    return ' '.join((text or '').split())


# ---- files -------------------------------------------------------------------
def safe_path(raw):
    path = Path(str(raw or '').strip() or '~').expanduser()
    if not path.is_absolute():
        path = HOME / path
    path = path.resolve()
    if path != HOME and HOME not in path.parents:
        raise ValueError('Only files under /home/logan can be read.')
    for part in path.relative_to(HOME).parts:
        if part in SECRET_DIRS or SECRET_NAME.search(part):
            raise ValueError('That path holds credentials or secrets, so it stays unreadable from voice.')
    return path


def read_file(raw, offset=0, limit=12000):
    path = safe_path(raw)
    if path.is_dir():
        entries = []
        for child in path.iterdir():
            if child.name in SECRET_DIRS or SECRET_NAME.search(child.name):
                continue
            try:
                info = child.stat()
            except OSError:
                continue
            entries.append((info.st_mtime, child.name + ('/' if child.is_dir() else ''), info.st_size))
        entries.sort(reverse=True)
        now = time.time()
        lines = [f'- {name} ({age(now - mtime)} ago{"" if name.endswith("/") else f", {size:,} bytes"})'
                 for mtime, name, size in entries[:80]]
        more = f'\n({len(entries) - 80} more not shown)' if len(entries) > 80 else ''
        return f'{path} (folder, newest first):\n' + ('\n'.join(lines) or '(empty)') + more
    if not path.is_file():
        raise ValueError(f'No file at {path}.')
    size = path.stat().st_size
    with path.open('rb') as stream:
        head = stream.read(4096)
    if b'\0' in head:
        return f'{path} is a binary file ({size:,} bytes); it cannot be read as text.'
    offset, limit = max(int(offset or 0), 0), min(max(int(limit or 12000), 500), TEXT_LIMIT)
    with path.open('r', errors='replace') as stream:
        stream.seek(0)
        text = stream.read(offset + limit + 1)[offset:]
    more = len(text) > limit
    text = text[:limit]
    out = f'{path} ({size:,} bytes, modified {time.strftime("%b %d %H:%M", time.localtime(path.stat().st_mtime))}), ' \
          f'characters {offset}-{offset + len(text)}:\n{text}'
    if more:
        out += f'\n\n(more: call read_file again with offset={offset + len(text)})'
    return out


# ---- transcripts ---------------------------------------------------------------
def message_text(content, kinds):
    if isinstance(content, str):
        return content
    return '\n'.join(c.get('text') or '' for c in content or () if isinstance(c, dict) and c.get('type') in kinds)


NOISE = ('<command-', '<local-command', '<system-reminder>', '<environment_context>', '<user_instructions>', '<permissions',
         '# AGENTS.md instructions', '<turn_aborted>', 'Caveat: The messages below')


def messages(path, provider):
    """Visible user and assistant text, in order. Tool calls and tool output are left out."""
    out = []
    try:
        stream = path.open(errors='replace')
    except OSError:
        return out
    with stream:
        for line in stream:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if provider == 'claude':
                kind = row.get('type')
                if kind not in ('user', 'assistant') or row.get('isMeta') or row.get('isSidechain'):
                    continue
                text = message_text((row.get('message') or {}).get('content'), ('text',))
                role = 'User' if kind == 'user' else 'Claude'
            else:
                payload = row.get('payload') or {}
                if row.get('type') != 'response_item' or payload.get('type') != 'message' or payload.get('role') not in ('user', 'assistant'):
                    continue
                text = message_text(payload.get('content'), ('input_text', 'output_text'))
                role = 'User' if payload['role'] == 'user' else 'Codex'
            text = text.strip()
            if text and not text.startswith(NOISE):
                out.append({'at': row.get('timestamp') or '', 'role': role, 'text': text})
    return out


def transcript_files(days):
    cutoff = time.time() - days * 86400
    found = []
    roots = [('claude', CLAUDE_ROOT)] + [('codex', root) for root in CODEX_ROOTS]
    for provider, root in roots:
        if not root.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            if provider == 'codex' and root.name == 'sessions':
                rel = Path(dirpath).relative_to(root).parts
                if len(rel) >= 3:
                    try:
                        if time.mktime((int(rel[0]), int(rel[1]), int(rel[2]) + 1, 0, 0, 0, 0, 0, -1)) < cutoff:
                            dirnames[:] = []
                            continue
                    except ValueError:
                        pass
            if provider == 'claude' and 'subagents' in dirpath:
                continue
            for name in filenames:
                if name.endswith('.jsonl'):
                    path = Path(dirpath) / name
                    try:
                        mtime = path.stat().st_mtime
                    except OSError:
                        continue
                    if mtime >= cutoff:
                        found.append((mtime, provider, path))
    found.sort(reverse=True)
    return found


def session_id(provider, path):
    if provider == 'claude':
        return path.stem
    match = ID.findall(path.name)
    return match[-1] if match else path.stem


def codex_names():
    names = {}
    try:
        for line in CODEX_INDEX.read_text(errors='replace').splitlines()[-5000:]:
            try:
                row = json.loads(line)
                names[row['id']] = row.get('thread_name') or ''
            except (ValueError, KeyError):
                continue
    except OSError:
        pass
    return names


def project_of(provider, path, rows):
    if provider == 'claude':
        return path.parent.name.replace('-home-logan', '~').replace('-', '/') or '~'
    try:
        with path.open(errors='replace') as stream:
            meta = json.loads(stream.readline()).get('payload') or {}
        return str(meta.get('cwd') or '').replace(str(HOME), '~')
    except (OSError, ValueError):
        return ''


def title_of(provider, sid, rows, names):
    if provider == 'codex' and names.get(sid):
        return names[sid]
    first = next((m['text'] for m in rows if m['role'] == 'User'), '')
    return clip(flat(first), 90)


def search_transcripts(query, days=14, provider=None, limit=8, timeout=50):
    terms = [t for t in re.findall(r'\w[\w.\-]*', query.casefold()) if len(t) > 1]
    if not terms:
        raise ValueError('Give words to search for.')
    files = [f for f in transcript_files(days) if not provider or f[1] == provider]
    if not files:
        return f'No transcripts in the last {days:g} days.'
    anchor = max(terms, key=len)
    hits, deadline, covered = set(), time.time() + timeout, 0
    for start in range(0, len(files), 200):
        if time.time() > deadline:
            break
        batch = [str(f[2]) for f in files[start:start + 200]]
        try:
            done = subprocess.run(['grep', '-liF', '--', anchor, *batch], capture_output=True, text=True,
                                  timeout=max(deadline - time.time(), 1))
        except subprocess.TimeoutExpired:
            break
        hits.update(done.stdout.splitlines())
        covered = start + len(batch)
    partial = '' if covered >= len(files) else (f' Only {covered} of {len(files)} transcripts were searched before the time '
                                                'limit; narrow with days or provider.')
    names, results = codex_names(), []
    phrase = ' '.join(terms)
    for mtime, prov, path in files:
        if str(path) not in hits:
            continue
        rows = messages(path, prov)
        matched = [m for m in rows if all(t in m['text'].casefold() for t in terms)]
        if not matched:
            continue
        sid = session_id(prov, path)
        snippets = []
        for m in matched[-2:]:
            low = m['text'].casefold()
            at = low.find(phrase) if phrase in low else low.find(anchor)
            snippets.append(f"   {m['role']} {m['at'][:16]}: …{flat(m['text'][max(at - 160, 0):at + 260])}…")
        results.append(f"- [{prov} {time.strftime('%b %d %H:%M', time.localtime(mtime))}] {title_of(prov, sid, rows, names)} "
                       f"({project_of(prov, path, rows)}; {len(matched)} matching messages) id={sid}\n" + '\n'.join(snippets))
        if len(results) >= limit:
            break
    if not results:
        return f'No transcript in the last {days:g} days mentions all of: {", ".join(terms)}.' + partial
    return ('Transcripts, newest first (session text, not Logan\'s current words). Read one with read_transcript id=...:\n'
            + '\n'.join(results) + ('\n' + partial.strip() if partial else ''))


def find_transcript(sid, provider=None):
    if provider in (None, 'claude'):
        found = list(CLAUDE_ROOT.glob(f'*/{sid}*.jsonl'))
        if found:
            return 'claude', max(found, key=lambda p: p.stat().st_mtime)
    if provider in (None, 'codex'):
        for root in CODEX_ROOTS:
            if not root.exists():
                continue
            found = list(root.rglob(f'*{sid}*.jsonl'))
            if found:
                return 'codex', max(found, key=lambda p: p.stat().st_mtime)
    raise ValueError(f'No transcript found for {sid}.')


def read_transcript(provider, path, before=None, after=None, chars=12000):
    rows = messages(path, provider)
    total = len(rows)
    chars = min(max(int(chars or 12000), 1000), TEXT_LIMIT)
    if not rows:
        return f'{path.name}: no visible messages yet.'
    if after is not None:
        start = min(max(int(after), 0), total)
        end, used = start, 0
        while end < total and (end == start or used + len(rows[end]['text']) <= chars):
            used += min(len(rows[end]['text']), chars)
            end += 1
    else:
        end = total if before is None else min(max(int(before), 0), total)
        start, used = end, 0
        while start > 0 and (start == end or used + len(rows[start - 1]['text']) <= chars):
            used += min(len(rows[start - 1]['text']), chars)
            start -= 1
    body = '\n\n'.join(f"[{i}] {rows[i]['role']} {rows[i]['at'][:16].replace('T', ' ')}:\n{clip(rows[i]['text'], chars)}"
                       for i in range(start, end))
    nav = []
    if start > 0:
        nav.append(f'older: before={start}')
    if end < total:
        nav.append(f'newer: after={end}')
    head = (f'{provider} transcript {session_id(provider, path)} ({project_of(provider, path, rows)}), messages {start}-{end - 1} '
            f'of {total}, oldest first. Session text, not Logan\'s current words.\n\n')
    return head + body + ('\n\n(' + '; '.join(nav) + ')' if nav else '\n\n(that is the whole conversation)')


# ---- monitor source events -------------------------------------------------------
def connect(db):
    return closing(sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=3))


BULK_LABELS = {'SPAM', 'CATEGORY_PROMOTIONS', 'CATEGORY_SOCIAL', 'CATEGORY_FORUMS'}


def from_a_person(labels):
    """Gmail's own split: people land in Primary (CATEGORY_PERSONAL or uncategorised); receipts and offers don't."""
    if labels & {'SPAM', 'DRAFT'}:
        return False
    categories = {l for l in labels if l.startswith('CATEGORY_')}
    return not categories or 'CATEGORY_PERSONAL' in categories
SLACK_FIELD = re.compile(r'^(Channel|From|Time|Text): ?(.*)$', re.M)


def slack_line(item, source_id, when):
    """'#channel, Name, 2026-12-01 13:15: text' from the monitor's labelled Slack block."""
    fields = {}
    for key, value in SLACK_FIELD.findall(item):
        fields.setdefault(key, re.sub(r' ?\(ID: [^)]*\)', '', value).strip())
    if 'Text' not in fields:
        return f'({source_id}) {when}: {clip(flat(item), 700)}'
    body = flat(item[item.index('Text:') + 5:])
    where = fields.get('Channel', source_id).split(' Participants')[0]
    return f"{where}, {fields.get('From', '?')}, {fields.get('Time', when)[:16]}: {clip(body, 700)}"


def event_lines(source_id, payload, accepted_at, important_only=False):
    """Readable lines for one raw source event, whatever its source."""
    kind = payload.get('kind', '')
    when = time.strftime('%b %d %H:%M', time.localtime(accepted_at))
    lines = []
    if kind.startswith('gmail'):
        for thread in payload.get('threads') or ():
            for m in thread.get('messages') or ():
                h, labels = m.get('headers') or {}, set(m.get('labels') or ())
                if important_only and not from_a_person(labels):
                    continue
                tag = ', '.join(sorted(l.split('_', 1)[-1].lower() for l in labels & BULK_LABELS))
                lines.append(f"email {h.get('date', when)} from {h.get('from', '?')}{' [' + tag + ']' if tag else ''}: "
                             f"{h.get('subject', '')} — {clip(flat(m.get('text')), 220)}")
        if not lines and not important_only:
            for m in payload.get('messages') or ():
                if isinstance(m, dict):
                    lines.append(f"email {m.get('email_ts', when)} from {m.get('from_', '?')}: {m.get('subject', '')}")
    elif kind.startswith('slack'):
        blocks = [payload.get('messages')] + [t.get('messages') if isinstance(t, dict) else None for t in payload.get('threads') or ()]
        for block in blocks:
            text = block.get('text') if isinstance(block, dict) else None
            for item in (text or '').split('\n---'):
                if item.strip():
                    lines.append(f'slack {slack_line(item, source_id, when)}')
    elif kind == 'calendar_evidence':
        event = calendar_event(payload)
        if event:
            lines.append(f"calendar: {event.get('summary')} {event.get('start')} ({payload.get('change')})")
    elif kind == 'session_evidence':
        lines.append(f"{payload.get('provider')} session {payload.get('role')} {payload.get('timestamp', when)[:16]} "
                     f"({payload.get('project', '')}): {clip(flat(payload.get('text')), 300)}")
    elif payload.get('documents'):
        for doc in payload['documents']:
            name = doc.get('name') or doc.get('title') or doc.get('id')
            lines.append(f"drive {when} {name} ({doc.get('mime_type', '').rsplit('.', 1)[-1]}): {clip(flat(doc.get('text')), 200)}")
    else:
        rest = {k: v for k, v in payload.items() if k not in ('coverage', 'authority')}
        lines.append(f'{source_id} {when}: {clip(json.dumps(rest, ensure_ascii=False), 300)}')
    return lines


CALENDAR_FIELD = re.compile(r'"(summary|display_title|start|end|status|my_response_status)": (?:"((?:[^"\\]|\\.)*)"|null)')


def calendar_event(payload):
    text = (payload.get('event') or {}).get('text') or ''
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        # The monitor's redaction can cut a URL mid-string; the plain fields before and after it survive.
        event = {}
        for key, value in CALENDAR_FIELD.findall(text):
            event.setdefault(key, value or None)
        return event or None


QUIET_SOURCES = ('local-work-sessions', 'local-jev-sessions', 'history-', 'historical-', 'native-user', 'conversation-continuity',
                 'assistant-worker', '-verification', 'connected-calendars')


DRIVE_WHEN = re.compile(r'^drive \w{3} \d\d \d\d:\d\d ')


def words(text):
    return re.findall(r'[0-9a-z]+', str(text or '').casefold())


def has_words(text, terms):
    """Every term starts a word in text, so "blu" finds "BLU Dog" but not "GBLUP"."""
    text = text.casefold()
    return all(re.search(r'(?<![0-9a-z])' + re.escape(t), text) for t in terms)


def recent_events(monitors, hours=24, source=None, query=None, limit=30, skip=(), important_only=False, since=None,
                  pointers=False):
    since = since if since is not None else time.time() - float(hours) * 3600
    terms = words(query)
    rows = []
    for scope, db in monitors.items():
        try:
            with connect(db) as con:
                sql = 'select source_id, payload, accepted_at, rowid from source_events where accepted_at >= ?'
                params = [since]
                if source:
                    sql += ' and source_id like ?'
                    params.append(f'%{source}%')
                for word in terms:
                    sql += ' and payload like ?'
                    params.append(f'%{word}%')
                rows += [(scope, *r) for r in con.execute(sql + f" order by accepted_at desc limit {2000 if terms else 400}", params)]
        except sqlite3.Error:
            continue
    out, seen = [], set()
    for scope, source_id, raw, accepted, rowid in sorted(rows, key=lambda r: r[3], reverse=True):
        if not source and any(q in source_id for q in QUIET_SOURCES + tuple(skip)):
            continue
        if terms and not has_words(raw.replace('\\n', ' ').replace('\\t', ' '), terms):
            continue
        try:
            payload = json.loads(raw)
        except ValueError:
            continue
        for line in event_lines(source_id, payload, accepted, important_only):
            # Drive re-snapshots the same document; keep only its newest copy.
            key = DRIVE_WHEN.sub('drive ', line).split(' (')[0] if line.startswith('drive ') else line[:160]
            if key in seen:
                continue
            seen.add(key)
            out.append(f'- [{scope}] {line}' + (f' (evt:{scope}:{rowid})' if pointers else ''))
        if len(out) >= limit:
            break
    return out[:limit]


def event(monitors, scope, rowid, chars=12000):
    """One monitor row in full, by the pointer recent_events gives."""
    if scope not in monitors:
        raise ValueError(f'No monitor named {scope}.')
    try:
        with connect(monitors[scope]) as con:
            row = con.execute('select source_id, payload, accepted_at from source_events where rowid = ?', (int(rowid),)).fetchone()
    except sqlite3.Error as error:
        raise ValueError(f'{scope} monitor unreadable ({type(error).__name__}).')
    if not row:
        raise ValueError(f'No event evt:{scope}:{rowid}.')
    source_id, raw, accepted = row
    try:
        payload = json.loads(raw)
        lines = event_lines(source_id, payload, accepted)
        raw = json.dumps(payload, ensure_ascii=False, indent=1)
    except ValueError:
        lines = []
    head = f"evt:{scope}:{rowid} from {source_id}, received {time.strftime('%a %b %d %H:%M', time.localtime(accepted))}."
    return '\n'.join([head, *lines, 'Full record:', clip(raw, chars)])


def last_checked(monitors, now, kinds=('gmail', 'slack', 'calendar')):
    """When each mail, Slack and calendar source last answered, oldest of its kind per monitor."""
    parts = []
    for scope, db in monitors.items():
        try:
            with connect(db) as con:
                status = con.execute('select source_id, last_success_at from source_monitor_status').fetchall()
        except sqlite3.Error:
            parts.append(f'{scope} unreadable')
            continue
        for kind in kinds:
            times = [ok or 0 for sid, ok in status if kind in sid]
            if times:
                parts.append(f'{scope} {kind} {age(now - min(times))} ago' if min(times) else f'{scope} {kind} never')
    return ', '.join(parts)


def upcoming(monitors, now, hours=72):
    events = {}
    for scope, db in monitors.items():
        try:
            with connect(db) as con:
                for raw, in con.execute("select payload from source_events where source_id = 'connected-calendars' order by accepted_at"):
                    payload = json.loads(raw)
                    key = payload.get('event_id')
                    event = calendar_event(payload)
                    if payload.get('change') == 'not_returned_in_completed_window' or event is None:
                        events.pop(key, None)
                    else:
                        events[key] = event
        except (sqlite3.Error, ValueError):
            continue
    found = []
    for event in events.values():
        start = parse_time(event.get('start'))
        if start and now - 3600 <= start <= now + hours * 3600 and event.get('status') != 'cancelled':
            found.append((start, event))
    return [(start, e.get('summary') or e.get('display_title') or '(untitled)', e.get('my_response_status'))
            for start, e in sorted(found, key=lambda item: item[0])]


def parse_time(value):
    if not value:
        return None
    value = str(value)
    try:
        if len(value) == 10:
            return time.mktime(time.strptime(value, '%Y-%m-%d'))
        from datetime import datetime
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None


def source_health(monitors, now, stale_after=6 * 3600):
    lines = []
    for scope, db in monitors.items():
        try:
            with connect(db) as con:
                status = con.execute('select source_id, last_success_at, last_error from source_monitor_status').fetchall()
                backoff = con.execute('select * from responsibility_backoff').fetchall() if con.execute(
                    "select 1 from sqlite_master where name='responsibility_backoff'").fetchone() else []
                columns = [d[0] for d in con.execute('select * from responsibility_backoff limit 0').description] if backoff else []
        except sqlite3.Error as error:
            lines.append(f'{scope} memory unreadable ({type(error).__name__}).')
            continue
        bad = [f"{sid} last ok {age(now - (ok or 0))} ago" + (f" ({clip(err, 60)})" if err else '')
               for sid, ok, err in status
               if not sid.startswith(('assistant-worker', 'history-', 'historical-')) and (not ok or now - ok > stale_after)]
        for row in backoff:
            item = dict(zip(columns, row))
            failures = item.get('failures') or item.get('failure_count') or item.get('consecutive_failures')
            if failures:
                name = item.get('responsibility') or item.get('responsibility_id') or item.get('key') or '?'
                lines.append(f'{scope} synthesis {name} failing ({failures} in a row): {clip(str(item.get("last_error") or ""), 90)}')
        if bad:
            lines.append(f'{scope} stale sources: ' + '; '.join(bad))
    return lines
