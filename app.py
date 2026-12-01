"""ZeroKey Clipper - keyless, YouTube-only AI-free clip finder. Single FastAPI server."""
import os, re, json, time, uuid, shutil, base64, zipfile, subprocess, threading, asyncio, urllib.request
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import yt_dlp
from yt_dlp.utils import download_range_func

BASE = Path(__file__).parent
WORK = Path(os.environ.get("WORK_DIR", "/tmp/zerokey")); WORK.mkdir(parents=True, exist_ok=True)
TTL = 30 * 60
JOBS, INFO_CACHE = {}, {}
YT_RE = re.compile(r"(youtube\.com/(watch\?|shorts/|live/)|youtu\.be/)")
FMT = "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720][ext=mp4]/best"
SIZES = {"9:16": (720, 1280), "1:1": (720, 720), "16:9": (1280, 720)}
# style -> (text colour, highlight colour) in ASS &HAABBGGRR
STYLES = {"yellow": ("&H00FFFFFF", "&H0000E5FF"), "green": ("&H00FFFFFF", "&H0014FF39"), "white": ("&H00FFFFFF", "&H00FFFFFF")}
HYPE = set("wow omg crazy insane unbelievable amazing incredible secret never always best worst biggest literally shocking money free huge".split())
HOOKS = {"how", "why", "what", "this", "here", "never", "stop", "you", "if", "the", "nobody", "everyone"}


class Cancelled(Exception): pass


def base_opts():
    o = {"quiet": True, "no_warnings": True, "noplaylist": True, "sleep_interval_requests": 1}
    b = os.environ.get("YT_COOKIES_B64")
    if b:
        p = WORK / "cookies.txt"; p.write_bytes(base64.b64decode(b)); o["cookiefile"] = str(p)
    return o


def get_info(url):
    c = INFO_CACHE.get(url)
    if c and time.time() - c[0] < 300: return c[1]
    o = base_opts() | {"skip_download": True, "writesubtitles": True, "writeautomaticsub": True, "subtitlesformat": "json3/vtt"}
    with yt_dlp.YoutubeDL(o) as y: info = y.extract_info(url, download=False)
    INFO_CACHE[url] = (time.time(), info)
    return info


# ---------------------------------------------------------------- captions
def clean(s): return re.sub(r"\[[^\]]*\]|[♪♫]|>>", "", s).replace("\n", " ").strip()


def spread(text, a, b):
    t = text.split()
    if not t: return []
    st = (b - a) / len(t)
    return [(a + i * st, a + (i + 1) * st, w) for i, w in enumerate(t)]


def pick_caption(info):
    lang = (info.get("language") or "en").split("-")[0]
    for src in ("subtitles", "automatic_captions"):
        d = info.get(src) or {}
        keys = [k for k in d if k.split("-")[0] == lang] or [k for k in d if k.split("-")[0] == "en"]
        for k in keys:
            fm = {f.get("ext"): f.get("url") for f in d[k] if f.get("url")}
            for ext in ("json3", "vtt"):
                if ext in fm: return ext, fm[ext]
    return None, None


def fetch(url):
    r = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    return urllib.request.urlopen(r, timeout=30).read().decode("utf-8", "replace")


def parse_json3(raw):
    out = []
    for ev in json.loads(raw).get("events", []):
        segs = ev.get("segs")
        if not segs: continue
        t0 = ev.get("tStartMs", 0) / 1000; t1 = t0 + ev.get("dDurationMs", 0) / 1000
        sp = [(t0 + s.get("tOffsetMs", 0) / 1000, clean(s.get("utf8", ""))) for s in segs]
        sp = [x for x in sp if x[1]]
        for i, (a, txt) in enumerate(sp):
            b = sp[i + 1][0] if i + 1 < len(sp) else t1
            b = min(max(b, a + .3), a + .5 * max(1, len(txt.split())))
            for w in spread(txt, a, b):
                if not out or w[0] >= out[-1][0] - .01: out.append(w)
    return out


def vt(s):
    return sum(float(x) * m for x, m in zip(reversed(s.split(":")), (1, 60, 3600)))


def parse_vtt(raw):
    out, prev = [], set()
    for blk in re.split(r"\n\s*\n", raw.replace("\r", "")):
        ls = blk.split("\n")
        k = next((i for i, l in enumerate(ls) if "-->" in l), None)
        if k is None: continue
        m = re.search(r"([\d:.]+)\s*-->\s*([\d:.]+)", ls[k])
        a, b = vt(m.group(1)), vt(m.group(2))
        allx = [x for x in (clean(re.sub(r"<[^>]+>", "", l)) for l in ls[k + 1:]) if x]
        new = [x for x in allx if x not in prev]; prev = set(allx)
        for w in spread(" ".join(new), a, max(b, a + .3)):
            if not out or w[0] >= out[-1][0] - .01: out.append(w)
    return out


def boundaries(words):
    starts, ends = ([words[0][0]] if words else []), []
    for i, (s, e, w) in enumerate(words):
        nxt = words[i + 1][0] if i + 1 < len(words) else None
        if nxt is None or re.search(r"[.!?…]$", w) or nxt - e > .8:
            ends.append(e)
            if nxt is not None: starts.append(nxt)
    return starts, ends


# ---------------------------------------------------------------- signals
def heat_energy(heat, dur):
    e = [0.0] * (int(dur) + 2)
    for h in heat:
        for t in range(int(h["start_time"]), min(len(e), int(h["end_time"]) + 1)): e[t] = h["value"]
    return e


def audio_energy(url, dur, d):
    o = base_opts() | {"format": "worstaudio/worst", "outtmpl": str(d / "audio.%(ext)s")}
    with yt_dlp.YoutubeDL(o) as y:
        path = y.prepare_filename(y.extract_info(url, download=True))
    try:
        af = "aresample=8000,asetnsamples=n=8000:p=0,astats=metadata=1:reset=1,ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-"
        r = subprocess.run(["ffmpeg", "-v", "error", "-threads", "2", "-i", path, "-af", af, "-f", "null", "-"], capture_output=True, text=True)
        e, t = [0.0] * (int(dur) + 2), 0
        for l in r.stdout.splitlines():
            if "pts_time:" in l: t = int(float(l.split("pts_time:")[1]))
            elif "RMS_level=" in l and t < len(e):
                v = l.split("=")[1]; v = -90.0 if "inf" in v else float(v)
                e[t] = min(1, max(0, (v + 55) / 40))
        return e
    finally:
        Path(path).unlink(missing_ok=True)


def caption_score(words, s, e):
    ws = [w for w in words if s <= w[0] < e]
    if len(ws) < 5: return 0
    pace = min(1, len(ws) / (e - s) / 4)
    first = " ".join(w[2] for w in ws[:8]).lower()
    hook = 1 if (re.search(r"\d", first) or first.split()[0].strip(",.") in HOOKS or "?" in first) else 0
    hype = min(1, sum(re.sub(r"\W", "", w[2]).lower() in HYPE for w in ws) / 3 + sum(("!" in w[2]) for w in ws) / 6)
    return .5 * pace + .25 * hook + .25 * hype


def find_clips(words, dur, energy, has_heat, mn, mx, n):
    tgt, starts, ends = (mn + mx) / 2, *boundaries(words)
    cands, t = [], 0
    while t + mn <= dur:
        s, e = t, min(dur, t + tgt)
        c = caption_score(words, s, e)
        if energy:
            seg = energy[int(s):int(e) + 1] or [0]
            en = .5 * max(seg) + .5 * sum(seg) / len(seg)
            sc = .65 * en + .35 * c
        else: en, sc = 0, c
        cands.append((sc, s, e, c, en)); t += 5
    cands.sort(reverse=True); picked = []
    for sc, s, e, c, en in cands:
        if len(picked) >= n: break
        if starts: s = min(starts, key=lambda x: abs(x - s))
        ok = [x for x in ends if mn <= x - s <= mx]
        e = min(ok, key=lambda x: abs(x - e)) if ok else min(dur, s + tgt)
        if any(s < p["end"] + 5 and e > p["start"] - 5 for p in picked): continue
        first = " ".join(w[2] for w in words if w[0] >= s - .01)[:200]
        title = re.split(r"(?<=[.!?])\s", first)[0][:60].strip() or "Highlight"
        badge = ("Most Replayed Peak" if has_heat else "High Energy Audio") if energy and en >= c else "Fast Pace Hook"
        picked.append({"start": round(s, 2), "end": round(e, 2), "title": title, "badge": badge,
                       "viral_score": int(min(99, 45 + 55 * sc)), "rev": 0, "ready": False, "busy": False})
    return picked


# ---------------------------------------------------------------- subtitles + render
def chunk(words, size):
    out, cur = [], []
    for w in words:
        if cur and (len(cur) >= size or w[0] - cur[-1][1] > .6 or re.search(r"[.!?,]$", cur[-1][2])): out.append(cur); cur = []
        cur.append(w)
    return out + ([cur] if cur else [])


def ts(t, kind):
    h, m, s = int(t // 3600), int(t % 3600 // 60), t % 60
    return f"{h}:{m:02d}:{s:05.2f}" if kind == "ass" else f"{h:02d}:{m:02d}:{int(s):02d},{int(round((s % 1) * 1000)) % 1000:03d}"


def make_ass(chs, W, H, style):
    pc, hc = STYLES[style]; fs, mv = (74, 420) if H > W else (54, 70)
    out = [f"[Script Info]\nScriptType: v4.00+\nPlayResX: {W}\nPlayResY: {H}\n\n[V4+ Styles]\n"
           "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding\n"
           f"Style: D,Arial,{fs},{pc},{pc},&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,5,2,2,40,40,{mv},1\n\n"
           "[Events]\nFormat: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text\n"]
    for ch in chs:
        for k, w in enumerate(ch):
            end = ch[k + 1][0] if k + 1 < len(ch) else w[1]
            txt = " ".join((f"{{\\c{hc}}}{x[2].upper()}{{\\c{pc}}}" if j == k else x[2].upper()) for j, x in enumerate(ch))
            out.append(f"Dialogue: 0,{ts(w[0], 'ass')},{ts(max(end, w[0] + .1), 'ass')},D,,0,0,0,,{txt}\n")
    return "".join(out)


def make_srt(chs):
    return "".join(f"{i}\n{ts(c[0][0], 'srt')} --> {ts(c[-1][1], 'srt')}\n{' '.join(w[2] for w in c)}\n\n" for i, c in enumerate(chs, 1))


def download_section(url, s, e, base):
    o = base_opts() | {"format": FMT, "outtmpl": str(base) + ".%(ext)s", "merge_output_format": "mp4"}
    off = s
    try:
        with yt_dlp.YoutubeDL(o | {"download_ranges": download_range_func(None, [(s, e)]), "force_keyframes_at_cuts": True}) as y: y.download([url])
    except Exception:  # stream without section support -> full 720p download, trimmed by ffmpeg
        for p in base.parent.glob(base.name + ".*"): p.unlink(missing_ok=True)
        with yt_dlp.YoutubeDL(o) as y: y.download([url])
        off = 0
    src = next(p for p in base.parent.glob(base.name + ".*") if p.suffix in (".mp4", ".mkv", ".webm"))
    return src, off


def vfilter(aspect, frame, has_ass, ass):
    W, H = SIZES[aspect]
    if aspect == "9:16" and frame == "blur":
        base = (f"[0:v]split[a][b];[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=20:5[bg];"
                f"[b]scale={W}:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2[v0]")
    elif aspect == "9:16": base = f"[0:v]crop='min(iw,ih*9/16)':'min(ih,iw*16/9)',scale={W}:{H}[v0]"
    elif aspect == "1:1": base = f"[0:v]crop='min(iw,ih)':'min(iw,ih)',scale={W}:{H}[v0]"
    else: base = f"[0:v]scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2[v0]"
    return base + (f";[v0]subtitles={ass}[v]" if has_ass else ";[v0]null[v]")


def render_clip(job, i, words):
    c, o, d = job["clips"][i], job["opts"], job["dir"]
    s, e = c["start"], c["end"]
    c["busy"] = True
    try:
        src, off = download_section(job["url"], s, e, d / f"src{i}")
        rel = [(max(0, a - s), min(e - s, b - s), w) for a, b, w in words]
        W, H = SIZES[o["aspect"]]; chs = chunk(rel, 3 if H > W else 4)
        (d / f"clip{i}.srt").write_text(make_srt(chs), encoding="utf-8")
        has_ass = o["style"] != "none" and bool(rel)
        if has_ass: (d / f"c{i}.ass").write_text(make_ass(chs, W, H, o["style"]), encoding="utf-8")
        out = d / f"clip{i}.mp4"
        cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{s - off:.2f}", "-i", src.name, "-t", f"{e - s:.2f}",
               "-filter_complex", vfilter(o["aspect"], o["frame"], has_ass, f"c{i}.ass"), "-map", "[v]", "-map", "0:a?",
               "-c:v", "libx264", "-preset", "ultrafast", "-crf", "24", "-threads", "2", "-c:a", "aac", "-b:a", "128k",
               "-movflags", "+faststart", out.name]
        r = subprocess.run(cmd, cwd=d, capture_output=True, text=True)
        if r.returncode: raise RuntimeError("FFmpeg failed: " + r.stderr[-300:])
        c["text"] = " ".join(w[2] for w in words); c["rev"] += 1; c["ready"] = True
    finally:
        for p in d.glob(f"src{i}.*"): p.unlink(missing_ok=True)
        (d / f"c{i}.ass").unlink(missing_ok=True)
        c["busy"] = False


# ---------------------------------------------------------------- job runner
def stage(job, name, pct):
    if job["cancel"]: raise Cancelled()
    job["stage"], job["progress"] = name, pct


def run_job(job):
    o = job["opts"]
    try:
        stage(job, "Inspecting YouTube Link", 5)
        info = get_info(job["url"]); dur = info.get("duration") or 0
        if not dur: raise RuntimeError("Could not read video duration (live streams in progress are not supported).")
        stage(job, "Reading Heatmap & Captions", 20)
        words = []
        kind, u = pick_caption(info)
        if u:
            try: words = parse_json3(fetch(u)) if kind == "json3" else parse_vtt(fetch(u))
            except Exception: words = []
        job["words"] = words
        heat = info.get("heatmap"); energy = None
        if heat: energy = heat_energy(heat, dur)
        elif dur <= 4 * 3600:
            stage(job, "Reading Heatmap & Captions (scanning audio)", 30)
            try: energy = audio_energy(job["url"], dur, job["dir"])
            except Exception: energy = None
        stage(job, "Finding Top Clips", 45)
        clips = find_clips(words, dur, energy, bool(heat), o["minlen"], o["maxlen"], o["max_clips"])
        if not clips: raise RuntimeError("No suitable clips found for this video.")
        job["clips"] = clips
        for i, c in enumerate(clips):
            stage(job, f"Cutting & Burning Subtitles ({i + 1}/{len(clips)})", 50 + 48 * i // len(clips))
            render_clip(job, i, [w for w in words if c["start"] <= w[0] < c["end"]])
        job["progress"], job["stage"], job["status"] = 100, "Done", "done"
    except Cancelled: job["status"], job["stage"] = "cancelled", "Cancelled"
    except Exception as ex: job["status"], job["error"] = "error", str(ex)[:400]


def public(j):
    return {"status": j["status"], "stage": j["stage"], "progress": j["progress"], "error": j.get("error"),
            "clips": [{k: v for k, v in c.items()} | {"id": i} for i, c in enumerate(j["clips"])]}


def janitor():
    while True:
        time.sleep(60)
        for k in [k for k, j in JOBS.items() if time.time() - j["t"] > TTL]:
            shutil.rmtree(JOBS.pop(k)["dir"], ignore_errors=True)


# ---------------------------------------------------------------- API
app = FastAPI(title="ZeroKey Clipper")
threading.Thread(target=janitor, daemon=True).start()


class UrlReq(BaseModel): url: str


class JobReq(BaseModel):
    url: str; aspect: str = "9:16"; frame: str = "crop"; minlen: int = 30; maxlen: int = 60
    max_clips: int = 5; style: str = "yellow"


class EditReq(BaseModel): start: float; end: float; text: str = ""


def job_or_404(jid):
    if jid not in JOBS: raise HTTPException(404, "Job expired or not found")
    return JOBS[jid]


@app.post("/api/inspect")
def inspect(r: UrlReq):
    if not YT_RE.search(r.url): raise HTTPException(400, "Paste a YouTube link (watch, youtu.be, live or Shorts).")
    try: i = get_info(r.url.strip())
    except Exception as ex: raise HTTPException(400, f"Could not read that video: {str(ex)[:200]}")
    return {"title": i.get("title"), "channel": i.get("channel") or i.get("uploader"), "duration": i.get("duration"),
            "thumbnail": i.get("thumbnail"), "has_heatmap": bool(i.get("heatmap"))}


@app.post("/api/jobs")
def create_job(r: JobReq):
    if not YT_RE.search(r.url): raise HTTPException(400, "Paste a YouTube link.")
    if r.aspect not in SIZES or r.style not in (*STYLES, "none") or r.frame not in ("crop", "blur"): raise HTTPException(400, "Bad option")
    jid = uuid.uuid4().hex[:10]; d = WORK / jid; d.mkdir(parents=True)
    job = {"url": r.url.strip(), "dir": d, "t": time.time(), "status": "running", "stage": "Queued", "progress": 0, "cancel": False,
           "clips": [], "words": [], "opts": {"aspect": r.aspect, "frame": r.frame, "style": r.style, "minlen": max(10, r.minlen),
                                                "maxlen": max(r.maxlen, r.minlen + 5), "max_clips": min(6, max(1, r.max_clips))}}
    JOBS[jid] = job
    threading.Thread(target=run_job, args=(job,), daemon=True).start()
    return {"job_id": jid}


@app.get("/api/jobs/{jid}/events")
async def events(jid: str):
    async def gen():
        last = None
        while True:
            j = JOBS.get(jid)
            if not j: yield 'data: {"status":"gone"}\n\n'; return
            p = public(j); s = json.dumps(p)
            if s != last: yield f"data: {s}\n\n"; last = s
            if p["status"] in ("done", "error", "cancelled") and not any(c["busy"] for c in p["clips"]): return
            await asyncio.sleep(.8)
    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/jobs/{jid}/cancel")
def cancel(jid: str): job_or_404(jid)["cancel"] = True; return {"ok": True}


@app.post("/api/jobs/{jid}/clips/{i}/render")
def rerender(jid: str, i: int, r: EditReq):
    j = job_or_404(jid)
    if i >= len(j["clips"]) or j["clips"][i]["busy"]: raise HTTPException(409, "Clip is busy or missing")
    c = j["clips"][i]; c["start"], c["end"] = max(0, r.start), r.end
    if c["end"] - c["start"] < 5: raise HTTPException(400, "Clip must be at least 5 seconds")
    words = [w for w in j["words"] if c["start"] <= w[0] < c["end"]]
    if r.text.strip() and r.text.strip() != " ".join(w[2] for w in words):
        words = spread(r.text.strip(), words[0][0] if words else c["start"], words[-1][1] if words else c["end"])
    j["t"] = time.time(); c["busy"] = True
    def go():
        try: render_clip(j, i, words)
        except Exception as ex: c["busy"] = False; j["error"] = str(ex)[:300]
    threading.Thread(target=go, daemon=True).start()
    return {"ok": True}


@app.get("/api/jobs/{jid}/clips/{i}/{kind}")
def download(jid: str, i: int, kind: str):
    j = job_or_404(jid)
    if kind not in ("mp4", "srt"): raise HTTPException(404)
    p = j["dir"] / f"clip{i}.{kind}"
    if not p.exists(): raise HTTPException(404, "Not ready")
    return FileResponse(p, filename=f"zerokey_clip_{i + 1}.{kind}", media_type="video/mp4" if kind == "mp4" else "text/plain")


@app.get("/api/jobs/{jid}/zip")
def zip_all(jid: str):
    j = job_or_404(jid); z = j["dir"] / "all.zip"
    with zipfile.ZipFile(z, "w") as zf:
        for p in sorted(j["dir"].glob("clip*.*")): zf.write(p, p.name)
    return FileResponse(z, filename="zerokey_clips.zip")


app.mount("/", StaticFiles(directory=BASE / "static", html=True), name="static")
