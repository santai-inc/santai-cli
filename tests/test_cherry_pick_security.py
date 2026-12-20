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
