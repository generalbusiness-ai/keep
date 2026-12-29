"""Exercise the shared Metal execution path without requiring Apple hardware."""

import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from keep.providers.base import EmbedTask
from keep.providers.embeddings import SentenceTransformerEmbedding
from keep.providers.mlx import MLXEmbedding


@pytest.mark.parametrize("other", ["single", "batch", "mlx", "cpu"])
def test_local_search_during_indexing(monkeypatch, other):
    """Metal calls share one guard across providers. CPU queries stay independent."""
    indexing = threading.Event()
    querying = threading.Event()
    attempted = threading.Event()
    finish = threading.Event()

    class Model:
        prompts = {"search_document": "doc", "search_query": "query"}

        def __init__(self, name, device=None, **kwargs):
            # The generic provider can auto-select MPS even without device=.
            self.device = SimpleNamespace(type=device or name)

        def encode(self, text, *, convert_to_numpy, prompt_name):
            assert convert_to_numpy
            if prompt_name == "search_document":
                indexing.set()
                assert finish.wait(5)
                return SimpleNamespace(tolist=lambda: [[1.0]])
            assert prompt_name == "search_query"
            querying.set()
            result = [[2.0]] if isinstance(text, list) else [2.0]
            return SimpleNamespace(tolist=lambda: result)

    monkeypatch.setitem(sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=Model))
    mlx = SimpleNamespace(core=SimpleNamespace())
    monkeypatch.setitem(sys.modules, "mlx", mlx)
    monkeypatch.setitem(sys.modules, "mlx.core", mlx.core)
    index = SentenceTransformerEmbedding("mps")
    search = index
    if other == "mlx":
        search = MLXEmbedding("local")
    elif other == "cpu":
        search = SentenceTransformerEmbedding("cpu")

    def query():
        attempted.set()
        if other == "batch":
            return search.embed_batch(["query"], task=EmbedTask.QUERY)
        return search.embed("query", task=EmbedTask.QUERY)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(index.embed_batch, ["note"])
        try:
            assert indexing.wait(5)
            second = pool.submit(query)
            assert attempted.wait(5)
            if other == "cpu":
                assert querying.wait(5)
            else:
                assert not querying.wait(0.1)
        finally:
            finish.set()
        assert first.result(timeout=5) == [[1.0]]
        assert second.result(timeout=5) == ([[2.0]] if other == "batch" else [2.0])
