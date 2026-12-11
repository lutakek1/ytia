import os, re, uuid, json, time, shutil, subprocess
from pathlib import Path
from typing import Optional
from fastapi import FastAPI, HTTPException, UploadFile, File, Form
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import httpx
from google import genai

app = FastAPI(title="WowCut Studio UA")
WORK_DIR = Path("/tmp/wowcut_jobs")
WORK_DIR.mkdir(parents=True, exist_ok=True)
STATIC_DIR = Path("static")
STATIC_DIR.mkdir(exist_ok=True)
app.mount("/jobs", StaticFiles(directory=str(WORK_DIR)), name="jobs")

def cleanup_old_jobs(max_age_sec: int = 7200):
    now = time.time()
    for item in WORK_DIR.iterdir():
        try:
            if now - item.stat().st_mtime > max_age_sec and item.is_file():
                item.unlink()
        except Exception:
            pass

class UrlRequest(BaseModel):
    url: str

class TranslateRequest(BaseModel):
    words: list
    target_lang: str
    gemini_key: Optional[str] = ""

class BrollRequest(BaseModel):
    query: str
    pexels_key: Optional[str] = ""

@app.get("/health")
def health_check():
    cleanup_old_jobs()
    return {"status": "online", "service": "wowcut-studio-ua"}

@app.get("/", response_class=HTMLResponse)
def serve_index():
    p = STATIC_DIR / "index.html"
    return p.read_text(encoding="utf-8") if p.exists() else "<h3>static/index.html not found</h3>"

@app.post("/api/upload-file")
async def upload_local_video(file: UploadFile = File(...)):
    cleanup_old_jobs()
    job_id = uuid.uuid4().hex[:10]
    ext = Path(file.filename or "video.mp4").suffix.lower() or ".mp4"
    raw_path = WORK_DIR / f"{job_id}_raw{ext}"
    final_path = WORK_DIR / f"{job_id}.mp4"
    with open(raw_path, "wb") as buf:
        shutil.copyfileobj(file.file, buf)
    if ext != ".mp4":
        subprocess.run(["ffmpeg", "-y", "-i", str(raw_path), "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-c:a", "aac", "-b:a", "128k", str(final_path)], check=True, capture_output=True)
        raw_path.unlink(missing_ok=True)
    else:
        raw_path.rename(final_path)
    return {"job_id": job_id, "video_url": f"/jobs/{final_path.name}", "filename": file.filename}

@app.post("/api/download-url")
def download_from_url(req: UrlRequest):
    cleanup_old_jobs()
    url = req.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="Empty URL")
    job_id = uuid.uuid4().hex[:10]
    out_template = str(WORK_DIR / f"{job_id}.%(ext)s")
    cmd = ["yt-dlp", "-f", "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720][ext=mp4]/best", "--merge-output-format", "mp4", "--max-filesize", "600M", "--no-playlist", "-o", out_template]
    yt_cookies = os.getenv("YT_COOKIES", "").strip()
    cookie_file = WORK_DIR / "cookies.txt"
    if yt_cookies:
        cookie_file.write_text(yt_cookies, encoding="utf-8")
        cmd.extend(["--cookies", str(cookie_file)])
    elif Path("cookies.txt").exists():
        cmd.extend(["--cookies", "cookies.txt"])
    cmd.append(url)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=240)
        if res.returncode != 0:
            raise HTTPException(status_code=400, detail=f"yt-dlp error: {res.stderr[-300:]}")
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=408, detail="Timeout")
    video_path = WORK_DIR / f"{job_id}.mp4"
    if not video_path.exists():
        found = list(WORK_DIR.glob(f"{job_id}.*"))
        if not found:
            raise HTTPException(status_code=500, detail="File not saved")
        video_path = found[0]
    return {"job_id": job_id, "video_url": f"/jobs/{video_path.name}", "filename": video_path.name}

@app.post("/api/process-ai")
async def process_ai(job_id: str = Form(...), groq_key: str = Form(""), gemini_key: str = Form("")):
    video_path = WORK_DIR / f"{job_id}.mp4"
    if not video_path.exists():
        raise HTTPException(status_code=404, detail="Video not found")
    audio_path = WORK_DIR / f"{job_id}.mp3"
    subprocess.run(["ffmpeg", "-y", "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", str(audio_path)], check=True, capture_output=True)
    w_key = groq_key.strip() or os.getenv("GROQ_API_KEY", "").strip()
    g_key = gemini_key.strip() or os.getenv("GEMINI_API_KEY", "").strip()
    if not w_key:
        raise HTTPException(status_code=400, detail="Groq API Key required")
    async with httpx.AsyncClient(timeout=180.0) as client:
        with open(audio_path, "rb") as f:
            r = await client.post("https://api.groq.com/openai/v1/audio/transcriptions", headers={"Authorization": f"Bearer {w_key}"}, data={"model": "whisper-large-v3-turbo", "response_format": "verbose_json", "timestamp_granularities[]": "word"}, files={"file": (audio_path.name, f, "audio/mpeg")})
            if r.status_code != 200:
                raise HTTPException(status_code=r.status_code, detail=r.text)
            whisper_json = r.json()
    raw_words = whisper_json.get("words", [])
    full_text = whisper_json.get("text", "")
    pauses = []
    for i in range(1, len(raw_words)):
        if raw_words[i]["start"] - raw_words[i - 1]["end"] > 0.65:
            pauses.append({"start": round(raw_words[i - 1]["end"] + 0.12, 2), "end": round(raw_words[i]["start"] - 0.12, 2)})
    clips = []
    if g_key and raw_words:
        try:
            ai = genai.Client(api_key=g_key)
            prompt = f"Find 3-5 viral TikTok/Shorts segments (15-55s) in transcript. Return ONLY valid JSON array of objects with keys: title, score (7.5-9.9), start (float), end (float), reason. Range: {raw_words[0]['start']}s to {raw_words[-1]['end']}s. Transcript: {full_text[:14000]}"
            resp = ai.models.generate_content(model="gemini-2.5-flash", contents=prompt)
            cleaned = re.sub(r"^```json|```$", "", resp.text.strip(), flags=re.MULTILINE).strip()
            clips = json.loads(cleaned)
        except Exception:
            clips = []
    if not clips and raw_words:
        clips = [{"title": "Main Highlight", "score": 8.9, "start": float(raw_words[0]["start"]), "end": min(45.0, float(raw_words[-1]["end"])), "reason": "Opening highlight"}]
    return {"text": full_text, "words": raw_words, "clips": clips, "pauses": pauses}

@app.post("/api/translate")
async def translate_subtitles(req: TranslateRequest):
    g_key = (req.gemini_key or "").strip() or os.getenv("GEMINI_API_KEY", "").strip()
    if not g_key:
        raise HTTPException(status_code=400, detail="Gemini API Key required")
    ai = genai.Client(api_key=g_key)
    words_compact = [{"i": idx, "w": item["word"]} for idx, item in enumerate(req.words)]
    prompt = f"Translate each word to {req.target_lang}, keeping exact item count and index i. Return ONLY JSON array [{{\"i\": 0, \"w\": \"text\"}}]. Data: {json.dumps(words_compact, ensure_ascii=False)}"
    resp = ai.models.generate_content(model="gemini-2.5-flash", contents=prompt)
    cleaned = re.sub(r"^```json|```$", "", resp.text.strip(), flags=re.MULTILINE).strip()
    t_map = {item["i"]: item["w"] for item in json.loads(cleaned)}
    updated = []
    for idx, item in enumerate(req.words):
        c = dict(item)
        if idx in t_map:
            c["word"] = t_map[idx]
        updated.append(c)
    return {"words": updated}

@app.post("/api/broll")
async def search_broll(req: BrollRequest):
    p_key = (req.pexels_key or "").strip() or os.getenv("PEXELS_API_KEY", "").strip()
    if not p_key:
        raise HTTPException(status_code=400, detail="Pexels API Key required")
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.get("https://api.pexels.com/videos/search", headers={"Authorization": p_key}, params={"query": req.query, "per_page": 6, "orientation": "portrait"})
        if r.status_code != 200:
            raise HTTPException(status_code=r.status_code, detail="Pexels API error")
        data = r.json()
    results = []
    for v in data.get("videos", []):
        files = [f for f in v.get("video_files", []) if f.get("file_type") == "video/mp4"]
        files.sort(key=lambda x: x.get("width", 0))
        if files:
            results.append({"id": v["id"], "image": v.get("image"), "url": files[0]["link"]})
    return {"videos": results}

def format_ass_time(sec: float) -> str:
    h, m, s = int(sec // 3600), int((sec % 3600) // 60), int(sec % 60)
    cs = int(round((sec - int(sec)) * 100))
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"

@app.post("/api/export-mp4")
async def export_mp4_server(job_id: str = Form(...), start_time: float = Form(0.0), end_time: float = Form(30.0), aspect: str = Form("9:16"), words_json: str = Form("[]"), primary_color: str = Form("#FACC15"), uppercase: bool = Form(True)):
    video_path = WORK_DIR / f"{job_id}.mp4"
    if not video_path.exists():
        raise HTTPException(status_code=404, detail="Video not found")
    words = json.loads(words_json)
    out_id = uuid.uuid4().hex[:8]
    ass_path = WORK_DIR / f"{job_id}_{out_id}.ass"
    out_mp4 = WORK_DIR / f"wowcut_{out_id}.mp4"
    hc = primary_color.lstrip("#")
    ass_hl = f"&H00{hc[4:6]}{hc[2:4]}{hc[0:2]}".upper() if len(hc) == 6 else "&H0015CCFA"
    rx, ry = (1080, 1920) if aspect == "9:16" else (1920, 1080)
    header = f"[Script Info]\nScriptType: v4.00+\nPlayResX: {rx}\nPlayResY: {ry}\n\n[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\nStyle: Default,DejaVu Sans,74,&H00FFFFFF,{ass_hl},&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,4,2,2,60,60,260,1\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    clip_words = [w for w in words if w["end"] >= start_time and w["start"] <= end_time]
    events = []
    for i in range(0, len(clip_words), 3):
        chunk = clip_words[i:i+3]
        for a_idx, aw in enumerate(chunk):
            ws = max(0.0, aw["start"] - start_time)
            we = max(ws + 0.1, aw["end"] - start_time)
            parts = []
            for j, it in enumerate(chunk):
                t = (it["word"].upper() if uppercase else it["word"]).replace("{", "").replace("}", "")
                parts.append(f"{{\\c{ass_hl}\\b1}}{t}{{\\c&H00FFFFFF&}}" if j == a_idx else t)
            events.append(f"Dialogue: 0,{format_ass_time(ws)},{format_ass_time(we)},Default,,0,0,0,,{' '.join(parts)}")
    ass_path.write_text(header + "\n".join(events), encoding="utf-8")
    dur = max(1.0, end_time - start_time)
    vf = f"scale=-2:1920,crop=1080:1920,ass={ass_path.as_posix()}" if aspect == "9:16" else f"scale=1920:-2,ass={ass_path.as_posix()}"
    res = subprocess.run(["ffmpeg", "-y", "-ss", str(start_time), "-t", str(dur), "-i", str(video_path), "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-c:a", "aac", "-b:a", "128k", str(out_mp4)], capture_output=True, text=True)
    if res.returncode != 0:
        raise HTTPException(status_code=500, detail=f"FFmpeg error: {res.stderr[-300:]}")
    return {"download_url": f"/jobs/{out_mp4.name}", "filename": out_mp4.name}
