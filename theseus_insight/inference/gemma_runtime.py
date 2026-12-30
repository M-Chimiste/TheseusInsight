"""Standalone Gemma runtime, also executable in an isolated Python environment.

No application imports: loading this by path leaves Docling's dependencies in the
parent process. Standard output is reserved for the local JSON-lines protocol.
"""
from __future__ import annotations

import contextlib
import json
import math
import sys
from importlib.metadata import version

MODEL = "google/embeddinggemma-2"
DIMENSIONS = 768


def load_model(config):
    from packaging.version import Version
    for package, minimum in (("sentence-transformers", "6.1.0"), ("transformers", "5.19.0")):
        if Version(version(package)) < Version(minimum):
            raise RuntimeError(f"Gemma 2 requires {package}>={minimum}; install scripts/requirements-gemma2.txt in its worker environment.")
    import torch
    from sentence_transformers import SentenceTransformer

    device = config.get("device") or "auto"
    if device == "auto":
        device = "cuda" if torch.cuda.is_available() else "mps" if torch.backends.mps.is_available() else "cpu"
    dtype_name = config.get("dtype") or "auto"
    if dtype_name not in ("auto", "float32", "bfloat16"):
        raise ValueError("Gemma 2 supports float32/bfloat16 inference, not float16.")
    use_bf16 = dtype_name == "bfloat16" or (dtype_name == "auto" and device == "cuda" and torch.cuda.is_bf16_supported())
    model = SentenceTransformer(MODEL, revision=config["revision"], device=device, trust_remote_code=False,
                               config_kwargs={"vision_config": None, "audio_config": None},
                               model_kwargs={"torch_dtype": torch.bfloat16 if use_bf16 else torch.float32})
    if model.get_embedding_dimension() != DIMENSIONS:
        raise RuntimeError(f"Gemma 2 must return {DIMENSIONS} dimensions.")
    length = config.get("max_seq_length") or 8192
    if not 1 <= length <= min(8192, model.max_seq_length):
        raise ValueError("Gemma token limit must be within its supported context.")
    model.max_seq_length = length
    return model


def validate_vectors(vectors, count):
    if len(vectors) != count:
        raise ValueError("Embedding response count differs from the number of inputs.")
    result = []
    for vector in vectors:
        values = [float(value) for value in vector]
        if len(values) != DIMENSIONS or not all(math.isfinite(value) for value in values):
            raise ValueError(f"Gemma must return {DIMENSIONS} finite values per input.")
        norm = math.sqrt(sum(value * value for value in values))
        if not math.isclose(norm, 1.0, rel_tol=0.001, abs_tol=0.001):
            raise ValueError("Gemma embeddings must have unit length.")
        result.append(values)
    return result


def encode(model, texts, batch_size):
    try:
        vectors = model.encode(texts, prompt="", normalize_embeddings=True, batch_size=batch_size,
                               convert_to_numpy=True, show_progress_bar=False)
        return validate_vectors(vectors, len(texts))
    except RuntimeError as exc:
        if "out of memory" not in str(exc).lower() or len(texts) <= 1:
            raise
    import gc
    import torch
    gc.collect()
    if torch.cuda.is_available():
        torch.cuda.empty_cache()
    if torch.backends.mps.is_available():
        torch.mps.empty_cache()
    middle = len(texts) // 2
    return encode(model, texts[:middle], min(batch_size, middle)) + encode(model, texts[middle:], min(batch_size, len(texts) - middle))


def serve():
    output = sys.stdout
    model = None
    for line in sys.stdin:
        try:
            request = json.loads(line)
            with contextlib.redirect_stdout(sys.stderr):
                if request["action"] == "load":
                    model = load_model(request["config"])
                    response = {"ready": True}
                elif request["action"] == "encode" and model is not None:
                    response = {"vectors": encode(model, request["texts"], request["batch_size"])}
                else:
                    raise ValueError("Invalid embedding worker request.")
        except Exception as exc:
            response = {"error": f"{type(exc).__name__}: {exc}"}
        output.write(json.dumps(response, allow_nan=False) + "\n")
        output.flush()


if __name__ == "__main__":
    serve()
