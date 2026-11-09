import hashlib
import json
from pathlib import Path
import sqlite3

from .sources import SourceCoverageError


def input_digest(content):
    if not isinstance(content, list) or any(p.get('type') != 'text' or not isinstance(p.get('text'), str) for p in content):
        raise SourceCoverageError('automated input content shape changed')
    return hashlib.sha256(json.dumps([p['text'] for p in content], ensure_ascii=False).encode()).hexdigest()


def is_registered_input(path, thread_id, item):
    client_id = item.get('clientId') or item.get('client_id')
    if not client_id:
        return False
    with sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=1) as db:
        row = db.execute('SELECT thread_id,digest FROM automated_inputs WHERE message_id=?', (client_id,)).fetchone()
    if row is None:
        return False
    if row[0] != thread_id or row[1] != input_digest(item['content']):
        raise SourceCoverageError('registered automated input identity or content changed')
    return True
