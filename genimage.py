"""One fresh illustration per story from Cloudflare Workers AI (free daily allocation).

Needs CF_ACCOUNT_ID and CF_API_TOKEN in the environment. Any problem (no token, daily
allocation used up, timeout) returns None and the caller falls back to the image library.
On the Workers Free plan an exhausted allocation is an error, never a charge.
"""
import base64
import os
import sys

import httpx

ACCOUNT = os.environ.get("CF_ACCOUNT_ID", "").strip()
TOKEN = os.environ.get("CF_API_TOKEN", "").strip()
TEXT_MODEL = "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
IMAGE_MODEL = "@cf/black-forest-labs/flux-2-klein-4b"

SCENE_SYSTEM = (
    "You write one image prompt for an editorial news illustration for an Omani news page. "
    "The user gives an Arabic headline and summary. Reply with ONE English sentence of 25 to 45 words describing "
    "a concrete, realistic scene that shows the TOPIC of the story using places and objects. "
    "Rules: no people, no faces, no named persons, no real logos, no flags, no text, signs, letters or numbers, "
    "no charts with labels, no weapons, no injuries, no accidents. Do not depict the actual event as if photographed; "
    "show a generic scene of the subject. When the story is set in Oman, use Omani landscape or architecture. "
    "Output the sentence only."
)
STYLE = (
    " Photorealistic editorial photograph, natural light, rich detail, main subject in the upper two thirds, "
    "calm darker area in the lower third. Empty of people. No text, no letters, no numbers, no logos, no flags, no watermark."
)


def enabled() -> bool:
    return bool(ACCOUNT and TOKEN)


async def generate(headline: str, summary: str = "") -> str | None:
    if not enabled():
        return None
    base = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}/ai/run/"
    try:
        async with httpx.AsyncClient(timeout=45.0, headers={"Authorization": f"Bearer {TOKEN}"}) as c:
            r = await c.post(base + TEXT_MODEL, json={"max_tokens": 160, "messages": [
                {"role": "system", "content": SCENE_SYSTEM},
                {"role": "user", "content": f"Headline: {headline}\nSummary: {summary}"}]})
            r.raise_for_status()
            scene = " ".join(str(r.json()["result"]["response"]).split()).strip('"')
            if len(scene) < 20:
                raise ValueError("empty scene")
            print(f"[nvr genimage] scene: {scene[:300]}", file=sys.stderr, flush=True)
            # multipart/form-data is required even for a text-only prompt
            form = {"prompt": scene + STYLE, "width": "1024", "height": "1024"}
            r = await c.post(base + IMAGE_MODEL, files={k: (None, v) for k, v in form.items()})
            r.raise_for_status()
            data = r.json()["result"]["image"]
            if len(base64.b64decode(data)) < 10_000:
                raise ValueError("image too small")
            return data
    except Exception as exc:
        body = getattr(getattr(exc, "response", None), "text", "")[:300]
        print(f"[nvr genimage] failed, using library: {exc!r} {body}", file=sys.stderr, flush=True)
        return None


def mime(data: str) -> str:
    return "image/png" if data.startswith("iVBOR") else "image/webp" if data.startswith("UklGR") else "image/jpeg"
