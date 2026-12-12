import pytest

from marshal_app.config import Settings
from marshal_app.db import Database
from marshal_app.embed import EmbedConfigError, Embedder
from marshal_app.search import search_case


def _case(tmp_path, texts, model_override=None):
    settings = Settings(data_dir=tmp_path, embed_backend="hash", public_base="http://x")
    emb = Embedder(settings)
    db = Database(tmp_path / "t.db")
    case = db.upsert_case("demo", "Demo", str(tmp_path))
    for i, t in enumerate(texts):
        fid = db.upsert_file(case.id, f"f{i}.txt", f"f{i}.txt", None, "text/plain", 1, None, None,
                             status="ready", meta={})
        vecs = emb.embed_documents([t])
        db.replace_chunks(fid, case.id, f"f{i}.txt", [{"text": t}],
                          [(v, model_override or emb.model_id) for v in vecs])
    return settings, emb, db, case


def test_semantic_search_ranks_and_returns_metadata(tmp_path):
    settings, emb, db, case = _case(tmp_path, [
        "officer stopped the silver sedan on main street",
        "lab report on the blood sample",
        "dispatch radio log about the sedan",
    ])
    hits = search_case(db, settings, emb, case, "silver sedan officer", mode="semantic", top_k=2)
    assert len(hits) == 2
    assert hits[0]["rel_path"] == "f0.txt"
    assert hits[0]["text"].startswith("officer") and hits[0]["open_url"].startswith("http://x/view/")


def test_index_refreshes_after_new_chunks(tmp_path):
    settings, emb, db, case = _case(tmp_path, ["alpha bravo"])
    assert search_case(db, settings, emb, case, "charlie delta", mode="semantic", top_k=5)[0]["rel_path"] == "f0.txt"
    fid = db.upsert_file(case.id, "new.txt", "new.txt", None, "text/plain", 1, None, None, status="ready", meta={})
    db.replace_chunks(fid, case.id, "new.txt", [{"text": "charlie delta"}],
                      [(emb.embed_documents(["charlie delta"])[0], emb.model_id)])
    hits = search_case(db, settings, emb, case, "charlie delta", mode="semantic", top_k=5)
    assert hits[0]["rel_path"] == "new.txt"


def test_model_mismatch_is_an_error_not_silence(tmp_path):
    settings, emb, db, case = _case(tmp_path, ["some text"], model_override="voyage-law-2")
    with pytest.raises(EmbedConfigError, match="voyage-law-2"):
        search_case(db, settings, emb, case, "some text", mode="hybrid")


def test_missing_voyage_key_is_an_error(tmp_path, monkeypatch):
    monkeypatch.delenv("VOYAGE_API_KEY", raising=False)
    monkeypatch.delenv("MARSHAL_VOYAGE_API_KEY", raising=False)
    monkeypatch.delenv("MARSHALOSS_VOYAGE_API_KEY", raising=False)
    with pytest.raises(EmbedConfigError, match="VOYAGE_API_KEY"):
        Embedder(Settings(data_dir=tmp_path, embed_backend="voyage", voyage_api_key=None))
