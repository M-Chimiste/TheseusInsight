"""Embedding role, process isolation, and streaming coverage regression checks."""
import json
from pathlib import Path
import subprocess
import sys

import numpy as np
import pytest

from theseus_insight.inference import embeddings
from theseus_insight.inference import gemma_runtime


class FakeModel:
    def __init__(self):
        self.inputs = []
        self.batches = []

    def encode(self, texts, **kwargs):
        assert kwargs['prompt'] == '' and kwargs['normalize_embeddings']
        self.inputs.extend(texts)
        self.batches.append(len(texts))
        vectors = np.zeros((len(texts), 768), dtype=np.float32)
        vectors[:, 0] = 1
        return vectors


@pytest.fixture
def native_model(monkeypatch):
    fake = FakeModel()
    monkeypatch.setattr(gemma_runtime, 'load_model', lambda config: fake)
    model = embeddings.Gemma2Inference(dict(embeddings.GEMMA_CONFIG))
    model.worker_python = None
    return model, fake


def test_queries_documents_and_interests_use_distinct_prompts(native_model):
    model, fake = native_model
    assert model.embed_query('graph learning').shape == (768,)
    assert model.embed_document('abstract', '  Paper title  ', to_list=True)[0] == 1
    assert model.embed_document('full PDF').shape == (768,)
    assert fake.inputs == ['task: search result | query: graph learning',
                           'title: Paper title | text: abstract', 'title: none | text: full PDF']
    with pytest.raises(ValueError, match='counts differ'):
        model.embed_documents(['a', 'b'], ['one title'])


def test_large_calls_remain_bounded_and_nonfinite_vectors_fail_before_writes(native_model):
    model, fake = native_model
    assert model.embed_documents(['abstract'] * 65, batch_size=1024).shape == (65, 768)
    assert fake.batches == [32, 32, 1]
    fake.encode = lambda *a, **k: [[float('nan')] + [0] * 767]
    with pytest.raises(ValueError, match='finite'):
        model.embed_query('query')


def test_factory_caches_pinned_gemma_and_preserves_legacy_provider(monkeypatch):
    import theseus_insight.inference as inference
    embeddings.close_embedding_models()
    config = dict(embeddings.GEMMA_CONFIG)
    assert embeddings.create_embedding_model(config) is embeddings.create_embedding_model(config)
    with pytest.raises(ValueError, match='pinned'):
        embeddings.create_embedding_model({**config, 'revision': 'main'})
    with pytest.raises(ValueError, match='provider'):
        embeddings.create_embedding_model({**config, 'model_type': 'ollama-embed'})
    calls = []
    monkeypatch.setattr(inference, 'SentenceTransformerInference', lambda *a, **k: calls.append((a, k)) or FakeModel())
    embeddings.create_embedding_model({'model_name': 'legacy-model', 'trust_remote_code': True})
    assert calls == [(('legacy-model',), {'remote_code': True})]
    embeddings.close_embedding_models()


def test_new_installs_keep_existing_default_and_gemma_is_opt_in(monkeypatch):
    from theseus_insight.api.models import EmbeddingModelConfig
    config = json.loads((Path(__file__).parents[2] / 'config/orchestration.json').read_text())['embedding_model']
    assert all(config[k] == v for k, v in embeddings.DEFAULT_EMBEDDING_CONFIG.items())
    monkeypatch.setenv("GEMMA2_PYTHON", "/server/worker/python")
    requested = {"model_name": embeddings.GEMMA_MODEL, "model_type": "sentence-transformers",
                 "worker_python": "/client/supplied/path"}
    assert "worker_python" not in EmbeddingModelConfig(**requested).model_dump()
    embeddings.close_embedding_models()
    try:
        model = embeddings.create_embedding_model(requested)
        assert model.config["revision"] == embeddings.GEMMA_REVISION
        assert model.config["max_seq_length"] == 8192
        assert model.worker_python == "/server/worker/python"
    finally:
        embeddings.close_embedding_models()


def test_worker_protocol_cleanup_and_errors_without_loading_real_weights(tmp_path, monkeypatch):
    fake_worker = tmp_path / 'worker.py'
    fake_worker.write_text('''import json, sys
for line in sys.stdin:
    request = json.loads(line)
    if request['action'] == 'load':
        response = {'ready': True}
    elif request['texts'] == ['error']:
        response = {'error': 'simulated inference error'}
    else:
        response = {'vectors': [[1.0] + [0.0] * 767 for text in request['texts']]}
    print(json.dumps(response), flush=True)
''')
    popen = subprocess.Popen
    commands = []
    def launch(command, **kwargs):
        commands.append(command)
        return popen([sys.executable, '-u', str(fake_worker)], **kwargs)
    monkeypatch.setattr(embeddings.subprocess, 'Popen', launch)
    worker = embeddings.EmbeddingWorker(sys.executable, embeddings.GEMMA_CONFIG, timeout=5)
    try:
        response = worker.request({'action': 'encode', 'texts': ['query'], 'batch_size': 1})
        assert gemma_runtime.validate_vectors(response['vectors'], 1)[0][0] == 1
        with pytest.raises(RuntimeError, match='simulated inference error'):
            worker.request({'action': 'encode', 'texts': ['error'], 'batch_size': 1})
        assert commands[0][0] == sys.executable and commands[0][2].endswith('gemma_runtime.py')
    finally:
        worker.close()
    assert worker.process.poll() is not None


def test_worker_timeout_terminates_child(tmp_path, monkeypatch):
    child = tmp_path / 'hang.py'
    child.write_text('import sys, time\nsys.stdin.readline()\ntime.sleep(30)\n')
    popen = subprocess.Popen
    processes = []
    def launch(command, **kwargs):
        process = popen([sys.executable, '-u', str(child)], **kwargs)
        processes.append(process)
        return process
    monkeypatch.setattr(embeddings.subprocess, 'Popen', launch)
    with pytest.raises(TimeoutError, match='timed out'):
        embeddings.EmbeddingWorker(sys.executable, embeddings.GEMMA_CONFIG, timeout=0.1)
    assert processes[0].poll() is not None


async def test_streaming_backfill_does_not_skip_shrinking_pending_rows(native_model, tmp_path, monkeypatch):
    from theseus_insight.services.embedding_service import StreamingEmbeddingService, EmbeddingServiceConfig, PaperRepository
    model, fake = native_model
    pending = [{'id': i, 'title': f'Title {i}', 'abstract': f'Abstract {i}'} for i in range(1, 6)]
    written = []
    monkeypatch.setattr(PaperRepository, 'count_papers_missing_embeddings_in_date_range', lambda **kwargs: len(pending))
    def fetch(**kwargs):
        assert kwargs['offset'] == 0
        return pending[:kwargs['limit']]
    def write(rows, embedding_model):
        assert embedding_model == embeddings.GEMMA_MODEL
        ids = {row[0] for row in rows}
        written.extend(row[0] for row in rows)
        pending[:] = [row for row in pending if row['id'] not in ids]
    monkeypatch.setattr(PaperRepository, 'get_papers_missing_embeddings_in_date_range_paginated', fetch)
    monkeypatch.setattr(PaperRepository, 'bulk_update_embeddings', write)
    service = StreamingEmbeddingService(EmbeddingServiceConfig(model_name=embeddings.GEMMA_MODEL, chunk_size=2, gpu_batch_size=2,
        db_flush_interval=1000, checkpoint_dir=str(tmp_path), auto_tune_batch_size=False))
    service.embedding_model = model
    service._load_embedding_model = lambda: model
    stats = await service.embed_all_missing_papers()
    assert stats['papers_embedded'] == 5 and written == [1, 2, 3, 4, 5] and not pending
    assert fake.inputs == [f'title: Title {i} | text: Abstract {i}' for i in range(1, 6)]


def test_embedding_settings_preserve_revision_and_reject_float16():
    from theseus_insight.api.models import EmbeddingModelConfig
    config = EmbeddingModelConfig(**embeddings.GEMMA_CONFIG)
    assert config.model_dump()['revision'] == embeddings.GEMMA_REVISION
    with pytest.raises(ValueError):
        EmbeddingModelConfig(**{**embeddings.GEMMA_CONFIG, 'dtype': 'float16'})


def test_legacy_providers_keep_their_own_input_format_and_host(monkeypatch):
    from LLMFactory import LLMModelFactory
    from unittest.mock import Mock
    model = Mock(spec=['invoke'])
    factory = Mock(return_value=model)
    monkeypatch.setattr(LLMModelFactory, 'create_model', factory)
    selected = embeddings.create_embedding_model({
        'model_type': 'ollama-embed', 'model_name': 'legacy', 'host': 'http://localhost:11434',
    })
    factory.assert_called_once_with('ollama-embed', model_name='legacy', url='http://localhost:11434')
    embeddings.embed_query(selected, 'query')
    model.invoke.assert_called_once_with('query')
    embeddings.embed_documents(selected, ['abstract'], ['title'])
    model.invoke.assert_called_with(['abstract'])


async def test_resume_checks_revision_before_loading_and_clears_done_checkpoint(tmp_path, monkeypatch):
    from uuid import uuid4
    from theseus_insight.services.embedding_service import EmbeddingServiceConfig, StreamingEmbeddingService, PaperRepository
    job_id = uuid4()
    config = EmbeddingServiceConfig(model_name=embeddings.GEMMA_MODEL, checkpoint_dir=str(tmp_path),
                                    model_config={**embeddings.GEMMA_CONFIG, 'revision': 'a' * 40}, verbose=False)
    service = StreamingEmbeddingService(config)
    service.checkpoint_manager.save(job_id, 'embed_date_range',
        {'model_name': embeddings.GEMMA_MODEL, 'model_config': embeddings.GEMMA_CONFIG},
        {'offset': 5, 'processed_papers': 5, 'total_papers': 5}, {})
    monkeypatch.setattr(service, '_load_embedding_model', lambda: pytest.fail('unnecessary model load'))
    monkeypatch.setattr(PaperRepository, 'count_papers_missing_embeddings_in_date_range', lambda **kwargs: 0)
    with pytest.raises(ValueError, match='configuration changed'):
        await service.resume_from_checkpoint(job_id)
    assert service.checkpoint_manager.load(job_id) is not None
    config.model_config = {'model_name': embeddings.GEMMA_MODEL, 'revision': None, 'device': 'cpu'}
    result = await service.resume_from_checkpoint(job_id)
    assert result['papers_embedded'] == result['total_papers'] == 5
    assert service.checkpoint_manager.load(job_id) is None
