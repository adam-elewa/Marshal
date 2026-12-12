from marshal_app.categories import categorize_document as cat


def test_media_and_photos():
    assert cat(name="Axon_Body_3_Video_2024-01-01.mp4") == "bodycam"
    assert cat(name="clip.mp4", media_kind="dashcam") == "dashcam"
    assert cat(name="Ring doorbell 1.mp4") == "video"
    assert cat(name="radio 0003.wav") == "audio"
    assert cat(name="DSC00103.JPG", rel_path="Photo Evidence/DSC00103.JPG") == "photos"
    assert cat(name="IMG_4410.jpg") == "photos"


def test_scanned_production_pages_are_documents_not_photos():
    page = dict(name="ABC 00001533.jpg", rel_path="Vol1/IMAGES/00001/ABC 00001533.jpg")
    assert cat(**page) == "other"                     # nothing to go on
    assert cat(**page, text="SPRINGFIELD POLICE DEPARTMENT General Order GO-12") == "policies"
    assert cat(name="ABC 0002.tif", text="INTERNAL AFFAIRS UNIT investigation report") == "internal_affairs"
    # AI description headings at the top of the text don't count as content
    assert cat(**page, text="# Forensic Image Analysis Report\nA photo of a sidewalk") != "forensic"


def test_documents_by_name_and_tags():
    assert cat(name="Smith IA - 100-150.pdf", rel_path="Officer IA files/Smith IA - 100-150.pdf") == "internal_affairs"
    assert cat(name="GO-4 Use of Force.pdf") == "policies"
    assert cat(name="2024.11.04 Certification of service.docx") == "court"
    assert cat(name="Plaintiff Resp to Defendants RFA.pdf") == "court"
    assert cat(name="Deposition of J Doe.pdf") == "statements"
    assert cat(name="ER discharge summary.pdf") == "medical"
    assert cat(name="Incident Reports 200-210.pdf") == "police_reports"
    assert cat(name="Doe CCH.pdf") == "criminal_history"
    assert cat(name="Lab report 22-114.pdf") == "forensic"
    assert cat(name="radio log.xlsx") == "data"
    assert cat(name="re discovery.msg") == "correspondence"
    assert cat(name="scan.pdf", tags=["court_filing"]) == "court"
