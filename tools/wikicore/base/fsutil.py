"""Хэши, канонический JSON, атомарная запись и межпроцессные блокировки."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import sys
import threading
import time
from pathlib import Path

from .errors import OpError

TMP_PREFIX = ".tmp-product-agent-"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical_json(obj) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def record_sha256(record: dict) -> str:
    """SHA-256(canonical_json(запись без поля sha256))."""
    body = {k: v for k, v in record.items() if k != "sha256"}
    return sha256_bytes(canonical_json(body).encode("utf-8"))


def seal(record: dict) -> dict:
    rec = dict(record)
    rec.pop("sha256", None)
    rec["sha256"] = record_sha256(rec)
    return rec


def pages_set_sha256(pairs) -> str:
    """Хэш набора страниц lint: отсортированный по имени список пар (имя, sha)."""
    lst = sorted([[p, s] for p, s in pairs], key=lambda x: x[0])
    return sha256_bytes(canonical_json(lst).encode("utf-8"))


def _fsync_dir(path: Path) -> None:
    if os.name == "nt":
        return  # на Windows каталог не открывается для fsync
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_tmp(directory: Path, data: bytes) -> Path:
    tmp = directory / f"{TMP_PREFIX}{secrets.token_hex(6)}"
    stream = open(tmp, "xb")
    try:
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return tmp


def check_writable(directory: Path) -> None:
    """Проверить создание и удаление файла в каталоге."""
    _write_tmp(directory, b"").unlink()


def atomic_replace(target: Path, data: bytes) -> str:
    """Атомарная замена одного файла: tmp в том же каталоге, fsync, os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = _write_tmp(target.parent, data)
    try:
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    _fsync_dir(target.parent)
    return sha256_bytes(data)


def atomic_create(target: Path, data: bytes) -> str:
    """Создать файл только при отсутствии цели; содержимое появляется целиком."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = _write_tmp(target.parent, data)
    try:
        if os.name == "nt":
            os.rename(tmp, target)  # MoveFileEx без REPLACE_EXISTING: отказ при наличии цели
        else:
            os.link(tmp, target)
            try:
                tmp.unlink()
                _fsync_dir(target.parent)
            except BaseException:
                # Вызывающий ещё не знает, что файл появился.
                with contextlib.suppress(OSError):
                    target.unlink()
                raise
    except FileExistsError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise OpError("already_exists", "файл уже существует", str(target.name))
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    return sha256_bytes(data)


def append_line(path: Path, line: str) -> None:
    """Добавить строку в журнал с flush и fsync. Вызывающий держит блокировку."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "ab") as f:
        f.write(line.encode("utf-8"))
        f.flush()
        os.fsync(f.fileno())


# блокировки

_thread_locks: dict[str, threading.RLock] = {}
_thread_locks_guard = threading.Lock()


def lock_path_for(root: Path, name: str) -> Path:
    workspace = root / "workspace"
    if name == "request":
        # Конвертер передаёт каталог пачки внутри workspace/conversion.
        for parent in root.absolute().parents:
            if parent.match("workspace/conversion"):
                workspace = parent.parent
                break
    key = sha256_bytes(str(root).lower().encode("utf-8"))[:16]
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in name)
    return workspace / "product-agent-locks" / f"agent-{key}-{safe}.lock"


@contextlib.contextmanager
def file_lock(lock_file: Path, timeout: float = 60.0):
    """Эксклюзивная межпроцессная блокировка (msvcrt на Windows, fcntl иначе).

    Внутри процесса дополнительно сериализуется потоковой блокировкой.
    Повторный вход тем же потоком не поддерживается для межпроцессной части,
    поэтому вложенный захват того же имени запрещён вызывающим кодом.
    """
    key = str(lock_file).lower()
    with _thread_locks_guard:
        tl = _thread_locks.setdefault(key, threading.RLock())
    deadline = time.monotonic() + timeout
    if not tl.acquire(timeout=timeout):
        raise OpError("dependency_unavailable", "блокировка занята", lock_file.name)
    try:
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_file, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                while True:
                    try:
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise OpError("dependency_unavailable",
                                          "межпроцессная блокировка занята", lock_file.name)
                        time.sleep(0.05)
                try:
                    yield
                finally:
                    fh.seek(0)
                    with contextlib.suppress(OSError):
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                while True:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise OpError("dependency_unavailable",
                                          "межпроцессная блокировка занята", lock_file.name)
                        time.sleep(0.05)
                try:
                    yield
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()
    finally:
        tl.release()


def utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def local_date() -> str:
    return time.strftime("%Y-%m-%d", time.localtime())


def python_info() -> dict:
    return {"python": sys.version.split()[0], "executable": sys.executable,
            "platform": sys.platform}
