import os
from pathlib import Path

from fastapi.testclient import TestClient

from marshal_app.config import Settings
from marshal_app.db import Database
from marshal_app.embed import Embedder
from marshal_app.ingest import ingest_case
from marshal_app.server import create_app


def _app(tmp_path: Path):
    root = tmp_path / "case"
    (root / "Prod").mkdir(parents=True)
    (root / "Prod/a.xml").write_text("<note>Officer Doe searched the sedan.</note>")
    settings = Settings(
        data_dir=tmp_path / "data", embed_backend="hash", public_base="http://x",
        ocr_escalate=False, asr_escalate=False, visual_analyze=False, entity_extract=False,
        expand_zips=False, ingest_workers=1, ingest_extensions=".xml",
    )
    db = Database(tmp_path / "t.db")
    emb = Embedder(settings)
    ingest_case(db, settings, emb, slug="demo", display_name="Demo", files_root=root)
    return TestClient(create_app(settings, db, emb)), db, root


def test_download_carries_ingest_sha256_while_file_unchanged(tmp_path):
    client, db, root = _app(tmp_path)
    case = db.get_case_by_slug("demo")
    sha = db.get_file(case.id, "Prod/a.xml")["sha256"]
    r = client.get("/files/demo/Prod/a.xml", params={"dl": 1})
    assert r.status_code == 200 and r.headers["x-marshal-sha256"] == sha
    assert "attachment" in r.headers["content-disposition"]

    # Changed on disk since ingest: no stale checksum.
    p = root / "Prod/a.xml"
    p.write_text("<note>edited</note>")
    os.utime(p, (1, 1))
    assert "x-marshal-sha256" not in client.get("/files/demo/Prod/a.xml").headers


def test_download_refuses_paths_outside_the_case(tmp_path):
    client, _db, _root = _app(tmp_path)
    assert client.get("/files/demo/..%2F..%2Fetc%2Fpasswd").status_code in (403, 404)
