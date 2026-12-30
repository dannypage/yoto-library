"""Tests for adding URLs straight to a playlist (`add_urls` and `yoto add`)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from yoto_lib.playlist import read_jsonl, write_jsonl
from yoto_lib.track_sources import add_urls, parse_webloc, unsupported_urls, write_webloc
from yoto_lib.track_sources.youtube import YouTubeProvider

URL_A = "https://www.youtube.com/watch?v=aaaaaaaaaaa"
URL_B = "https://youtu.be/bbbbbbbbbbb"


def _provider(tmp_path: Path, titles: dict[str, str], fail: set[str] | None = None) -> MagicMock:
    """A provider that handles YouTube URLs and 'downloads' a stub file titled per URL."""
    fail = fail or set()
    provider = MagicMock()
    provider.can_handle.side_effect = YouTubeProvider().can_handle

    def download(url, output_dir, on_progress=None, audio_format=None):
        if url in fail:
            raise RuntimeError("yt-dlp download failed")
        audio = tmp_path / f"{titles[url]}.{audio_format or 'opus'}"
        audio.write_bytes(b"audio")
        return audio, {"title": titles[url], "source_url": url}

    provider.download.side_effect = download
    return provider


@pytest.fixture
def pipeline():
    """Stub the trim, title cleanup and MKA steps that need ffmpeg, mkvtoolnix or Claude."""

    def fake_wrap(src, dst):
        dst.write_bytes(b"mka")

    with (
        patch("yoto_lib.track_sources.trim_audio", side_effect=lambda p: p),
        patch("yoto_lib.track_sources.clean_title", side_effect=lambda t: t),
        patch("yoto_lib.track_sources.wrap_in_mka", side_effect=fake_wrap),
        patch("yoto_lib.track_sources.write_tags") as tags,
    ):
        yield tags


class TestWebloc:
    def test_write_then_parse_round_trips(self, tmp_path):
        path = tmp_path / "x.webloc"
        write_webloc(path, URL_A)
        assert parse_webloc(path) == URL_A


class TestUnsupportedUrls:
    def test_flags_non_youtube(self):
        assert unsupported_urls([URL_A, "https://example.com/song.mp3", URL_B]) == ["https://example.com/song.mp3"]


class TestAddUrls:
    def test_appends_in_given_order_after_existing_tracks(self, tmp_path, pipeline):
        folder = tmp_path / "Bedtime Songs"
        folder.mkdir()
        (folder / "zebra.mka").write_bytes(b"mka")
        write_jsonl(folder / "playlist.jsonl", ["zebra.mka"])
        provider = _provider(tmp_path, {URL_A: "Song B", URL_B: "Song A"})

        with patch("yoto_lib.track_sources._get_providers", return_value=[provider]):
            created = add_urls(folder, [URL_A, URL_B])

        assert [p.name for p in created] == ["Song B.mka", "Song A.mka"]
        assert read_jsonl(folder / "playlist.jsonl") == ["zebra.mka", "Song B.mka", "Song A.mka"]
        assert not list(folder.glob("*.webloc"))

    def test_creates_missing_folder(self, tmp_path, pipeline):
        folder = tmp_path / "Road Trip"
        provider = _provider(tmp_path, {URL_A: "Tune"})

        with patch("yoto_lib.track_sources._get_providers", return_value=[provider]):
            add_urls(folder, [URL_A])

        assert read_jsonl(folder / "playlist.jsonl") == ["Tune.mka"]

    def test_failed_download_leaves_webloc_for_retry(self, tmp_path, pipeline):
        folder = tmp_path / "Road Trip"
        provider = _provider(tmp_path, {URL_A: "Good", URL_B: "Bad"}, fail={URL_B})

        with patch("yoto_lib.track_sources._get_providers", return_value=[provider]):
            created = add_urls(folder, [URL_A, URL_B])

        assert [p.name for p in created] == ["Good.mka"]
        assert read_jsonl(folder / "playlist.jsonl") == ["Good.mka"]
        leftovers = list(folder.glob("*.webloc"))
        assert len(leftovers) == 1
        assert parse_webloc(leftovers[0]) == URL_B

    def test_mp3_is_passed_to_provider_and_recorded(self, tmp_path, pipeline):
        folder = tmp_path / "Road Trip"
        provider = _provider(tmp_path, {URL_A: "Tune"})

        with patch("yoto_lib.track_sources._get_providers", return_value=[provider]):
            add_urls(folder, [URL_A], audio_format="mp3")

        assert provider.download.call_args.kwargs["audio_format"] == "mp3"
        assert pipeline.call_args.args[1]["source_format"] == "mp3"

    def test_unsupported_url_writes_nothing(self, tmp_path, pipeline):
        folder = tmp_path / "Road Trip"

        with pytest.raises(ValueError, match=r"example\.com"):
            add_urls(folder, [URL_A, "https://example.com/a.mp3"])

        assert not folder.exists()

    def test_does_not_duplicate_listed_track(self, tmp_path, pipeline):
        folder = tmp_path / "Road Trip"
        folder.mkdir()
        write_jsonl(folder / "playlist.jsonl", ["Tune.mka"])
        provider = _provider(tmp_path, {URL_A: "Tune"})

        with (
            patch("yoto_lib.track_sources._get_providers", return_value=[provider]),
            patch("yoto_lib.track_sources._unique_path", side_effect=lambda d, stem, suffix: d / f"{stem}{suffix}"),
        ):
            add_urls(folder, [URL_A])

        assert read_jsonl(folder / "playlist.jsonl") == ["Tune.mka"]


class TestTitle:
    def test_title_renames_track_and_tag(self, tmp_path, pipeline):
        folder = tmp_path / "Bedtime Songs"
        provider = _provider(tmp_path, {URL_A: 'Hampton the Hamster "The Hamsterdance Song"'})

        with (
            patch("yoto_lib.track_sources._get_providers", return_value=[provider]),
            patch("yoto_lib.track_sources.read_tags", return_value={"title": "old", "source_url": URL_A}),
        ):
            created = add_urls(folder, [URL_A], title="The Hamsterdance Song")

        assert [p.name for p in created] == ["The Hamsterdance Song.mka"]
        assert (folder / "The Hamsterdance Song.mka").exists()
        assert read_jsonl(folder / "playlist.jsonl") == ["The Hamsterdance Song.mka"]
        assert pipeline.call_args.args[1] == {"title": "The Hamsterdance Song", "source_url": URL_A}

    def test_title_needs_one_url(self, tmp_path, pipeline):
        with pytest.raises(ValueError, match="single URL"):
            add_urls(tmp_path / "Bedtime Songs", [URL_A, URL_B], title="x")

    def test_retitle_updates_existing_jsonl_entry(self, tmp_path):
        from yoto_lib.track_sources import retitle_track

        folder = tmp_path / "Bedtime Songs"
        folder.mkdir()
        (folder / "old name.mka").write_bytes(b"mka")
        write_jsonl(folder / "playlist.jsonl", ["Recording 1.mka", "old name.mka"])

        with (
            patch("yoto_lib.track_sources.read_tags", return_value={}),
            patch("yoto_lib.track_sources.write_tags") as tags,
        ):
            new = retitle_track(folder / "old name.mka", "New: Name")

        assert new.name == "New- Name.mka"
        assert read_jsonl(folder / "playlist.jsonl") == ["Recording 1.mka", "New- Name.mka"]
        assert tags.call_args.args[1] == {"title": "New: Name"}


class TestYouTubeAudioFormat:
    def _run(self, tmp_path, audio_format):
        commands = []

        def fake_run(cmd, **kwargs):
            result = MagicMock(returncode=0, stdout=json.dumps({"title": "T"}))
            return result

        def fake_popen(cmd, **kwargs):
            commands.append(cmd)
            tmpl = cmd[cmd.index("-o") + 1]
            Path(tmpl.replace("%(ext)s", audio_format or "opus")).write_bytes(b"x")
            return MagicMock(stderr=iter([]), returncode=0)

        with (
            patch("yoto_lib.track_sources.youtube.subprocess.run", side_effect=fake_run),
            patch("yoto_lib.track_sources.youtube.subprocess.Popen", side_effect=fake_popen),
        ):
            audio, _ = YouTubeProvider().download(URL_A, tmp_path, audio_format=audio_format)
        return commands[0], audio

    def test_mp3_requests_conversion(self, tmp_path):
        cmd, audio = self._run(tmp_path, "mp3")
        assert cmd[cmd.index("--audio-format") + 1] == "mp3"
        assert audio.suffix == ".mp3"

    def test_default_keeps_source_codec(self, tmp_path):
        cmd, _ = self._run(tmp_path, None)
        assert "--audio-format" not in cmd


class TestAddCommand:
    def _args(self, folder, urls, **overrides):
        values = {"path": folder, "urls": urls, "no_trim": False, "mp3": False, "sync": False, "title": None}
        values.update(overrides)
        return argparse.Namespace(**values)

    def test_parses(self):
        from yoto_cli.main import build_parser

        args = build_parser().parse_args(["add", "Road Trip", URL_A, URL_B, "--mp3", "--sync"])
        assert args.command == "add"
        assert args.urls == [URL_A, URL_B]
        assert args.mp3
        assert args.sync

    def test_rejects_unsupported_url_before_downloading(self, tmp_path):
        from yoto_cli.commands.import_cmd import handle_add

        with patch("yoto_lib.track_sources.add_urls") as add, pytest.raises(SystemExit):
            handle_add(self._args(tmp_path / "Road Trip", ["https://example.com/x.mp3"]))
        add.assert_not_called()

    def test_passes_options_and_syncs(self, tmp_path):
        from yoto_cli.commands.import_cmd import handle_add

        folder = tmp_path / "Road Trip"
        with (
            patch("yoto_lib.track_sources.add_urls", return_value=[folder / "Tune.mka"]) as add,
            patch("yoto_cli.commands.sync.handle_sync") as sync,
        ):
            handle_add(self._args(folder, [URL_A], mp3=True, no_trim=True, sync=True))

        assert add.call_args.kwargs["audio_format"] == "mp3"
        assert add.call_args.kwargs["trim"] is False
        sync_args = sync.call_args.args[0]
        assert sync_args.path == folder
        assert sync_args.dry_run is False

    def test_all_failed_exits_nonzero_and_skips_sync(self, tmp_path):
        from yoto_cli.commands.import_cmd import handle_add

        with (
            patch("yoto_lib.track_sources.add_urls", return_value=[]),
            patch("yoto_cli.commands.sync.handle_sync") as sync,
            pytest.raises(SystemExit),
        ):
            handle_add(self._args(tmp_path / "Road Trip", [URL_A], sync=True))
        sync.assert_not_called()
