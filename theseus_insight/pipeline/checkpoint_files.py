"""File checkpoint ownership for durable pipeline tasks, including their worker threads."""
import asyncio
import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID


NEWSLETTERS = {"newsletter", "custom_newsletter", "profile_newsletter"}
FILE_HANDLERS = NEWSLETTERS | {"bulk_embed", "profile_aware_ingest"}


class CheckpointFilesRemoved(asyncio.CancelledError):
    """A cooperative stop, distinct from worker shutdown or a pipeline failure."""


def has_stage_file(directory):
    try:
        with os.scandir(directory) as files:
            for entry in files:
                if entry.name.endswith("_checkpoint.pkl"):
                    try:
                        if entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_size > 0:
                            return True
                    except FileNotFoundError:
                        continue
    except (FileNotFoundError, NotADirectoryError):
        pass
    return False


def recovery_checkpoint_status(conn, task_id, handler):
    if handler not in FILE_HANDLERS or Path(task_id).name != task_id or task_id in {"", ".", ".."}:
        return "missing"
    directory = Path("data/checkpoints") / task_id
    if not has_stage_file(directory):
        return "missing"
    if handler not in NEWSLETTERS:
        return "ready"
    try:
        manifest = json.loads((directory / "manifest.json").read_text())
        if not isinstance(manifest, dict) or manifest.get("version") != 1 or not manifest.get("config_hash"):
            return "review"
        if manifest.get("job_id") is None:
            return "ready"
        job_id = UUID(str(manifest["job_id"]))
    except (FileNotFoundError, ValueError):
        return "review"
    job = conn.execute("""SELECT id FROM processing_jobs WHERE id=%s AND job_type='newsletter_generation'
                          AND configuration->>'task_id'=%s""", (job_id, task_id)).fetchone()
    return "ready" if job else "review"


@dataclass
class _FileWatch:
    directory: Path
    required: bool


_watch = ContextVar("task_checkpoint_files", default=None)


@contextmanager
def watch_checkpoint_files(task_id, handler, *, required):
    if handler not in FILE_HANDLERS:
        yield
        return
    directory = Path("data/checkpoints", task_id).absolute()
    token = _watch.set(_FileWatch(directory, required or has_stage_file(directory)))
    try:
        check_checkpoint_files()
        yield
    finally:
        _watch.reset(token)


def current_file_watch(directory):
    watch = _watch.get()
    if watch and watch.directory == Path(directory).absolute():
        return watch
    return None


def check_checkpoint_files():
    watch = _watch.get()
    if watch and watch.required and not has_stage_file(watch.directory):
        raise CheckpointFilesRemoved("Automatically canceled because the task's checkpoint files were removed.")


def monitor_progress(callback):
    if callback is None or _watch.get() is None:
        return callback

    def report(*args, **kwargs):
        check_checkpoint_files()
        return callback(*args, **kwargs)

    return report
