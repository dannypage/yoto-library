"""`yoto status` says which side each difference is on."""

from __future__ import annotations

import argparse
import io
from unittest.mock import MagicMock, patch

import httpx
import pytest
from rich.console import Console

from yoto_cli.commands.sync import handle_status
from yoto_lib.playlist import write_jsonl


def _remote(titles: list[str]) -> dict:
    return {
        "content": {
            "chapters": [
                {"key": f"{t}.mka", "title": t, "tracks": [{"trackUrl": f"yoto:#hash{i}"}]}
                for i, t in enumerate(titles)
            ]
        },
        "metadata": {},
    }


@pytest.fixture
def folder(tmp_path):
    folder = tmp_path / "Bedtime Songs"
    folder.mkdir()
    for name in ("Keep.mka", "Recording 1.mka"):
        (folder / name).write_bytes(b"mka")
    write_jsonl(folder / "playlist.jsonl", ["Recording 1.mka", "Keep.mka"])
    (folder / ".yoto-card-id").write_text("abc12")
    return folder


def _status(folder, remote=None, error=None) -> str:
    out = io.StringIO()
    api = MagicMock()
    if error is not None:
        api.get_content.side_effect = error
    else:
        api.get_content.return_value = remote
    with (
        patch("yoto_cli.progress._console", Console(file=out, width=200, no_color=True)),
        patch("yoto_cli.commands.sync.YotoAPI", return_value=api),
    ):
        handle_status(argparse.Namespace(path=folder))
    return out.getvalue()


class TestStatusLabels:
    def test_track_deleted_on_card_is_only_in_folder(self, folder):
        text = _status(folder, _remote(["Keep"]))
        assert "only in folder  Recording 1.mka" in text
        assert "+" not in text
        assert "yoto pull makes this folder match the card" in text

    def test_track_added_on_card_is_only_on_card(self, folder):
        text = _status(folder, _remote(["Recording 1", "Keep", "New Song"]))
        assert "only on card    New Song" in text
        assert "only in folder" not in text

    def test_order_differs(self, folder):
        assert "track order differs" in _status(folder, _remote(["Keep", "Recording 1"]))

    def test_in_sync(self, folder):
        assert _status(folder, _remote(["Recording 1", "Keep"])).strip() == "No changes."

    def test_titles_with_brackets_print_literally(self, folder):
        (folder / "Song [Live].mka").write_bytes(b"mka")
        assert "only in folder  Song [Live].mka" in _status(folder, _remote(["Recording 1", "Keep"]))

    def test_fetch_failure_exits_instead_of_listing_everything(self, folder):
        with pytest.raises(SystemExit):
            _status(folder, error=httpx.ConnectError("offline"))

    def test_no_card_yet(self, folder):
        (folder / ".yoto-card-id").unlink()
        text = _status(folder)
        assert "Not on a card yet" in text
        assert "Recording 1.mka" in text


class TestDescriptionComparison:
    def test_description_in_metadata_matches_local(self, folder):
        (folder / "description.txt").write_text("Beach songs", encoding="utf-8")
        remote = _remote(["Recording 1", "Keep"])
        remote["metadata"] = {"description": "Beach songs"}
        assert _status(folder, remote).strip() == "No changes."

    def test_changed_description_is_reported(self, folder):
        (folder / "description.txt").write_text("Beach songs", encoding="utf-8")
        remote = _remote(["Recording 1", "Keep"])
        remote["metadata"] = {"description": "Edited in the app"}
        assert "description differs" in _status(folder, remote)
