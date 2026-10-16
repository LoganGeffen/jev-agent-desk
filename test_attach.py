import json
from pathlib import Path
import tempfile
import unittest
from urllib.request import Request, urlopen

from launch import attach_start, attach_status, attach_stop, attach_restart
from server import tmux
from websockets.sync.client import connect


class AttachLifecycleTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="jev-attach-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.socket = str(self.root / "tmux.sock")
        self.run = self.root / "run"
        tmux(self.socket, "-f", "/dev/null", "new-session", "-d", "-s", "source",
             "-n", "One", "cat")
        self.first = tmux(self.socket, "display-message", "-p", "-t", "=source:",
                          "#{window_id}")
        self.second = tmux(self.socket, "new-window", "-d", "-P", "-F", "#{window_id}",
                           "-t", "source:", "-n", "Two", "cat")
        tmux(self.socket, "new-session", "-d", "-t", "source", "-s", "desktop")
        tmux(self.socket, "new-session", "-d", "-t", "source", "-s", "phone")
        self.addCleanup(tmux, self.socket, "kill-server")

    def post(self, url, path, body):
        request = Request(url + path, data=json.dumps(body).encode(),
                          headers={"Content-Type": "application/json"})
        with urlopen(request) as response:
            return json.load(response)

    def test_attached_web_lifecycle_preserves_grouped_tmux_sessions(self):
        state = attach_start(self.socket, "source", "desktop", self.run,
                             reuse_private_auth=False)
        self.addCleanup(lambda: attach_stop(self.run) if (self.run / "owner.json").exists() else None)
        status = attach_status(self.run)
        self.assertEqual(status["socket"], self.socket)
        self.assertEqual(state["target"], {"source_session": "source", "view_session": "desktop"})

        selected = self.post(status["url"], "/api/select", {"tab": self.second})
        self.assertEqual(selected["selected"], self.second)
        self.assertEqual(tmux(self.socket, "display-message", "-p", "-t", "=desktop:",
                              "#{window_id}"), self.second)
        self.assertEqual(tmux(self.socket, "display-message", "-p", "-t", "=source:",
                              "#{window_id}"), self.first)
        self.assertEqual(tmux(self.socket, "display-message", "-p", "-t", "=phone:",
                              "#{window_id}"), self.first)

        pane = next(tab for tab in selected['tabs'] if tab['id'] == self.second)['panes'][0]
        source = {'tab': self.second, 'pane': pane['id'], 'identity': pane['identity']}
        created = self.post(status["url"], "/api/tabs/create",
                            {"name": "Three", "group": "workspace", "source": source})["selected"]
        expected = set(tmux(self.socket, "list-windows", "-t", "=source",
                            "-F", "#{window_id}").splitlines())
        self.assertIn(created, expected)
        for session in ("desktop", "phone"):
            self.assertEqual(set(tmux(self.socket, "list-windows", "-t", f"={session}",
                                      "-F", "#{window_id}").splitlines()), expected)

        attach_stop(self.run)
        for session in ("source", "desktop", "phone"):
            self.assertEqual(tmux(self.socket, "display-message", "-p", "-t", f"={session}:",
                                  "#{session_name}"), session)
        self.assertFalse((self.run / "owner.json").exists())

    def test_minecraft_bridge_is_opt_in_and_survives_attached_restart(self):
        attach_start(self.socket, 'source', 'desktop', self.run,
                     reuse_private_auth=False, independent_selection=True, minecraft_port=0)
        self.addCleanup(lambda: attach_stop(self.run) if (self.run / 'owner.json').exists() else None)

        def snapshot():
            with connect((self.run / 'minecraft-url').read_text()) as client:
                client.send(json.dumps({'v': 1, 'type': 'hello', 'protocol': 1, 'client': 'mod'}))
                return json.loads(client.recv(timeout=3))

        before = snapshot()
        self.assertTrue(before['desk']['enabled'])
        self.assertEqual(before['agents'], [])
        self.assertTrue(before['desk']['voiceUrl'].startswith('ws://127.0.0.1:'))
        attach_restart(self.run)
        after = snapshot()
        self.assertNotEqual(before['desk']['sessionId'], after['desk']['sessionId'])
        self.assertEqual(attach_status(self.run)['minecraft_port'], 0)
        self.assertEqual(tmux(self.socket, 'display-message', '-p', '-t', '=desktop:',
                              '#{window_id}'), self.first)


if __name__ == "__main__":
    unittest.main()
