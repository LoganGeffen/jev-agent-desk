import json
from pathlib import Path


def load_memory(directory, scope):
    result = {}
    for kind in ('seed', 'brief'):
        path = Path(directory) / (scope + '-' + kind + '.json')
        try:
            if path.stat().st_size > 128 * 1024:
                raise ValueError('working memory too large')
            value = json.loads(path.read_text())
            if value.get('scope') != scope or not isinstance(value.get('facts'), list):
                raise ValueError('invalid working memory')
            for fact in value['facts']:
                if not isinstance(fact.get('text'), str) or not isinstance(fact.get('evidence_refs'), list):
                    raise ValueError('invalid working fact')
                if any(not isinstance(ref, str) for ref in fact['evidence_refs']):
                    raise ValueError('invalid working reference')
            result[kind] = value
        except FileNotFoundError:
            continue
        except (OSError, ValueError, TypeError, AttributeError):
            result[kind] = {'availability': 'unavailable'}
    return result
