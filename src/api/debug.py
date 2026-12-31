"""Isolated diagnostics API; transport authentication is configured by the caller."""
import re
from typing import Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from src.bot.music.lavalink import AudioUnavailable
from src.bot.music.sources import SourceUnavailable


class SearchRequest(BaseModel):
    source: Literal["youtube", "soundcloud"]
    query: str = Field(min_length=1, max_length=500)


class PlayRequest(BaseModel):
    channel_id: int
    query: str = Field(min_length=1, max_length=500)


def create_debug_app(bot, debug) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def audio():
        music = bot.get_cog("Music")
        if music is None:
            raise HTTPException(503, "Music unavailable")
        return music.service.audio

    @app.get("/debug/status")
    async def status():
        music = bot.get_cog("Music")
        connected = music is not None and music.service.audio.is_connected()
        return {"bot_ready": bot.is_ready(), "node_connected": connected}

    @app.get("/debug/voice")
    async def voice():
        guild = bot.get_guild(bot.guild_id) if bot.guild_id is not None else None
        if guild is None:
            raise HTTPException(503, "Guild unavailable")
        return {"channels": [
            {"id": channel.id, "name": channel.name,
             "members": [{"id": member.id, "name": member.display_name} for member in channel.members]}
            for channel in guild.voice_channels if channel.members
        ]}

    @app.post("/debug/search")
    async def search(request: SearchRequest):
        query = request.query.strip()
        if not query or re.search(r"(?:\w+://|\b(?:[\w-]+\.)+[a-z]{2,}(?:[/:?#]|\b))", query, re.I):
            raise HTTPException(422, "Text search only")
        try:
            result = await audio().search_provider(request.source, query, limit=5)
        except (AudioUnavailable, SourceUnavailable):
            raise HTTPException(503, "Search unavailable") from None
        return {"tracks": [
            {"title": track.title, "artist": track.artist, "duration_ms": track.duration_ms,
             "source": track.source, "url": track.source_url}
            for track in result.tracks[:5]
        ]}

    @app.post("/debug/play")
    async def play(request: PlayRequest):
        return await debug.play(request.channel_id, request.query)

    @app.post("/debug/stop")
    async def stop():
        return await debug.stop()

    @app.get("/debug/playback")
    async def playback():
        return debug.playback()

    @app.get("/debug/logs")
    async def logs():
        return debug.logs()

    return app
