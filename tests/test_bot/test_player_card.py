from dataclasses import replace
from unittest.mock import Mock

import pytest
from PIL import Image

from src.bot.music.display import track_parts
from src.bot.music.player_card import fetch_cover, player_card
from src.bot.music.session import Track


SONG = Track("hidden", "K/DA - FIRESTARTER ft. MIYEON (Official Music Video)", "YouTube", 12, 207000, True,
             artist="League of Legends and 3 more")


def test_music_video_title_and_featured_artists():
    assert track_parts(SONG) == ("FIRESTARTER", "K/DA ft. MIYEON")
    assert track_parts(replace(SONG, title="Песня", artist="Группа - Topic")) == ("Песня", "Группа")


def test_progress_is_drawn_to_scale_with_invalid_cover_and_long_next_title():
    card = player_card(SONG, replace(SONG, title="А" * 800), "Сейчас играет", 103500, b"broken")
    assert "FIRESTARTER · K/DA ft. MIYEON · 1:43" in card.description
    assert len(card.description) <= 1024
    with Image.open(card.fp) as image:
        assert image.size == (960, 372)
        assert image.getpixel((605, 200)) == (167, 175, 255)
        assert image.getpixel((611, 200)) == (74, 75, 83)


@pytest.mark.parametrize("url", [
    "https://127.0.0.1/vi/abcdefghijk/photo.jpg",
    "https://i.ytimg.com.evil.example/vi/abcdefghijk/photo.jpg",
    "https://i.ytimg.com/vi/abcdefghijk/photo.jpg?token=hidden",
])
async def test_untrusted_cover_never_requested(url, monkeypatch):
    client = Mock()
    monkeypatch.setattr("src.bot.music.player_card.aiohttp.ClientSession", client)
    assert await fetch_cover(url) is None
    client.assert_not_called()
