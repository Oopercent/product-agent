"""Свойства операций, общие для серверов и очереди (ADR-0008)."""
from dataclasses import dataclass
from enum import StrEnum


class Queue(StrEnum):
    NONE = "none"
    SHORT = "short"
    BEGIN = "begin"
    FINISH = "finish"
    CANCEL = "cancel"
    PAGE = "page"
    AMEND = "amend"
    BUDGET = "budget"
    EXTEND = "extend"
    MARK = "mark"
    REMOVE = "remove"
    RELINK = "relink"


class Sync(StrEnum):
    NONE = "none"
    MANUAL = "manual"
    AFTER_WRITE = "after_write"
    BEFORE_TRANSFER = "before_transfer"


@dataclass(frozen=True, kw_only=True)
class Properties:
    read_only: bool
    queue: Queue
    sync: Sync
    external: bool
    destructive: bool = False

    def validate(self, name: str) -> None:
        flags = self.read_only, self.external, self.destructive
        if (not all(type(flag) is bool for flag in flags)
                or not isinstance(self.queue, Queue) or not isinstance(self.sync, Sync)):
            raise ValueError(f"{name}: проверьте типы свойств операции")
        if self.read_only and (self.queue != Queue.NONE or self.sync != Sync.NONE
                               or self.destructive):
            raise ValueError(f"{name}: у чтения не может быть очереди, обмена или удаления")
        if self.queue != Queue.NONE and self.sync != Sync.NONE:
            raise ValueError(f"{name}: очередь уже выполняет обмен, уберите отдельный обмен")


READ = Properties(read_only=True, queue=Queue.NONE, sync=Sync.NONE, external=False)
WRITE = Properties(read_only=False, queue=Queue.NONE, sync=Sync.NONE, external=False)
EXTERNAL = Properties(read_only=False, queue=Queue.NONE, sync=Sync.NONE, external=True)
WIKI = Properties(read_only=False, queue=Queue.SHORT, sync=Sync.NONE, external=False)
