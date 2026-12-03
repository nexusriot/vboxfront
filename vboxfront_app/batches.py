"""Batch outcomes, and the store that keeps them across restarts.

A `BatchReport` holds the operations of one batch and what became of each.
The live report keeps the `Operation` objects themselves, so a retry in the
same session still has each command's follow-up and preparation.

Reports are also written to QSettings as JSON on every state change, so the
outcome of a batch survives the window — and a batch the app never saw finish
(a crash, a kill, a power cut) comes back with its running command marked
*interrupted* rather than silently missing. A report read back from there
holds only argument lists: follow-ups (moving a file into the trash, pruning
the library, preparing an overwrite backup) are code, and cannot be saved. So
a restored report can be inspected and copied as a script, but not retried
from the dialog.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import time
import uuid as uuidlib

from .persistence import get_settings


#: How many recent batches are kept.
BATCH_HISTORY_LIMIT = 20
BATCH_SETTINGS_KEY = "batches/recent"
STATES = ("succeeded", "failed", "skipped", "interrupted")


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


@dataclass(eq=False)
class BatchItem:
    op: object
    state: str = "waiting"
    code: int | None = None
    #: A restored item whose command needed a password or a stream.
    secret: bool = False

    @property
    def args(self) -> list[str]:
        return self.op.args

    def needs_secret(self) -> bool:
        return self.secret or self.op.has_secret()


class BatchReport:
    def __init__(self, ops, title: str = "", *, ident: str = "",
                 started: str = "", finished: str = "", restored: bool = False):
        # Imported here: operations imports this module.
        from .operations import as_operation
        self.id = ident or uuidlib.uuid4().hex
        self.title = title
        self.started = started or _now()
        self.finished = finished
        #: Read back from settings: argument lists only, no follow-ups.
        self.restored = restored
        self.items = [BatchItem(as_operation(o)) for o in ops]

    def start(self) -> BatchItem:
        item = next(i for i in self.items if i.state == "waiting")
        item.state = "running"
        return item

    def skip_waiting(self):
        for i in self.items:
            if i.state == "waiting":
                i.state = "skipped"

    def finish(self):
        self.finished = self.finished or _now()

    def summary(self) -> str:
        parts = [f"{sum(i.state == state for i in self.items)} {state}"
                 for state in ("succeeded", "failed", "skipped")]
        interrupted = sum(i.state == "interrupted" for i in self.items)
        if interrupted:
            parts.append(f"{interrupted} interrupted")
        return ", ".join(parts)

    def label(self) -> str:
        title = self.title or "batch"
        return f"{self.started} — {title} ({self.summary()})"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "started": self.started,
            "finished": self.finished,
            "items": [{"args": list(i.args), "state": i.state, "code": i.code,
                       "secret": i.op.has_secret()} for i in self.items],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "BatchReport":
        """A report read back from settings.

        One that never recorded its end was cut short: the command that was
        running is *interrupted*, and those still waiting never ran.
        """
        from .operations import Operation
        items = [i for i in data.get("items") or []
                 if isinstance(i, dict) and isinstance(i.get("args"), list)]
        ops = [Operation([str(a) for a in i["args"]]) for i in items]
        report = cls(ops, str(data.get("title", "")), ident=str(data.get("id", "")),
                     started=str(data.get("started", "")),
                     finished=str(data.get("finished", "")), restored=True)
        for item, raw in zip(report.items, items):
            state = str(raw.get("state", "waiting"))
            code = raw.get("code")
            item.code = code if isinstance(code, int) else None
            if not report.finished and state == "running":
                state = "interrupted"
            elif not report.finished and state == "waiting":
                state = "skipped"
            item.state = state
            item.secret = bool(raw.get("secret"))
        return report


class BatchStore:
    """Recent batch reports in QSettings, oldest first.

    One JSON blob, like the command history: the INI backend splits string
    lists on commas, which a command line can contain.
    """

    def __init__(self, limit: int = BATCH_HISTORY_LIMIT):
        self.limit = limit

    def _raw(self) -> list[dict]:
        raw = get_settings().value(BATCH_SETTINGS_KEY, "", str)
        try:
            entries = json.loads(raw) if raw else []
        except ValueError:
            return []
        return [e for e in entries if isinstance(e, dict) and e.get("id")]

    def load(self) -> list[BatchReport]:
        return [BatchReport.from_dict(e) for e in self._raw()]

    def save(self, report: BatchReport) -> None:
        entries = [e for e in self._raw() if e.get("id") != report.id]
        entries.append(report.to_dict())
        get_settings().setValue(BATCH_SETTINGS_KEY, json.dumps(entries[-self.limit:]))

    def clear(self) -> None:
        get_settings().remove(BATCH_SETTINGS_KEY)
