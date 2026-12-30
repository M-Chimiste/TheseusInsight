"""Exercise the real pgvector similarity SQL with a fake embedder.

The endpoint lazily imports SentenceTransformerInference inside the handler
(api/routers/papers.py), so monkeypatching the attribute on
theseus_insight.inference takes effect at call time.
"""
import json

EMB_DIM = 768


class FakeEmbedder:
    """Stands in for SentenceTransformerInference; returns a vector near axis 0."""

    def __init__(self, model_name, remote_code=False):
        self.model_name = model_name

    def invoke(self, text):
        vec = [0.0] * EMB_DIM
        vec[0] = 0.9
        vec[1] = 0.1
        return vec


def test_similarity_search_orders_by_cosine(client, seeded_data, db, monkeypatch):
    # The handler reads the embedding model name from the stored config.
    db.execute(
        """
        INSERT INTO settings (key, value) VALUES ('orchestration', %s)
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
        """,
        (json.dumps({"embedding_model": {"model_name": "fake-model"}}),),
    )

    import theseus_insight.inference as inference

    monkeypatch.setattr(inference, "SentenceTransformerInference", FakeEmbedder)

    resp = client.post(
        "/api/papers/similarity-search",
        json={"query_text": "transformers", "limit": 10, "similarity_threshold": 0.05},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    titles = [p["title"] for p in body["results"]]
    # Query vector is ~axis 0: Alpha (axis 0) ranks above Beta (axis 1);
    # Gamma has no embedding and must not appear.
    assert titles == ["Alpha Paper", "Beta Paper"]
    assert body["total_results"] == 2


def test_gemma_query_and_lazy_document_embedding_use_matching_roles(client, seeded_data, db, monkeypatch):
    import numpy as np
    from theseus_insight.inference.embeddings import Gemma2Inference, GEMMA_CONFIG
    from theseus_insight.services import search_service
    from theseus_insight.data_access.papers import PaperRepository

    config = dict(GEMMA_CONFIG)
    db.execute("INSERT INTO settings(key, value) VALUES ('orchestration', %s) ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value",
               (json.dumps({'embedding_model': config}),))
    db.execute("UPDATE papers SET embedding_model=%s WHERE embedding IS NOT NULL", (config['model_name'],))
    inputs = []
    class NativeModel:
        def encode(self, texts, **kwargs):
            inputs.extend(texts)
            assert kwargs['prompt'] == '' and kwargs['normalize_embeddings']
            vectors = np.zeros((len(texts), 768), dtype=np.float32)
            vectors[:, 0] = 1
            return vectors
    model = Gemma2Inference(config)
    model.worker_python = None
    model.model = NativeModel()
    monkeypatch.setattr(search_service, '_model', lambda config_json: model)
    response = client.post('/api/papers/similarity-search', json={'query_text': 'transformers', 'limit': 10, 'similarity_threshold': 0.05})
    assert response.status_code == 200, response.text
    assert inputs == ['task: search result | query: transformers']
    assert [paper['title'] for paper in response.json()['results']] == ['Alpha Paper']
    response = client.post('/api/papers/3/update-embedding')
    assert response.status_code == 200, response.text
    assert inputs[-1] == 'title: Gamma Paper | text: Survey of obsolete techniques.'
    row = db.execute('SELECT embedding_model, vector_dims(embedding) AS dimensions FROM papers WHERE id=3').fetchone()
    assert row == {'embedding_model': config['model_name'], 'dimensions': 768}
    # Every vector comparison filters to the same model, including mind-maps.
    db.execute("UPDATE papers SET embedding_model='older-model' WHERE id=3")
    assert PaperRepository.find_similar_mindmap(1, similarity_threshold=0.05) == []
