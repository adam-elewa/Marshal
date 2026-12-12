from pathlib import Path

from fastapi.testclient import TestClient

from marshal_app.config import Settings
from marshal_app.db import Database
from marshal_app.dedupe import plan_ingest
from marshal_app.embed import Embedder
from marshal_app.ingest import ingest_case
from marshal_app.server import create_app


def test_plan_picks_original_over_copy_folders():
    rels = [
        "__Productions/Vol1/report.pdf",
        "Docs to co-counsel/Productions/Vol1/report.pdf",
        "Productions/Vol1/report.pdf",
        "Productions/Vol1/other.pdf",
    ]
    sha = {rels[0]: "A", rels[1]: "A", rels[2]: "A", rels[3]: "B"}
    plan = plan_ingest(rels, sha)
    assert plan.process == ["Productions/Vol1/other.pdf", "Productions/Vol1/report.pdf"]
    assert plan.duplicates == {rels[0]: rels[2], rels[1]: rels[2]}


def test_plan_text_sidecars_only_in_text_folders_with_a_matching_document():
    rels = [
        "Prod/IMAGES/0001/ABC 0001.jpg",
        "Prod/TEXT/0001/ABC 0001.txt",      # sidecar of the image
        "Prod/TEXT/0001/ABC 0002.txt",      # no matching document: keep
        "Prod/notes/ABC 0001.txt",          # not a TEXT folder: keep
    ]
    plan = plan_ingest(rels, {r: r for r in rels})  # all distinct contents
    assert plan.text_sidecars == {"Prod/TEXT/0001/ABC 0001.txt": "Prod/IMAGES/0001/ABC 0001.jpg"}
    assert "Prod/TEXT/0001/ABC 0002.txt" in plan.process
    assert "Prod/notes/ABC 0001.txt" in plan.process


def _offline_settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data", embed_backend="hash", public_base="http://x",
        ocr_escalate=False, asr_escalate=False, visual_analyze=False, entity_extract=False,
        expand_zips=False, ingest_workers=1,
    )


def test_ingest_processes_each_unique_file_once(tmp_path):
    root = tmp_path / "case"
    body = "<note>Officer Doe searched the silver sedan at 10:42.</note>"
    for rel in ["Prod/a.xml", "__Prod copy/a.xml", "Other/b.xml"]:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / "Prod/a.xml").write_text(body)
    (root / "__Prod copy/a.xml").write_text(body)              # exact duplicate
    (root / "Other/b.xml").write_text("<note>Unrelated lab result.</note>")
    (root / "Prod/TEXT").mkdir()
    (root / "Prod/TEXT/a.txt").write_text("producer text for a")  # sidecar of a.xml

    settings = _offline_settings(tmp_path)
    settings.ingest_extensions = ".xml,.txt"
    db = Database(tmp_path / "t.db")
    emb = Embedder(settings)
    stats = ingest_case(db, settings, emb, slug="demo", display_name="Demo", files_root=root)
    assert stats["duplicates"] == 1 and stats["text_sidecars"] == 1 and stats["files"] == 2

    case = db.get_case_by_slug("demo")
    status = {r["rel_path"]: r["ingest_status"] for r in db.list_production_manifest(case.id)}
    assert status["Prod/a.xml"] == "ready"
    assert status["__Prod copy/a.xml"] == "duplicate"
    assert status["Prod/TEXT/a.txt"] == "text_sidecar"
    assert db.get_file(case.id, "__Prod copy/a.xml") is None   # not indexed twice

    # Search finds the text once; reading the copy returns the processed file.
    app = TestClient(create_app(settings, db, emb))
    hits = app.get("/api/search", params={"q": "silver sedan", "mode": "keyword", "case_id": case.id}).json()["hits"]
    assert [h["rel_path"] for h in hits] == ["Prod/a.xml"]
    detail = app.get("/api/files/detail", params={"path": "__Prod copy/a.xml", "case_id": case.id}).json()["file"]
    assert detail["same_file_as"] == "Prod/a.xml" and "silver sedan" in detail["text"]
    detail = app.get("/api/files/detail", params={"path": "Prod/a.xml", "case_id": case.id}).json()["file"]
    assert detail["duplicates"] == ["__Prod copy/a.xml"]
    detail = app.get("/api/files/detail", params={"path": "Prod/TEXT/a.txt", "case_id": case.id}).json()["file"]
    assert detail["text_copy_of"] == "Prod/a.xml"

    # A second run keeps the same decisions and reprocesses nothing.
    again = ingest_case(db, settings, emb, slug="demo", display_name="Demo", files_root=root)
    assert again["files"] == 0 and again["skipped"] == 2 and again["duplicates"] == 1


def test_folder_view_hides_copies_and_copy_only_folders(tmp_path):
    root = tmp_path / "case"
    for rel, body in [("Prod/a.xml", "<a>one</a>"), ("Prod/b.xml", "<b>two</b>"),
                      ("__Resent/Prod/a.xml", "<a>one</a>"), ("__Resent/Prod/b.xml", "<b>two</b>"),
                      ("Mixed/a.xml", "<a>one</a>"), ("Mixed/c.xml", "<c>three</c>")]:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(body)
    settings = _offline_settings(tmp_path)
    settings.ingest_extensions = ".xml"
    db = Database(tmp_path / "t.db")
    emb = Embedder(settings)
    ingest_case(db, settings, emb, slug="demo", display_name="Demo", files_root=root)
    case = db.get_case_by_slug("demo")
    app = TestClient(create_app(settings, db, emb))

    top = app.get("/api/files/list", params={"case_id": case.id}).json()
    assert [e["name"] for e in top["entries"]] == ["Mixed", "Prod"]   # __Resent holds only copies
    assert top["hidden_duplicate_folders"] == 1
    mixed = app.get("/api/files/list", params={"case_id": case.id, "path": "Mixed"}).json()
    assert [e["name"] for e in mixed["entries"]] == ["c.xml"] and mixed["hidden_duplicates"] == 1
    everything = app.get("/api/files/list", params={"case_id": case.id, "show_duplicates": True}).json()
    assert [e["name"] for e in everything["entries"]] == ["__Resent", "Mixed", "Prod"]


def test_user_links_mark_reencoded_copies_and_survive_rebuilds():
    rels = ["Radio/clip_1015.wav", "CityZip/610_WEST_16_18_57.wav", "Radio/clip_1016.wav"]
    sha = {r: r for r in rels}                       # all different bytes
    plan = plan_ingest(rels, sha, {"CityZip/610_WEST_16_18_57.wav": "Radio/clip_1015.wav"})
    assert plan.duplicates == {"CityZip/610_WEST_16_18_57.wav": "Radio/clip_1015.wav"}
    assert plan.process == ["Radio/clip_1015.wav", "Radio/clip_1016.wav"]
    # link to a missing target is ignored rather than dropping the file
    plan = plan_ingest(rels, sha, {"Radio/clip_1016.wav": "gone.wav"})
    assert "Radio/clip_1016.wav" in plan.process
