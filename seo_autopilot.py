"""The Nextwork - daily SEO blog autopilot (100% free-tier stack).

Every run:
  1. Keeps the WordPress schedule filled BUFFER_DAYS ahead (one post per day).
  2. For each empty day: pick next keyword from keywords.csv -> free search research
     (DuckDuckGo results + Google autocomplete) -> Gemini (free tier) writes the post as JSON
     -> quality gate -> real Pixabay photos (checked by Gemini) -> upload to WordPress
     with Yoast fields, internal links and FAQ schema -> schedule it for that day.
  3. When fewer than MIN_PENDING keywords are left, new long-tail keywords are found from
     autocomplete data and appended to keywords.csv.

Env vars (GitHub Secrets):
  GEMINI_API_KEY, PIXABAY_API_KEY, WP_URL, WP_USER, WP_APP_PASSWORD
Optional: BUFFER_DAYS (7), MAX_NEW_PER_RUN (2), PUBLISH_HOUR_IST (9), DRY_RUN (0), GEMINI_MODELS
"""
from __future__ import annotations

import base64
import csv
import datetime as dt
import io
import json
import os
import re
import sys
import time
from pathlib import Path

import requests
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent
KEYWORDS_CSV = ROOT / "keywords.csv"
LOG_JSON = ROOT / "published.json"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))

WP_URL = os.environ.get("WP_URL", "https://thenextwork.in").rstrip("/")
WP_AUTH = (os.environ.get("WP_USER", ""), os.environ.get("WP_APP_PASSWORD", ""))
BUFFER_DAYS = int(os.environ.get("BUFFER_DAYS", "7"))
MAX_NEW_PER_RUN = int(os.environ.get("MAX_NEW_PER_RUN", "2"))
PUBLISH_HOUR_IST = int(os.environ.get("PUBLISH_HOUR_IST", "9"))
MIN_PENDING = int(os.environ.get("MIN_PENDING", "10"))
DRY_RUN = os.environ.get("DRY_RUN", "0") == "1"

CSV_FIELDS = ["id", "cluster", "role", "keyword", "location", "intent", "status", "post_id", "publish_date", "url", "attempts"]

BUSINESS = """The Nextwork (thenextwork.in) is a digital marketing agency at Imperial Plaza,
near Darjeeling Restaurant, Jamalpur, Aligarh, Uttar Pradesh, India. Phone/WhatsApp +91-7300900163,
email query@thenextwork.in. Serves businesses across India and the UAE/Gulf (Dubai, Abu Dhabi,
Sharjah, Qatar, Oman). Services: social media marketing & management, content creation (reels,
carousels, graphics, video editing, branding), professional ad shoots, website development
(WordPress/Elementor, custom, e-commerce, landing pages), SEO (on-page, technical, local),
Google Ads, Google My Business optimisation, custom software (CRM, billing, school software),
and Android/iOS app development."""

SERVICE_PAGES = {
    "Services": f"{WP_URL}/services/",
    "Pricing": f"{WP_URL}/pricing/",
    "Our work / portfolio": f"{WP_URL}/work/",
    "About us": f"{WP_URL}/about/",
    "Contact us": f"{WP_URL}/contact/",
}

# --------------------------------------------------------------------------- Gemini (free tier)
GEMINI_MODELS = [m.strip() for m in os.environ.get(
    "GEMINI_MODELS", "gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-3.8-flash").split(",") if m.strip()]


def _missing_keys(data: dict, schema: dict) -> list[str]:
    return [k for k in schema.get("required", []) if k not in data]


def llm_json(system: str, prompt: str, schema: dict) -> dict:
    """Gemini call that returns JSON matching `schema`. Falls back to the next free model on 429/5xx."""
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": prompt + "\n\nReturn ONLY JSON matching this JSON Schema:\n"
                                                  + json.dumps(schema)}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.7,
                             "maxOutputTokens": 32000},
    }
    last_err = None
    for model in GEMINI_MODELS:
        for attempt in range(3):
            try:
                r = requests.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    headers={"x-goog-api-key": clean_secret(os.environ["GEMINI_API_KEY"])}, json=body, timeout=300)
            except (requests.Timeout, requests.ConnectionError) as e:
                last_err = f"{model}: {e}"
                time.sleep(15)
                continue
            if r.status_code in (429, 500, 503):
                last_err = f"{model}: {r.status_code} {r.text[:200]}"
                time.sleep(20 * (attempt + 1))
                continue
            if r.status_code >= 400:
                last_err = f"{model}: {r.status_code} {r.text[:300]}"
                break
            try:
                parts = r.json()["candidates"][0]["content"]["parts"]
                text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
                text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip())
                data = json.loads(text)
            except (KeyError, IndexError, json.JSONDecodeError) as e:
                last_err = f"{model}: bad JSON ({e})"
                continue
            missing = _missing_keys(data, schema)
            if missing:
                last_err = f"{model}: missing keys {missing}"
                continue
            print(f"LLM ok via {model}")
            return data
    raise RuntimeError(f"All Gemini models failed: {last_err}")


# --------------------------------------------------------------------------- free search research
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"}


def autocomplete(q: str, gl: str = "in") -> list[str]:
    try:
        r = requests.get("https://suggestqueries.google.com/complete/search",
                         params={"client": "firefox", "q": q, "hl": "en", "gl": gl}, headers=UA, timeout=20)
        return r.json()[1]
    except Exception:
        return []


def web_results(q: str, n: int = 8) -> list[dict]:
    """Top organic results (title, url, snippet) from DuckDuckGo's HTML page. Best-effort."""
    try:
        r = requests.post("https://html.duckduckgo.com/html/", data={"q": q, "kl": "in-en"}, headers=UA, timeout=30)
        html = r.text
    except Exception:
        return []
    out = []
    for m in re.finditer(r'class="result__a" href="([^"]+)"[^>]*>(.*?)</a>.*?class="result__snippet"[^>]*>(.*?)</a>',
                         html, re.S):
        url = m.group(1)
        if "uddg=" in url:
            url = requests.utils.unquote(url.split("uddg=")[1].split("&")[0])
        strip = lambda t: re.sub(r"<[^>]+>", "", t).strip()
        out.append({"title": strip(m.group(2)), "url": url, "snippet": strip(m.group(3))})
        if len(out) >= n:
            break
    return out


def serp_brief(keyword: str, location: str) -> str:
    gl = "ae" if any(c in location.lower() for c in ("dubai", "uae", "abu dhabi", "sharjah")) else \
         "qa" if any(c in location.lower() for c in ("qatar", "doha")) else \
         "om" if any(c in location.lower() for c in ("oman", "muscat")) else "in"
    lines = ["Top search results right now:"]
    for i, res in enumerate(web_results(keyword), 1):
        lines.append(f"{i}. {res['title']} | {res['url']}\n   {res['snippet']}")
    sugg = set(autocomplete(keyword, gl))
    for prefix in ("how", "what", "best", "cost"):
        sugg.update(autocomplete(f"{prefix} {keyword}", gl)[:4])
    lines.append("Related searches people type (Google autocomplete): " + "; ".join(sorted(sugg)[:25]))
    return "\n".join(lines)


POST_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["title", "seo_title", "meta_description", "slug", "focus_keyphrase", "excerpt",
                 "category", "tags", "content_html", "faqs", "featured_image_prompt",
                 "featured_image_alt", "inline_images", "sources"],
    "properties": {
        "title": {"type": "string"},
        "seo_title": {"type": "string"},
        "meta_description": {"type": "string"},
        "slug": {"type": "string"},
        "focus_keyphrase": {"type": "string"},
        "excerpt": {"type": "string"},
        "category": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "content_html": {"type": "string"},
        "faqs": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["q", "a"],
            "properties": {"q": {"type": "string"}, "a": {"type": "string"}}}},
        "featured_image_prompt": {"type": "string"},
        "featured_image_alt": {"type": "string"},
        "inline_images": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["placeholder", "prompt", "alt"],
            "properties": {"placeholder": {"type": "string"}, "prompt": {"type": "string"},
                           "alt": {"type": "string"}}}},
        "sources": {"type": "array", "items": {"type": "string"}},
    },
}

WRITER_SYSTEM = f"""You are the senior content strategist and SEO writer for this business:
{BUSINESS}

You write blog posts that follow Google's Search Essentials, helpful-content and E-E-A-T guidance:
written for people first, answering the searcher's real question completely, with first-hand,
practical agency experience (processes, checklists, realistic examples, typical timelines and
price ranges clearly marked as typical ranges, not promises). Never invent statistics, client
names, reviews, awards or results. Only cite a statistic if it appears in the research notes
given to you, and list that source URL; otherwise describe things qualitatively. No keyword stuffing, no filler, no fluff intros.

Writing rules:
- VOICE: write like an experienced person from our Aligarh agency talking to a shop owner over chai.
  Very simple, easy English (class 8 reading level). Short sentences, mixed with a few longer ones.
  Use "you" and "we". Give real-life Indian examples (a sweet shop on Railway Road, a coaching
  centre near AMU, a lock maker, a salon owner). Say things plainly. Do not use filler openers like
  "honestly", "here is the thing", "let's be real", "simple as that", "the truth is".
  Every post must feel unique, not like a template.
- Only the closing section has a call to action. Elsewhere, internal links sit naturally inside
  a sentence; never write "check out our ..." or "contact us today" in the middle of the post.
- NEVER use these AI-sounding words and phrases: delve, landscape, realm, tapestry, navigate,
  unlock, unleash, elevate, empower, seamless, robust, leverage, harness, game-changer,
  cutting-edge, ever-evolving, in today's digital age, in today's fast-paced world, it is
  important to note, in conclusion, furthermore, moreover, ultimately, comprehensive guide,
  ultimate guide, look no further, whether you are, embark, journey, crucial, pivotal, paramount,
  vibrant, bustling, testament, boasts. No em dashes. No exclamation marks in headings.
- Titles: plain and specific, like a real person would write (no "Ultimate", "Complete",
  "Comprehensive", "Everything You Need to Know").
- 1,300-2,000 words. One H1 is the WordPress title, so content_html starts with an intro <p>
  and uses <h2>/<h3>, short paragraphs, bullet lists, and at least one table or checklist.
- Focus keyphrase: in the SEO title (near the start), first 100 words, one H2, slug and meta
  description, and naturally 3-6 times overall. Use synonyms and related terms.
- seo_title max 60 characters; meta_description 140-155 characters with a reason to click.
- slug: lowercase, hyphens, 3-6 words, no stop words or years.
- Local relevance: mention the target location concretely (areas, local business types, local
  search behaviour) without making up facts.
- Internal links: 3-5 natural contextual <a href> links, only to URLs given in the prompt.
- External links: 0-2 links, only to authoritative URLs that appear in the research notes
  (e.g. Google documentation). Never invent URLs.
- End with a short "How The Nextwork can help" section and a CTA linking to the contact page
  and WhatsApp https://wa.me/917300900163.
- Put the inline image placeholders exactly as given (e.g. <!--IMG1-->) on their own line
  where an image helps the reader. Provide 1-2 inline images.
- Do NOT include the FAQ in content_html; return 4-6 FAQs separately in faqs (short, direct answers).
- Image prompts (featured_image_prompt and inline_images[].prompt) are SHORT English stock-photo
  search queries of 2-4 concrete words for a real photograph, e.g. "shop owner smartphone",
  "business meeting laptop", "restaurant owner counter". No abstract concepts, no "illustration".
  Alt text describes what a real photo of that scene shows and naturally includes the topic.
"""

KEYWORD_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["keywords"],
    "properties": {"keywords": {"type": "array", "items": {
        "type": "object", "additionalProperties": False,
        "required": ["cluster", "role", "keyword", "location", "intent", "why"],
        "properties": {
            "cluster": {"type": "string"}, "role": {"type": "string", "enum": ["pillar", "support"]},
            "keyword": {"type": "string"}, "location": {"type": "string"},
            "intent": {"type": "string", "enum": ["informational", "commercial", "local"]},
            "why": {"type": "string"}}}}},
}


# --------------------------------------------------------------------------- keywords
def load_keywords() -> list[dict]:
    with KEYWORDS_CSV.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def save_keywords(rows: list[dict]) -> None:
    with KEYWORDS_CSV.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in CSV_FIELDS})


SEEDS = [
    ("digital marketing aligarh", "in"), ("website design aligarh", "in"), ("seo aligarh", "in"),
    ("social media marketing aligarh", "in"), ("business in aligarh", "in"),
    ("seo cost india", "in"), ("instagram marketing for", "in"), ("google business profile", "in"),
    ("digital marketing dubai", "ae"), ("social media agency dubai", "ae"), ("website cost dubai", "ae"),
    ("digital marketing qatar", "qa"), ("website design doha", "qa"),
    ("digital marketing oman", "om"), ("seo muscat", "om"),
]


def research_new_keywords(rows: list[dict]) -> None:
    suggestions = []
    for seed, gl in SEEDS:
        for q in (seed, f"how to {seed}", f"best {seed}", f"{seed} for"):
            suggestions += [f"{s_} (gl={gl})" for s_ in autocomplete(q, gl)]
    existing = "\n".join(f"- [{r['cluster']}] {r['keyword']}" for r in rows)
    prompt = f"""Pick 20 NEW blog keywords for this business from the real Google autocomplete
suggestions below (you may lightly rephrase them into natural long-tail queries). Targets:
Aligarh (and nearby UP towns), India-wide service searches, Dubai/UAE, Qatar (Doha), Oman (Muscat).

Prefer long-tail, specific, problem- or cost-based queries that a small agency site can rank for,
and that bring potential clients (not job seekers or students). Avoid head terms dominated by big
brands. Group them into the existing clusters or new clusters, with at most one new pillar per new
cluster. In `why`, say briefly why it should be low competition.

Autocomplete suggestions:
{chr(10).join(sorted(set(suggestions))[:300])}

Already planned (do not repeat or near-duplicate):
{existing}"""
    data = llm_json(WRITER_SYSTEM, prompt, KEYWORD_SCHEMA)
    next_id = max(int(r["id"]) for r in rows) + 1 if rows else 1
    seen = {r["keyword"].lower() for r in rows}
    for k in data["keywords"]:
        if k["keyword"].lower() in seen:
            continue
        rows.append({"id": next_id, "cluster": k["cluster"], "role": k["role"], "keyword": k["keyword"],
                     "location": k["location"], "intent": k["intent"], "status": "pending"})
        seen.add(k["keyword"].lower())
        next_id += 1
    print(f"Added keywords; pending now {sum(r['status'] == 'pending' for r in rows)}")


def pick_keyword(rows: list[dict], skip: set | None = None) -> dict | None:
    pending = [r for r in rows if r["status"] == "pending" and r["keyword"] not in (skip or set())]
    if not pending:
        return None
    # Pillars first inside each cluster, then file order (the plan's priority order).
    started = {r["cluster"] for r in rows if r["status"] == "done"}
    for r in pending:
        if r["role"] == "pillar" and r["cluster"] not in started:
            return r
    for r in pending:
        if r["cluster"] in started:
            return r
    return pending[0]


# --------------------------------------------------------------------------- WordPress
def wp(method: str, path: str, **kw) -> requests.Response:
    r = requests.request(method, f"{WP_URL}/wp-json/wp/v2/{path}", auth=WP_AUTH, timeout=120, **kw)
    if r.status_code >= 400:
        raise RuntimeError(f"WordPress {method} {path} -> {r.status_code}: {r.text[:500]}")
    return r


def scheduled_dates() -> set[dt.date]:
    dates: set[dt.date] = set()
    for status in ("future", "publish"):
        r = wp("GET", "posts", params={"status": status, "per_page": 100,
                                       "after": (dt.datetime.now(IST) - dt.timedelta(days=1)).isoformat(),
                                       "_fields": "id,date_gmt,slug"})
        for p in r.json():
            if p.get("slug") == "hello-world":  # WordPress default post is not a real blog post
                continue
            gmt = dt.datetime.fromisoformat(p["date_gmt"]).replace(tzinfo=dt.timezone.utc)
            dates.add(gmt.astimezone(IST).date())
    return dates


def term_id(taxonomy: str, name: str) -> int:
    r = wp("GET", taxonomy, params={"search": name, "per_page": 100})
    for t in r.json():
        if t["name"].lower() == name.lower():
            return t["id"]
    return wp("POST", taxonomy, json={"name": name}).json()["id"]


def upload_image(data: bytes, filename: str, alt: str, title: str) -> dict:
    r = wp("POST", "media", data=data, headers={
        "Content-Disposition": f'attachment; filename="{filename}"', "Content-Type": "image/webp"})
    media = r.json()
    wp("POST", f"media/{media['id']}", json={"alt_text": alt, "title": title, "caption": ""})
    return media


def internal_link_targets(rows: list[dict], kw: dict) -> str:
    lines = [f"- {name}: {url}" for name, url in SERVICE_PAGES.items()]
    same = [r for r in rows if r["status"] == "done" and r.get("url") and r["cluster"] == kw["cluster"]]
    other = [r for r in rows if r["status"] == "done" and r.get("url") and r["cluster"] != kw["cluster"]]
    for r in same + other[-8:]:
        lines.append(f"- Blog ({r['cluster']}): \"{r['keyword']}\" -> {r['url']}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- images
def clean_secret(value: str) -> str:
    """Secrets pasted with extra lines or spaces: keep the longest token-like piece."""
    parts = [p for p in re.split(r"\s+", value.strip()) if p and p.lower() != "bearer"]
    return max(parts, key=len) if parts else ""


USED_PHOTOS = ROOT / "used_photos.json"
PHOTO_CHECK_SCHEMA = {"type": "object", "additionalProperties": False,
                      "required": ["looks_ai_generated", "has_non_english_text", "is_real_photo", "fits_query",
                                   "has_people", "people_look_indian", "setting_looks_foreign"],
                      "properties": {"looks_ai_generated": {"type": "boolean"},
                                     "has_non_english_text": {"type": "boolean"},
                                     "is_real_photo": {"type": "boolean"},
                                     "fits_query": {"type": "boolean"},
                                     "has_people": {"type": "boolean"},
                                     "people_look_indian": {"type": "boolean"},
                                     "setting_looks_foreign": {"type": "boolean"}}}


def photo_ok(jpeg: bytes, query: str) -> bool:
    """Gemini looks at the photo: real camera photo, not AI-looking, only English text (or none)."""
    body = {"contents": [{"role": "user", "parts": [
        {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(jpeg).decode()}},
        {"text": f"""Check this image for a business blog. Search query was: "{query}".
Answer strictly. looks_ai_generated: true if it shows any sign of AI generation (waxy skin, odd hands,
garbled text, too-perfect CGI look). has_non_english_text: true if any visible writing is not English.
is_real_photo: true only for a genuine camera photograph (not illustration, 3D render or vector).
fits_query: true if it reasonably matches the query. This is for an India-based company, so:
has_people: true if any person is visible. people_look_indian: true if the visible people look Indian /
South Asian (false if they look Western, East Asian or other). setting_looks_foreign: true if the place
clearly looks Western or non-Indian (e.g. American/European streets, snow, western signage).
Return only JSON: {json.dumps(PHOTO_CHECK_SCHEMA)}"""}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0}}
    rate_limited: list[bool] = []
    for model in GEMINI_MODELS:
        try:
            r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                              headers={"x-goog-api-key": clean_secret(os.environ["GEMINI_API_KEY"])},
                              json=body, timeout=120)
        except (requests.Timeout, requests.ConnectionError):
            time.sleep(10)
            continue
        if r.status_code != 200:
            rate_limited.append(r.status_code == 429)
            time.sleep(5)
            continue
        try:
            parts = r.json()["candidates"][0]["content"]["parts"]
            v = json.loads("".join(p.get("text", "") for p in parts if not p.get("thought")))
        except Exception:
            continue
        indian_ok = (not v.get("has_people") or v.get("people_look_indian")) and not v.get("setting_looks_foreign")
        return bool(v.get("is_real_photo") and not v.get("looks_ai_generated")
                    and not v.get("has_non_english_text") and v.get("fits_query", True) and indian_ok)
    if rate_limited and all(rate_limited):
        raise RuntimeError("Gemini daily free limit reached; photo checks paused until it resets")
    return False


def http_get(url: str, **kw) -> requests.Response:
    for attempt in range(4):
        try:
            r = requests.get(url, timeout=90, **kw)
            if r.status_code < 500 and r.status_code != 429:
                r.raise_for_status()
                return r
        except (requests.ConnectionError, requests.Timeout):
            pass
        time.sleep(10 * (attempt + 1))
    raise RuntimeError(f"GET failed after retries: {url.split('?')[0]}")


def get_photo(query: str) -> tuple[bytes, str]:
    """A real, unused stock photo from Pixabay for `query`, as WebP bytes plus a credit line."""
    used = set(json.loads(USED_PHOTOS.read_text())) if USED_PHOTOS.exists() else set()
    q0 = query if "india" in query.lower() else f"indian {query}"
    words = [w for w in query.split() if w.lower() not in ("indian", "india")]
    queries = [q0, "indian " + " ".join(words[:2]), "indian " + (words[0] if words else "business"),
               "indian business", "india shop", "indian office"]
    for q in dict.fromkeys(queries):
        r = http_get("https://pixabay.com/api/", params={
            "key": clean_secret(os.environ["PIXABAY_API_KEY"]), "q": q[:100], "image_type": "photo",
            "orientation": "horizontal", "safesearch": "true", "min_width": 1200, "per_page": 30,
            "order": "popular"})
        r.raise_for_status()
        checked = 0
        for hit in r.json().get("hits", []):
            tags = hit.get("tags", "").lower()
            if hit["id"] in used or "ai generated" in tags or "generated" in tags or "render" in tags:
                continue
            raw = http_get(hit["largeImageURL"]).content
            img = Image.open(io.BytesIO(raw)).convert("RGB")
            small = io.BytesIO()
            img.copy().resize((768, int(768 * img.height / img.width))).save(small, "JPEG", quality=80)
            checked += 1
            if not photo_ok(small.getvalue(), q):
                if checked >= 8:
                    break
                continue
            w, h = img.size
            target_h = int(w * 9 / 16)
            if h > target_h:
                top = (h - target_h) // 2
                img = img.crop((0, top, w, top + target_h))
            img.thumbnail((1280, 1280))
            out = io.BytesIO()
            img.save(out, "WEBP", quality=82, method=6)
            used.add(hit["id"])
            USED_PHOTOS.write_text(json.dumps(sorted(used)))
            return out.getvalue(), f"Photo: {hit.get('user', 'Pixabay')} / Pixabay"
    raise RuntimeError(f"No suitable real photo found for '{query}'")


def photo_figure(url: str, alt: str, credit: str) -> str:
    return (f'<figure class="wp-block-image size-large"><img src="{url}" alt="{alt}" width="1200" '
            f'loading="lazy"/><figcaption class="wp-element-caption">{credit}</figcaption></figure>')


FONT_CANDIDATES = [str(ROOT / "Poppins-Bold.ttf"), "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]


def _font(size: int):
    for f in FONT_CANDIDATES:
        if os.path.exists(f):
            return ImageFont.truetype(f, size)
    return ImageFont.load_default(size)


def _wrap(draw, text: str, font, max_w: int) -> list[str]:
    lines, cur = [], ""
    for word in text.split():
        trial = f"{cur} {word}".strip()
        if draw.textlength(trial, font=font) <= max_w:
            cur = trial
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def title_image(photo: bytes, title: str) -> bytes:
    """Featured image: the real photo with the blog title (English) in clean bold type over a dark gradient."""
    W, H = 1280, 720
    img = Image.open(io.BytesIO(photo)).convert("RGB")
    scale = max(W / img.width, H / img.height)
    img = img.resize((int(img.width * scale) + 1, int(img.height * scale) + 1))
    left, top = (img.width - W) // 2, (img.height - H) // 2
    img = img.crop((left, top, left + W, top + H))
    # gradient from transparent (top) to dark (bottom) for readable text
    grad = Image.new("L", (1, H))
    for y in range(H):
        grad.putpixel((0, y), int(235 * max(0.0, (y - H * 0.25) / (H * 0.75)) ** 1.1))
    shade = Image.new("RGB", (W, H), (10, 14, 24))
    img = Image.composite(shade, img, grad.resize((W, H)))
    draw = ImageDraw.Draw(img)
    pad = 64
    clean = re.sub(r"\s+", " ", title).strip()
    for size in (64, 58, 52, 46, 42, 38):
        font = _font(size)
        lines = _wrap(draw, clean, font, W - 2 * pad)
        if len(lines) <= 3:
            break
    line_h = int(size * 1.22)
    y = H - pad - line_h * len(lines) - 20
    draw.rectangle((pad, y - 34, pad + 90, y - 26), fill=(255, 196, 0))  # accent bar
    for line in lines:
        draw.text((pad + 2, y + 2), line, font=font, fill=(0, 0, 0))
        draw.text((pad, y), line, font=font, fill=(255, 255, 255))
        y += line_h
    draw.text((pad, H - pad + 4), "thenextwork.in", font=_font(24), fill=(255, 196, 0))
    out = io.BytesIO()
    img.save(out, "WEBP", quality=85, method=6)
    return out.getvalue()


def retitle_featured_images() -> None:
    """One-off: put the post title on the featured image of every post that does not have it yet."""
    done_file = ROOT / "titled_posts.json"
    done = set(json.loads(done_file.read_text())) if done_file.exists() else set()
    posts = wp("GET", "posts", params={"status": "future,publish", "per_page": 50, "context": "edit",
                                       "_fields": "id,slug,title,featured_media"}).json()
    for p in posts:
        if p["slug"] == "hello-world" or p["id"] in done or not p.get("featured_media"):
            continue
        try:
            media = wp("GET", f"media/{p['featured_media']}", params={"_fields": "source_url,alt_text"}).json()
            title = p["title"]["raw"]
            data = title_image(http_get(media["source_url"]).content, title)
            new = upload_image(data, f"{p['slug']}-title.webp", media.get("alt_text") or title, title)
            wp("POST", f"posts/{p['id']}", json={"featured_media": new["id"]})
            done.add(p["id"])
            done_file.write_text(json.dumps(sorted(done)))
            print(f"Title added to featured image of post {p['id']}")
        except Exception as e:
            print(f"WARNING: could not retitle post {p['id']}: {e}", file=sys.stderr)


QUERY_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["query"],
                "properties": {"query": {"type": "string"}}}


def photo_query(text: str) -> str:
    return llm_json("You turn descriptions into stock photo searches.", f"""Give a 2-4 word English
stock-photo search query for a real photograph that fits this (concrete scene, people or objects,
no abstract words): {text}""", QUERY_SCHEMA)["query"]


# --------------------------------------------------------------------------- quality gate
def quality_problems(post: dict) -> list[str]:
    p, kp = [], post["focus_keyphrase"].lower()
    text = re.sub(r"<[^>]+>", " ", post["content_html"])
    words = len(text.split())
    if words < 1100:
        p.append(f"too short ({words} words)")
    if len(post["seo_title"]) > 65:
        p.append("seo_title over 65 chars")
    if not 120 <= len(post["meta_description"]) <= 160:
        p.append(f"meta description length {len(post['meta_description'])}")
    if kp not in post["meta_description"].lower():
        p.append("keyphrase missing from meta description")
    if kp not in " ".join(text.split()[:120]).lower():
        p.append("keyphrase missing from intro")
    if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", post["slug"]):
        p.append("bad slug")
    if post["content_html"].count(WP_URL) < 2:
        p.append("fewer than 2 internal links")
    if len(post["faqs"]) < 3:
        p.append("fewer than 3 FAQs")
    return p


AI_WORDS = ["delve", "landscape", "realm", "tapestry", "navigate", "unlock", "unleash", "elevate",
            "empower", "seamless", "robust", "leverage", "harness", "game-changer", "game changer",
            "cutting-edge", "ever-evolving", "digital age", "fast-paced", "it is important to note",
            "in conclusion", "furthermore", "moreover", "ultimately", "comprehensive", "ultimate guide",
            "look no further", "embark", "journey", "crucial", "pivotal", "paramount", "vibrant",
            "bustling", "testament", "boasts"]


def ai_words_in(html: str) -> list[str]:
    text = re.sub(r"<[^>]+>", " ", html).lower()
    return [w for w in AI_WORDS if re.search(rf"\b{re.escape(w)}\b", text)]


def tidy(html: str) -> str:
    return html.replace(" — ", ", ").replace("—", ", ").replace(" – ", " - ")


FILLERS = [r"Honestly,\s*", r"Here(?: is|'s|&#8217;s) the thing[:,.]\s*", r"Let(?:'s|&#8217;s) be real[:,.]\s*",
           r"The truth is,?\s*", r"Simple as that\.\s*", r"To be honest,\s*"]


def cleanup_html(html: str) -> str:
    """Remove repeated AI-ish filler and keep only the last mid-post 'check out our' style CTA."""
    for pat in FILLERS:
        html = re.sub(pat, "", html, flags=re.I)
    # capitalise sentence starts left lower-case after removing an opener
    html = re.sub(r"(<p>|<li>|[.!?]\s)([a-z])", lambda m: m.group(1) + m.group(2).upper(), html)
    ctas = list(re.finditer(r"[^.>]*\b(?:check out our|contact us today|get in touch with us today)\b[^.<]*(?:<a[^>]*>[^<]*</a>[^.<]*)?\.\s*",
                            html, re.I))
    for m in reversed(ctas[:-1]):
        html = html[:m.start()] + html[m.end():]
    # restore a missing space between sentences in text (not inside tags or URLs)
    html = re.sub(r">([^<]+)<", lambda m: ">" + re.sub(r"([A-Za-z]{2}[.!?])([A-Z])", r"\1 \2", m.group(1)) + "<", html)
    return html


def cleanup_existing_posts() -> None:
    posts = wp("GET", "posts", params={"status": "future,publish", "per_page": 50, "context": "edit",
                                       "_fields": "id,slug,content"}).json()
    for p in posts:
        if p["slug"] == "hello-world":
            continue
        raw = p["content"]["raw"]
        new = cleanup_html(raw)
        if new != raw:
            wp("POST", f"posts/{p['id']}", json={"content": new})
            print(f"Cleaned filler in post {p['id']}")


def humanize_html(html: str, context: str) -> str:
    """Rewrite one chunk of a post in the human VOICE, keeping links, images and facts."""
    out = llm_json(WRITER_SYSTEM, f"""Rewrite this part of a blog post so it reads like a real person from
our agency wrote it, following the VOICE rules exactly. Keep the same meaning, facts, headings level
(<h2>/<h3>), every <a href> link (same URL), and every <figure>...</figure> block exactly as it is.
Keep lists/tables where useful. Similar length (do not shorten much). Return the rewritten html.
Post context: {context}

HTML:
{html}""", SECTION_SCHEMA)["html"]
    return tidy(out)


PLAN_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["title", "seo_title", "meta_description", "slug", "focus_keyphrase", "excerpt",
                 "category", "tags", "intro_html", "sections", "faqs", "featured_image_prompt",
                 "featured_image_alt", "inline_images", "sources"],
    "properties": {
        **{k: POST_SCHEMA["properties"][k] for k in (
            "title", "seo_title", "meta_description", "slug", "focus_keyphrase", "excerpt", "category",
            "tags", "faqs", "featured_image_prompt", "featured_image_alt", "inline_images", "sources")},
        "intro_html": {"type": "string"},
        "sections": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["h2", "brief"],
            "properties": {"h2": {"type": "string"}, "brief": {"type": "string"}}}},
    },
}
SECTION_SCHEMA = {"type": "object", "additionalProperties": False, "required": ["html"],
                  "properties": {"html": {"type": "string"}}}


def write_post(kw: dict, rows: list[dict], publish_date: dt.date) -> dict:
    """Plan first, then write each section in its own call so posts reach full length on free models."""
    links = internal_link_targets(rows, kw)
    research = serp_brief(kw["keyword"], kw["location"])
    base = f"""Focus keyword: "{kw['keyword']}"
Target location: {kw['location']}
Search intent: {kw['intent']}
Cluster: {kw['cluster']} (this post is the {kw['role']} of the cluster)
Publish date: {publish_date.isoformat()}

Research notes (live data collected today):
{research}

Allowed internal link URLs:
{links}"""
    plan = llm_json(WRITER_SYSTEM, base + """

Plan one blog post (do not write the body yet). Study what the results cover and what people search
around this topic; cover the real questions behind the related searches and what top results miss.
Return:
- all SEO fields (seo_title max 60 chars with the keyphrase near the start; meta_description
  140-155 chars that contains the exact focus keyphrase; slug; tags; one category name)
- intro_html: 2 short <p> paragraphs (90-130 words) in the VOICE style that use the exact focus
  keyphrase in the first sentence and start with a real-life situation, not a generic statement
- sections: 6-8 H2 sections in a logical order. The last section is "How The Nextwork can help".
  Each brief says exactly what the section must cover (points, examples, checklist or table).
  One H2 contains the focus keyphrase.
- 4-6 FAQs, image prompts and alt texts, 1-2 inline_images with placeholders <!--IMG1-->, <!--IMG2-->
- sources: URLs from the research notes you relied on (may be empty).""", PLAN_SCHEMA)

    html_parts = [tidy(plan["intro_html"])]
    used_links: set[str] = set()
    n = len(plan["sections"])
    for i, sec in enumerate(plan["sections"]):
        img = ""
        for j, im in enumerate(plan["inline_images"][:2]):
            if i == (j + 1) * n // 3:
                img = f"Place the line {im['placeholder']} on its own line after the first paragraph."
        cta = ("This is the closing section: add a clear call to action linking to "
               f"{SERVICE_PAGES['Contact us']} and WhatsApp https://wa.me/917300900163." if i == n - 1 else "")
        part = llm_json(WRITER_SYSTEM, base + f"""

You are writing ONE section of the post "{plan['title']}".
Outline of the whole post: {' | '.join(x['h2'] for x in plan['sections'])}

Write the section: <h2>{sec['h2']}</h2>
It must cover: {sec['brief']}

Rules: return html starting with that <h2>. 230-320 words. Use <p>, <h3>, <ul>/<ol>, or a <table> where it helps.
Follow the VOICE rules: simple words, short sentences, a real Indian example, no AI-sounding words.
Concrete, practical and specific to {kw['location']}; no repetition of other sections; no filler.
Add at most one natural internal link from the allowed list, preferring ones not used yet
(already used: {', '.join(sorted(used_links)) or 'none'}). {img} {cta}""", SECTION_SCHEMA)
        html = tidy(part["html"])
        if len(ai_words_in(html)) >= 2:
            html = humanize_html(html, plan["title"])
        html_parts.append(html)
        used_links.update(re.findall(rf'href="({re.escape(WP_URL)}[^"]*)"', part["html"]))
        time.sleep(4)  # stay under free-tier requests-per-minute

    post = {k: plan[k] for k in POST_SCHEMA["required"] if k in plan}
    post["content_html"] = cleanup_html("\n".join(html_parts))
    kp = post["focus_keyphrase"].lower()
    if kp not in post["meta_description"].lower():  # repair in code instead of another model call
        post["meta_description"] = (post["focus_keyphrase"][:1].upper() + post["focus_keyphrase"][1:] + ": " + post["meta_description"])[:155]
    problems = quality_problems(post)
    if problems:
        raise RuntimeError(f"Post fails quality gate: {problems}")
    return post


def faq_html(faqs: list[dict]) -> str:
    items = "".join(f"<h3>{f['q']}</h3>\n<p>{f['a']}</p>\n" for f in faqs)
    schema = {"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": [
        {"@type": "Question", "name": f["q"], "acceptedAnswer": {"@type": "Answer", "text": f["a"]}}
        for f in faqs]}
    return (f"<h2>Frequently asked questions</h2>\n{items}"
            f'<script type="application/ld+json">{json.dumps(schema, ensure_ascii=False)}</script>')


def publish(kw: dict, rows: list[dict], publish_date: dt.date) -> None:
    print(f"== {publish_date}: {kw['keyword']}")
    post = write_post(kw, rows, publish_date)
    if DRY_RUN:
        (ROOT / "dry_run").mkdir(exist_ok=True)
        (ROOT / "dry_run" / f"{post['slug']}.json").write_text(json.dumps(post, indent=2, ensure_ascii=False))
        print("DRY_RUN: saved draft JSON, nothing uploaded")
        return

    content = post["content_html"]
    featured = None
    try:  # images are nice to have: never miss a day because the image service failed
        feat_bytes, _ = get_photo(post["featured_image_prompt"])
        feat_bytes = title_image(feat_bytes, post["title"])
        featured = upload_image(feat_bytes, f"{post['slug']}.webp", post["featured_image_alt"], post["title"])
        for i, im in enumerate(post["inline_images"], 1):
            data, credit = get_photo(im["prompt"])
            media = upload_image(data, f"{post['slug']}-{i}.webp", im["alt"], im["alt"])
            content = content.replace(im["placeholder"], photo_figure(media["source_url"], im["alt"], credit))
    except Exception as e:
        print(f"WARNING: images skipped for this post: {e}", file=sys.stderr)
    content = re.sub(r"<!--IMG\d-->", "", content) + "\n" + faq_html(post["faqs"])

    when = dt.datetime.combine(publish_date, dt.time(PUBLISH_HOUR_IST), IST)
    body = {
        "title": post["title"], "content": content, "excerpt": post["excerpt"], "slug": post["slug"],
        "status": "future",
        "date_gmt": when.astimezone(dt.timezone.utc).replace(tzinfo=None).isoformat(),
        "categories": [term_id("categories", post["category"])],
        "tags": [term_id("tags", t) for t in post["tags"][:8]],
        **({"featured_media": featured["id"]} if featured else {}),
        "meta": {"_yoast_wpseo_focuskw": post["focus_keyphrase"],
                 "_yoast_wpseo_title": post["seo_title"],
                 "_yoast_wpseo_metadesc": post["meta_description"]},
    }
    created = wp("POST", "posts", json=body).json()
    if featured:
        tf = ROOT / "titled_posts.json"
        titled = set(json.loads(tf.read_text())) if tf.exists() else set()
        tf.write_text(json.dumps(sorted(titled | {created["id"]})))
    saved = wp("GET", f"posts/{created['id']}", params={"context": "edit", "_fields": "meta"}).json()
    if saved.get("meta", {}).get("_yoast_wpseo_focuskw") != post["focus_keyphrase"]:
        print("WARNING: Yoast fields were not saved. Check the WPCode 'Yoast API fields' snippet.", file=sys.stderr)
    kw.update(status="done", post_id=created["id"], publish_date=publish_date.isoformat(),
              url=f"{WP_URL}/{post['slug']}/")
    log = json.loads(LOG_JSON.read_text()) if LOG_JSON.exists() else []
    log.append({"date": publish_date.isoformat(), "keyword": kw["keyword"], "post_id": created["id"],
                "title": post["title"], "link": created.get("link"), "sources": post["sources"]})
    LOG_JSON.write_text(json.dumps(log, indent=2, ensure_ascii=False))
    save_keywords(rows)  # save after every post so a later failure keeps earlier progress
    print(f"Scheduled post {created['id']} for {when.isoformat()}")


def backfill_featured_images(limit: int = 3) -> None:
    """Give posts that were saved without an image a featured photo."""
    try:
        posts = wp("GET", "posts", params={"status": "future,publish", "per_page": 30,
                                           "_fields": "id,slug,title,featured_media"}).json()
        for p in [p for p in posts if not p.get("featured_media")][:limit]:
            title = re.sub(r"<[^>]+>", "", p["title"]["rendered"])
            data, _ = get_photo(photo_query(title))
            media = upload_image(title_image(data, title), f"{p['slug']}.webp", title, title)
            wp("POST", f"posts/{p['id']}", json={"featured_media": media["id"]})
            print(f"Backfilled featured image for post {p['id']}")
    except Exception as e:
        print(f"WARNING: image backfill skipped: {e}", file=sys.stderr)


def replace_all_images(limit: int = 100) -> None:
    """One-off: swap every featured and inline image on blog posts for real Pixabay photos."""
    posts = wp("GET", "posts", params={"status": "future,publish", "per_page": 50, "context": "edit",
                                       "_fields": "id,slug,title,content"}).json()
    done_file = ROOT / "replaced_posts.json"
    done = set(json.loads(done_file.read_text())) if done_file.exists() else set()
    todo = [p for p in posts if p["slug"] != "hello-world" and p["id"] not in done][:limit]
    for p in todo:
        title = p["title"]["raw"]
        content = p["content"]["raw"]
        try:
            data, _ = get_photo(photo_query(title))
            featured = upload_image(title_image(data, title), f"{p['slug']}-in.webp", title, title)
            figures = re.findall(r'<figure class="wp-block-image[^"]*">.*?</figure>', content, re.S)
            for i, fig in enumerate(figures, 1):
                alt = (re.search(r'alt="([^"]*)"', fig) or [None, title])[1]
                data, credit = get_photo(photo_query(alt))
                media = upload_image(data, f"{p['slug']}-in-{i}.webp", alt, alt)
                content = content.replace(fig, photo_figure(media["source_url"], alt, credit))
            wp("POST", f"posts/{p['id']}", json={"featured_media": featured["id"], "content": content})
            print(f"Replaced images on post {p['id']} ({len(figures)} inline)")
            done.add(p["id"])
            done_file.write_text(json.dumps(sorted(done)))
        except Exception as e:
            print(f"WARNING: could not replace images on post {p['id']}: {e}", file=sys.stderr)


def humanize_existing_posts() -> None:
    """One-off: rewrite the body of every existing post in the human VOICE (links, images, FAQ kept)."""
    done_file = ROOT / "humanized_posts.json"
    done = set(json.loads(done_file.read_text())) if done_file.exists() else set()
    posts = wp("GET", "posts", params={"status": "future,publish", "per_page": 50, "context": "edit",
                                       "_fields": "id,slug,title,content"}).json()
    for p in posts:
        if p["slug"] == "hello-world" or p["id"] in done:
            continue
        raw = p["content"]["raw"]
        marker = "<h2>Frequently asked questions</h2>"
        body, faq = (raw.split(marker, 1) + [""])[:2] if marker in raw else (raw, "")
        chunks = re.split(r"(?=<h2[ >])", body)
        try:
            new_chunks = []
            for chunk in chunks:
                if not chunk.strip():
                    continue
                new_chunks.append(humanize_html(chunk, p["title"]["raw"]))
                time.sleep(4)
            new_body = "\n".join(new_chunks)
            if len(re.sub(r"<[^>]+>", " ", new_body).split()) < 0.7 * len(re.sub(r"<[^>]+>", " ", body).split()):
                raise RuntimeError("rewrite came out too short")
            content = new_body + ("\n" + marker + faq if faq else "")
            update = {"content": content}
            title = p["title"]["raw"]
            if re.search(r"ultimate|complete|comprehensive|everything you need", title, re.I):
                update["title"] = llm_json(WRITER_SYSTEM, f"""Rewrite this blog title so it sounds plain and
human (no Ultimate/Complete/Comprehensive), keeps the main keyword words, max 70 characters.
Title: {title}""", {"type": "object", "additionalProperties": False, "required": ["query"],
                    "properties": {"query": {"type": "string"}}})["query"].strip().strip('"')
            wp("POST", f"posts/{p['id']}", json=update)
            done.add(p["id"])
            done_file.write_text(json.dumps(sorted(done)))
            print(f"Humanized post {p['id']}")
        except Exception as e:
            print(f"WARNING: could not humanize post {p['id']}: {e}", file=sys.stderr)


def main() -> int:
    if os.environ.get("HUMANIZE_POSTS") == "true":
        humanize_existing_posts()
        cleanup_existing_posts()
    if os.environ.get("REPLACE_IMAGES") == "true":
        replace_all_images()
    if os.environ.get("HUMANIZE_POSTS") == "true" or os.environ.get("REPLACE_IMAGES") == "true":
        return 0
    if os.environ.get("TITLE_IMAGES") == "true":
        retitle_featured_images()
        return 0
    rows = load_keywords()
    if sum(r["status"] == "pending" for r in rows) < MIN_PENDING:
        research_new_keywords(rows)
        save_keywords(rows)

    today = dt.datetime.now(IST).date()
    taken = set() if DRY_RUN else scheduled_dates()
    # If today's post-time already passed, start filling from tomorrow.
    start = today if dt.datetime.now(IST).hour < PUBLISH_HOUR_IST else today + dt.timedelta(days=1)
    missing = [start + dt.timedelta(days=i) for i in range(BUFFER_DAYS)
               if start + dt.timedelta(days=i) not in taken]
    print(f"Buffer: {BUFFER_DAYS - len(missing)}/{BUFFER_DAYS} days filled; filling {missing[:MAX_NEW_PER_RUN]}")

    failures = 0
    tried: set[str] = set()
    for day in missing[:MAX_NEW_PER_RUN]:
        kw = pick_keyword(rows, tried)
        if not kw:
            print("No pending keywords left")
            break
        tried.add(kw["keyword"])
        try:
            publish(kw, rows, day)
        except Exception as e:  # keep going so one bad keyword does not block the day
            failures += 1
            print(f"FAILED for {kw['keyword']}: {e}", file=sys.stderr)
            kw["attempts"] = str(int(kw.get("attempts") or 0) + 1)
            if int(kw["attempts"]) >= 3:
                kw["status"] = "failed"  # skipped from now on; review failed rows in keywords.csv
            save_keywords(rows)
    if not DRY_RUN:
        backfill_featured_images()
        replace_all_images(limit=3)  # finish swapping any older posts to Indian photos, a few per run
    # Any failure fails the workflow so GitHub emails an alert. The buffer covers the gap.
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
