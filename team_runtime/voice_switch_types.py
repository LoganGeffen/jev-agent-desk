from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class SwitchRefused(RuntimeError):
    def __init__(self, code: str, message: str, **detail: Any):
        super().__init__(message)
        self.code = code
        self.detail = detail

    def result(self) -> dict[str, Any]:
        return {'status': 'refused', 'code': self.code, 'message': str(self), **self.detail}


@dataclass(frozen=True)
class Target:
    key: str
    label: str
    aliases: tuple[str, ...]
    thread_id: str
    cwd: str
    backend_mode: str
    tmux_socket: str
    tmux_session: str
    window_id: str
    pane_id: str
    process: str
    codex_home: str
    voice_key: str = 'F8'

