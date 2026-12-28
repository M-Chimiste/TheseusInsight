import asyncio
import uuid
import pytest
from theseus_insight.data_access import TaskRepository
from theseus_insight.data_access.runtime import DispatchRepository, DeliveryRepository


def create(handler='newsletter'):
    task_id = str(uuid.uuid4())
    TaskRepository.insert_task(task_id, handler, 'pending', {})
    DispatchRepository.enqueue(task_id, handler, 'general')
    return task_id


def test_expired_lease_cannot_steal_live_lock(empty_db, tmp_path, monkeypatch):
    from theseus_insight.pipeline.checkpoints import CheckpointAdapter
    monkeypatch.chdir(tmp_path)
    task_id = create()
    with DispatchRepository.claim(task_id, 'first') as first:
        assert first['attempts'] == 1
        empty_db.execute("UPDATE task_dispatch SET lease_until=now()-interval '1 minute' WHERE task_id=%s", (task_id,))
        with DispatchRepository.claim(task_id, 'second') as other:
            assert other is None
        assert TaskRepository.get_task(task_id)['status'] == 'pending'
        directory = tmp_path / "data" / "checkpoints" / task_id
        CheckpointAdapter(str(directory)).save("papers_downloaded", [1])
        (directory / "manifest.json").write_text('{"version":1,"config_hash":"test"}')
    with DispatchRepository.claim(task_id, 'second') as recovered:
        assert recovered['attempts'] == 2
        DispatchRepository.finish(task_id, 'second')
    assert task_id not in DispatchRepository.candidates('general')


def test_stale_dispatch_without_progress_is_canceled_once(empty_db, tmp_path, monkeypatch):
    import json
    monkeypatch.chdir(tmp_path)
    task_id, other = create(), create()
    job_id = empty_db.execute("""
        INSERT INTO processing_jobs(job_type,status,configuration) VALUES ('newsletter_generation','running',%s)
        RETURNING id
    """, (json.dumps({"task_id": task_id}),)).fetchone()["id"]
    directory = tmp_path / "data" / "checkpoints" / task_id
    directory.mkdir(parents=True)
    (directory / "manifest.json").write_text(json.dumps({"version": 1, "config_hash": "test", "job_id": str(job_id)}))
    with DispatchRepository.claim(task_id, 'first') as fresh:
        assert fresh['attempts'] == 1
    empty_db.execute("UPDATE task_dispatch SET lease_until=now()-interval '1 minute' WHERE task_id=%s", (task_id,))
    for _ in range(2):
        with DispatchRepository.claim(task_id, 'replacement') as recovered:
            assert recovered is None
    task = TaskRepository.get_task(task_id)
    assert (task['status'], task['current_step']) == ('failed', 'aborted')
    assert 'no checkpoint file' in task['message']
    assert empty_db.execute("SELECT status, attempts, owner, lease_until FROM task_dispatch WHERE task_id=%s",
                            (task_id,)).fetchone() == {'status':'done', 'attempts':1, 'owner':None, 'lease_until':None}
    assert empty_db.execute("SELECT status FROM processing_jobs WHERE id=%s", (job_id,)).fetchone()['status'] == 'cancelled'
    assert empty_db.execute("SELECT count(*) AS n FROM task_stage_events WHERE task_id=%s AND status='aborted'",
                            (task_id,)).fetchone()['n'] == 1
    assert DispatchRepository.candidates('general') == [other]


@pytest.mark.parametrize("handler", ["visualizer", "bulk_embed", "profile_aware_ingest"])
def test_slow_queue_does_not_cancel_unstarted_work(empty_db, handler):
    task_id = create(handler)
    empty_db.execute("UPDATE task_dispatch SET updated_at=now()-interval '5 hours' WHERE task_id=%s", (task_id,))
    with DispatchRepository.claim(task_id, 'worker') as fresh:
        assert fresh['attempts'] == 1
        assert not fresh['requires_checkpoint']


def test_interrupted_star_map_can_recompute_without_stage_files(empty_db):
    task_id = create('star-map')
    empty_db.execute("UPDATE task_dispatch SET status='leased', attempts=1, lease_until=now()-interval '1 minute' WHERE task_id=%s", (task_id,))
    with DispatchRepository.claim(task_id, 'worker') as resumed:
        assert resumed['attempts'] == 2
        assert not resumed['requires_checkpoint']


def test_stale_newsletter_requires_fresh_submission(empty_db, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    task_id = create('newsletter')
    empty_db.execute("UPDATE task_dispatch SET updated_at=now()-interval '5 hours' WHERE task_id=%s", (task_id,))
    with DispatchRepository.claim(task_id, 'worker') as stale:
        assert stale is None
    assert 'four hours' in TaskRepository.get_task(task_id)['message']
    with pytest.raises(ValueError, match="Start a new run"):
        DispatchRepository.retry(task_id)


def test_database_stage_cannot_resurrect_newsletter_without_checkpoint_files(empty_db, tmp_path, monkeypatch):
    import json
    import pytest
    monkeypatch.chdir(tmp_path)
    task_id = create('custom_newsletter')
    job_id = empty_db.execute("""
        INSERT INTO processing_jobs(job_type,status,configuration) VALUES ('newsletter_generation','running',%s)
        RETURNING id
    """, (json.dumps({"task_id": task_id}),)).fetchone()['id']
    empty_db.execute("""INSERT INTO processing_checkpoints(job_id, checkpoint_type, checkpoint_data)
                        VALUES (%s,'newsletter_editorial','{}')""", (job_id,))
    directory = tmp_path / "data" / "checkpoints" / task_id
    directory.mkdir(parents=True)
    (directory / "manifest.json").write_text(json.dumps({"version": 1, "config_hash": "test", "job_id": str(job_id)}))
    empty_db.execute("UPDATE task_dispatch SET status='leased', lease_until=now()-interval '1 minute',attempts=1 WHERE task_id=%s",
                     (task_id,))
    with DispatchRepository.claim(task_id, 'replacement') as recovered:
        assert recovered is None
    assert TaskRepository.get_task(task_id)['current_step'] == 'aborted'
    with pytest.raises(ValueError, match="Start a new run"):
        DispatchRepository.retry(task_id)


def test_stop_only_selected_orphaned_newsletter(empty_db):
    from scripts.stop_stale_newsletter import stop_run

    stale, other = create(), create()
    with DispatchRepository.claim(stale, 'first'):
        assert 'worker is executing' in stop_run(empty_db, stale)
        assert TaskRepository.get_task(stale)['status'] == 'pending'
    assert 'Stopped' in stop_run(empty_db, stale)
    assert TaskRepository.get_task(stale)['current_step'] == 'aborted'
    assert empty_db.execute("SELECT status, owner, lease_until FROM task_dispatch WHERE task_id=%s",
                            (stale,)).fetchone() == {'status': 'done', 'owner': None, 'lease_until': None}
    assert DispatchRepository.candidates('general') == [other]
    assert 'no longer queued' in stop_run(empty_db, stale)


def test_delivery_requires_explicit_resolution_after_interruption(empty_db):
    task_id = create()
    assert DeliveryRepository.begin(task_id, task_id)
    with pytest.raises(RuntimeError, match='uncertain'):
        DeliveryRepository.begin(task_id, task_id)
    DeliveryRepository.finish(task_id, 'sent')
    assert not DeliveryRepository.begin(task_id, task_id)


async def test_dispatch_survives_manager_recreation(empty_db, monkeypatch):
    from theseus_insight.api.tasks import TaskManager, TaskStatus
    from theseus_insight.api.task_handlers import HANDLERS
    task_id = create()
    calls = []
    async def fake(manager, tid):
        calls.append(tid)
        await manager.update_task_status(tid, TaskStatus.COMPLETED)
    monkeypatch.setitem(HANDLERS, 'newsletter', fake)
    manager = TaskManager()
    assert calls == []
    await manager.start_worker()
    try:
        for _ in range(50):
            if calls:
                break
            await asyncio.sleep(.1)
    finally:
        await manager.stop_worker()
    assert calls == [task_id]
    assert TaskRepository.get_task(task_id)['status'] == 'completed'


def test_hybrid_retains_keyword_only_matches(seeded_data, db):
    from theseus_insight.data_access import PaperRepository
    class Model:
        def invoke(self, query):
            return [1.] + [0.] * 767
    result = PaperRepository.hybrid_search('obsolete', Model(), embedding_model_name='fake-model')
    assert 3 in [paper['id'] for paper in result['items']]
    assert result['count_scope'] == 'retrieved_candidates'
    other_model = PaperRepository.hybrid_search('nonexistent', Model(), embedding_model_name='different-model')
    assert other_model['items'] == []


def test_hybrid_profile_filters_apply_to_both_branches(seeded_data):
    from theseus_insight.data_access import PaperRepository
    result = PaperRepository.hybrid_search('graph', None, semantic_weight=0, keyword_weight=1,
        profile_ids=[seeded_data['test_profile_id']], min_profile_score=7)
    assert result['items'] == []
    result = PaperRepository.hybrid_search('transformers', None, semantic_weight=0, keyword_weight=1,
        profile_ids=[seeded_data['test_profile_id']], min_profile_score=7)
    assert [p['id'] for p in result['items']] == [1]
    assert result['items'][0]['profile_score'] == 8


def test_keyword_only_api_accepts_missing_embeddings(client, seeded_data, db, monkeypatch):
    from theseus_insight.api.routers import papers
    from theseus_insight.data_access import SettingsRepository
    import json
    db.execute("UPDATE papers SET embedding_model=NULL WHERE id=3")
    SettingsRepository.set('orchestration', json.dumps({'embedding_model': {'model_name': 'fake-model'}}))
    def forbidden(*args):
        raise AssertionError('Keyword-only search must not initialize an embedding model')
    monkeypatch.setattr(papers, 'get_search_model', forbidden)
    response = client.post('/api/papers/hybrid-search', json={'query_text': 'obsolete', 'semantic_weight': 0, 'keyword_weight': 1})
    assert response.status_code == 200
    assert response.json()['results'][0]['id'] == 3
