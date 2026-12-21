from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from santai_cli.server.app import create_server_app


@pytest.fixture
def projects(tmp_path: Path) -> tuple[Path, Path]:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    for folder in (source / "notes", source / "notes" / ".git", destination):
        folder.mkdir(parents=True)
    for name in ("note.md", ".env", "credentials.json", ".git/config"):
        (source / "notes" / name).write_text("test content", encoding="utf-8")
    return source, destination


def _cherry_pick(projects: tuple[Path, Path], target: str) -> Response:
    source, destination = projects
    return TestClient(create_server_app()).post(
        "/api/cherry-pick",
        json={
            "source": str(source),
            "destination": str(destination),
            "files": [target],
        },
    )


@pytest.mark.parametrize(
    "target", ["../outside.md", "notes/.env", "notes/credentials.json", "notes/.git"]
)
def test_cherry_pick_rejects_disallowed_targets(
    projects: tuple[Path, Path], target: str
) -> None:
    assert _cherry_pick(projects, target).status_code == 403
    assert not list(projects[1].iterdir())


def test_cherry_pick_directory_skips_protected_paths(
    projects: tuple[Path, Path],
) -> None:
    response = _cherry_pick(projects, "notes")

    assert response.status_code == 200
    assert response.json()["copied"] == [str(Path("notes/note.md"))]
    assert sorted(path.name for path in (projects[1] / "notes").iterdir()) == [
        "note.md"
    ]


def test_cherry_pick_by_name_skips_protected_matches(
    projects: tuple[Path, Path],
) -> None:
    source = projects[0]
    (source / "media" / ".git").mkdir(parents=True)
    (source / "media" / ".git" / "config").write_text("secret", encoding="utf-8")
    (source / "notes" / "config").write_text("plain", encoding="utf-8")

    response = _cherry_pick(projects, "config")

    assert response.status_code == 200
    assert response.json()["copied"] == [str(Path("notes/config"))]


def test_cherry_pick_directory_skips_symlinks_out_of_project(
    projects: tuple[Path, Path], tmp_path: Path
) -> None:
    (tmp_path / "outside.md").write_text("outside", encoding="utf-8")
    (projects[0] / "notes" / "link.md").symlink_to(tmp_path / "outside.md")

    response = _cherry_pick(projects, "notes")

    assert response.status_code == 200
    assert response.json()["copied"] == [str(Path("notes/note.md"))]
