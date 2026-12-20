"""Regression tests for nested copy and merge destinations."""

import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from santai_cli.cli import app
from santai_cli.core.project import SANTAI_DIRS
from santai_cli.server import routes
from santai_cli.server.app import create_server_app


@pytest.fixture
def sources(tmp_path: Path) -> tuple[Path, Path]:
    primary, secondary = tmp_path / "primary", tmp_path / "secondary"
    for source in (primary, secondary):
        for directory in SANTAI_DIRS:
            (source / directory).mkdir(parents=True)
    return primary, secondary


@pytest.fixture
def block_copytree(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected_copy(*args, **kwargs):
        pytest.fail("Copying started before the destination was validated")

    monkeypatch.setattr(shutil, "copytree", unexpected_copy)


@pytest.mark.usefixtures("block_copytree")
@pytest.mark.parametrize(
    ("command", "source_index"), [("copy", 0), ("merge", 0), ("merge", 1)]
)
def test_cli_rejects_nested_destination(
    sources: tuple[Path, Path], command: str, source_index: int
) -> None:
    destination = sources[source_index] / "notes" / "backup"
    inputs = sources[:1] if command == "copy" else sources
    result = CliRunner().invoke(app, [command, *map(str, inputs), str(destination)])

    assert result.exit_code == 1
    assert "cannot be inside" in result.output
    assert not destination.exists()


@pytest.mark.usefixtures("block_copytree")
@pytest.mark.parametrize(
    ("endpoint", "source_index"), [("copy", 0), ("merge", 0), ("merge", 1)]
)
def test_api_rejects_nested_destination(
    sources: tuple[Path, Path], endpoint: str, source_index: int
) -> None:
    destination = sources[source_index] / "notes" / "backup"
    primary, secondary = map(str, sources)
    if endpoint == "copy":
        payload = {"source": primary, "destination": str(destination)}
    else:
        payload = {
            "primary": primary,
            "secondary": secondary,
            "output": str(destination),
        }

    with TestClient(create_server_app()) as client:
        response = client.post(f"/api/{endpoint}", json=payload)

    assert response.status_code == 400
    assert "cannot be inside" in response.json()["detail"]
    assert not destination.exists()


def test_api_copy_allows_similarly_named_sibling(
    sources: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    source = sources[0]
    destination = source.with_name(f"{source.name}-backup")
    (source / "notes" / "example.txt").write_text("example", encoding="utf-8")
    monkeypatch.setattr(routes, "_run_command", lambda *_args, **_kwargs: True)

    with TestClient(create_server_app()) as client:
        response = client.post(
            "/api/copy", json={"source": str(source), "destination": str(destination)}
        )

    assert response.status_code == 200
    assert (destination / "notes" / "example.txt").read_text(
        encoding="utf-8"
    ) == "example"
