"""Run: venv/bin/python -m tests.test_music   (no network: the player runs against a fake voice client)"""
import asyncio, os, tempfile
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[1]
os.chdir(tempfile.mkdtemp())
import sys; sys.path.insert(0, str(ROOT))

import discord
from core import db, modules, voice_hold
db.close(); db.init(Path(tempfile.mkdtemp()) / "t.sqlite")
from modules import music as mu

# helpers
assert mu.fmt_duration(65) == "1:05" and mu.fmt_duration(3725) == "1:02:05" and mu.fmt_duration(None) == "🔴 эфир"
assert mu.looks_direct("https://radio.example.com/live") and mu.looks_direct("http://x.com/a/b.mp3?x=1")
assert mu.looks_direct("https://ice.icecast.net/mount") and not mu.looks_direct("https://youtube.com/watch?v=1")
assert mu.single_video("https://www.youtube.com/watch?v=tHFS3EUTfQM&list=RDtHFS3EUTfQM&start_radio=1") == "https://www.youtube.com/watch?v=tHFS3EUTfQM"
assert mu.single_video("https://youtu.be/tHFS3EUTfQM?list=RDx&si=1") == "https://youtu.be/tHFS3EUTfQM"
assert mu.single_video("https://music.youtube.com/watch?v=abc&list=x") == "https://music.youtube.com/watch?v=abc"
assert mu.single_video("https://www.youtube.com/playlist?list=PLx") == "https://www.youtube.com/playlist?list=PLx"
assert "cookies" in mu.friendly_error("ERROR: [youtube] x: Sign in to confirm you're not a bot")
assert not mu.looks_direct("believer") and mu.is_url("https://a") and not mu.is_url("a b")
assert modules.get_config(1, "music")["enabled"] is True          # on by default
assert mu.ffmpeg_exe(), "ffmpeg not found (pip install imageio-ffmpeg)"
assert mu.ensure_opus() and discord.opus.is_loaded(), "libopus not found (pip install av)"


class FakeVC:
    def __init__(self):
        self.playing, self.paused_, self.after, self.played, self.source = False, False, None, [], None
        self.channel = NS(id=7, mention="#v", members=[])
    def is_connected(self): return True
    def is_playing(self): return self.playing
    def is_paused(self): return self.paused_
    def play(self, source, after): self.playing, self.after, self.source = True, after, source; self.played.append(source.track)
    def stop(self):
        if self.playing or self.paused_:
            self.playing = self.paused_ = False
            self.after(None)
    def finish(self): self.stop()


vc = FakeVC()
guild = NS(id=1, voice_client=vc)


async def main():
    loop = asyncio.get_running_loop()
    bot = NS(get_guild=lambda gid: guild, get_channel=lambda cid: None, loop=loop)
    made, cleaned = [], []
    def fake_raw(t):                                                 # no network, no ffmpeg
        made.append(t.title)
        return NS(track=t.title, cleanup=lambda: cleaned.append(t.title))
    mu.make_raw, mu.wrap = fake_raw, (lambda raw, vol: raw)
    p = mu.player_for(bot, 1)
    assert p.volume == 0.6
    T = lambda n: mu.Track(title=n, url=f"https://x/{n}", duration=60, requester_id=5)
    settle = lambda: asyncio.sleep(0.05)

    # plays in order, then idles without leaving
    p.queue += [T("a"), T("b")]
    await p.advance()
    assert vc.played == ["a"] and p.current.title == "a" and [t.title for t in p.queue] == ["b"]
    assert made == ["a", "b"] and p._prepared[0].title == "b"          # next track prefetched
    vc.finish(); await settle()
    assert vc.played == ["a", "b"] and p.current.title == "b" and made == ["a", "b"]   # prefetched source reused
    vc.finish(); await settle()
    assert p.current is None and not p.active() and p._idle_task is not None

    # loop track repeats, skip moves on even then
    p.queue += [T("c"), T("d")]; p.loop = "track"
    await p.advance()
    vc.finish(); await settle()
    assert vc.played[-2:] == ["c", "c"]
    p.skip(); await settle()
    assert vc.played[-1] == "d"

    # loop queue: finished track goes to the end
    p.loop = "queue"; p.queue += [T("e")]
    vc.finish(); await settle()
    assert vc.played[-1] == "e" and [t.title for t in p.queue] == ["d"]

    # stop clears everything (and kills the prefetched source) and does not start the next track
    p.queue += [T("z")]; p.prepare_next()
    assert p._prepared[0].title == "d"
    p.stop(); await settle()
    assert p._prepared is None and "d" in cleaned
    assert p.current is None and p.queue == [] and p.loop == "off" and not vc.playing

    # a track whose source cannot start is skipped
    def boom(t):
        if t.title == "bad":
            raise RuntimeError("nope")
        return fake_raw(t)
    mu.make_raw = boom
    p.queue += [T("bad"), T("ok")]
    await p.advance()
    assert vc.played[-1] == "ok"

    # several failures in a row stop the queue instead of chewing through it
    def always_bad(t):
        raise RuntimeError("blocked")
    mu.make_raw = always_bad
    p.queue += [T(f"x{i}") for i in range(10)]
    vc.finish(); await settle()
    assert p.queue == [] and p.current is None and p._fails == 0
    mu.make_raw = fake_raw

    # volume is clamped
    p.set_volume(500); assert p.volume == 1.5
    p.set_volume(0); assert p.volume == 0.01

    # thrown out of voice -> session forgotten, presence may take over
    voice_hold.hold(1)
    p.reset()
    assert not p.active() and not voice_hold.is_held(1)

    # permissions: DJ role restricts control to DJs (and own track for skip)
    perms = lambda admin=False: NS(manage_guild=admin, administrator=admin)
    vc.channel = NS(id=7, mention="#v")
    member = NS(id=5, guild=NS(id=1, voice_client=vc), voice=NS(channel=NS(id=7)), roles=[NS(id=99)], guild_permissions=perms())
    outsider = NS(id=6, guild=member.guild, voice=None, roles=[], guild_permissions=perms())
    assert mu.check_control(member, p) is None and mu.check_control(outsider, p)
    modules.set_config(1, "music", {"dj_role": 42})
    assert mu.check_control(member, p) == "Это может делать только DJ."
    p.current = T("mine")
    assert mu.check_control(member, p, own_track_ok=True) is None
    member.roles.append(NS(id=42))
    assert mu.check_control(member, p) is None
    p.current = None

    e = mu.player_embed(p)
    assert e.title.startswith("🎵")


asyncio.run(main())

# Spotify: metadata from the embed page, audio searched on YouTube at play time
import json as _json
def page(entity):
    return ("https://open.spotify.com/x", '<script id="__NEXT_DATA__" type="application/json">'
            + _json.dumps({"props": {"pageProps": {"state": {"data": {"entity": entity}}}}}) + "</script>")
mu._http_get = lambda url: page({"type": "track", "name": "Believer", "artists": [{"name": "Imagine Dragons"}],
                                 "duration": 204346, "uri": "spotify:track:0pqnGHJpmpxLKifKRmU6WP"})
t, = mu.resolve_query("https://open.spotify.com/intl-de/track/0pqnGHJpmpxLKifKRmU6WP?si=abc", 5)
assert t.title == "Imagine Dragons — Believer" and t.duration == 204 and t.source == "ytsearch1:Imagine Dragons - Believer"
assert t.url == "https://open.spotify.com/track/0pqnGHJpmpxLKifKRmU6WP" and not t.direct
mu._http_get = lambda url: page({"type": "playlist", "trackList": [
    {"title": "A", "subtitle": "X,\xa0Y", "duration": 1000, "uri": "spotify:track:1"},
    {"title": "B", "subtitle": "Z", "duration": 2000, "uri": "spotify:track:2", "isPlayable": False}]})
ts = mu.resolve_query("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M", 5)
assert [x.title for x in ts] == ["X, Y — A"] and ts[0].source == "ytsearch1:X, Y - A"
assert mu.is_spotify("spotify:album:4yP0hdKOZPNshxUOjY0cZj") and not mu.is_spotify("https://youtube.com/x")
print("test_music OK")
