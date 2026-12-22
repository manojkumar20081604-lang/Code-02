from code02.arena import run_arena
from conftest import mock_settings


def test_arena_perfect_score_on_mock():
    result = run_arena(mock_settings())
    assert result["tasks"] >= 6
    assert result["passed"] == result["tasks"], result["results"]
    assert result["score"] == 1.0
    assert len(result["hash"]) == 16
