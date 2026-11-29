import zipfile

from mission_kneeboards import pack_all, pack_mission


def test_pack_mission_adds_and_replaces_project_pages(tmp_path):
    mission = tmp_path / "training.miz"
    image_dir = tmp_path / "kneeboard"
    image_dir.mkdir()
    (image_dir / "01-start.jpg").write_bytes(b"new start page")
    (image_dir / "02-landing.jpg").write_bytes(b"landing page")

    with zipfile.ZipFile(mission, "w") as archive:
        archive.comment = b"mission comment"
        archive.writestr("mission", b"mission data")
        archive.writestr("kneeboard/images/01-START.JPG", b"old start page")
        archive.writestr("KNEEBOARD/IMAGES/custom.jpg", b"custom page")
        archive.writestr("KNEEBOARD/IMAGES/F-16C_50/01-start.jpg",
                         b"aircraft-specific page")

    images = sorted(image_dir.iterdir())
    assert pack_mission(mission, images)

    with zipfile.ZipFile(mission) as archive:
        assert archive.comment == b"mission comment"
        assert archive.read("mission") == b"mission data"
        assert archive.read("kneeboard/images/01-START.JPG") == b"new start page"
        assert archive.read("KNEEBOARD/IMAGES/02-landing.jpg") == b"landing page"
        assert archive.read("KNEEBOARD/IMAGES/custom.jpg") == b"custom page"
        assert archive.read("KNEEBOARD/IMAGES/F-16C_50/01-start.jpg") == \
            b"aircraft-specific page"
        assert archive.testzip() is None

    assert not pack_mission(mission, images)


def test_pack_all_finds_nested_missions_and_reports_bad_archive(tmp_path,
                                                                 capsys):
    missions = tmp_path / "Missions"
    nested = missions / "campaign"
    nested.mkdir(parents=True)
    image_dir = tmp_path / "kneeboard"
    image_dir.mkdir()
    (image_dir / "01-start.jpg").write_bytes(b"start page")

    good = nested / "training.miz"
    with zipfile.ZipFile(good, "w") as archive:
        archive.writestr("mission", b"mission data")
    broken = missions / "broken.miz"
    broken.write_bytes(b"not a zip archive")
    (missions / "notes.txt").write_text("not a mission")

    assert pack_all(missions, image_dir) == (1, 0, 1)
    output = capsys.readouterr()
    assert "Updated:" in output.out
    assert "Failed:" in output.err
    with zipfile.ZipFile(good) as archive:
        assert archive.read("KNEEBOARD/IMAGES/01-start.jpg") == b"start page"
        assert archive.read("mission") == b"mission data"

