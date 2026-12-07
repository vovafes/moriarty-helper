"""
Music -- the bot plays YouTube / Spotify / SoundCloud / direct radio streams in voice.
Spotify audio is DRM-locked: its links give title + artist, the audio comes from YouTube.

  /tools play <запрос или ссылка>   add a track (or a playlist) and show the player
  /tools music                      show the player: now playing, queue, buttons
  !play !skip !stop !pause !resume !queue !np !volume !loop !shuffle   same, as prefix commands

Slash commands live in /tools because the bot is at the 100 global slash command
limit. The player panel is a persistent view, so its buttons keep working after
a restart (the queue itself is in memory and is lost then).

The bot never leaves voice on its own: when the queue runs out it stays in the
channel, and after a while hands the connection back to voice presence
(legacy/timers.py), which returns it to the configured home channel.
Coordination with presence goes through core.voice_hold.

Audio: yt-dlp finds the stream, ffmpeg decodes it. ffmpeg and deno (yt-dlp needs
a JS runtime for YouTube) come from pip wheels (imageio-ffmpeg, deno), so the
server needs no apt packages. If YouTube asks the server to sign in, put a
Netscape cookies file at yt_cookies.txt (or point YTDLP_COOKIES at one).
"""

import asyncio
import ctypes.util
import glob
import json
import os
import re
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass

import discord
from discord import app_commands, ui
from discord.ext import commands

from core import embeds, modules, voice_hold
from core.tools_group import install as install_tools, tool, uninstall as uninstall_tools

try:
    import yt_dlp
except ImportError:  # the bot must still start without it; play then says what is missing
    yt_dlp = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COLOR = 0x1DB954
IDLE_RELEASE = 600          # сек тишины после конца очереди, потом бот возвращается в домашний канал
PLAYLIST_LIMIT = 50
RESOLVE_TIMEOUT = 60
# 234/233 — HLS-аудио YouTube (~128/48 кбит/с): отдаётся сразу. У обычных bestaudio-форматов
# tv-клиента есть рекламная пауза 10–30 с, которую yt-dlp честно выжидает перед загрузкой.
# Для Discord (он сам пережимает в opus ~96 кбит/с) качества 234 хватает.
YTDLP_FORMAT = "234/233/bestaudio/best"
MAX_FAILS_IN_ROW = 3
PRIME_TIMEOUT = 90          # сек на старт звука (рекламная пауза YouTube + загрузка)
LOOP_MODES = ("off", "track", "queue")
LOOP_LABEL = {"off": "выкл", "track": "🔂 трек", "queue": "🔁 очередь"}
AUDIO_EXT = (".mp3", ".ogg", ".opus", ".aac", ".m4a", ".flac", ".wav", ".m3u8", ".pls")

MODULE = modules.register(modules.Module(
    key="music", title="Музыка", icon="🎵", category="community", default_enabled=True,
    description="Бот играет музыку в голосовом канале: YouTube, Spotify (ищет треки на YouTube), SoundCloud, радио. "
                "Команды: /tools play, /tools music, !play, !skip, !stop, !queue.",
    fields=[
        {"key": "dj_role", "label": "DJ-роль", "type": "role", "default": None,
         "help": "Если задана — пропускать чужие треки, останавливать, менять громкость и режим повтора могут "
                 "только DJ и администраторы. Пусто — все, кто сидит в канале с ботом."},
        {"key": "default_volume", "label": "Громкость по умолчанию, %", "type": "number", "default": 60, "min": 1, "max": 150},
        {"key": "max_queue", "label": "Максимум треков в очереди", "type": "number", "default": 100, "min": 1, "max": 500},
    ],
    tables=[{"id": "queue", "title": "Сейчас в очереди", "columns": [
        {"key": "pos", "label": "#"}, {"key": "title", "label": "Трек"}, {"key": "duration", "label": "Длина"},
        {"key": "requester", "label": "Заказал"}]}],
))


# ── tools: ffmpeg, deno, yt-dlp ─────────────────────────────────────────────

def ffmpeg_exe() -> str | None:
    path = shutil.which("ffmpeg")
    if path:
        return path
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def deno_exe() -> str | None:
    try:
        import deno
        return deno.find_deno_bin()
    except Exception:
        return shutil.which("deno")


def ensure_opus() -> bool:
    """discord.py encodes audio with libopus. The server has no system libopus (and no apt
    access), so fall back to the copy bundled in the PyAV wheel (av.libs/libopus-*.so)."""
    if discord.opus.is_loaded():
        return True
    candidates = []
    found = ctypes.util.find_library("opus")
    if found:
        candidates.append(found)
    try:
        import av
        libs_dir = os.path.join(os.path.dirname(os.path.dirname(av.__file__)), "av.libs")
        candidates += sorted(glob.glob(os.path.join(libs_dir, "libopus*.so*")))
    except Exception:
        pass
    for lib in candidates:
        try:
            discord.opus.load_opus(lib)
            return True
        except Exception as e:
            print(f"WARNING: music: libopus {lib} не загрузилась: {e!r}")
    return False


def cookies_file() -> str | None:
    path = os.getenv("YTDLP_COOKIES") or os.path.join(ROOT, "yt_cookies.txt")
    return path if os.path.isfile(path) else None


def ydl_opts(**extra) -> dict:
    opts = {
        "format": "bestaudio/best", "quiet": True, "no_warnings": True, "noplaylist": True,
        "skip_download": True, "source_address": "0.0.0.0", "socket_timeout": 15,
    }
    dn = deno_exe()
    if dn:
        opts["js_runtimes"] = {"deno": {"path": dn}}
    ck = cookies_file()
    if ck:
        opts["cookiefile"] = ck
    opts.update(extra)
    return opts


# ── tracks ──────────────────────────────────────────────────────────────────

@dataclass
class Track:
    title: str
    url: str                          # страница (youtube/soundcloud) или прямая ссылка на поток
    duration: int | None = None       # сек; None — прямой эфир / неизвестно
    requester_id: int = 0
    stream: str | None = None         # прямая ссылка на аудио (только для direct)
    direct: bool = False              # радио / файл: ffmpeg играет url как есть
    source: str | None = None         # что отдать yt-dlp вместо url (Spotify -> "ytsearch1:исполнитель - трек")

    def link(self) -> str:
        return f"[{embeds.clip(self.title, 80)}]({self.url})" if self.url.startswith("http") else embeds.clip(self.title, 80)


def fmt_duration(sec: int | None) -> str:
    if not sec:
        return "🔴 эфир" if sec is None else "?"
    sec = int(sec)
    h, rest = divmod(sec, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


def is_url(q: str) -> bool:
    return q.startswith(("http://", "https://"))


def looks_direct(url: str) -> bool:
    """A radio stream / audio file link that ffmpeg can play as is."""
    if not is_url(url):
        return False
    path = url.split("?", 1)[0].lower()
    host = url.split("/")[2].lower() if url.count("/") >= 2 else ""
    return path.endswith(AUDIO_EXT) or "stream" in path or "icecast" in host or "radio" in host


def single_video(url: str) -> str:
    """A YouTube link to one video keeps only that video. Links copied from a mix or a playlist
    carry &list=... (a "Микс" is endless), and yt-dlp would queue the whole list. Only a
    /playlist?list=... link means "play the playlist"."""
    parts = urllib.parse.urlsplit(url)
    host = parts.netloc.lower().removeprefix("www.").removeprefix("m.")
    if host in ("youtube.com", "music.youtube.com") and parts.path == "/watch":
        v = urllib.parse.parse_qs(parts.query).get("v")
        if v:
            return f"https://{'music.' if host.startswith('music.') else 'www.'}youtube.com/watch?v={v[0]}"
    if host == "youtu.be" and parts.path.strip("/"):
        return f"https://youtu.be/{parts.path.strip('/')}"
    return url


def friendly_error(msg: str) -> str:
    msg = msg.replace("ERROR: ", "")
    if "Sign in to confirm" in msg or "not a bot" in msg:
        return "YouTube не пускает сервер бота (просит войти в аккаунт) — нужен файл cookies, сообщите администратору"
    return msg


def _track_from_info(info: dict, requester_id: int) -> Track:
    return Track(
        title=info.get("title") or info.get("webpage_url") or "Без названия",
        url=info.get("webpage_url") or info.get("original_url") or info.get("url"),
        duration=None if info.get("is_live") else (int(info["duration"]) if info.get("duration") else 0),
        requester_id=requester_id,
    )


SPOTIFY_RE = re.compile(r"(?:open\.spotify\.com/(?:intl-[a-z-]+/)?(?:embed/)?|spotify:)(track|album|playlist)[/:]([A-Za-z0-9]{22})")


def is_spotify(q: str) -> bool:
    return "spotify.com/" in q or "spotify.link/" in q or q.startswith("spotify:")


def _http_get(url: str) -> tuple[str, str]:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.geturl(), r.read().decode("utf-8", "replace")


def spotify_tracks(query: str, requester_id: int, limit: int = PLAYLIST_LIMIT) -> list[Track]:
    """Blocking. Spotify audio is DRM-locked, so take title + artist from the public
    embed page (no API key needed) and let yt-dlp find each track on YouTube when it plays."""
    m = SPOTIFY_RE.search(query)
    if m is None and "spotify.link/" in query:          # короткая ссылка из приложения -> редирект
        m = SPOTIFY_RE.search(_http_get(query)[0])
    if m is None:
        raise RuntimeError("не понял ссылку Spotify: нужна ссылка на трек, альбом или плейлист")
    kind, sid = m.groups()
    _, html = _http_get(f"https://open.spotify.com/embed/{kind}/{sid}")
    data = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    try:
        entity = json.loads(data.group(1))["props"]["pageProps"]["state"]["data"]["entity"]
    except Exception:
        raise RuntimeError("Spotify не отдал данные (приватный плейлист или ссылка устарела)")

    def track(title, artists, ms, uri):
        artists = ", ".join(a.strip() for a in artists.replace("\xa0", " ").split(",") if a.strip())
        tid = (uri or "").rsplit(":", 1)[-1]
        return Track(title=f"{artists} — {title}" if artists else title,
                     url=f"https://open.spotify.com/track/{tid}" if tid else query,
                     duration=int(ms) // 1000 if ms else 0, requester_id=requester_id,
                     source=f"ytsearch1:{artists} - {title}")

    if kind == "track":
        return [track(entity.get("name") or entity.get("title") or "?",
                      ", ".join(a.get("name", "") for a in entity.get("artists") or []),
                      entity.get("duration"), entity.get("uri") or f"spotify:track:{sid}")]
    out = [track(t.get("title") or "?", t.get("subtitle") or "", t.get("duration"), t.get("uri"))
           for t in entity.get("trackList") or [] if t.get("isPlayable", True)]
    if not out:
        raise RuntimeError("в этом альбоме/плейлисте Spotify нет доступных треков")
    return out[:limit]


def resolve_query(query: str, requester_id: int, limit: int = PLAYLIST_LIMIT) -> list[Track]:
    """Blocking (run in a thread). Text -> one search hit; URL -> one track or a playlist."""
    if yt_dlp is None:
        raise RuntimeError("на сервере не установлен yt-dlp")
    if is_spotify(query):
        return spotify_tracks(query, requester_id, limit)
    if is_url(query):
        query = single_video(query)
        try:
            with yt_dlp.YoutubeDL(ydl_opts(noplaylist=False, extract_flat="in_playlist", playlistend=limit)) as y:
                info = y.extract_info(query, download=False)
        except Exception:
            if looks_direct(query):  # радио/файл, который yt-dlp не понял: отдаём ffmpeg как есть
                return [Track(title=query.rsplit("/", 1)[-1] or query, url=query, duration=None,
                              requester_id=requester_id, stream=query, direct=True)]
            raise
        if info.get("_type") == "playlist" or "entries" in info:
            out = []
            for e in list(info.get("entries") or [])[:limit]:
                if not e:
                    continue
                url = e.get("webpage_url") or e.get("url")
                if not url:
                    continue
                if not is_url(url) and e.get("ie_key") == "Youtube":
                    url = f"https://www.youtube.com/watch?v={url}"
                out.append(Track(title=e.get("title") or url, url=url,
                                 duration=int(e["duration"]) if e.get("duration") else 0, requester_id=requester_id))
            if not out:
                raise RuntimeError("плейлист пуст или недоступен")
            return out
        t = _track_from_info(info, requester_id)
        if info.get("extractor") == "generic" and info.get("url") == query:
            t.direct, t.stream = True, query
        return [t]

    yt_error = None
    try:  # ignoreerrors=False: иначе yt-dlp молча глотает ошибку результата поиска и причина теряется
        with yt_dlp.YoutubeDL(ydl_opts(noplaylist=False, ignoreerrors=False)) as y:
            found = y.extract_info(f"ytsearch1:{query}", download=False)
        hits = [e for e in found.get("entries") or [] if e]
        if hits:
            return [_track_from_info(hits[0], requester_id)]
        yt_error = "на YouTube ничего не нашлось"
    except Exception as ex:
        yt_error = str(ex).replace("ERROR: ", "")
        print(f"WARNING: music youtube search {query!r}: {yt_error}")
    errors = []
    for search in (f"scsearch5:{query}",):  # запасной вариант, если YouTube не пускает сервер
        try:
            with yt_dlp.YoutubeDL(ydl_opts(noplaylist=False, extract_flat="in_playlist")) as y:
                found = y.extract_info(search, download=False)
            for e in found.get("entries") or []:
                if not e:
                    continue
                try:  # отдельная попытка на каждый результат: на SoundCloud часть треков под DRM
                    with yt_dlp.YoutubeDL(ydl_opts()) as y:
                        return [_track_from_info(y.extract_info(e.get("webpage_url") or e["url"], download=False), requester_id)]
                except Exception as ex:
                    errors.append(str(ex))
        except Exception as ex:
            errors.append(str(ex))
    if errors and all("DRM" in e for e in errors):
        sc = "на SoundCloud нашлись только треки под DRM"
    else:
        sc = errors[0].replace("ERROR: ", "")[:120] if errors else "на SoundCloud ничего не нашлось"
    raise RuntimeError(f"YouTube: {yt_error[:200]}; запасной поиск — {sc}")


class YtdlpSource(discord.FFmpegPCMAudio):
    """yt-dlp downloads the track to stdout, ffmpeg decodes it from the pipe.

    Handing ffmpeg the googlevideo URL directly gets 403 now (YouTube only serves
    clients that fetch the way yt-dlp does), so the download stays in yt-dlp.
    No link to expire either: yt-dlp resolves the track when playback starts."""

    def __init__(self, track: Track):
        self.started = time.monotonic()
        self._first: bytes | None = None
        self._err = tempfile.TemporaryFile()
        cmd = [sys.executable, "-m", "yt_dlp", "-f", YTDLP_FORMAT, "-o", "-", "-q", "--no-warnings",
               "--no-playlist", "--force-ipv4", "--ffmpeg-location", ffmpeg_exe(),
               # HLS (формат 234) качает ffmpeg и отдаёт нормальный mpegts. Родной загрузчик yt-dlp
               # просто склеивает сегменты в stdout, и у части видео звук обрывался через 5 с.
               "--downloader", "m3u8:ffmpeg"]
        dn = deno_exe()
        if dn:
            cmd += ["--js-runtimes", f"deno:{dn}"]
        ck = cookies_file()
        if ck:
            cmd += ["--cookies", ck]
        cmd += ["--", track.source or track.url]
        self.dl = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=self._err)
        try:
            super().__init__(self.dl.stdout, pipe=True, executable=ffmpeg_exe(), before_options="-nostdin", options="-vn")
        except Exception:
            self.dl.kill()
            raise

    def prime(self) -> None:
        """Blocking: wait for the first frame (yt-dlp may sit out a YouTube ad pause first).
        Must happen before vc.play(): discord.py's player paces frames from its start time
        and would burst the backlog after a long first read, swallowing the track's start."""
        if self._first is None:
            self._first = super().read()

    def read(self) -> bytes:
        if self._first is not None:
            frame, self._first = self._first, None
            return frame
        return super().read()

    def _pipe_writer(self, source):
        try:
            super()._pipe_writer(source)
        except Exception:  # ffmpeg/yt-dlp уже закрыты (стоп, скип, битый трек) — это не ошибка
            pass

    def error_text(self) -> str | None:
        """What yt-dlp complained about, if it failed (None if it was fine or we stopped it)."""
        code = self.dl.poll()
        if code is None:  # ffmpeg может закончить на миг раньше, чем завершится упавший yt-dlp
            try:
                code = self.dl.wait(timeout=1)
            except subprocess.TimeoutExpired:
                return None
        if code <= 0:
            return None
        try:
            self._err.seek(0)
            lines = [ln for ln in self._err.read().decode("utf-8", "replace").splitlines() if ln.strip()]
        except Exception:
            lines = []
        return (lines[-1] if lines else f"yt-dlp завершился с кодом {code}").replace("ERROR: ", "")

    def cleanup(self):
        # Сначала гасим yt-dlp: поток-писатель discord.py дочитает пустой pipe и выйдет сам.
        # Иначе он пишет в ffmpeg, которого cleanup уже закрыл, и сыплет AttributeError в лог.
        if self.dl.poll() is None:
            self.dl.kill()
            try:
                self.dl.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        writer = getattr(self, "_pipe_writer_thread", None)
        if writer is not None and writer.is_alive():
            writer.join(timeout=2)
        super().cleanup()
        try:
            self.dl.stdout.close()
        except Exception:
            pass


def make_raw(track: Track) -> discord.AudioSource:
    if track.direct:  # радио / файл по прямой ссылке
        before = "-nostdin -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
        return discord.FFmpegPCMAudio(track.stream or track.url, executable=ffmpeg_exe(), before_options=before, options="-vn")
    return YtdlpSource(track)


def wrap(raw: discord.AudioSource, volume: float) -> discord.AudioSource:
    return discord.PCMVolumeTransformer(raw, volume=volume)


# ── per-guild player ────────────────────────────────────────────────────────

class Player:
    def __init__(self, bot, guild_id: int, volume: float):
        self.bot, self.guild_id = bot, guild_id
        self.queue: list[Track] = []
        self.current: Track | None = None
        self.loop = "off"
        self.volume = volume
        self.text_channel_id: int | None = None
        self.panel: discord.Message | None = None
        self._skip = False
        self._fails = 0
        self._source = None
        self._prepared: tuple[Track, discord.AudioSource] | None = None
        self._advance_lock = asyncio.Lock()
        self._idle_task: asyncio.Task | None = None

    @property
    def guild(self) -> discord.Guild | None:
        return self.bot.get_guild(self.guild_id)

    @property
    def vc(self) -> discord.VoiceClient | None:
        g = self.guild
        return g.voice_client if g else None

    def active(self) -> bool:
        return self.current is not None or bool(self.queue)

    def paused(self) -> bool:
        vc = self.vc
        return bool(vc and vc.is_paused())

    # playback

    def _after(self, error):  # called from the audio thread
        if error:
            print(f"WARNING: music guild={self.guild_id}: {error!r}")
        src, track = self._source, self.current
        failed = src.error_text() if isinstance(src, YtdlpSource) else None
        if isinstance(src, YtdlpSource) and track is not None:
            print(f"INFO: music guild={self.guild_id} finished {track.title!r} after "
                  f"{time.monotonic() - src.started:.0f}s, error={error!r}, yt-dlp={failed!r}")
        user_skip = self._skip
        if isinstance(src, YtdlpSource) and not failed and not user_skip and track is not None and track.duration:
            played = time.monotonic() - src.started
            if played < track.duration * 0.5 and played < track.duration - 10:
                print(f"WARNING: music guild={self.guild_id} track={track.url!r}: оборвался через {played:.0f}s из {track.duration}s")
        asyncio.run_coroutine_threadsafe(self._finished(track, None if user_skip else failed), self.bot.loop)

    async def _log_started(self, track: Track):
        await asyncio.sleep(5)
        guild = self.guild
        if guild is not None and self.current is track:
            log_diag(guild, f"playing {track.title!r} (5s in)")

    async def _finished(self, track, failed: str | None):
        if failed and track is not None:
            # трек не заиграл (недоступен, регион, YouTube не пускает) — сказать и не крутить его по кругу
            self._skip = True
            await self._fail(track, failed)
        else:
            self._fails = 0
        await self.advance()

    async def _fail(self, track: Track, why: str):
        """Report a track that would not start. Several in a row means the source itself is
        broken (e.g. YouTube blocks the server): stop instead of burning through the queue."""
        why = friendly_error(why)
        print(f"WARNING: music guild={self.guild_id} track={track.url!r}: {why}")
        self._fails += 1
        if self._fails >= MAX_FAILS_IN_ROW:
            self._fails = 0
            self.queue.clear()
            self._drop_prepared()
            self.loop = "off"
            await self.say(f"⛔ {MAX_FAILS_IN_ROW} трека подряд не запустились, очередь остановлена.\nПричина: {embeds.clip(why, 300)}", keep=True)
        else:
            await self.say(f"⚠️ Не удалось включить **{embeds.clip(track.title, 80)}**: {embeds.clip(why, 300)}", keep=True)

    async def advance(self):
        async with self._advance_lock:
            vc = self.vc
            if vc and (vc.is_playing() or vc.is_paused()):
                return
            prev, skipped, self._skip = self.current, self._skip, False
            if prev is not None and self.loop == "track" and not skipped:
                queue_next = prev
            else:
                if prev is not None and self.loop == "queue":
                    self.queue.append(prev)
                queue_next = self.queue.pop(0) if self.queue else None
            while queue_next is not None:
                self.current = queue_next
                if vc is None or not vc.is_connected():
                    break
                try:
                    raw = self._take_prepared(queue_next) or make_raw(queue_next)
                    if isinstance(raw, YtdlpSource):
                        await self.refresh_panel()
                        try:
                            await asyncio.wait_for(asyncio.to_thread(raw.prime), PRIME_TIMEOUT)
                        except BaseException:
                            self._cleanup(raw)
                            raise
                        if self.current is not queue_next or not vc.is_connected():  # пока ждали — стоп/вылет
                            self._cleanup(raw)
                            break
                    self._source = raw
                    vc.play(wrap(raw, self.volume), after=self._after)
                    asyncio.ensure_future(self._log_started(queue_next))
                    self._cancel_idle()
                    self.prepare_next()
                    await self.refresh_panel()
                    return
                except Exception as e:
                    why = str(e) or ("слишком долго не загружался" if isinstance(e, TimeoutError) else type(e).__name__)
                    await self._fail(queue_next, why)
                    queue_next = self.queue.pop(0) if self.queue else None
            self.current = None
            await self.refresh_panel()
            self._start_idle()

    # prefetch: the next track starts its yt-dlp while this one plays, so the switch
    # is instant (and a slow source, e.g. one that has to sit out a YouTube ad pause, is hidden).

    def prepare_next(self):
        nxt = self.queue[0] if self.queue and self.loop != "track" else None
        if self._prepared and self._prepared[0] is nxt:
            return
        self._drop_prepared()
        if nxt is None or nxt.direct:  # радио не предзагружаем: поток "живой"
            return
        try:
            self._prepared = (nxt, make_raw(nxt))
        except Exception as e:
            print(f"WARNING: music prefetch guild={self.guild_id}: {e!r}")

    def _take_prepared(self, track: Track):
        prep, self._prepared = self._prepared, None
        if prep and prep[0] is track:
            return prep[1]
        if prep:
            self._cleanup(prep[1])
        return None

    def _drop_prepared(self):
        prep, self._prepared = self._prepared, None
        if prep:
            self._cleanup(prep[1])

    @staticmethod
    def _cleanup(raw):
        """Kill a source's processes off the event loop (it may wait a few seconds for them)."""
        def run():
            try:
                raw.cleanup()
            except Exception:
                pass
        threading.Thread(target=run, daemon=True, name="music-cleanup").start()

    def skip(self):
        self._skip = True
        vc = self.vc
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()                  # after -> advance()
        else:
            asyncio.ensure_future(self.advance())

    def stop(self):
        self.queue.clear()
        self._drop_prepared()
        self.loop = "off"
        self.current = None
        self._skip = True
        vc = self.vc
        if vc and (vc.is_playing() or vc.is_paused()):
            vc.stop()
        self._start_idle()

    def set_volume(self, percent: int):
        self.volume = max(1, min(150, percent)) / 100
        vc = self.vc
        if vc and isinstance(vc.source, discord.PCMVolumeTransformer):
            vc.source.volume = self.volume

    # idle: stay in the channel, then give the connection back to voice presence

    def _cancel_idle(self):
        if self._idle_task and not self._idle_task.done():
            self._idle_task.cancel()
        self._idle_task = None

    def _start_idle(self):
        self._cancel_idle()
        self._idle_task = asyncio.ensure_future(self._idle())

    async def _idle(self):
        try:
            await asyncio.sleep(IDLE_RELEASE)
        except asyncio.CancelledError:
            return
        if self.active():
            return
        voice_hold.release(self.guild_id)
        guild = self.guild
        if guild is not None:
            try:
                from legacy.timers import _voice_presence_ensure
                await _voice_presence_ensure(guild)
            except Exception as e:
                print(f"WARNING: music idle -> presence guild={self.guild_id}: {e!r}")

    def reset(self):
        """The bot was thrown out of voice: forget the session."""
        self._cancel_idle()
        self._drop_prepared()
        self.queue.clear()
        self.current = None
        self.loop = "off"
        voice_hold.release(self.guild_id)

    # panel

    async def say(self, text: str, keep: bool = False):
        ch = self.bot.get_channel(self.text_channel_id) if self.text_channel_id else None
        if ch is not None:
            try:
                await ch.send(embed=embeds.make("", text, COLOR), delete_after=None if keep else 30)
            except discord.HTTPException:
                pass

    async def refresh_panel(self):
        if self.panel is None:
            return
        try:
            await self.panel.edit(embed=player_embed(self), view=PlayerView())
        except discord.NotFound:
            self.panel = None
        except discord.HTTPException:
            pass


PLAYERS: dict[int, Player] = {}


def player_for(bot, guild_id: int) -> Player:
    p = PLAYERS.get(guild_id)
    if p is None:
        vol = modules.get_config(guild_id, "music")["default_volume"] / 100
        p = PLAYERS[guild_id] = Player(bot, guild_id, vol)
    return p


def player_embed(p: Player) -> discord.Embed:
    vc = p.vc
    if p.current:
        state = "⏸ Пауза" if p.paused() else "▶️ Сейчас играет"
        e = embeds.make(f"🎵 {state}", p.current.link(), COLOR)
        e.add_field(name="Длина", value=fmt_duration(p.current.duration))
        e.add_field(name="Заказал", value=f"<@{p.current.requester_id}>" if p.current.requester_id else "—")
    else:
        e = embeds.make("🎵 Музыка", "Сейчас ничего не играет.\nДобавить трек: `/tools play` или `!play <название или ссылка>`", COLOR)
    e.add_field(name="Громкость", value=f"{round(p.volume * 100)}%")
    e.add_field(name="Повтор", value=LOOP_LABEL[p.loop])
    if vc and vc.channel:
        e.add_field(name="Канал", value=vc.channel.mention)
    if p.queue:
        lines = [f"`{i}.` {t.link()} · {fmt_duration(t.duration)}" for i, t in enumerate(p.queue[:10], 1)]
        if len(p.queue) > 10:
            lines.append(f"…и ещё {len(p.queue) - 10}")
        total = sum(t.duration or 0 for t in p.queue)
        e.add_field(name=f"Очередь — {len(p.queue)} ({fmt_duration(total) if total else '?'})",
                    value=embeds.clip("\n".join(lines), 1024), inline=False)
    return e


# ── diagnostics ─────────────────────────────────────────────────────────────

def voice_diag(guild: discord.Guild) -> dict:
    """What the voice connection looks like from inside: is audio actually being sent, and can
    it be encrypted? (Discord drops unencrypted frames in E2EE/DAVE calls: silence, no error.)"""
    vc = guild.voice_client
    me = guild.me.voice if guild.me else None
    d = {"connected": bool(vc and vc.is_connected()), "channel": getattr(getattr(vc, "channel", None), "name", None),
         "playing": bool(vc and vc.is_playing()), "paused": bool(vc and vc.is_paused()),
         "self_mute": getattr(me, "self_mute", None), "server_mute": getattr(me, "mute", None),
         "suppress": getattr(me, "suppress", None), "opus": discord.opus.is_loaded()}
    try:
        import discord.voice_state as vs
        d["davey_installed"] = vs.has_dave
    except Exception:
        pass
    conn = getattr(vc, "_connection", None)
    if conn is not None:
        sess = getattr(conn, "dave_session", None)
        d["dave_version"] = getattr(conn, "dave_protocol_version", None)
        d["dave_session"] = sess is not None
        d["dave_ready"] = getattr(sess, "ready", None) if sess is not None else None
        d["dave_session_has_key"] = getattr(sess, "can_encrypt", None) if sess is not None else None
        try:
            d["can_encrypt"] = conn.can_encrypt
        except Exception:
            pass
    try:
        from core import dave_fix
        d["dave_fix"] = dave_fix.APPLIED
    except Exception:
        pass
    player = getattr(vc, "_player", None)
    if player is not None:
        d["frames_sent"] = getattr(player, "loops", None)
    return d


def log_diag(guild: discord.Guild, what: str) -> None:
    print(f"INFO: music guild={guild.id} {what}: {voice_diag(guild)}")


# ── permissions ─────────────────────────────────────────────────────────────

def in_bot_channel(member: discord.Member) -> bool:
    vc = member.guild.voice_client
    return bool(vc and vc.channel and member.voice and member.voice.channel and member.voice.channel.id == vc.channel.id)


def is_dj(member: discord.Member) -> bool:
    if member.guild_permissions.manage_guild or member.guild_permissions.administrator:
        return True
    role = modules.get_config(member.guild.id, "music").get("dj_role")
    return not role or any(r.id == role for r in member.roles)


def check_control(member: discord.Member, p: Player, *, own_track_ok: bool = False) -> str | None:
    """None if allowed, else the reason."""
    if member.guild_permissions.manage_guild or member.guild_permissions.administrator:
        return None
    if not in_bot_channel(member):
        return "Зайдите в голосовой канал, где сидит бот."
    if is_dj(member):
        return None
    if own_track_ok and p.current and p.current.requester_id == member.id:
        return None
    return "Это может делать только DJ."


# ── actions shared by slash, prefix and buttons (return the reply text) ─────

async def connect_for(bot, member: discord.Member) -> discord.VoiceClient:
    """Get the bot into the member's channel (or raise RuntimeError with a reason)."""
    if not member.voice or not member.voice.channel:
        raise RuntimeError("Сначала зайдите в голосовой канал.")
    target = member.voice.channel
    guild = member.guild
    perms = target.permissions_for(guild.me)
    if not (perms.connect and perms.speak):
        raise RuntimeError(f"У бота нет права подключаться или говорить в {target.mention}.")
    p = player_for(bot, guild.id)
    async with voice_hold.lock(guild.id):
        vc = guild.voice_client
        if vc and vc.is_connected() and vc.channel is not None:
            if vc.channel.id != target.id:
                listeners = [m for m in vc.channel.members if not m.bot]
                if p.active() and listeners and not member.guild_permissions.manage_guild:
                    raise RuntimeError(f"Бот уже играет музыку в {vc.channel.mention} — заходите туда.")
                voice_hold.hold(guild.id)
                await vc.move_to(target)
        else:
            if vc:
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass
            voice_hold.hold(guild.id)
            vc = await target.connect(self_mute=False, self_deaf=True, reconnect=True, timeout=20)
        voice_hold.hold(guild.id)
    me = guild.me.voice
    if me and me.self_mute:  # подключился как "присутствие" со старым self_mute=True
        await guild.change_voice_state(channel=vc.channel, self_mute=False, self_deaf=True)
    return vc


async def do_play(bot, member: discord.Member, query: str, text_channel_id: int) -> str:
    if not modules.is_enabled(member.guild.id, "music"):
        return "Музыка на этом сервере выключена."
    if yt_dlp is None or not ffmpeg_exe():
        return "На сервере бота не установлены yt-dlp/ffmpeg — сообщите администратору."
    if not ensure_opus():
        return "На сервере бота нет libopus (нужен пакет av из requirements.txt) — сообщите администратору."
    query = query.strip().strip("<>")
    if not query:
        return "Напишите название трека или ссылку."
    cfg = modules.get_config(member.guild.id, "music")
    p = player_for(bot, member.guild.id)
    room = cfg["max_queue"] - len(p.queue)
    if room <= 0:
        return f"Очередь заполнена ({cfg['max_queue']} треков)."
    try:
        await connect_for(bot, member)
    except RuntimeError as e:
        return f"❌ {e}"
    except Exception as e:
        return f"❌ Не удалось подключиться к голосовому каналу: {embeds.clip(str(e), 150)}"
    p.text_channel_id = text_channel_id
    try:
        tracks = await asyncio.wait_for(asyncio.to_thread(resolve_query, query, member.id, min(room, PLAYLIST_LIMIT)),
                                        RESOLVE_TIMEOUT)
    except asyncio.TimeoutError:
        return "❌ Поиск занял слишком долго, попробуйте ещё раз."
    except Exception as e:
        msg = str(e)
        if "Sign in to confirm" in msg or "not a bot" in msg:
            return "❌ YouTube не пускает сервер бота (просит вход). Попробуйте ссылку на SoundCloud или сообщите администратору."
        return f"❌ Не получилось: {embeds.clip(msg.replace('ERROR: ', ''), 200)}"
    voice_hold.hold(member.guild.id)
    p.queue.extend(tracks)
    starting = p.current is None
    if starting:
        await p.advance()
    else:
        p.prepare_next()
        await p.refresh_panel()
    if len(tracks) > 1:
        return f"📜 В очередь добавлено **{len(tracks)}** треков."
    t = tracks[0]
    if starting and p.current is t:
        return f"▶️ Играет: {t.link()} · {fmt_duration(t.duration)}"
    return f"➕ В очереди #{p.queue.index(t) + 1 if t in p.queue else len(p.queue)}: {t.link()} · {fmt_duration(t.duration)}"


def do_skip(member, p: Player) -> str:
    if not p.current:
        return "Сейчас ничего не играет."
    why = check_control(member, p, own_track_ok=True)
    if why:
        return f"❌ {why}"
    title = p.current.title
    p.skip()
    return f"⏭ Пропущено: **{embeds.clip(title, 80)}**"


def do_stop(member, p: Player) -> str:
    if not p.active():
        return "Сейчас ничего не играет."
    why = check_control(member, p)
    if why:
        return f"❌ {why}"
    p.stop()
    return "⏹ Музыка остановлена, очередь очищена."


def do_pause(member, p: Player) -> str:
    vc = p.vc
    if not (vc and p.current):
        return "Сейчас ничего не играет."
    if not in_bot_channel(member) and not member.guild_permissions.manage_guild:
        return "❌ Зайдите в голосовой канал, где сидит бот."
    if vc.is_paused():
        vc.resume()
        return "▶️ Продолжаем."
    vc.pause()
    return "⏸ Пауза."


def do_volume(member, p: Player, percent: int) -> str:
    why = check_control(member, p)
    if why:
        return f"❌ {why}"
    p.set_volume(percent)
    return f"🔊 Громкость: {round(p.volume * 100)}%"


def do_loop(member, p: Player, mode: str | None = None) -> str:
    why = check_control(member, p)
    if why:
        return f"❌ {why}"
    p.loop = mode if mode in LOOP_MODES else LOOP_MODES[(LOOP_MODES.index(p.loop) + 1) % len(LOOP_MODES)]
    if p.current:
        p.prepare_next()
    return f"Повтор: {LOOP_LABEL[p.loop]}"


def do_shuffle(member, p: Player) -> str:
    why = check_control(member, p)
    if why:
        return f"❌ {why}"
    if len(p.queue) < 2:
        return "В очереди меньше двух треков."
    random.shuffle(p.queue)
    p.prepare_next()
    return "🔀 Очередь перемешана."


# ── player panel (persistent buttons) ───────────────────────────────────────

class PlayerView(ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def _run(self, interaction: discord.Interaction, fn):
        p = player_for(interaction.client, interaction.guild_id)
        text = fn(interaction.user, p)
        if p.panel is None or p.panel.id != interaction.message.id:
            p.panel = interaction.message
        if text.startswith("❌") or text.startswith("Сейчас ничего"):
            return await interaction.response.send_message(text, ephemeral=True)
        await interaction.response.edit_message(embed=player_embed(p), view=self)
        if fn is do_skip or fn is do_stop:
            await asyncio.sleep(1.5)  # дать следующему треку стартовать и обновить панель
            await p.refresh_panel()

    @ui.button(emoji="⏯", style=discord.ButtonStyle.secondary, custom_id="music:pause")
    async def b_pause(self, interaction, _):
        await self._run(interaction, do_pause)

    @ui.button(emoji="⏭", style=discord.ButtonStyle.primary, custom_id="music:skip")
    async def b_skip(self, interaction, _):
        await self._run(interaction, do_skip)

    @ui.button(emoji="⏹", style=discord.ButtonStyle.danger, custom_id="music:stop")
    async def b_stop(self, interaction, _):
        await self._run(interaction, do_stop)

    @ui.button(emoji="🔁", style=discord.ButtonStyle.secondary, custom_id="music:loop")
    async def b_loop(self, interaction, _):
        await self._run(interaction, do_loop)

    @ui.button(emoji="🔀", style=discord.ButtonStyle.secondary, custom_id="music:shuffle")
    async def b_shuffle(self, interaction, _):
        await self._run(interaction, do_shuffle)

    @ui.button(emoji="🔉", style=discord.ButtonStyle.secondary, custom_id="music:vol_down", row=1)
    async def b_vol_down(self, interaction, _):
        await self._run(interaction, lambda m, p: do_volume(m, p, round(p.volume * 100) - 10))

    @ui.button(emoji="🔊", style=discord.ButtonStyle.secondary, custom_id="music:vol_up", row=1)
    async def b_vol_up(self, interaction, _):
        await self._run(interaction, lambda m, p: do_volume(m, p, round(p.volume * 100) + 10))

    @ui.button(label="Обновить", emoji="🔄", style=discord.ButtonStyle.secondary, custom_id="music:refresh", row=1)
    async def b_refresh(self, interaction, _):
        p = player_for(interaction.client, interaction.guild_id)
        p.panel = interaction.message
        await interaction.response.edit_message(embed=player_embed(p), view=self)


# ── cog ─────────────────────────────────────────────────────────────────────

class Music(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        if not ensure_opus():
            print("WARNING: music: libopus не найдена — музыка играть не сможет")
        install_tools(self.bot, self)
        self.bot.add_view(PlayerView())

    async def cog_unload(self):
        uninstall_tools(self)

    async def _post_panel(self, channel, p: Player):
        old = p.panel
        try:
            p.panel = await channel.send(embed=player_embed(p), view=PlayerView())
        except discord.HTTPException:
            return
        if old is not None and old.id != p.panel.id:
            try:
                await old.delete()
            except discord.HTTPException:
                pass

    # slash (in /tools: the global 100 command limit is reached)

    @tool("play", "Включить музыку: название или ссылка (YouTube, Spotify, SoundCloud, радио)")
    @app_commands.describe(query="Название трека, ссылка на трек/альбом/плейлист или на поток радио")
    async def play_slash(self, interaction: discord.Interaction, query: str):
        await interaction.response.defer(thinking=True)
        text = await do_play(self.bot, interaction.user, query, interaction.channel_id)
        await interaction.followup.send(embed=embeds.make("", text, COLOR))
        if not text.startswith("❌"):
            await self._post_panel(interaction.channel, player_for(self.bot, interaction.guild_id))

    @tool("music", "Плеер: что играет, очередь, кнопки управления")
    async def music_slash(self, interaction: discord.Interaction):
        p = player_for(self.bot, interaction.guild_id)
        await interaction.response.send_message(embed=player_embed(p), view=PlayerView())
        old, p.panel = p.panel, await interaction.original_response()
        if old is not None and old.id != p.panel.id:
            try:
                await old.delete()
            except discord.HTTPException:
                pass

    # prefix

    async def _reply(self, ctx, text: str):
        await ctx.send(embed=embeds.make("", text, COLOR))

    @commands.command(name="play", aliases=["p", "плей"])
    @commands.guild_only()
    async def play_cmd(self, ctx, *, query: str):
        async with ctx.typing():
            text = await do_play(self.bot, ctx.author, query, ctx.channel.id)
        await self._reply(ctx, text)
        if not text.startswith("❌"):
            await self._post_panel(ctx.channel, player_for(self.bot, ctx.guild.id))

    @commands.command(name="skip", aliases=["s", "скип"])
    @commands.guild_only()
    async def skip_cmd(self, ctx):
        await self._reply(ctx, do_skip(ctx.author, player_for(self.bot, ctx.guild.id)))

    @commands.command(name="stop", aliases=["стоп"])
    @commands.guild_only()
    async def stop_cmd(self, ctx):
        await self._reply(ctx, do_stop(ctx.author, player_for(self.bot, ctx.guild.id)))

    @commands.command(name="pause", aliases=["resume", "пауза"])
    @commands.guild_only()
    async def pause_cmd(self, ctx):
        await self._reply(ctx, do_pause(ctx.author, player_for(self.bot, ctx.guild.id)))

    @commands.command(name="volume", aliases=["vol", "громкость"])
    @commands.guild_only()
    async def volume_cmd(self, ctx, percent: int):
        await self._reply(ctx, do_volume(ctx.author, player_for(self.bot, ctx.guild.id), percent))

    @commands.command(name="loop", aliases=["повтор"])
    @commands.guild_only()
    async def loop_cmd(self, ctx, mode: str | None = None):
        mode = {"off": "off", "выкл": "off", "track": "track", "трек": "track", "queue": "queue", "очередь": "queue"}.get((mode or "").lower())
        await self._reply(ctx, do_loop(ctx.author, player_for(self.bot, ctx.guild.id), mode))

    @commands.command(name="shuffle", aliases=["перемешать"])
    @commands.guild_only()
    async def shuffle_cmd(self, ctx):
        await self._reply(ctx, do_shuffle(ctx.author, player_for(self.bot, ctx.guild.id)))

    @commands.command(name="musicdebug")
    @commands.guild_only()
    @commands.has_permissions(manage_guild=True)
    async def musicdebug_cmd(self, ctx):
        d = voice_diag(ctx.guild)
        p = PLAYERS.get(ctx.guild.id)
        d["current"] = p.current.title if p and p.current else None
        d["queue"] = len(p.queue) if p else 0
        log_diag(ctx.guild, "musicdebug")
        await ctx.send("```\n" + "\n".join(f"{k}: {v}" for k, v in d.items()) + "\n```")

    @commands.command(name="queue", aliases=["q", "np", "очередь", "плеер"])
    @commands.guild_only()
    async def queue_cmd(self, ctx):
        await self._post_panel(ctx.channel, player_for(self.bot, ctx.guild.id))

    # the bot was thrown out of voice -> forget the session (presence brings it back home)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if member.id != self.bot.user.id or after.channel is not None or before.channel is None:
            return
        p = PLAYERS.get(member.guild.id)
        if p is not None:
            p.reset()
            await p.refresh_panel()


# ── web panel ───────────────────────────────────────────────────────────────

def _queue_table(guild):
    p = PLAYERS.get(guild.id)
    if p is None:
        return []
    rows = []
    for i, t in enumerate(([p.current] if p.current else []) + p.queue):
        m = guild.get_member(t.requester_id)
        rows.append({"pos": "▶" if i == 0 and p.current else str(i if p.current else i + 1),
                     "title": embeds.clip(t.title, 120), "duration": fmt_duration(t.duration),
                     "requester": m.display_name if m else str(t.requester_id or "—")})
    return rows


modules.register_table("music", "queue", _queue_table)


async def _act_stop(ctx, _params):
    p = PLAYERS.get(ctx.guild.id)
    if p is None or not p.active():
        return "Сейчас ничего не играет"
    p.stop()
    await p.refresh_panel()
    return "Музыка остановлена, очередь очищена"


async def _act_skip(ctx, _params):
    p = PLAYERS.get(ctx.guild.id)
    if p is None or not p.current:
        return "Сейчас ничего не играет"
    p.skip()
    return "Трек пропущен"


MODULE.actions.extend([
    modules.Action("skip", "Пропустить трек", _act_skip),
    modules.Action("stop", "Остановить музыку", _act_stop, danger=True),
])


async def setup(bot):
    await bot.add_cog(Music(bot))
