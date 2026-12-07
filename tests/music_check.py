# Диагностика музыки на сервере: cd ~/apps/moriarty && .venv/bin/python tests/music_check.py
import os, sys, time, tempfile
sys.path.insert(0, os.getcwd())
from pathlib import Path
from core import db
db.close(); db.init(Path(tempfile.mkdtemp()) / "t.sqlite")   # не трогаем боевую базу
import discord
from modules import music as mu
print("python", sys.version.split()[0], "| discord.py", discord.__version__)
print("ffmpeg:", mu.ffmpeg_exe())
print("deno:", mu.deno_exe())
print("opus:", mu.ensure_opus(), getattr(getattr(discord.opus, "_lib", None), "_name", None))
print("cookies:", mu.cookies_file())
for q in ["https://www.youtube.com/watch?v=tHFS3EUTfQM", "believer imagine dragons"]:
    t0 = time.time()
    try:
        t = mu.resolve_query(q, 1)[0]
        print(f"resolve OK {round(time.time()-t0,1)}s:", t.title)
    except Exception as e:
        print("resolve FAIL:", e); continue
    raw = mu.make_raw(t); t0 = time.time(); raw.prime(); n = len(raw._first or b"")
    for _ in range(100):
        n += len(raw.read() or b"")
    print(f"audio: {n} bytes (норма ~384000) за {round(time.time()-t0,1)}s; ошибка yt-dlp:", raw.error_text())
    raw.cleanup()
    enc = discord.opus.Encoder(); print("opus encode:", len(enc.encode(b"\0" * 3840, 960)), "bytes")
