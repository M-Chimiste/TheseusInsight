import pytest

from scripts.build_search_index import validate_index


def test_invalid_or_mismatched_index_is_not_reported_as_built():
    state = dict(on_papers=True, method='hnsw', column_name='embedding',
                 operator_class='vector_cosine_ops', columns=1,
                 unfiltered_column=True, valid=True, ready=True)
    validate_index(state)
    with pytest.raises(RuntimeError, match='incomplete or invalid'):
        validate_index({**state, 'valid': False})
    with pytest.raises(RuntimeError, match='different definition'):
        validate_index({**state, 'operator_class': 'vector_l2_ops'})
    with pytest.raises(RuntimeError, match='different definition'):
        validate_index({**state, 'on_papers': False})
