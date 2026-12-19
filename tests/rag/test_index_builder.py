"""Test FAISS index builder."""
from unittest.mock import Mock

import numpy as np

from aequitas.api.services.rag import retrieve_chunks
from aequitas.rag.index_builder import chunk_narrative


def test_chunk_narrative_splits_on_paragraphs():
    text = "First paragraph about equity.\n\nSecond paragraph about Gini.\n\nThird paragraph."
    chunks = chunk_narrative(text, max_tokens=50)
    assert len(chunks) >= 2
    assert all(isinstance(c, str) for c in chunks)
    assert all(len(c.strip()) > 0 for c in chunks)


def test_chunk_narrative_short_text_returns_single():
    text = "Short text."
    chunks = chunk_narrative(text, max_tokens=500)
    assert chunks == ["Short text."]


def test_chunk_narrative_empty_returns_empty():
    chunks = chunk_narrative("", max_tokens=500)
    assert chunks == []


def test_retrieval_skips_legacy_equity_and_appraisal_chunks():
    model = Mock()
    model.encode.return_value = [[1.0]]
    index = Mock()
    index.search.return_value = np.ones((1, 4)), np.array([[0, 1, 2, 3]])
    metadata = [
        {"section_id": "f1_gini", "text": "Old equity"},
        {"section_id": "j2_bcr", "text": "Old appraisal"},
        {"section_id": "f1_gini", "text": "Corrected equity", "equity_appraisal_current": True},
        {"section_id": "j1_economic_value", "text": "Other legacy narrative"},
    ]
    hits = retrieve_chunks("equity and appraisal", model, index, metadata, top_k=4)
    assert [row["text"] for row in hits] == ["Corrected equity"]
