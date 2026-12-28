"""Role-aware embeddings with a shared, optional isolated Gemma 2 runtime."""
from __future__ import annotations

import atexit
from collections import OrderedDict
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import threading

from . import gemma_runtime

GEMMA_MODEL = gemma_runtime.MODEL
GEMMA_REVISION = "914f7f89142e33e77833254d9c9b90c3cef7303b"
DEFAULT_EMBEDDING_CONFIG = {
    "model_name": "Alibaba-NLP/gte-modernbert-base", "model_type": "sentence-transformers",
    "trust_remote_code": True,
}
GEMMA_CONFIG = {
    "model_name": GEMMA_MODEL, "model_type": "sentence-transformers", "trust_remote_code": False,
    "revision": GEMMA_REVISION, "max_seq_length": 8192, "device": "auto", "dtype": "auto",
}
_cache = OrderedDict()
_cache_lock = threading.RLock()


def document_text(text, title=None):
    return f"title: {title.strip() if isinstance(title, str) and title.strip() else 'none'} | text: {text}"


def query_text(text):
    return f"task: search result | query: {text}"


class EmbeddingWorker:
    def __init__(self, python, config, timeout=600):
        self.timeout = timeout
        self.responses = queue.Queue()
        self.process = subprocess.Popen([python, "-u", str(Path(gemma_runtime.__file__).resolve())],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
        # A dedicated reader enforces a timeout even if a broken child writes a
        # partial line. Model logs go to stderr, which is inherited by the app.
        def read(stream, responses):
            try:
                for line in stream:
                    responses.put(line)
            finally:
                responses.put(None)
        self.reader = threading.Thread(target=read, args=(self.process.stdout, self.responses), daemon=True)
        self.reader.start()
        try:
            if not self.request({"action": "load", "config": config}).get("ready"):
                raise RuntimeError("Gemma worker did not become ready.")
        except BaseException:
            self.close()
            raise

    def request(self, request):
        try:
            self.process.stdin.write(json.dumps(request, allow_nan=False) + "\n")
            self.process.stdin.flush()
            line = self.responses.get(timeout=self.timeout)
            if line is None:
                raise RuntimeError("Gemma worker exited; inspect its error output.")
            response = json.loads(line)
            if "error" in response:
                raise RuntimeError(response["error"])
            return response
        except queue.Empty:
            self.close()
            raise TimeoutError("Gemma embedding worker timed out.") from None
        except (BrokenPipeError, OSError, json.JSONDecodeError):
            self.close()
            raise RuntimeError("Gemma worker protocol failed; inspect its error output.") from None

    def close(self):
        # EOF lets the worker release model resources before we force a shutdown.
        try:
            self.process.stdin.close()
        except BrokenPipeError:
            pass
        if self.process.poll() is None:
            try:
                self.process.wait(timeout=min(3, self.timeout))
            except subprocess.TimeoutExpired:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)
        self.reader.join(timeout=1)
        self.process.stdout.close()


class Gemma2Inference:
    model_name = GEMMA_MODEL

    def __init__(self, config):
        self.config = config
        self.lock = threading.RLock()
        self.model = None
        self.worker = None
        self.worker_python = os.getenv("GEMMA2_PYTHON")
        if not self.worker_python:
            local_python = Path(__file__).resolve().parents[2] / ".venv-gemma2" / "bin" / "python"
            if local_python.exists():
                self.worker_python = str(local_python)
        self.timeout = float(os.getenv("GEMMA2_TIMEOUT_SECONDS", "600"))

    def close(self):
        with self.lock:
            if self.worker:
                self.worker.close()
                self.worker = None
            self.model = None

    def _encode(self, texts, **kwargs):
        import numpy as np
        batch_size = min(int(kwargs.get("batch_size", 32)), 32)
        if batch_size < 1:
            raise ValueError("Embedding batch size must be positive.")
        vectors = []
        with self.lock:
            if self.worker and self.worker.process.poll() is not None:
                self.worker.close()
                self.worker = None
            if self.worker_python and self.worker is None:
                self.worker = EmbeddingWorker(self.worker_python, self.config, self.timeout)
            elif not self.worker_python and self.model is None:
                self.model = gemma_runtime.load_model(self.config)
            for start in range(0, len(texts), batch_size):
                batch = texts[start:start + batch_size]
                if self.worker:
                    response = self.worker.request({"action": "encode", "texts": batch, "batch_size": batch_size})
                    vectors.extend(gemma_runtime.validate_vectors(response["vectors"], len(batch)))
                else:
                    vectors.extend(gemma_runtime.encode(self.model, batch, batch_size))
        if kwargs.get("to_list", False):
            return vectors
        return np.asarray(vectors, dtype=np.float32).reshape((-1, gemma_runtime.DIMENSIONS))

    def embed_query(self, text, **kwargs):
        single = isinstance(text, str)
        texts = [text] if single else list(text)
        result = self._encode([query_text(value) for value in texts], **kwargs)
        return result[0] if single else result

    def embed_documents(self, texts, titles=None, **kwargs):
        texts = list(texts)
        titles = list(titles) if titles is not None else [None] * len(texts)
        if len(titles) != len(texts):
            raise ValueError("Document/title counts differ.")
        return self._encode([document_text(text, title) for text, title in zip(texts, titles)], **kwargs)

    def embed_document(self, text, title=None, **kwargs):
        return self.embed_documents([text], [title], **kwargs)[0]

    def invoke(self, text, **kwargs):
        # Keep document semantics for callers that use invoke. Query and interest writers use
        # embed_query explicitly so that the two roles cannot be confused.
        if isinstance(text, str):
            return self.embed_document(text, **kwargs)
        return self.embed_documents(text, **kwargs)


def create_embedding_model(config):
    config = {key: value for key, value in config.items() if value is not None}
    if not config:
        config = DEFAULT_EMBEDDING_CONFIG.copy()
    model_name = config["model_name"]
    provider = config.get("model_type", config.get("provider", "sentence-transformers")).lower()
    if model_name == GEMMA_MODEL:
        config = {**GEMMA_CONFIG, **config}
        if provider not in ("sentence-transformers", "sentence-transformer"):
            raise ValueError("EmbeddingGemma 2 requires the sentence-transformers provider.")
        if not re.fullmatch(r"[0-9a-f]{40}", config.get("revision", "")):
            raise ValueError("Gemma requires a pinned 40-character model revision.")
        settings = {"model_name": model_name, "revision": config["revision"],
                    "max_seq_length": config.get("max_seq_length", 8192), "device": config.get("device", "auto"),
                    "dtype": config.get("dtype", "auto")}
        key = json.dumps(settings, sort_keys=True)
        with _cache_lock:
            if key not in _cache:
                _cache[key] = Gemma2Inference(settings)
            _cache.move_to_end(key)
            while len(_cache) > 2:
                _, old_model = _cache.popitem(last=False)
                old_model.close()
            return _cache[key]
    if provider in ("sentence-transformers", "sentence-transformer"):
        from . import SentenceTransformerInference
        kwargs = {"remote_code": config.get("trust_remote_code", config.get("remote_code", False))}
        if config.get("device") and config["device"] != "auto":
            kwargs["device"] = config["device"]
        return SentenceTransformerInference(model_name, **kwargs)
    from LLMFactory import LLMModelFactory
    if provider == "ollama-embed":
        return LLMModelFactory.create_model(provider, model_name=model_name,
                                            url=config.get("url") or config.get("host"))
    kwargs = {key: config[key] for key in ("host", "url", "device") if key in config}
    return LLMModelFactory.create_model(provider, model_name=model_name, **kwargs)


def embed_query(model, text, **kwargs):
    return model.embed_query(text, **kwargs) if hasattr(model, "embed_query") else model.invoke(text, **kwargs)


def embed_document(model, text, title=None, **kwargs):
    return model.embed_document(text, title, **kwargs) if hasattr(model, "embed_document") else model.invoke(text, **kwargs)


def embed_documents(model, texts, titles=None, **kwargs):
    return model.embed_documents(texts, titles, **kwargs) if hasattr(model, "embed_documents") else model.invoke(texts, **kwargs)


def close_embedding_models():
    with _cache_lock:
        for model in _cache.values():
            model.close()
        _cache.clear()


atexit.register(close_embedding_models)
