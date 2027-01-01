"""Запуск, повтор и чтение расчётов задачи.

Расчёт исполняется отдельным процессом с правами пользователя. Из окружения удаляются
ключи из servers.yaml и переменные с признаками секрета. Доступ к сети и остальной
файловой системе сохраняется."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from wikicore.base.errors import OpError
from wikicore.base.fsutil import (
    atomic_create, canonical_json, record_sha256, seal, sha256_bytes, utc_now_iso,
)
from wikicore.formats.taskmodel import CALC_DIR, Card, PLAN_HASH_SCHEMA

from .taskbase import (
    CALC_ID_RE, check_expected_card, load_card, norm_rel, sha_arg, task_dir, task_path,
)

MAX_PARAMS = 64 * 1024
MAX_INPUTS = 50
SECRET_NAME_RE = re.compile(r"(?i)(api_?key|token|secret|password|passwd|credential)")
PY_FLAGS = ("-I", "-B", "-X", "utf8")  # -I игнорирует PYTHON*; кодировка задаётся -X utf8
CALC_NOTE = ("процесс исполняется с правами пользователя; сеть и файловая система вне "
             "временной папки ему не закрыты")
_PY_INFO: dict[str, dict] = {}


def calc_list(d: Path) -> list[dict]:
    cd = d / CALC_DIR
    out = []
    if not cd.is_dir():
        return out
    for x in sorted(cd.iterdir(), key=lambda q: q.name):
        if not x.is_dir() or not CALC_ID_RE.match(x.name):
            continue
        rp = x / "record.json"
        if not rp.is_file():
            out.append({"calculation_id": x.name, "status": "record_missing",
                        "note": "запись не завершена: исход запуска неизвестен"})
            continue
        try:
            rec = json.loads(rp.read_text(encoding="utf-8"))
        except ValueError:
            out.append({"calculation_id": x.name, "status": "record_unreadable"})
            continue
        out.append({"calculation_id": x.name, "status": rec.get("status"),
                    "exit_code": rec.get("exit_code"), "finished_at": rec.get("finished_at"),
                    "script": (rec.get("script") or {}).get("original_path"),
                    "seal_ok": rec.get("sha256") == record_sha256(rec)})
    return out


def _python_info(py: str) -> dict:
    if py in _PY_INFO:
        return _PY_INFO[py]
    info = {"executable": py}
    try:
        r = subprocess.run([py, "-I", "-c", "import sys,platform;print(sys.version);"
                            "print(platform.platform())"], capture_output=True, text=True,
                           timeout=30, stdin=subprocess.DEVNULL)
        lines = r.stdout.strip().split("\n")
        info["version"] = lines[0] if lines else None
        info["platform"] = lines[1] if len(lines) > 1 else None
    except (OSError, subprocess.SubprocessError) as e:
        info["problem"] = f"{type(e).__name__}"
    _PY_INFO[py] = info
    return info


def _calc_env(ctx) -> tuple[dict, list[str]]:
    env, removed = {}, []
    secret = set(ctx.secret_envs)
    for k, v in os.environ.items():
        if k in secret or SECRET_NAME_RE.search(k) or k.upper().startswith("PYTHON"):
            removed.append(k)
            continue
        env[k] = v
    return env, sorted(removed)


def _input_path(ctx, task_id: str, path: str) -> Path:
    v = ctx.vault
    return v.resolve_vault_rel(path, [v.raw, v.tasks / task_id, v.incoming], must_exist=True)


def _kill_tree(p: subprocess.Popen):
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True,
                           timeout=30, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        import signal
        try:
            os.killpg(p.pid, signal.SIGKILL)
            return
        except OSError:
            pass
    try:
        p.kill()
    except OSError:
        pass


def _new_calc_dir(d: Path) -> Path:
    cd = d / CALC_DIR
    cd.mkdir(parents=True, exist_ok=True)
    nums = [int(x.name[2:]) for x in cd.iterdir() if CALC_ID_RE.match(x.name)]
    n = max(nums, default=0) + 1
    while True:
        p = cd / f"C-{n:03d}"
        try:
            p.mkdir()
            return p
        except FileExistsError:
            n += 1


def _safe_name(name: str, i: int) -> str:
    s = re.sub(r"[^\w.\-]", "_", name)[:80] or "input"
    return f"{i:02d}_{s}"


def _check_calc_plan(card: Card):
    if card.require_level() == "L2" and not any(card.plan_confirmed(c)
                                               for c in card.confirmations):
        raise OpError("confirmation_required", "L2: подтвердите план заново — требуется "
                      "подтверждение текущего хэша новой схемы с формулировкой владельца",
                      {"plan_sha256": card.plan_sha256, "plan_hash_schema": PLAN_HASH_SCHEMA})


@dataclass
class _CalcSpec:
    """Что исполнять: скрипт, входы (original_path, sha256, bytes), параметры, ожидаемые выходы."""
    script_bytes: bytes
    script_meta: dict
    in_items: list
    params: dict
    outs: list | None


@dataclass
class _CalcRun:
    """Запуск после записи копий: каталог записи, хэш плана, время начала и исход процесса."""
    rec_dir: Path
    plan_sha: str
    started: str
    status: str
    code: int | None


def _calc_spec_from_record(ctx, d: Path, from_record) -> _CalcSpec:
    """Повтор по сохранённой записи: печать записи и копий скрипта/входов должна совпасть."""
    if not isinstance(from_record, str) or not CALC_ID_RE.match(from_record):
        raise OpError("invalid_argument", "from_record: идентификатор C-NNN")
    src_dir = ctx.vault.resolve_in(d, f"{CALC_DIR}/{from_record}", must_exist=True)
    try:
        old = json.loads((src_dir / "record.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise OpError("not_found", "запись расчёта не читается", from_record) from None
    if old.get("sha256") != record_sha256(old):
        raise OpError("protected_object", "печать записи расчёта не совпадает", from_record)
    script_bytes = (src_dir / "script.py").read_bytes()
    if sha256_bytes(script_bytes) != old["script"]["sha256"]:
        raise OpError("protected_object", "копия скрипта в записи изменена", from_record)
    script_meta = {"original_path": old["script"]["original_path"],
                   "sha256": old["script"]["sha256"]}
    in_items = []
    for it in old.get("inputs") or []:
        b = (src_dir / "inputs" / it["local_name"]).read_bytes()
        if sha256_bytes(b) != it["sha256"]:
            raise OpError("protected_object", "копия входа в записи изменена",
                          it["original_path"])
        in_items.append((it["original_path"], it["sha256"], b))
    return _CalcSpec(script_bytes, script_meta, in_items, old.get("parameters") or {},
                     old.get("output_names_expected"))


def _calc_inputs(ctx, task_id, inputs) -> list:
    if not isinstance(inputs, list) or len(inputs) > MAX_INPUTS:
        raise OpError("invalid_argument", f"inputs: список до {MAX_INPUTS} "
                      "{path, expected_sha256}")
    in_items = []
    for i, it in enumerate(inputs):
        if not isinstance(it, dict) or set(it) != {"path", "expected_sha256"}:
            raise OpError("invalid_argument", f"inputs[{i}]: ровно path, expected_sha256")
        sha_arg(it["expected_sha256"], f"inputs[{i}].expected_sha256")
        ip = _input_path(ctx, task_id, it["path"])
        if not ip.is_file():
            raise OpError("invalid_argument", f"inputs[{i}]: не файл")
        b = ip.read_bytes()
        sh = sha256_bytes(b)
        if sh != it["expected_sha256"]:
            raise OpError("version_conflict", f"inputs[{i}]: версия отличается",
                          {"path": it["path"], "sha256": sh})
        in_items.append((ctx.vault.rel(ip), sh, b))
    return in_items


def _check_output_names(outs):
    if outs is None:
        return
    if not isinstance(outs, list) or not all(isinstance(x, str) for x in outs) \
            or len(outs) > 50:
        raise OpError("invalid_argument", "output_names: список имён до 50")
    for x in outs:
        if "/" in x or "\\" in x or x in ("", ".", ".."):
            raise OpError("invalid_argument", "output_names: только имена файлов", x)


def _calc_spec_from_args(ctx, task_id, script_path, expected_script_sha256, inputs,
                         parameters, output_names) -> _CalcSpec:
    """Новый расчёт: скрипт из рабочих файлов задачи и входы с ожидаемыми хэшами."""
    if not isinstance(script_path, str):
        raise OpError("invalid_argument", "script_path или from_record обязателен")
    sha_arg(expected_script_sha256, "expected_script_sha256")
    if not script_path.lower().endswith(".py"):
        raise OpError("unsupported_format", "исполняются только скрипты .py")
    sp = task_path(ctx, task_id, script_path, must_exist=True)
    if norm_rel(script_path).split("/")[0] == CALC_DIR:
        raise OpError("invalid_argument", "скрипт берётся из рабочих файлов задачи; для "
                      "повтора — from_record")
    script_bytes = sp.read_bytes()
    s_sha = sha256_bytes(script_bytes)
    if s_sha != expected_script_sha256:
        raise OpError("version_conflict", "скрипт изменился", {"sha256": s_sha})
    script_meta = {"original_path": ctx.vault.rel(sp), "sha256": s_sha}
    in_items = _calc_inputs(ctx, task_id, inputs)
    if not isinstance(parameters, dict):
        raise OpError("invalid_argument", "parameters: JSON-объект")
    if len(canonical_json(parameters).encode("utf-8")) > MAX_PARAMS:
        raise OpError("limit_exceeded", f"parameters: не более {MAX_PARAMS} байт")
    _check_output_names(output_names)
    return _CalcSpec(script_bytes, script_meta, in_items, parameters, output_names)


def _calc_input_meta(in_items) -> list[dict]:
    return [{"original_path": orig, "sha256": sh, "local_name": _safe_name(Path(orig).name, i),
             "bytes": len(b)}
            for i, (orig, sh, b) in enumerate(in_items, 1)]


def _prepare_calc_work(work: Path, spec: _CalcSpec, in_meta):
    """Временный каталог исполнения: скрипт, входы, манифест входов и параметры."""
    (work / "inputs").mkdir()
    (work / "out").mkdir()
    (work / "script.py").write_bytes(spec.script_bytes)
    for m, (_, _, b) in zip(in_meta, spec.in_items):
        (work / "inputs" / m["local_name"]).write_bytes(b)
    manifest = [{"index": i, "original_path": m["original_path"], "sha256": m["sha256"],
                 "local_path": str(work / "inputs" / m["local_name"])}
                for i, m in enumerate(in_meta, 1)]
    (work / "inputs.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1),
                                      encoding="utf-8")
    (work / "params.json").write_text(json.dumps(spec.params, ensure_ascii=False, indent=1),
                                      encoding="utf-8")


def _check_calc_card(ctx, task_id, card_sha256):
    _, current = load_card(ctx, task_id)
    check_expected_card(current, card_sha256)
    _check_calc_plan(current)
    return current


def _start_calc(res, ctx, task_id, d, card_sha256, spec, in_meta, cmd, work, env, fo, fe):
    """Под task-lock: сверка карточки, копии в calc_records и запуск процесса."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    with ctx.task_lock(task_id):
        plan_sha = _check_calc_card(ctx, task_id, card_sha256).plan_sha256
        rec_dir = _new_calc_dir(d)
        res.data["calculation_id"] = rec_dir.name
        (rec_dir / "inputs").mkdir()
        atomic_create(rec_dir / "script.py", spec.script_bytes)
        for m, (_, _, b) in zip(in_meta, spec.in_items):
            atomic_create(rec_dir / "inputs" / m["local_name"], b)
        # Внешний редактор может не соблюдать task-lock: сверяем и после копирования.
        try:
            _check_calc_card(ctx, task_id, card_sha256)
        except OpError:
            shutil.rmtree(rec_dir)
            res.data.pop("calculation_id", None)
            raise
        res.done("копии скрипта и входов")
        started = utc_now_iso()
        proc = subprocess.Popen(cmd, cwd=str(work), env=env, stdin=subprocess.DEVNULL,
                                stdout=fo, stderr=fe, creationflags=flags,
                                start_new_session=os.name != "nt")
    return rec_dir, plan_sha, started, proc


def _wait_calc(proc, timeout) -> tuple[str, int | None]:
    try:
        code = proc.wait(timeout=timeout)
        return ("succeeded" if code == 0 else "failed"), code
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            pass
        return "timeout", proc.returncode


def _run_calc(res, ctx, task_id, d, card_sha256, py, spec, in_meta, work, env,
              timeout) -> _CalcRun:
    with open(work / "stdout.txt", "wb") as fo, open(work / "stderr.txt", "wb") as fe:
        rec_dir, plan_sha, started, proc = _start_calc(
            res, ctx, task_id, d, card_sha256, spec, in_meta,
            [py, *PY_FLAGS, str(work / "script.py")], work, env, fo, fe)
        status, code = _wait_calc(proc, timeout)
    return _CalcRun(rec_dir, plan_sha, started, status, code)


def _store_calc_streams(work: Path, rec_dir: Path, limit: int) -> dict:
    cid = rec_dir.name
    streams = {}
    for name in ("stdout", "stderr"):
        b = (work / f"{name}.txt").read_bytes()
        atomic_create(rec_dir / f"{name}.txt", b[:limit])
        streams[name] = {"stored": f"{CALC_DIR}/{cid}/{name}.txt", "bytes": len(b),
                         "truncated": len(b) > limit}
    return streams


def _store_calc_outputs(res, work: Path, rec_dir: Path, limit: int) -> list[dict] | None:
    """Копии выходных файлов; None — суммарный размер больше лимита, ничего не сохранено."""
    cid = rec_dir.name
    produced = sorted(x for x in (work / "out").rglob("*") if x.is_file())
    total = sum(x.stat().st_size for x in produced)
    if total > limit:
        res.warn(f"выходные файлы ({total} байт) больше лимита {limit}; не сохранены")
        return None
    (rec_dir / "outputs").mkdir()
    out_meta = []
    for x in produced:
        rel = x.relative_to(work / "out").as_posix()
        b = x.read_bytes()
        tgt = rec_dir / "outputs" / rel
        tgt.parent.mkdir(parents=True, exist_ok=True)
        atomic_create(tgt, b)
        out_meta.append({"name": rel, "sha256": sha256_bytes(b), "bytes": len(b),
                         "stored": f"{CALC_DIR}/{cid}/outputs/{rel}"})
    return out_meta


def _calc_record(task_id, from_record, py, spec, in_meta, run: _CalcRun, status, duration,
                 streams, out_meta, missing, removed, timeout, limit) -> dict:
    cid = run.rec_dir.name
    return {
        "calculation_id": cid, "task_id": task_id, "started_at": run.started,
        "finished_at": utc_now_iso(), "duration_seconds": duration,
        "from_record": from_record, "plan_sha256": run.plan_sha,
        "script": {**spec.script_meta, "stored": f"{CALC_DIR}/{cid}/script.py"},
        "inputs": [{**m, "stored": f"{CALC_DIR}/{cid}/inputs/{m['local_name']}"}
                   for m in in_meta],
        "parameters": spec.params, "output_names_expected": spec.outs,
        "outputs": out_meta, "missing_outputs": missing,
        "status": status, "exit_code": run.code, "streams": streams,
        "environment": {**_python_info(py), "flags": list(PY_FLAGS),
                        "removed_env_names": removed,
                        "interface": ["AGENT_CALC_INPUTS", "AGENT_CALC_PARAMS",
                                      "AGENT_CALC_OUT"],
                        "isolation": CALC_NOTE},
        "limits": {"timeout_seconds": timeout, "output_limit_bytes": limit},
    }


def calculation_run(res, ctx, task_id, script_path=None, expected_script_sha256=None,
                    inputs=None, parameters=None, output_names=None, from_record=None):
    calc = ctx.calc or {}
    if not calc.get("python"):
        raise OpError("dependency_unavailable", "services.project.calculation не настроен")
    py = calc["python"]
    if not Path(py).is_file():
        raise OpError("dependency_unavailable", "интерпретатор расчёта не найден", py)
    d = task_dir(ctx, task_id)
    if from_record is not None:
        if any(x is not None for x in (script_path, expected_script_sha256, inputs,
                                       parameters, output_names)):
            raise OpError("invalid_argument", "from_record несовместим с script_path, "
                          "expected_script_sha256, inputs, parameters и output_names")
        spec = _calc_spec_from_record(ctx, d, from_record)
    else:
        spec = _calc_spec_from_args(ctx, task_id, script_path, expected_script_sha256, inputs,
                                    parameters, output_names)
    timeout = float(calc.get("timeout_seconds", 300))
    limit = int(calc.get("output_limit_bytes", 1024 * 1024))
    res.plan("копии скрипта и входов", "исполнение", "запись calc_record")
    with ctx.task_lock(task_id):
        _, card = load_card(ctx, task_id)
        _check_calc_plan(card)
    in_meta = _calc_input_meta(spec.in_items)
    work = Path(tempfile.mkdtemp(prefix="product-agent-calc-"))
    t0 = time.monotonic()
    try:
        _prepare_calc_work(work, spec, in_meta)
        env, removed = _calc_env(ctx)
        env.update({"AGENT_CALC_INPUTS": str(work / "inputs.json"),
                    "AGENT_CALC_PARAMS": str(work / "params.json"),
                    "AGENT_CALC_OUT": str(work / "out")})
        run = _run_calc(res, ctx, task_id, d, card.sha256, py, spec, in_meta, work, env, timeout)
        res.done("исполнение")
        duration = round(time.monotonic() - t0, 3)
        status = run.status
        streams = _store_calc_streams(work, run.rec_dir, limit)
        out_meta = _store_calc_outputs(res, work, run.rec_dir, limit)
        if out_meta is None:
            out_meta = []
            if status == "succeeded":
                status = "output_limit_exceeded"
        missing = [x for x in (spec.outs or []) if x not in {m["name"] for m in out_meta}]
        if missing and status == "succeeded":
            status = "output_missing"
        record = _calc_record(task_id, from_record, py, spec, in_meta, run, status, duration,
                              streams, out_meta, missing, removed, timeout, limit)
        sealed = seal(record)
        atomic_create(run.rec_dir / "record.json",
                      json.dumps(sealed, ensure_ascii=False, indent=1).encode("utf-8"))
        res.done("запись calc_record")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    rec_dir = run.rec_dir
    res.data.update({"task_id": task_id, "status": status, "exit_code": run.code,
                     "record_path": ctx.vault.rel(rec_dir / "record.json"),
                     "record_sha256": sealed["sha256"], "outputs": out_meta,
                     "missing_outputs": missing, "duration_seconds": duration,
                     "stderr_head": (rec_dir / "stderr.txt").read_bytes()[:2000]
                     .decode("utf-8", "replace")})
    if status != "succeeded":
        res.warn(f"расчёт не успешен (status {status}); результат не объявляется успешным")
    res.warn(CALC_NOTE)


def calculation_read(res, ctx, task_id, calculation_id):
    if not isinstance(calculation_id, str) or not CALC_ID_RE.match(calculation_id):
        raise OpError("invalid_argument", "calculation_id: C-NNN")
    d = task_dir(ctx, task_id)
    rd = ctx.vault.resolve_in(d, f"{CALC_DIR}/{calculation_id}", must_exist=True)
    rp = rd / "record.json"
    if not rp.is_file():
        raise OpError("not_found", "запись расчёта не завершена: исход запуска неизвестен",
                      calculation_id)
    try:
        rec = json.loads(rp.read_text(encoding="utf-8"))
    except ValueError:
        raise OpError("operation_incomplete", "record.json не разбирается") from None
    checks = {"seal_ok": rec.get("sha256") == record_sha256(rec)}
    sp = rd / "script.py"
    checks["script_copy_ok"] = sp.is_file() and \
        sha256_bytes(sp.read_bytes()) == (rec.get("script") or {}).get("sha256")
    bad = []
    for o in rec.get("outputs") or []:
        op = rd / "outputs" / o["name"]
        if not op.is_file() or sha256_bytes(op.read_bytes()) != o["sha256"]:
            bad.append(o["name"])
    checks["outputs_changed_or_missing"] = bad
    heads = {}
    for name in ("stdout", "stderr"):
        p = rd / f"{name}.txt"
        if p.is_file():
            heads[name] = p.read_bytes()[:8000].decode("utf-8", "replace")
    res.data.update({"task_id": task_id, "record": rec, "checks": checks,
                     "stream_heads": heads, "record_sha256_file": sha256_bytes(rp.read_bytes())})
    if not checks["seal_ok"] or not checks["script_copy_ok"] or bad:
        res.warn("запись расчёта или её копии не совпадают с печатью")
