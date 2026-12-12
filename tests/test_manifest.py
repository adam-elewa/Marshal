import json
import zipfile
from pathlib import Path

from marshal_app.archives import EXTRACT_SUFFIX
from marshal_app.config import Settings
from marshal_app.db import Database
from marshal_app.hashing import sniff_ext
from marshal_app.manifest import prepare_production


def test_prepare_unzips_and_manifest(tmp_path: Path):
    (tmp_path / "docs").mkdir()
    pdf = tmp_path / "docs" / "PROD_00001234.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")

    zpath = tmp_path / "radio.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("clip.wav", b"RIFF$$$$WAVEfmt ")
        zf.writestr("PROD_00001590", b"\xff\xfb\x90d" + b"\x00" * 32 + b"Xing")

    settings = Settings(expand_zips=True, expand_zip_max_depth=1)
    db = Database(tmp_path / "test.db")
    result = prepare_production(
        tmp_path,
        settings,
        db=db,
        slug="demo-case",
        display_name="Demo Case",
        expand=True,
    )

    assert result.summary["file_count"] >= 3
    assert (tmp_path / f"radio{EXTRACT_SUFFIX}").is_dir()
    assert Path(result.jsonl_path).is_file()
    assert Path(result.summary_path).is_file()

    summary = json.loads(Path(result.summary_path).read_text())
    assert summary["schema"] == "marshal.production_manifest.v1"
    assert summary["ingestible_count"] >= 1

    case = db.get_case_by_slug("demo-case")
    assert case is not None
    rows = db.list_production_manifest(case.id)
    assert len(rows) == result.summary["file_count"]
    assert any(r["sha256"] for r in rows)

    bare = next(r for r in rows if r["name"] == "PROD_00001590")
    assert bare["detected_ext"] == ".mp3"
    assert bare["produced_from"] == "zip_expand"
    assert bare["parent_zip"] and bare["parent_zip"].endswith("radio.zip")


def test_sniff_pdf_and_mp3(tmp_path: Path):
    p = tmp_path / "x"
    p.write_bytes(b"%PDF-1.7")
    assert sniff_ext(p) == ".pdf"
    p.write_bytes(b"\xff\xfb\x90d" + b"\x00" * 40)
    assert sniff_ext(p) == ".mp3"


def test_prepare_reuses_hashes_for_unchanged_files(tmp_path, monkeypatch):
    from marshal_app import manifest as m
    from marshal_app.config import Settings
    from marshal_app.db import Database

    root = tmp_path / "case"
    root.mkdir()
    (root / "a.txt").write_text("alpha")
    (root / "b.txt").write_text("bravo")
    settings = Settings(data_dir=tmp_path / "d", embed_backend="hash", expand_zips=False)
    db = Database(tmp_path / "t.db")
    m.prepare_production(root, settings, db=db, slug="c")

    hashed = []
    real = m.sha256_file
    monkeypatch.setattr(m, "sha256_file", lambda p, *a, **k: hashed.append(p.name) or real(p, *a, **k))
    (root / "b.txt").write_text("bravo, edited")
    m.prepare_production(root, settings, db=db, slug="c")
    assert hashed == ["b.txt"]          # only the changed file was read again
    case = db.get_case_by_slug("c")
    sha = {r["rel_path"]: r["sha256"] for r in db.list_production_manifest(case.id)}
    assert sha["a.txt"] == real(root / "a.txt") and sha["b.txt"] == real(root / "b.txt")
