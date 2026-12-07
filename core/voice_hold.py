"""
Who owns the bot's voice connection in a guild.

Two features drive the same discord.VoiceClient: voice presence (legacy/timers.py
keeps the bot sitting in one configured channel) and music (modules/music.py
moves it to the listeners' channel). Music "holds" the guild while it has a
queue; while held, presence must not drag the bot back to its home channel.
Both connect under the same per-guild lock so they never race on connect().
"""

import asyncio

_holds: set[int] = set()
_locks: dict[int, asyncio.Lock] = {}


def lock(guild_id: int) -> asyncio.Lock:
    return _locks.setdefault(guild_id, asyncio.Lock())


def hold(guild_id: int) -> None:
    _holds.add(guild_id)


def release(guild_id: int) -> None:
    _holds.discard(guild_id)


def is_held(guild_id: int) -> bool:
    return guild_id in _holds
