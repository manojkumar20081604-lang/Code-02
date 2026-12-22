from code02.blueprint import Blueprint


def test_hash_stable_and_sensitive():
    a = Blueprint(model="m1", tools=["calculator"])
    b = Blueprint(model="m1", tools=["calculator"])
    c = Blueprint(model="m2", tools=["calculator"])
    assert a.content_hash() == b.content_hash()
    assert a.content_hash() != c.content_hash()
    assert len(a.content_hash()) == 16


def test_diff_reports_changes():
    a = Blueprint(model="m1", tools=["calculator"], parameters={"temperature": 0.3})
    b = Blueprint(model="m2", tools=["calculator", "web_search"],
                  parameters={"temperature": 0.7}, version="9.9")
    diff = a.diff(b)
    assert diff["model"] == {"old": "m1", "new": "m2"}
    assert diff["tools"] == {"added": ["web_search"], "removed": []}
    assert "parameters" in diff


def test_save_load_roundtrip(tmp_path):
    bp = Blueprint(name="x", model="m", tools=["a", "b"], parameters={"k": 1})
    path = tmp_path / "bp.json"
    bp.save(path)
    loaded = Blueprint.load(path)
    assert loaded == bp
    assert loaded.content_hash() == bp.content_hash()


def test_to_dict_keeps_custom_prompt():
    bp = Blueprint(system_prompt="custom prompt here")
    data = bp.to_dict()
    assert data["system_prompt"] == "custom prompt here"
    assert Blueprint(**data) == bp
