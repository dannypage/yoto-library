"""Tests for `yoto set-icon`."""

from __future__ import annotations

import argparse
import io
from unittest.mock import patch

import pytest
from PIL import Image

from yoto_cli.commands.icons import handle_set_icon, icon_png_16


def _png(path, size, color=(120, 70, 30, 255)):
    Image.new("RGBA", size, color).save(path)
    return path


class TestIconPng16:
    def test_keeps_16x16(self, tmp_path):
        icon = Image.open(io.BytesIO(icon_png_16(_png(tmp_path / "i.png", (16, 16)))))
        assert icon.size == (16, 16)
        assert icon.format == "PNG"

    def test_scales_pixel_art_with_nearest_neighbour(self, tmp_path):
        big = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        big.paste((255, 0, 0, 255), (0, 0, 4, 4))  # one 4x4 block = one icon pixel
        big.save(tmp_path / "big.png")

        icon = Image.open(io.BytesIO(icon_png_16(tmp_path / "big.png")))

        assert icon.size == (16, 16)
        assert icon.getpixel((0, 0)) == (255, 0, 0, 255)
        assert icon.getpixel((1, 1)) == (0, 0, 0, 0)


class TestSetIconCommand:
    def test_parses(self):
        from yoto_cli.main import build_parser

        args = build_parser().parse_args(["set-icon", "hamster.png", "a.mka", "b.mka"])
        assert args.command == "set-icon"
        assert [p.name for p in args.tracks] == ["a.mka", "b.mka"]

    def test_attaches_to_each_track(self, tmp_path):
        icon = _png(tmp_path / "hamster.png", (16, 16))
        tracks = [tmp_path / "a.mka", tmp_path / "b.mka"]
        for t in tracks:
            t.write_bytes(b"mka")

        with patch("yoto_lib.icons.macos.apply_icon_to_mka") as apply:
            handle_set_icon(argparse.Namespace(icon=icon, tracks=tracks))

        assert [c.args[0] for c in apply.call_args_list] == tracks
        assert Image.open(io.BytesIO(apply.call_args.args[1])).size == (16, 16)

    def test_no_mka_tracks_exits(self, tmp_path):
        icon = _png(tmp_path / "hamster.png", (16, 16))
        (tmp_path / "a.mp3").write_bytes(b"mp3")
        with pytest.raises(SystemExit):
            handle_set_icon(argparse.Namespace(icon=icon, tracks=[tmp_path / "a.mp3"]))
