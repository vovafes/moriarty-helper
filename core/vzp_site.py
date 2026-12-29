"""
Reads finished VZP events from vzp-gta5rp.com pages.

Copied from famqstats (backend/modules/live_ticker/vzp_site.py) -- if the site
changes its layout, fix it there and in both family bots.

The site's own API (/api/v1) needs a personal key, so the public pages are read:
the list (/vzp?status=finished) plus one event page per new fight of our family.
No retries against blocks: on 403/429 the caller pauses (VzpBlocked).

The pages are Next.js; their data comes as React Server Component ("flight")
rows inside self.__next_f.push(...) scripts, which are far steadier to read
than the HTML. Rows reference each other with "$L<id>", and a page can carry
more than one flight stream with overlapping ids (PPR shell + resumed part).
"""

import json
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import aiohttp

SITE = "https://vzp-gta5rp.com"
MSK = ZoneInfo("Europe/Moscow")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

_PUSH = re.compile(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>', re.S)
_ROW = re.compile(r'(?m)^([0-9a-f]+):(.*)$')
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_CROWN = "M3 8l4.5 4L12 5"          # start of the crown icon path drawn next to the winner


class VzpBlocked(Exception):
    """The site refused us (403/429). Stop asking for a while."""


class VzpLayoutChanged(Exception):
    """The page loaded but holds none of the data we expect."""


# ── flight payload ────────────────────────────────────────────────────────────

def _streams(html: str) -> list[dict]:
    out, cur = [], {}
    for chunk in _PUSH.findall(html):
        try:
            body = json.loads('"' + chunk + '"')
        except ValueError:
            continue
        defs = {}
        for m in _ROW.finditer(body):
            try:
                defs[m.group(1)] = json.loads(m.group(2))
            except ValueError:
                pass
        if cur and set(defs) & set(cur):      # an id seen before → a new stream starts
            out.append(cur)
            cur = {}
        cur.update(defs)
    if cur:
        out.append(cur)
    return out


def _resolve(node, table: dict, depth: int = 0):
    if depth > 80:
        return node
    if isinstance(node, str) and node.startswith("$L") and node[2:] in table:
        return _resolve(table[node[2:]], table, depth + 1)
    if isinstance(node, list):
        return [_resolve(n, table, depth + 1) for n in node]
    if isinstance(node, dict):
        return {k: _resolve(v, table, depth + 1) for k, v in node.items()}
    return node


def _elements(node):
    """Every React element ["$", type, key, props] in document order."""
    if isinstance(node, list):
        if len(node) == 4 and node[0] == "$" and isinstance(node[3], dict):
            yield node
            yield from _elements(node[3].get("children"))
        else:
            for n in node:
                yield from _elements(n)


def _text(node) -> str:
    """Visible text of a subtree, pieces joined without separators."""
    if isinstance(node, bool) or node is None:
        return ""
    if isinstance(node, (str, int, float)):
        s = str(node)
        return "" if s.startswith("$") else s
    if isinstance(node, list):
        if len(node) == 4 and node[0] == "$" and isinstance(node[3], dict):
            return _text(node[3].get("children"))
        return "".join(_text(n) for n in node)
    return ""


def _cls(el) -> str:
    return el[3].get("className", "") or ""


def _has_crown(el) -> bool:
    return any(e[1] == "path" and str(e[3].get("d", "")).startswith(_CROWN) for e in _elements(el))


def _num(s: str) -> int | None:
    digits = re.sub(r"[^\d]", "", s or "")
    return int(digits) if digits else None


# ── list page ─────────────────────────────────────────────────────────────────

def parse_finished_list(html: str) -> list[dict]:
    """Rows of /vzp?status=finished, newest start first."""
    seen: dict[str, dict] = {}
    for table in _streams(html):
        for node in table.values():
            for el in _elements(_resolve(node, table)):
                key = el[2]
                if not (isinstance(key, str) and _UUID.match(key) and "group relative grid" in _cls(el)):
                    continue
                if key in seen:
                    continue
                row = _parse_row(key, el)
                if row:
                    seen[key] = row
    return list(seen.values())


def _parse_row(event_id: str, el) -> dict | None:
    teams = []
    started_iso = duration = size = None
    for e in _elements(el[3].get("children")):
        p, cls = e[3], _cls(e)
        if "iso" in p and started_iso is None:
            started_iso = p["iso"]
        elif "caps absolute bottom-0.5" in cls:
            size = _text(e).strip() or None
        elif "num font-mono text-[10px]" in cls and "мин" in _text(e):
            duration = _num(_text(e))
        elif "flex min-w-0 items-center gap-2.5 rounded-md" in cls:
            link = next((x for x in _elements(e) if str(x[3].get("href", "")).startswith("/families/")), None)
            if link:
                role = "attack" if "Атака" in _text(e) else "defense" if "Защита" in _text(e) else None
                teams.append({"name": _text(link).strip() or link[3].get("title", ""),
                              "role": role, "won": _has_crown(e)})
    # right column: point, then map name and server as plain strings
    tail = el[3].get("children") or []
    right = tail[-1] if isinstance(tail, list) and tail else None
    point = map_name = server = ""
    if right:
        spans = [_text(e).strip() for e in _elements(right) if e[1] == "span" and _text(e).strip()]
        if spans:
            point = spans[0]
        rest = [s for s in spans[1:] if s]
        if len(rest) >= 2:
            map_name, server = rest[-2], rest[-1]
        elif rest:
            server = rest[-1]
    atk = next((t for t in teams if t["role"] == "attack"), None)
    dfn = next((t for t in teams if t["role"] == "defense"), None)
    if not (atk and dfn and started_iso):
        return None
    started = datetime.fromisoformat(started_iso.replace("Z", "+00:00")).astimezone(MSK)
    winner = "attack" if atk["won"] else "defense" if dfn["won"] else None
    return {
        "id": event_id, "url": f"{SITE}/vzp/{event_id}",
        "server": server, "point": point, "map": map_name, "size": size,
        "attack": atk["name"], "defense": dfn["name"], "winner": winner,
        "started": started, "duration_min": duration,
    }


# ── event page ────────────────────────────────────────────────────────────────

_STAT_KEYS = {"Убийства": "kills", "Урон": "damage", "HIT%": "hit", "HS%": "hs"}


def parse_event(html: str) -> dict | None:
    """Score, per-side stats, MVP, map size and format of one event page."""
    for table in _streams(html):
        for node in table.values():
            root = _resolve(node, table)
            out = _parse_event_tree(root)
            if out:
                return out
    return None


_ROSTER_HEAD = ["Игрок", "K", "D", "Урон", "HIT%", "HS%"]


def _parse_roster(table_el) -> list[dict] | None:
    """Players of one side; None if this is not a roster or any row looks unfamiliar
    (half a roster on the banner would be worse than none)."""
    inner = list(_elements(table_el[3].get("children")))
    if [_text(e).strip() for e in inner if e[1] == "th"] != _ROSTER_HEAD:
        return None
    players = []
    for tr in (e for e in inner if e[1] == "tr"):
        kids = list(_elements(tr[3].get("children")))
        cells = [_text(e).replace("\xa0", " ").strip() for e in kids if e[1] == "td"]
        if not cells:
            continue                                  # header row
        name = next((_text(e).strip() for e in kids if str(e[3].get("href", "")).startswith("/players/")), "")
        if len(cells) != len(_ROSTER_HEAD) or not name:
            return None
        kills, deaths = _num(cells[1]), _num(cells[2])
        if kills is None or deaths is None:
            return None
        players.append({"name": name, "kills": kills, "deaths": deaths, "damage": _num(cells[3]),
                        "hit": cells[4] or "—", "hs": cells[5] or "—",
                        "mvp": any(e[1] == "span" and _text(e) == "MVP" for e in kids)})
    return players or None


def pick_mvp(players: list[dict]) -> dict | None:
    """The site's own mark, else the most damage among players with a kill."""
    best = next((p for p in players if p.get("mvp")), None) or max(
        (p for p in players if p["kills"]), key=lambda p: p["damage"] or 0, default=None)
    return {k: best[k] for k in ("name", "kills", "damage")} if best else None


def _parse_event_tree(root) -> dict | None:
    sides: list[dict] = []
    rosters: list[list[dict]] = []
    result = map_label = fmt = None
    mvp = None
    for e in _elements(root):
        tag, cls = e[1], _cls(e)
        if tag == "dl":
            stats = {}
            for item in _elements(e[3].get("children")):
                if item[1] != "div":
                    continue
                kids = [k for k in _elements(item[3].get("children")) if k[1] in ("dd", "dt")]
                dd = next((k for k in kids if k[1] == "dd"), None)
                dt = next((k for k in kids if k[1] == "dt"), None)
                if dd and dt and _text(dt) in _STAT_KEYS:
                    stats[_STAT_KEYS[_text(dt)]] = _text(dd).replace("\xa0", " ").strip()
            if "kills" in stats:
                sides.append(stats)
        elif tag == "table":
            roster = _parse_roster(e)
            if roster:
                rosters.append(roster)
        elif tag == "span" and _text(e).startswith("Победа "):
            result = _text(e)
        elif tag == "span" and "caps rounded-sm border" in cls and "·" in _text(e) and map_label is None:
            map_label = _text(e).replace(" · ", " ·").replace("·", " · ").replace("  ", " ").strip()
        elif tag == "span" and _text(e).startswith("Формат:"):
            nums = re.findall(r"\d+", _text(e))
            fmt = f"{nums[0]} на {nums[1]}" if len(nums) >= 2 else None
        elif tag == "tr" and mvp is None and "MVP" in [_text(x) for x in _elements(e[3].get("children")) if x[1] == "span"]:
            cells = [x for x in _elements(e[3].get("children")) if x[1] == "td"]
            name = next((_text(x) for x in _elements(e[3].get("children"))
                         if str(x[3].get("href", "")).startswith("/players/")), "")
            if len(cells) >= 4 and name:
                mvp = {"name": name.strip(), "kills": _num(_text(cells[1])), "damage": _num(_text(cells[3]))}
    if len(sides) < 2 or not result:
        return None
    a, d = sides[0], sides[1]
    if len(rosters) != 2:                             # attack first, defense second — or nothing
        rosters = [None, None]
    elif mvp is None:
        mvp = pick_mvp(rosters[0] + rosters[1])
    return {
        "kills_attack": _num(a.get("kills")), "kills_defense": _num(d.get("kills")),
        "damage_attack": _num(a.get("damage")), "damage_defense": _num(d.get("damage")),
        "hs_attack": a.get("hs"), "hs_defense": d.get("hs"),
        "attacker_won": result.strip().lower().endswith("атаки"),
        "map_label": map_label, "format": fmt, "mvp": mvp,
        "players_attack": rosters[0], "players_defense": rosters[1],
    }


# ── fetching ──────────────────────────────────────────────────────────────────

async def _get(session: aiohttp.ClientSession, path: str) -> str:
    async with session.get(f"{SITE}{path}", headers={"User-Agent": UA},
                           timeout=aiohttp.ClientTimeout(total=30)) as resp:
        if resp.status in (403, 429):
            raise VzpBlocked(f"HTTP {resp.status}")
        if resp.status != 200:
            raise RuntimeError(f"vzp-gta5rp.com: HTTP {resp.status}")
        return await resp.text()


async def fetch_finished(session: aiohttp.ClientSession, page: int = 1) -> list[dict]:
    html = await _get(session, "/vzp?status=finished" + (f"&page={page}" if page > 1 else ""))
    rows = parse_finished_list(html)
    if not rows:
        raise VzpLayoutChanged("на странице ВЗП не нашлось ни одного боя — сайт поменял вёрстку?")
    return rows


async def fetch_event(session: aiohttp.ClientSession, event_id: str) -> dict | None:
    return parse_event(await _get(session, f"/vzp/{event_id}"))


# ── text helpers ──────────────────────────────────────────────────────────────

def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def group_thousands(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def ended_at(row: dict) -> datetime | None:
    if row.get("duration_min") is None:
        return None
    return row["started"] + timedelta(minutes=row["duration_min"])
