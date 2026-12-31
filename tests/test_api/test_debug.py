from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from src.api.debug import create_debug_app
from src.bot.music.lavalink import LavalinkAudio
from src.bot.music.sources import Lookup, TrackResults


@pytest.mark.asyncio
async def test_debug_routes_are_isolated_and_delegate():
    member = SimpleNamespace(id=3, display_name="listener")
    channel = SimpleNamespace(id=2, name="room", members=[member])
    guild = SimpleNamespace(voice_channels=[channel, SimpleNamespace(members=[])])
    audio = LavalinkAudio("http://localhost", "unused")
    audio._connected_node = MagicMock()
    audio._resolve_lookups = AsyncMock(return_value=TrackResults(()))
    bot = MagicMock(guild_id=1)
    bot.get_guild.return_value = guild
    bot.get_cog.return_value = SimpleNamespace(service=SimpleNamespace(audio=audio))
    debug = SimpleNamespace(play=AsyncMock(return_value={"ok": True}), stop=AsyncMock(return_value={"ok": True}),
                            playback=lambda: {"playing": True}, logs=lambda: {"entries": []})
    async with AsyncClient(transport=ASGITransport(app=create_debug_app(bot, debug)), base_url="http://test") as client:
        assert (await client.get('/docs')).status_code == 404
        assert (await client.get('/openapi.json')).status_code == 404
        assert (await client.get('/debug/status')).json()['node_connected'] is True
        assert (await client.get('/debug/voice')).json()['channels'][0]['members'][0]['id'] == 3
        bot.get_guild.assert_called_once_with(1)
        assert (await client.post('/debug/search', json={'source': 'soundcloud', 'query': 'song'})).json() == {'tracks': []}
        audio._resolve_lookups.assert_awaited_once_with((Lookup('scsearch:song', 'soundcloud'),), 0, limit=5)
        for query in ('https://example.com/a', 'example.com/a', 'listen https://example.com'):
            assert (await client.post('/debug/search', json={'source': 'youtube', 'query': query})).status_code == 422
        assert (await client.post('/debug/search', json={'source': 'other', 'query': 'song'})).status_code == 422
        assert (await client.post('/debug/play', json={'channel_id': 2, 'query': 'song'})).json() == {'ok': True}
        debug.play.assert_awaited_once_with(2, 'song')
        assert (await client.post('/debug/stop')).json() == {'ok': True}
        assert (await client.get('/debug/playback')).json() == {'playing': True}
        assert (await client.get('/debug/logs')).json() == {'entries': []}
        bot.get_cog.return_value = None
        assert (await client.get('/debug/status')).json()['node_connected'] is False
