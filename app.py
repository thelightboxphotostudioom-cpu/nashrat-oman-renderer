import asyncio
import base64
import gc
import json
import os
import resource
import shutil
import sys
import tempfile
from contextlib import asynccontextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from jinja2 import Environment, FileSystemLoader
from playwright.async_api import async_playwright
from pydantic import BaseModel, Field

import genimage
import library

BUILD_VERSION = os.environ.get("RENDER_GIT_COMMIT", "local-dev")[:12]


def _log_rss(stage: str) -> None:
    # Visible in Render's own log stream even though we can't read it
    # ourselves - at least gives a trail of which stage reached how much
    # memory before any crash, for whoever can see the dashboard.
    rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    print(f"[nvr {BUILD_VERSION}] {stage}: peak_rss={rss_mb:.0f}MB", file=sys.stderr, flush=True)

ROOT = os.path.dirname(os.path.abspath(__file__))

with open(f"{ROOT}/assets/tajawal_base64.css", encoding="utf-8") as f:
    TAJAWAL_CSS = f.read()
with open(f"{ROOT}/assets/khanjar_base64.txt", encoding="utf-8") as f:
    LOGO_B64 = f.read()
with open(f"{ROOT}/assets/khanjar_navy_base64.txt", encoding="utf-8") as f:
    LOGO_NAVY_B64 = f.read()

# The page's one signature background track (user-confirmed 18 Oct 2026):
# same sound on every reel/video post, breaking news included - never swapped
# per post. Bundled with the service so breaking-news-image-to-video clips
# never depend on an external URL for it.
SIGNATURE_MUSIC_PATH = f"{ROOT}/assets/tv-news-theme.mp3"

ENV = Environment(loader=FileSystemLoader(f"{ROOT}/templates"))
TEMPLATE = ENV.get_template("post.html")
VIDEO_TEMPLATE = ENV.get_template("post_video.html")
VIDEO_TEMPLATE_SQUARE = ENV.get_template("post_video_square.html")

ARABIC_MONTHS = [
    "", "يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
    "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر",
]


class RenderRequest(BaseModel):
    headline: str
    summary: str | None = None
    source: str | None = None
    category_emoji: str = "📰"
    category_label: str = "خبر"
    photo_url: str | None = None
    photo_fit: str = "cover"  # "cover" for real photos, "contain" for logos/graphics with their own bg
    photo_bg: str = "#FFFFFF"  # canvas bg behind a "contain"-fit graphic
    photo_tag_text: str | None = None  # e.g. "صورة حقيقية" / "صورة أرشيفية"
    ai_disclaimer: bool = False
    is_mourning: bool = False
    is_breaking: bool = False  # red breaking treatment (pill + "خبر عاجل" bar), Ahmed 10 Nov 2026
    vip_focus: bool | None = None  # photo-focus layout so VIP faces are never covered (Ahmed 17 Nov 2026); None = auto-detect
    date_text: str | None = None
    file_name: str | None = None
    token: str | None = Field(default=None, description="shared secret, optional")


class VideoRenderRequest(BaseModel):
    headline: str
    summary: str | None = None
    source: str | None = None
    category_emoji: str = "📰"
    category_label: str = "خبر"
    video_url: str
    date_text: str | None = None
    file_name: str | None = None
    token: str | None = Field(default=None, description="shared secret, optional")


class BreakingImageVideoRequest(BaseModel):
    # Breaking-news still photo -> short branded video with a slow Ken-Burns
    # zoom and the page's signature background music, instead of going out
    # as a silent static image. Requested by Ahmed 9 Nov 2026 (rule 2).
    headline: str
    summary: str | None = None
    source: str | None = None
    category_emoji: str = "🚨"
    category_label: str = "عاجل"
    photo_url: str
    music_url: str | None = Field(
        default=None,
        description="optional override URL for the background track; if omitted, the bundled signature 'TV News Theme' track (assets/tv-news-theme.mp3) is used",
    )
    no_music: bool = Field(
        default=False,
        description="set true to render silent instead of using the signature track",
    )
    duration_seconds: float = Field(default=8.0, ge=3.0, le=20.0)
    date_text: str | None = None
    file_name: str | None = None
    token: str | None = Field(default=None, description="shared secret, optional")


RENDER_TOKEN = os.environ.get("RENDER_SHARED_TOKEN")  # optional simple auth

_playwright = None
_browser = None
_browser_lock = asyncio.Lock()
# One Chromium page at a time: several drafts tapped back-to-back in Telegram
# arrive within the same second, and parallel pages can exhaust the 512MB instance.
_page_slot = asyncio.Semaphore(1)


async def _ensure_browser(force: bool = False):
    """Return a live Chromium, relaunching it if it has died.

    Chromium used to be launched once at startup only. When it crashed, every
    render returned 500 until the next restart while /health still said ok
    (outage found 28 Dec 2026).
    """
    global _playwright, _browser
    async with _browser_lock:
        if _browser is not None and _browser.is_connected() and not force:
            return _browser
        print(f"[nvr {BUILD_VERSION}] (re)launching chromium", file=sys.stderr, flush=True)
        for obj, method in ((_browser, "close"), (_playwright, "stop")):
            if obj is not None:
                try:
                    await asyncio.wait_for(getattr(obj, method)(), timeout=5)
                except Exception:
                    pass
        _browser = None
        _playwright = await async_playwright().start()
        _browser = await _playwright.chromium.launch(
            args=["--no-sandbox", "--disable-dev-shm-usage"]
        )
        return _browser


async def _screenshot_html(html: str, width: int, height: int, **shot) -> bytes:
    """Render HTML to a PNG; on a browser failure relaunch Chromium and retry once."""
    async with _page_slot:
        for attempt in (1, 2):
            page = None
            try:
                browser = await _ensure_browser(force=attempt == 2)
                page = await browser.new_page(viewport={"width": width, "height": height})
                await page.set_content(html, wait_until="networkidle", timeout=20000)
                return await page.screenshot(type="png", **shot)
            except Exception as exc:
                print(f"[nvr {BUILD_VERSION}] screenshot attempt {attempt} failed: {exc!r}",
                      file=sys.stderr, flush=True)
                if attempt == 2:
                    raise HTTPException(status_code=503, detail=f"stage=chromium {str(exc)[:300]}")
            finally:
                if page is not None:
                    try:
                        await asyncio.wait_for(page.close(), timeout=5)
                    except Exception:
                        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    print(f"[nvr {BUILD_VERSION}] starting up", file=sys.stderr, flush=True)
    await _ensure_browser()
    print(f"[nvr {BUILD_VERSION}] chromium launched, ready", file=sys.stderr, flush=True)
    yield
    try:
        await _browser.close()
        await _playwright.stop()
    except Exception:
        pass


app = FastAPI(lifespan=lifespan)


def default_date_text() -> str:
    now = datetime.now(ZoneInfo("Asia/Muscat"))
    return f"{now.day} {ARABIC_MONTHS[now.month]} {now.year}"


async def _download(url: str, dest: str) -> None:
    # n8n often hands us an already-fetched image as a base64 data: URI
    # (the "photo" binary it already has in memory) rather than a remote
    # URL - decode it straight to disk instead of trying to GET a data:
    # URI over HTTP, which httpx can't do.
    if url.startswith("data:"):
        _, _, b64 = url.partition(",")
        with open(dest, "wb") as f:
            f.write(base64.b64decode(b64))
        return
    if _is_social_page(url):
        await _download_social_video(url, dest)
        return
    async with httpx.AsyncClient(follow_redirects=True, timeout=60.0) as client:
        async with client.stream("GET", url) as resp:
            resp.raise_for_status()
            with open(dest, "wb") as f:
                async for chunk in resp.aiter_bytes(1 << 16):
                    f.write(chunk)


# A news item whose source is itself a reel/video post (Instagram reel, X video
# tweet, ...) must go out as the REAL video, never a screenshot of it (Ahmed,
# 14 Nov 2026 - third time raised). n8n can only hand us the post's page URL,
# so resolve it to the actual media file here with yt-dlp.
_SOCIAL_HOSTS = ("instagram.com", "x.com", "twitter.com", "tiktok.com", "youtube.com", "youtu.be", "facebook.com", "fb.watch")


def _is_social_page(url: str) -> bool:
    try:
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return any(host == h or host.endswith("." + h) for h in _SOCIAL_HOSTS)


async def _download_social_video(url: str, dest: str) -> None:
    tmpl = dest + ".%(ext)s"
    await _run(
        sys.executable, "-m", "yt_dlp",
        "--no-playlist", "--no-warnings", "--quiet",
        "-f", "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/bv*+ba/b",
        "--merge-output-format", "mp4",
        "--max-filesize", "150M",
        "-o", tmpl,
        url,
        timeout=180.0,
        stage="yt-dlp",
    )
    produced = [f for f in os.listdir(os.path.dirname(dest) or ".")
                if f.startswith(os.path.basename(dest) + ".")]
    if not produced:
        raise HTTPException(status_code=502, detail="stage=yt-dlp produced no file")
    shutil.move(os.path.join(os.path.dirname(dest) or ".", produced[0]), dest)


async def _run(*args: str, timeout: float = 120.0, stage: str = "") -> tuple[bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        # Don't leave the subprocess running - and surface which stage/how
        # long, instead of the caller just getting a bare connection drop.
        proc.kill()
        await proc.wait()
        raise HTTPException(
            status_code=504,
            detail=f"stage={stage or args[0]} timed out after {timeout}s",
        )
    if proc.returncode != 0:
        raise HTTPException(
            status_code=502,
            detail=f"stage={stage or args[0]} failed (code {proc.returncode}): "
                   f"{err.decode(errors='ignore')[-800:]}",
        )
    return out, err


async def _probe(path: str) -> dict:
    out, _ = await _run(
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", path,
        stage="ffprobe",
    )
    data = json.loads(out)
    v_stream = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    has_audio = any(s.get("codec_type") == "audio" for s in data.get("streams", []))
    if not v_stream:
        raise HTTPException(status_code=400, detail="source has no video stream")
    width = int(v_stream["width"])
    height = int(v_stream["height"])
    # respect rotation metadata if present so a sideways phone clip reports correctly
    rotation = 0
    try:
        rotation = int(v_stream.get("tags", {}).get("rotate", 0))
    except (TypeError, ValueError):
        rotation = 0
    side_data = v_stream.get("side_data_list") or []
    for sd in side_data:
        rot = sd.get("rotation")
        if rot is not None:
            rotation = int(rot)
    if abs(rotation) in (90, 270):
        width, height = height, width
    duration = float(data.get("format", {}).get("duration") or v_stream.get("duration") or 0)
    return {"width": width, "height": height, "duration": duration, "has_audio": has_audio}


@app.get("/health")
async def health():
    # Reports (and repairs) the state of Chromium, not just of the web server:
    # a non-200 here makes Render restart the instance.
    try:
        await asyncio.wait_for(_ensure_browser(), timeout=20)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"chromium unavailable: {str(exc)[:200]}")
    return {"ok": True, "browser": True, "build": BUILD_VERSION}


# STRICT RULE (Ahmed, 17 Nov 2026): photos of heads of state, royals, ministers and other VIPs
# must never have their faces covered or obscured by the text panel. Auto-switch to the
# photo-focus layout whenever the story is about such a person (caller can force with vip_focus).
VIP_KEYWORDS = ("جلالة", "السلطان", "سمو", "صاحب السمو", "ولي العهد", "الأمير", "الملك", "الرئيس",
                "رئيس", "وزير", "وزيرة", "معالي", "سعادة", "ديوان البلاط", "قصر العلم", "زيارة دولة", "بيان مشترك",
                "مباحثات", "يستقبل", "يودّع", "يودع", "ذي يزن", "بلعرب")


def _is_vip(req) -> bool:
    if req.vip_focus is not None:
        return bool(req.vip_focus) and bool(req.photo_url)
    if not req.photo_url:
        return False
    text = f"{req.headline} {req.summary or ''}"
    return any(k in text for k in VIP_KEYWORDS)


class LibraryRequest(BaseModel):
    headline: str
    summary: str | None = None
    token: str | None = None


@app.post("/library-image")
async def library_image(req: LibraryRequest):
    """Illustration for a story with no real photo (replaces the paid Gemini API).

    The response mirrors Gemini's interactions shape, so the n8n node that
    follows ("Prepare Base Image") works unchanged.
    """
    # Generation uses the owner's daily allocation, so only our own workflow may trigger it.
    authorised = not RENDER_TOKEN or req.token == RENDER_TOKEN
    topic, mime = "plain", "image/jpeg"
    data = None
    if not library.is_sensitive(req.headline, req.summary or ""):
        data = await genimage.generate(
            req.headline, req.summary or "", library.pick_topic(req.headline, req.summary or "")) if authorised else None
        if data:
            topic, mime = "generated", genimage.mime(data)
        else:
            topic = library.pick_topic(req.headline, req.summary or "")
            data = library.load(topic, req.headline) if topic != "plain" else None
    if data is None:
        # Navy placeholder keeps the downstream flow alive; the render request
        # drops it and uses the template's own background.
        topic, data = "plain", library.load("_plain")
    return {"library_topic": topic,
            "steps": [{"content": [{"type": "image", "mime_type": mime, "data": data}]}]}


@app.post("/render")
async def render(req: RenderRequest):
    if RENDER_TOKEN and req.token != RENDER_TOKEN:
        raise HTTPException(status_code=401, detail="invalid token")

    html = TEMPLATE.render(
        tajawal_css=TAJAWAL_CSS,
        logo_b64=LOGO_B64,
        logo_navy_b64=LOGO_NAVY_B64,
        photo_url=req.photo_url,
        photo_fit=req.photo_fit,
        photo_bg=req.photo_bg,
        category_emoji=req.category_emoji,
        category_label=req.category_label,
        photo_tag_text=req.photo_tag_text,
        ai_disclaimer=req.ai_disclaimer,
        is_mourning=req.is_mourning,
        is_breaking=req.is_breaking,
        vip_focus=_is_vip(req),
        headline=req.headline,
        summary=req.summary,
        source=req.source,
        date_text=req.date_text or default_date_text(),
    )

    png_bytes = await _screenshot_html(html, 1080, 1080)

    headers = {}
    if req.file_name:
        headers["Content-Disposition"] = f'inline; filename="{req.file_name}.png"'
    return Response(content=png_bytes, media_type="image/png", headers=headers)


# Reel-safe canvas: Instagram republishes every video as a Reel regardless of
# the source's own aspect ratio, so every branded video we hand back is
# already a 1080x1920 frame. A portrait/near-9:16 source fills it edge to
# edge (same look as the existing full-bleed photo template); a square or
# landscape source is shown un-cropped inside a centered window instead of
# being stretched or cropped to fit.
VIDEO_CANVAS_W = 1080
VIDEO_CANVAS_H = 1920
MAX_CLIP_SECONDS = 90  # Instagram's own Reel cap


@app.post("/render-video")
async def render_video(req: VideoRenderRequest):
    if RENDER_TOKEN and req.token != RENDER_TOKEN:
        raise HTTPException(status_code=401, detail="invalid token")

    tmpdir = tempfile.mkdtemp(prefix="nvr_")
    _log_rss("start")
    try:
        src_path = os.path.join(tmpdir, "src.bin")
        await _download(req.video_url, src_path)
        _log_rss("downloaded")

        info = await _probe(src_path)
        _log_rss("probed")
        width, height, duration, has_audio = (
            info["width"], info["height"], info["duration"], info["has_audio"]
        )
        if duration <= 0:
            duration = 10.0
        duration = min(duration, MAX_CLIP_SECONDS)
        aspect = width / height if height else 1.0

        video_mode = "cover" if aspect <= 0.8 else "window"

        window_left = window_top = window_draw_w = window_draw_h = 0
        if video_mode == "window":
            margin = 60
            top_safe = 170
            bottom_reserve = 460
            avail_h = VIDEO_CANVAS_H - top_safe - bottom_reserve
            draw_w = VIDEO_CANVAS_W - 2 * margin
            draw_h = draw_w * height / width
            if draw_h > avail_h:
                scale = avail_h / draw_h
                draw_h = avail_h
                draw_w = draw_w * scale
            window_top = int(top_safe + (avail_h - draw_h) / 2)
            window_left = int((VIDEO_CANVAS_W - draw_w) / 2)
            window_draw_w = int(draw_w)
            window_draw_h = int(draw_h)

        # Earlier approach played the clip live inside the page and had
        # Chromium record the composited result as video - that 502'd on
        # Render's 512MB free instance even after --disable-dev-shm-usage and
        # a half-resolution capture: Chromium's own video-encode pipeline is
        # just too heavy for that budget. Chromium now renders the branded
        # chrome ONCE as a transparent still PNG (the same cheap cost as the
        # existing, already-stable /render image endpoint - no <video>
        # element, no recording), and ffmpeg alone - much lighter than
        # Chromium's compositor - does all the actual video work: scaling
        # the source clip and compositing it under the chrome PNG.
        chrome_png = os.path.join(tmpdir, "chrome.png")
        html = VIDEO_TEMPLATE.render(
            tajawal_css=TAJAWAL_CSS,
            logo_b64=LOGO_B64,
            logo_navy_b64=LOGO_NAVY_B64,
            canvas_w=VIDEO_CANVAS_W,
            canvas_h=VIDEO_CANVAS_H,
            video_mode=video_mode,
            window_top=window_top,
            window_left=window_left,
            window_draw_w=window_draw_w,
            window_draw_h=window_draw_h,
            category_emoji=req.category_emoji,
            category_label=req.category_label,
            headline=req.headline,
            summary=req.summary,
            source=req.source,
            date_text=req.date_text or default_date_text(),
        )
        await _screenshot_html(
            html, VIDEO_CANVAS_W, VIDEO_CANVAS_H, path=chrome_png, omit_background=True
        )
        _log_rss("chrome_png_rendered")
        # Force Chromium's renderer to actually release pages/buffers before
        # ffmpeg starts its own allocations, rather than letting Python's GC
        # get to it whenever - on a 512MB instance that overlap matters.
        gc.collect()

        final_mp4 = os.path.join(tmpdir, "final.mp4")
        # Signature-track rule (user-confirmed 18 Oct 2026, reaffirmed
        # 9 Nov 2026): every reel/video post carries the SAME TV News
        # Theme track, no exceptions - including a real sourced video that
        # already has its own audio (e.g. an official statement), where it
        # plays as a quiet background bed under the original audio rather
        # than replacing it.
        fade_start = max(duration - 1.0, 0.0)
        if has_audio:
            audio_filter = (
                f"[{{music_idx}}:a]atrim=0:{duration},asetpts=PTS-STARTPTS,"
                f"volume=0.22,afade=t=out:st={fade_start}:d=1.0[bgm];"
                f"[{{voice_idx}}:a]volume=1.0[voice];"
                f"[voice][bgm]amix=inputs=2:duration=first:dropout_transition=2[outa]"
            )
        else:
            audio_filter = (
                f"[{{music_idx}}:a]atrim=0:{duration},asetpts=PTS-STARTPTS,"
                f"volume=0.9,afade=t=out:st={fade_start}:d=1.0[outa]"
            )

        if video_mode == "cover":
            # Video fills the whole canvas edge-to-edge, same crop math as
            # the CSS object-fit:cover it replaces.
            # Inputs: 0=source clip, 1=chrome (looped), 2=signature music.
            video_filter = (
                f"[0:v]scale={VIDEO_CANVAS_W}:{VIDEO_CANVAS_H}:"
                f"force_original_aspect_ratio=increase,"
                f"crop={VIDEO_CANVAS_W}:{VIDEO_CANVAS_H}[clip];"
                f"[clip][1:v]overlay=0:0:format=auto[outv]"
            )
            filter_complex = video_filter + ";" + audio_filter.format(music_idx=2, voice_idx=0)
            mux_args = [
                "ffmpeg", "-y",
                "-i", src_path,
                "-loop", "1", "-t", str(duration), "-i", chrome_png,
                "-stream_loop", "-1", "-i", SIGNATURE_MUSIC_PATH,
                "-filter_complex", filter_complex,
                "-map", "[outv]", "-map", "[outa]", "-c:a", "aac", "-b:a", "128k",
            ]
        else:
            # Navy canvas, the clip scaled to fit un-cropped inside the
            # window rect (object-fit:contain), then the chrome PNG - whose
            # window-rect area is left unpainted/transparent so the clip
            # shows through - on top.
            # Inputs: 0=navy bg, 1=chrome (looped), 2=source clip, 3=music.
            video_filter = (
                f"[2:v]scale={window_draw_w}:{window_draw_h}[clip];"
                f"[0:v][clip]overlay={window_left}:{window_top}[bg];"
                f"[bg][1:v]overlay=0:0:format=auto[outv]"
            )
            filter_complex = video_filter + ";" + audio_filter.format(music_idx=3, voice_idx=2)
            mux_args = [
                "ffmpeg", "-y",
                "-f", "lavfi", "-i",
                f"color=c=#0B1F3A:s={VIDEO_CANVAS_W}x{VIDEO_CANVAS_H}:"
                f"d={duration}:r=25",
                "-loop", "1", "-t", str(duration), "-i", chrome_png,
                "-i", src_path,
                "-stream_loop", "-1", "-i", SIGNATURE_MUSIC_PATH,
                "-filter_complex", filter_complex,
                "-map", "[outv]", "-map", "[outa]", "-c:a", "aac", "-b:a", "128k",
            ]
        mux_args += [
            "-t", str(duration),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-profile:v", "main",
            # Render's free-tier CPU is heavily shared/throttled - the last
            # attempt wasn't OOM-killed any more (that was silent, this one
            # is a clean 500 from our own asyncio timeout), it was just too
            # slow: ffmpeg didn't finish within the old 120s budget. Trade
            # encode quality for speed (ultrafast + a higher CRF - this
            # output gets re-encoded by Instagram on upload anyway, so
            # perfect compression here buys nothing), one thread to avoid
            # core-count detection overhead on a constrained host, and a
            # short lookahead buffer.
            "-threads", "1", "-preset", "ultrafast", "-crf", "26",
            "-x264-params", "rc-lookahead=10",
            "-movflags", "+faststart", final_mp4,
        ]
        try:
            # 270s leaves margin under n8n's "Render Branded Video" node's
            # own 300s wait, and under this handler's overall budget.
            await _run(*mux_args, timeout=270.0, stage="ffmpeg_encode")
        except HTTPException:
            _log_rss("ffmpeg_failed")
            raise
        _log_rss("ffmpeg_done")

        with open(final_mp4, "rb") as f:
            mp4_bytes = f.read()
        _log_rss("read_final")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    headers = {}
    if req.file_name:
        headers["Content-Disposition"] = f'inline; filename="{req.file_name}.mp4"'
    return Response(content=mp4_bytes, media_type="video/mp4", headers=headers)


class ProbeVideoRequest(BaseModel):
    url: str
    token: str | None = None


@app.post("/probe-video")
async def probe_video(req: ProbeVideoRequest):
    # Diagnostic: can we fetch the real video behind a post URL? Returns size/duration only.
    if RENDER_TOKEN and req.token != RENDER_TOKEN:
        raise HTTPException(status_code=401, detail="invalid token")
    d = tempfile.mkdtemp()
    try:
        path = os.path.join(d, "src")
        await _download(req.url, path)
        out, _ = await _run("ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height",
                            "-of", "json", path, timeout=30, stage="ffprobe")
        return {"ok": True, "bytes": os.path.getsize(path), "probe": json.loads(out or b"{}")}
    finally:
        shutil.rmtree(d, ignore_errors=True)


@app.post("/render-breaking-image-video")
async def render_breaking_image_video(req: BreakingImageVideoRequest):
    if RENDER_TOKEN and req.token != RENDER_TOKEN:
        raise HTTPException(status_code=401, detail="invalid token")

    tmpdir = tempfile.mkdtemp(prefix="nvrbi_")
    _log_rss("start")
    try:
        photo_path = os.path.join(tmpdir, "photo.bin")
        await _download(req.photo_url, photo_path)
        _log_rss("photo_downloaded")

        duration = req.duration_seconds
        fps = 25
        frames = max(int(duration * fps), 1)

        # Square (1080x1080), matching the locked normal-post template
        # exactly - Ahmed confirmed 9 Nov 2026 a breaking-news post that
        # was going to be a normal square post stays square as a video
        # (animated + sound), it should NOT be forced into the vertical
        # 1080x1920 reel canvas just because it became a video.
        canvas = 1080
        chrome_png = os.path.join(tmpdir, "chrome.png")
        html = VIDEO_TEMPLATE_SQUARE.render(
            tajawal_css=TAJAWAL_CSS,
            logo_b64=LOGO_B64,
            logo_navy_b64=LOGO_NAVY_B64,
            category_emoji=req.category_emoji,
            category_label=req.category_label,
            headline=req.headline,
            summary=req.summary,
            source=req.source,
            date_text=req.date_text or default_date_text(),
        )
        await _screenshot_html(html, canvas, canvas, path=chrome_png, omit_background=True)
        _log_rss("chrome_png_rendered")
        gc.collect()

        music_path = None
        if not req.no_music:
            if req.music_url:
                music_path = os.path.join(tmpdir, "music.bin")
                await _download(req.music_url, music_path)
                _log_rss("music_downloaded")
            else:
                music_path = SIGNATURE_MUSIC_PATH

        final_mp4 = os.path.join(tmpdir, "final.mp4")
        # Slow Ken-Burns zoom on the still photo: scale/crop to cover the
        # square canvas first (same crop math as object-fit:cover), then
        # zoompan does a very gentle creep from 1.0x to ~1.12x over the
        # whole clip so the frame never looks completely static.
        zoom_end = 1.0 + 0.12 * (duration / 8.0)
        video_filter = (
            f"scale={canvas * 2}:{canvas * 2}:force_original_aspect_ratio=increase,"
            f"crop={canvas * 2}:{canvas * 2},"
            f"zoompan=z='min(1+({zoom_end}-1)*on/{frames},{zoom_end})':"
            f"d={frames}:s={canvas}x{canvas}:fps={fps}"
        )
        filter_complex = f"[0:v]{video_filter}[zoomed];[zoomed][1:v]overlay=0:0:format=auto[outv]"

        mux_args = [
            "ffmpeg", "-y",
            "-loop", "1", "-i", photo_path,
            "-loop", "1", "-t", str(duration), "-i", chrome_png,
        ]
        if music_path:
            mux_args += ["-i", music_path]
        mux_args += ["-filter_complex", filter_complex, "-map", "[outv]"]
        if music_path:
            # Signature background track, trimmed to the clip length with a
            # short fade-out so it never cuts off abruptly mid-note.
            fade_start = max(duration - 1.0, 0.0)
            mux_args += [
                "-filter:a", f"afade=t=out:st={fade_start}:d=1.0",
                "-map", "2:a:0", "-c:a", "aac", "-b:a", "128k", "-shortest",
            ]
        mux_args += [
            "-t", str(duration),
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-profile:v", "main",
            "-threads", "1", "-preset", "ultrafast", "-crf", "26",
            "-x264-params", "rc-lookahead=10",
            "-movflags", "+faststart", final_mp4,
        ]
        try:
            await _run(*mux_args, timeout=270.0, stage="ffmpeg_encode")
        except HTTPException:
            _log_rss("ffmpeg_failed")
            raise
        _log_rss("ffmpeg_done")

        with open(final_mp4, "rb") as f:
            mp4_bytes = f.read()
        _log_rss("read_final")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    headers = {}
    if req.file_name:
        headers["Content-Disposition"] = f'inline; filename="{req.file_name}.mp4"'
    return Response(content=mp4_bytes, media_type="video/mp4", headers=headers)
