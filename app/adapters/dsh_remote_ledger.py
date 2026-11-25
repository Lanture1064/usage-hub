from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Iterable, Iterator

from .base import UsageEvent
from .dsh_ledger import DshLedgerAdapter


class DshRemoteLedgerAdapter:
    """Pull a DSH usage-ledger.json from a remote host over SSH.

    Keeps a local cache copy so the ingest loop can stat/mtime-cache it like
    any other file; parsing is delegated to DshLedgerAdapter with event ids
    prefixed to avoid clashing with local ledger events.
    """

    name = "dsh-remote-ledger"
    kind = "usage"

    def __init__(
        self,
        ssh_target: str | None = None,
        remote_path: str | None = None,
        cache: Path | None = None,
    ) -> None:
        from .. import config

        self.ssh_target = config.DSH_REMOTE_LEDGER_SSH if ssh_target is None else ssh_target
        self.remote_path = config.DSH_REMOTE_LEDGER_PATH if remote_path is None else remote_path
        self.ssh_target = self.ssh_target.strip()
        self.remote_path = self.remote_path.strip()
        self.cache = Path(cache or config.DB_PATH.parent / "dsh-remote-ledger.json")

    def files(self) -> Iterable[Path]:
        if not self.ssh_target or not self.remote_path:
            return []
        result = subprocess.run(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=10",
                self.ssh_target,
                "cat",
                self.remote_path,
            ],
            capture_output=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            message = result.stderr.decode("utf-8", "replace").strip()
            raise RuntimeError(f"ssh pull failed: {message[:200]}")
        data = result.stdout
        if not data.strip():
            return []
        if not self.cache.is_file() or self.cache.read_bytes() != data:
            self.cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(self.cache)
        return [self.cache]

    def parse_file(self, path: Path) -> Iterator[UsageEvent]:
        inner = DshLedgerAdapter(path=self.cache)
        for event in inner.parse_file(path):
            event.event_id = event.event_id.replace("dsh:", "dsh-remote:", 1)
            event.adapter = self.name
            _, rest = event.source_ref.split("#", 1)
            event.source_ref = f"ssh://{self.ssh_target}{self.remote_path}#{rest}"
            yield event
