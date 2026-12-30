import asyncio
import json
from unittest.mock import Mock

import pytest

from theseus_insight.data_access.runtime import _claim_or_cancel
from theseus_insight.pipeline.checkpoints import CheckpointAdapter
from theseus_insight.pipeline.checkpoint_files import (
    CheckpointFilesRemoved, check_checkpoint_files, recovery_checkpoint_status, watch_checkpoint_files,
)


@pytest.mark.parametrize(("handler", "stage", "manifest", "expected"), [
    ("newsletter", None, True, "missing"),
    ("newsletter", "papers_downloaded", True, "ready"),
    ("custom_newsletter", "brief_paper1", True, "ready"),
    ("profile_newsletter", "newsletter_editorial", True, "ready"),
    ("newsletter", "papers_downloaded", False, "review"),
    ("bulk_embed", "papers_embedded", False, "ready"),
    ("profile_aware_ingest", "papers_stored", False, "ready"),
    ("star-map", "papers_embedded", True, "missing"),
    ("podcast", "papers_downloaded", True, "missing"),
])
def test_recovery_checks_task_specific_files(tmp_path, monkeypatch, handler, stage, manifest, expected):
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "data/checkpoints/run"
    directory.mkdir(parents=True)
    CheckpointAdapter(str(directory.parent / "other")).save("papers_downloaded", [1])
    (directory / "papers_ranked_checkpoint.pkl").touch()
    if stage:
        CheckpointAdapter(str(directory)).save(stage, [1])
    if manifest:
        (directory / "manifest.json").write_text(json.dumps({"version": 1, "config_hash": "test"}))
    assert recovery_checkpoint_status(None, "run", handler) == expected


@pytest.mark.parametrize(("dispatch", "old", "task_status", "expect_abort"), [
    ("pending", False, "pending", False),
    ("pending", True, "pending", True),
    ("leased", False, "processing", True),
    ("leased", True, "completed", False),
])
def test_claim_checks_checkpoint_before_starting_handler(tmp_path, monkeypatch, dispatch, old, task_status, expect_abort):
    from contextlib import nullcontext
    from theseus_insight.data_access import runtime

    monkeypatch.chdir(tmp_path)
    conn = Mock()
    conn.transaction.return_value = nullcontext()
    claimed = {"task_id": "run", "owner": "replacement"}
    conn.execute.return_value.fetchone.side_effect = [
        {"handler": "custom_newsletter", "status": dispatch, "old_pending": old, "task_status": task_status,
         "current_step": None},
        claimed,
    ]
    abort = Mock()
    monkeypatch.setattr(runtime, "close_dispatch", abort)
    result = _claim_or_cancel(conn, "run", "replacement")
    if expect_abort:
        assert result is None
        abort.assert_called_once()
        assert "no checkpoint file" in abort.call_args.args[2]
    else:
        assert result == claimed
        abort.assert_not_called()


async def test_removing_files_stops_live_thread_before_db_fallback_write_or_email(tmp_path, monkeypatch):
    from theseus_insight.communication.communication import GmailCommunication
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "data/checkpoints/run"
    with watch_checkpoint_files("run", "newsletter", required=False):
        adapter = CheckpointAdapter(str(directory))
        adapter.checkpoint_manager = Mock()
        adapter.job_id = "job"
        await asyncio.to_thread(adapter.save, "papers_downloaded", [1])
        (directory / "manifest.json").write_text('{"version":1,"config_hash":"test"}')
        (directory / "papers_downloaded_checkpoint.pkl").unlink()
        with pytest.raises(CheckpointFilesRemoved):
            await adapter.load_async("papers_downloaded")
        adapter.checkpoint_manager.get_latest_checkpoint.assert_not_called()
        with pytest.raises(CheckpointFilesRemoved):
            await asyncio.to_thread(adapter.save, "papers_ranked", [1])
        with pytest.raises(CheckpointFilesRemoved):
            await asyncio.to_thread(GmailCommunication.send_error_notification, None, "error")
        with pytest.raises(CheckpointFilesRemoved):
            await asyncio.to_thread(GmailCommunication.send_email, None)
        assert not list(directory.glob("*_checkpoint.pkl"))


def test_partial_deletion_and_successful_cleanup(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "data/checkpoints/run"
    with watch_checkpoint_files("run", "bulk_embed", required=False):
        adapter = CheckpointAdapter(str(directory))
        adapter.save("papers_downloaded", [1])
        adapter.save("papers_embedded", [2])
        (directory / "papers_downloaded_checkpoint.pkl").unlink()
        check_checkpoint_files()
        adapter.cleanup()
        check_checkpoint_files()


async def test_worker_closes_live_dispatch_after_file_deletion(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from theseus_insight.api import tasks
    from theseus_insight.data_access.runtime import DispatchRepository

    monkeypatch.chdir(tmp_path)
    manager = tasks.TaskManager()
    async def handler(task_id):
        def run_pipeline():
            directory = tmp_path / "data/checkpoints" / task_id
            adapter = CheckpointAdapter(str(directory))
            adapter.save("papers_downloaded", [1])
            (directory / "papers_downloaded_checkpoint.pkl").unlink()
            adapter.load("papers_downloaded")
        await asyncio.to_thread(run_pipeline)

    async def record(*args, **kwargs):
        pass

    def cancel(task_id, owner, reason):
        assert task_id == "run" and owner == manager.owner and "files were removed" in reason
        manager._stopping = True

    manager._handlers["newsletter"] = handler
    monkeypatch.setattr(tasks, "record_async", record)
    monkeypatch.setattr(tasks.TaskRepository, "get_task", lambda tid: {"status": "pending"})
    monkeypatch.setattr(DispatchRepository, "candidates", lambda queue: ["run"])
    monkeypatch.setattr(DispatchRepository, "claim", lambda *args: nullcontext({
        "handler": "newsletter", "requires_checkpoint": False, "attempts": 1,
    }))
    monkeypatch.setattr(DispatchRepository, "cancel_owned", cancel)
    finish = Mock()
    monkeypatch.setattr(DispatchRepository, "finish", finish)
    await asyncio.wait_for(manager._worker("general"), timeout=5)
    finish.assert_not_called()
    assert not manager._abandoned_claims
