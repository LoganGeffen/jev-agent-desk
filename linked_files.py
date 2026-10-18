import base64
import hashlib
import json
import os
from pathlib import Path
import re
from urllib.parse import unquote

from visual import read_file
from visual_workspace import KINDS, safe_components


LINK = re.compile(r'(?<!!)\[[^\]\n]+\]\(\s*(?:<([^>\n]+)>|([^\s)]+))(?:\s+"[^"\n]*")?\s*\)')


def local_links(text):
    links = {}
    for match in LINK.finditer(text):
        href = match[1] or match[2]
        path = unquote(href)
        if path.startswith('file:///'):
            path = path[7:]
        if not path.startswith('/') or path.startswith(('//', '/api/', '/visual-preview/')):
            continue
        path = re.sub(r'(?::\d+(?::\d+)?|#L\d+(?:-L\d+)?)$', '', path)
        links[href] = path
    return links


def publish_link(app, target, href, turn_id, item_id, before=None):
    page = app.conversation_history(**target, before=before)
    item = next((item for turn in page['turns'] if turn['id'] == turn_id
                 for item in turn['items'] if item.get('id') == item_id and item['type'] == 'agentMessage'), None)
    if item is None or href not in local_links(item.get('text', '')):
        raise ValueError('This file link is no longer in the selected reply; refresh history')
    live = app.validate_pane(target['tab'], target['pane'], target['identity'])
    path = Path(local_links(item['text'])[href])
    root = Path(live['workspace'])
    legacy = Path.home() / '.claude' / 'workspace'
    if path.is_relative_to(legacy) and root == Path.home():
        root = legacy
    roots = [root, *(Path(value).expanduser() for value in os.environ.get('JEV_EXPORT_ROOTS', '').split(os.pathsep) if value)]
    root = next((candidate for candidate in roots if candidate.is_absolute() and path.is_relative_to(candidate)), None)
    if root is None or '..' in path.parts:
        raise ValueError('Linked file is outside this conversation workspace and configured export folders')
    if root != legacy:
        safe_components(root.parts)
    safe_components(path.relative_to(root).parts)
    kind = next((kind for kind, extensions in KINDS.items() if path.suffix.lower() in extensions), None)
    if kind is None:
        raise ValueError('This file type cannot be opened in Visuals')
    data = read_file(path, trusted_root=root)
    body = {'target': target, 'title': path.name[:120], 'kind': kind, 'mode': 'imported',
            'entrypoint': path.name, 'files': [{'path': path.name, 'data': base64.b64encode(data).decode()}]}
    body['receipt_key'] = 'link-' + hashlib.sha256(json.dumps([str(path), body], sort_keys=True).encode()).hexdigest()
    app.validate_pane(target['tab'], target['pane'], target['identity'])
    return app.visual.register(body)
