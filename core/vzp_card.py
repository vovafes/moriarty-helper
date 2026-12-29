"""Family VZP banner (variant B). render(theme, event) -> PNG bytes. Pillow only; the same file in diamond and moriarty.

event: one item of famqstats data/vzp_feed.json. Our family is always on the left, the result is from our side."""
import io, math
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageFilter
A=Path(__file__).resolve().parent.parent/"assets"/"vzp"
W=1893; X0,X1=120,1773
WHITE=(255,255,255); WIN=(107,232,128); LOSE=(255,92,92); GOLD=(255,196,61)
THEMES={
 "diamond":{"name":"DIAMOND","accent":(168,110,255),"muted":(176,166,196),"panel":(14,6,28,170),"edge":(150,90,255,120),"row":(150,100,255,22),
            "mvp":(255,196,61,40),"footer":"DISCORD.GG/DIAMONDFAMILY","art_h":560,"art_x":40,"art_y":0},
 "moriarty":{"name":"MORIARTY","accent":(214,220,232),"muted":(158,163,174),"panel":(8,9,12,165),"edge":(220,226,240,80),"row":(255,255,255,14),
            "mvp":(255,196,61,34),"footer":"MORIARTY FAMILY","art_h":520,"art_x":110,"art_y":24},
}
COLS=(("K",.467),("D",.540),("УРОН",.648),("HIT%",.785),("HS%",.920))
@lru_cache(64)
def F(size,wt):
    f=ImageFont.truetype(str(A/"Unbounded.ttf"),size); f.set_variation_by_axes([wt]); return f
def num(n): return "—" if n is None else f"{n:,}".replace(",", " ")
def plural(n,a,b,c): return a if n%10==1 and n%100!=11 else b if 2<=n%10<=4 and not 12<=n%100<=14 else c
def fit(d,t,f,w):
    if d.textlength(t,font=f)<=w: return t
    while t and d.textlength(t+"…",font=f)>w: t=t[:-1].rstrip()
    return t+"…"
def norm(n): return "".join(c for c in n if c.isalnum()).lower()
def star(cv,cx,cy,r):
    s=4; D=int(r*2)+4; im=Image.new("RGBA",(D*s,D*s),GOLD+(0,)); c=D*s/2
    ImageDraw.Draw(im).polygon([(c+(r if i%2==0 else r*.45)*s*math.cos(-math.pi/2+i*math.pi/5),c+(r if i%2==0 else r*.45)*s*math.sin(-math.pi/2+i*math.pi/5)) for i in range(10)],fill=GOLD+(255,))
    cv.alpha_composite(im.resize((D,D),Image.LANCZOS),(round(cx-D/2),round(cy-D/2)))
def glow_text(cv,xy,t,f,fill,anchor,blur=18,alpha=150):
    g=Image.new("RGBA",cv.size,fill+(0,)); ImageDraw.Draw(g).text(xy,t,font=f,fill=fill+(alpha,),anchor=anchor)
    cv.alpha_composite(g.filter(ImageFilter.GaussianBlur(blur))); ImageDraw.Draw(cv).text(xy,t,font=f,fill=fill,anchor=anchor)
def background(theme,h):
    b=Image.open(A/"bg.png").convert("RGB"); out=Image.new("RGB",(W,h)); cut=min(700,h)
    out.paste(b.crop((0,0,W,cut)),(0,0))
    if h>cut: out.paste(b.crop((0,cut,W,b.height)).resize((W,h-cut),Image.BICUBIC),(0,cut))
    return out.convert("RGBA")
def table(cv,T,x0,x1,y,rows,row_h,fs,mvp):
    w=x1-x0; d=ImageDraw.Draw(cv); hf=F(max(14,fs-5),500)
    d.text((x0+14,y+18),"ИГРОК",font=hf,fill=T["muted"],anchor="lm")
    for l,s in COLS: d.text((x0+w*s,y+18),l,font=hf,fill=T["muted"],anchor="mm")
    y+=38; lay=Image.new("RGBA",cv.size,(0,0,0,0)); ld=ImageDraw.Draw(lay)
    for i,p in enumerate(rows):
        c=T["mvp"] if p is mvp else T["row"] if i%2==0 else None
        if c: ld.rounded_rectangle((x0,y+i*row_h,x1,y+(i+1)*row_h-3),radius=8,fill=c)
    cv.alpha_composite(lay); d=ImageDraw.Draw(cv)
    for i,p in enumerate(rows):
        cy=y+i*row_h+row_h/2-1; nw=w*.435-(44 if p is mvp else 14); z=fs
        while z>fs-4 and d.textlength(p["name"],font=F(z,600))>nw: z-=1
        f=F(z,600); n=fit(d,p["name"],f,nw)
        d.text((x0+14,cy),n,font=f,fill=WHITE,anchor="lm")
        if p is mvp: star(cv,x0+32+d.textlength(n,font=f),cy,fs*.5)
        for (l,s),v in zip(COLS,(str(p["kills"]),str(p["deaths"]),num(p["damage"]),p["hit"],p["hs"])):
            d.text((x0+w*s,cy),v,font=F(fs,700 if l=="K" else 500),fill=WHITE if l=="УРОН" or (l=="K" and p["kills"]) else T["muted"],anchor="mm")
def best_player(us, players, mvp):
    """(is it the fight's MVP, player): the MVP if ours, else our most damage among those with a kill."""
    ours=next((p for p in players if mvp and p["name"]==mvp["name"] and p["kills"]==mvp.get("kills",p["kills"])),None)
    if ours: return True,ours
    return False,max(players,key=lambda p:(p["kills"]>0,p["damage"] or 0),default=None)
def side_of(event, family):
    """"attack" | "defense" | None. Compares letters and digits only: the site writes «M O R I A R T Y»."""
    f=norm(family)
    return next((s for s in ("attack","defense") if f and norm(event.get(s) or "")==f),None)
def render(theme, event, us, footer=None):
    T=THEMES[theme]; det=event["detail"]; em="defense" if us=="attack" else "attack"
    won=det["attacker_won"]==(us=="attack"); rc=WIN if won else LOSE
    P={s:det.get(f"players_{s}") or [] for s in (us,em)}; m=det.get("mvp")
    is_mvp,b=best_player(us,P[us],m)
    mvp=b if is_mvp else next((p for p in P[em] if m and p["name"]==m["name"]),None)
    n=max(map(len,P.values())); summary=n>15; row_h,fs=(46,21) if n<=10 or summary else (36,18)
    if summary: P={s:sorted(v,key=lambda p:-(p["damage"] or 0))[:3] for s,v in P.items()}
    nrows=3 if summary else n; top=480; tt=top+14
    pb=tt+56+(38+nrows*row_h if n else 0)+22; H=pb+(84 if b else 20)+100
    cv=background(theme,H); st=datetime.fromisoformat(event["started"]); enemy=event[em].upper()
    k,_,sz=(x.strip() for x in (det.get("map_label") or event.get("map") or "").partition("·"))
    place=[event.get("point"),f"{k} ({sz})" if sz else k]
    when=[det.get("format") and f"до {det['format']}",event.get("duration_min") is not None and f"{event['duration_min']} мин",f"{st:%H:%M} МСК"]
    ks,ke=("?" if v is None else str(v) for v in (det.get(f"kills_{us}"),det.get(f"kills_{em}")))
    ar=Image.open(A/"art.png"); ar=ar.resize((round(ar.width*T["art_h"]/ar.height),T["art_h"]),Image.LANCZOS)
    halo=Image.new("RGBA",cv.size,T["accent"]+(0,)); cx=W-T["art_x"]-ar.width/2
    ImageDraw.Draw(halo).ellipse((cx-250,20,cx+250,470),fill=T["accent"]+(90,)); cv.alpha_composite(halo.filter(ImageFilter.GaussianBlur(80)))
    cv.alpha_composite(ar,(W-T["art_x"]-ar.width,T["art_y"]))
    pan=Image.new("RGBA",cv.size,(0,0,0,0)); pd=ImageDraw.Draw(pan)
    pd.rounded_rectangle((X0,top,X1,pb),radius=20,fill=T["panel"],outline=T["edge"],width=2)
    pd.line((W/2,tt+20,W/2,pb-22),fill=T["edge"][:3]+(50,),width=2); cv.alpha_composite(pan)
    d=ImageDraw.Draw(cv)
    d.text((X0,78),f"ВЗП · {(event.get('server') or '').upper()} · {'АТАКА' if us=='attack' else 'ЗАЩИТА'}",font=F(26,600),fill=T["accent"],anchor="lm")
    glow_text(cv,(X0-4,168),"ПОБЕДА" if won else "ПОРАЖЕНИЕ",F(92,900),rc,"lm",26,120); d=ImageDraw.Draw(cv)
    sf=F(64,800); x=X0
    for t,c in ((ks,WHITE),(" : ",T["muted"]),(ke,WHITE)): d.text((x,284),t,font=sf,fill=c,anchor="lm"); x+=d.textlength(t,font=sf)
    d.text((x+40,284),fit(d,f"против {enemy}",F(34,700),1220-x),font=F(34,700),fill=WHITE,anchor="lm")
    for y,bits in ((372,place),(412,when)): d.text((X0,y),fit(d," · ".join(z for z in bits if z).upper(),F(23,500),1120),font=F(23,500),fill=T["muted"],anchor="lm")
    for s,x0,x1 in ((us,X0+34,W//2-30),(em,W//2+30,X1-34)):
        d=ImageDraw.Draw(cv); f=F(24,700); name=T["name"] if s==us else enemy
        if summary: name=f"{name} · ТОП-3 ИЗ {len(det[f'players_{s}'] or [])}"
        d.text((x0+14,tt+34),fit(d,name,f,450),font=f,fill=T["accent"] if s==us else WHITE,anchor="lm")
        d.text((x1-14,tt+34),f"{num(det.get(f'damage_{s}'))} УРОНА",font=F(22,600),fill=WHITE,anchor="rm")
        if P[s]: table(cv,T,x0,x1,tt+56,P[s],row_h,fs,mvp)
    d=ImageDraw.Draw(cv)
    if b:
        tail=f" — {b['kills']} {plural(b['kills'],'убийство','убийства','убийств')}, {num(b['damage'])} урона"
        parts=(("MVP боя: " if is_mvp else "Лучший у нас: ",F(28,700),GOLD),(b["name"],F(28,700),WHITE),(tail,F(28,500),WHITE))
        x=W/2-(sum(d.textlength(t,font=f) for t,f,_ in parts)+42)/2; cy=pb+50; star(cv,x+16,cy,17); x+=42
        for t,f,c in parts: d.text((x,cy),t,font=f,fill=c,anchor="lm"); x+=d.textlength(t,font=f)
    d.text((X0,H-52),fit(d,(footer or T["footer"]).upper(),F(22,500),660),font=F(22,500),fill=T["muted"],anchor="lm")
    d.text((X1,H-52),f"{st:%d.%m.%Y}",font=F(22,500),fill=T["muted"],anchor="rm")
    lg=Image.open(A/"logo.png"); lg=lg.resize((round(lg.width*74/lg.height),74),Image.LANCZOS); cv.alpha_composite(lg,((W-lg.width)//2,H-90))
    buf=io.BytesIO(); cv.convert("RGB").save(buf,"PNG",optimize=True); return buf.getvalue()
