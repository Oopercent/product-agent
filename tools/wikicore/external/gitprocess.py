"""Run Git with an inactivity deadline and a dedicated process tree."""
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time

IDLE_SECONDS = 120


class WindowsJob:
    """Assign the suspended Git process before it can create a helper."""
    def __init__(self):
        import ctypes as c
        from ctypes import wintypes as w
        self.kernel = k = c.WinDLL("kernel32", use_last_error=True)
        k.CreateJobObjectW.restype = w.HANDLE
        k.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        k.TerminateJobObject.argtypes = [w.HANDLE, w.UINT]
        k.CloseHandle.argtypes = [w.HANDLE]
        self.resume = c.WinDLL("ntdll").NtResumeProcess
        self.resume.argtypes = [w.HANDLE]
        self.handle = k.CreateJobObjectW(None, None)
        if not self.handle:
            raise c.WinError()

    def start(self, proc):
        if not self.kernel.AssignProcessToJobObject(self.handle, int(proc._handle)) or \
                self.resume(int(proc._handle)) != 0:
            proc.kill()
            proc.wait()
            raise OSError("Git job assignment failed")

    def kill(self):
        if not self.kernel.TerminateJobObject(self.handle, 1):
            raise OSError("Git job termination failed")

    def close(self):
        self.kernel.CloseHandle(self.handle)


def locks(root, args, index):
    # Only files this command can create. Leave pre-existing and unrelated locks alone.
    git = root / ".git"
    if index:
        yield Path(str(index) + ".lock")
    elif args[0] in ("read-tree", "write-tree"):
        yield git / "index.lock"
    if args[0] == "fetch":
        yield git / "FETCH_HEAD.lock"
        yield from (git / "refs/product-agent").rglob("*.lock")
    if args[0] == "update-ref":
        yield git / "HEAD.lock"
        head = (git / "HEAD").read_text().strip()
        if head.startswith("ref: refs/heads/") and ".." not in head:
            yield git / (head[5:] + ".lock")


def activity(root, stdout, stderr, progress):
    # A single large object can take minutes between Git's object-count updates.
    sizes = [os.fstat(stream.fileno()).st_size for stream in (stdout, stderr)]
    for files in ([progress], (root / ".git/objects/pack").glob("tmp_pack_*"),
                  (root / ".git/lfs/incomplete").glob("*")):
        total = 0
        for path in files:
            try:
                total += path.stat().st_size
            except FileNotFoundError:
                pass  # The transfer just renamed or removed the temporary file.
        sizes.append(total)
    return sizes


def run(command, root, env, data, args, index=None):
    before = {p for p in locks(root, args, index) if p.exists()}
    with tempfile.TemporaryDirectory(dir=root / ".git/product-agent") as tmp, \
            tempfile.TemporaryFile(dir=tmp) as stdin, tempfile.TemporaryFile(dir=tmp) as stdout, \
            tempfile.TemporaryFile(dir=tmp) as stderr:
        progress = Path(tmp) / "lfs-progress"
        env["GIT_LFS_PROGRESS"] = str(progress)
        stdin.write(data)
        stdin.seek(0)
        job = WindowsJob() if os.name == "nt" else None
        try:
            proc = subprocess.Popen(command, cwd=root, env=env, stdin=stdin, stdout=stdout,
                                    stderr=stderr, start_new_session=not job,
                                    creationflags=0x00000004 if job else 0)
            if job:
                job.start(proc)
            last = time.monotonic()
            previous = [0] * 5
            while True:
                try:
                    proc.wait(timeout=min(1, IDLE_SECONDS / 4))
                    break
                except subprocess.TimeoutExpired:
                    current = activity(root, stdout, stderr, progress)
                    if current != previous:
                        previous, last = current, time.monotonic()
                    elif time.monotonic() - last >= IDLE_SECONDS:
                        if job:
                            job.kill()
                        else:
                            os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait()
                        for path in set(locks(root, args, index)) - before:
                            if path.resolve() == path.absolute() and path.is_relative_to(root / ".git"):
                                path.unlink(missing_ok=True)
                        raise
            stdout.seek(0)
            return subprocess.CompletedProcess(command, proc.returncode, stdout.read())
        finally:
            if job:
                job.close()
