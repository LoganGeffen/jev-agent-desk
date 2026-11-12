import argparse
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        return None


def request(origin, path, body):
    url = urlsplit(origin)
    if url.scheme != 'http' or url.hostname != '127.0.0.1' or url.path not in ('', '/') or url.username or url.password or url.query or url.fragment:
        raise ValueError('Existing Desk loopback origin required')
    req = Request(origin.rstrip('/')+path, json.dumps(body).encode(),
                  {'Content-Type': 'application/json', 'Origin': origin.rstrip('/')})
    with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=45) as response:
        return json.load(response)


def main(argv=None):
    parser = argparse.ArgumentParser(description='One root-granted coexisting task; no handoff, focus, or parent retirement.')
    parser.add_argument('--grant', type=Path, required=True, help='Private bearer grant file; never paste its contents into prompts')
    commands = parser.add_subparsers(dest='action', required=True)
    issue = commands.add_parser('issue')
    issue.add_argument('--url', required=True)
    issue.add_argument('--spec', type=Path, required=True)
    for action in ('launch', 'status', 'read', 'cleanup', 'revoke'):
        commands.add_parser(action)
    args = parser.parse_args(argv)
    if args.action == 'issue':
        fd = os.open(args.grant, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w') as stream:
            result = request(args.url, '/api/task-sessions/issue', json.loads(args.spec.read_text()))
            json.dump({'url': args.url, **result}, stream)
        print(json.dumps({key: value for key, value in result.items() if key != 'token'}))
        return
    fd = os.open(args.grant, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd) as stream:
        if os.fstat(stream.fileno()).st_mode & 0o077:
            raise ValueError('Grant file must be owner-only')
        grant = json.load(stream)
    print(json.dumps(request(grant['url'], '/api/task-sessions/action', {'token': grant['token'], 'action': args.action})))


if __name__ == '__main__':
    main()
