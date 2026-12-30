"""Tracks removed from the card go to bench/ on pull, so the next sync doesn't re-add them."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from yoto_lib.playlist import load_playlist, read_jsonl, write_jsonl
from yoto_lib.pull import bench_unlisted_tracks, pull_playlist


def _remote(titles: list[str]) -> dict:
    return {
        "cardId": "abc12",
        "content": {
            "chapters": [
                {
                    "key": f"{t}.mka",
                    "title": t,
                    "tracks": [{"title": t, "trackUrl": f"https://signed.url/{i}.aac", "duration": 60}],
                }
                for i, t in enumerate(titles)
            ]
        },
        "metadata": {},
    }


@pytest.fixture
def playlist_dir(tmp_path):
    folder = tmp_path / "Bedtime Songs"
    folder.mkdir()
    (folder / ".yoto-card-id").write_text("abc12")
    for name in ("Keep Me.mka", "Removed On Card.mka"):
        (folder / name).write_bytes(b"old audio")
    write_jsonl(folder / "playlist.jsonl", ["Removed On Card.mka", "Keep Me.mka"])
    return folder


@pytest.fixture
def remote_api(mocker):
    def install(titles: list[str]) -> MagicMock:
        api = MagicMock()
        api.get_content.return_value = _remote(titles)
        mocker.patch("yoto_lib.pull.YotoAPI", return_value=api)
        mocker.patch("yoto_lib.pull._download_file", return_value=b"\x00" * 100)
        mocker.patch("yoto_lib.pull.wrap_in_mka", side_effect=lambda src, dst: dst.write_bytes(b"new audio"))
        return api

    return install


class TestPullBench:
    def test_track_removed_on_card_moves_to_bench(self, playlist_dir, remote_api):
        remote_api(["Keep Me"])

        result = pull_playlist(playlist_dir)

        assert result.benched == ["Removed On Card.mka"]
        assert not (playlist_dir / "Removed On Card.mka").exists()
        assert (playlist_dir / "bench" / "Removed On Card.mka").read_bytes() == b"old audio"
        assert read_jsonl(playlist_dir / "playlist.jsonl") == ["Keep Me.mka"]
        # The next sync would see only what is on the card.
        assert load_playlist(playlist_dir).track_files == ["Keep Me.mka"]

    def test_nothing_benched_when_folder_matches(self, playlist_dir, remote_api):
        remote_api(["Removed On Card", "Keep Me"])

        result = pull_playlist(playlist_dir)

        assert result.benched == []
        assert not (playlist_dir / "bench").exists()

    def test_dry_run_reports_without_moving(self, playlist_dir, remote_api):
        remote_api(["Keep Me"])

        result = pull_playlist(playlist_dir, dry_run=True)

        assert result.benched == ["Removed On Card.mka"]
        assert (playlist_dir / "Removed On Card.mka").exists()
        assert not (playlist_dir / "bench").exists()

    def test_emptied_card_benches_everything_and_clears_jsonl(self, playlist_dir, remote_api):
        remote_api([])

        result = pull_playlist(playlist_dir)

        assert sorted(result.benched) == ["Keep Me.mka", "Removed On Card.mka"]
        assert read_jsonl(playlist_dir / "playlist.jsonl") == []
        assert load_playlist(playlist_dir).track_files == []

    def test_title_needing_sanitizing_is_not_benched(self, tmp_path, remote_api):
        folder = tmp_path / "Mix"
        folder.mkdir()
        (folder / ".yoto-card-id").write_text("abc12")
        (folder / "AC-DC.mka").write_bytes(b"old")
        remote_api(["AC/DC"])

        result = pull_playlist(folder)

        assert result.benched == []
        assert (folder / "AC-DC.mka").exists()


class TestBenchUnlistedTracks:
    def test_never_overwrites_a_benched_track(self, tmp_path):
        (tmp_path / "bench").mkdir()
        (tmp_path / "bench" / "Song.mka").write_bytes(b"first")
        (tmp_path / "Song.mka").write_bytes(b"second")

        assert bench_unlisted_tracks(tmp_path, keep=set()) == ["Song.mka"]

        assert (tmp_path / "bench" / "Song.mka").read_bytes() == b"first"
        assert (tmp_path / "bench" / "Song 2.mka").read_bytes() == b"second"

    def test_leaves_non_audio_files(self, tmp_path):
        for name in ("cover.png", "playlist.jsonl", "description.txt", "later.webloc"):
            (tmp_path / name).write_text("x")

        assert bench_unlisted_tracks(tmp_path, keep=set()) == []
        assert not (tmp_path / "bench").exists()

    def test_missing_folder(self, tmp_path):
        assert bench_unlisted_tracks(tmp_path / "nope", keep=set()) == []
