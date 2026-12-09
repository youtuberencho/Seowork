"""The Nextwork - daily SEO blog autopilot (100% free-tier stack).

Every run:
  1. Keeps the WordPress schedule filled BUFFER_DAYS ahead (one post per day).
  2. For each empty day: pick next keyword from keywords.csv -> free search research
     (DuckDuckGo results + Google autocomplete) -> Gemini (free tier) writes the post as JSON
     -> quality gate -> Cloudflare Workers AI (free tier) makes images -> upload to WordPress
     with Yoast fields, internal links and FAQ schema -> schedule it for that day.
  3. When fewer than MIN_PENDING keywords are left, new long-tail keywords are found from
     autocomplete data and appended to keywords.csv.

Env vars (GitHub Secrets):
  GEMINI_API_KEY, CF_ACCOUNT_ID, CF_API_TOKEN, WP_URL, WP_USER, WP_APP_PASSWORD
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
from PIL import Image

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
            r = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers={"x-goog-api-key": clean_secret(os.environ["GEMINI_API_KEY"])}, json=body, timeout=600)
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
- Language: simple, clear English that Indian and Gulf small-business owners understand.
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
- Image prompts: describe a realistic, professional editorial photo or clean illustration that
  fits the section, with no text, logos, or watermarks in the image. Alt text describes the image
  and naturally includes the topic (not stuffed).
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


def generate_image(prompt: str) -> bytes:
    """Cloudflare Workers AI FLUX.1 schnell (free daily allowance covers several images a day)."""
    full = prompt + " Photorealistic or clean modern illustration, no text, no letters, no logos, no watermark."
    r = requests.post(
        f"https://api.cloudflare.com/client/v4/accounts/{clean_secret(os.environ['CF_ACCOUNT_ID'])}/ai/run/"
        + os.environ.get("CF_IMAGE_MODEL", "@cf/black-forest-labs/flux-1-schnell"),
        headers={"Authorization": f"Bearer {clean_secret(os.environ['CF_API_TOKEN'])}"},
        json={"prompt": full[:2000], "steps": 6}, timeout=300)
    if r.status_code >= 400:
        raise RuntimeError(f"Cloudflare image error {r.status_code}: {r.text[:300]}")
    raw = base64.b64decode(r.json()["result"]["image"])
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    # crop to 16:9 for blog headers, then compress to WebP
    w, h = img.size
    target_h = int(w * 9 / 16)
    if h > target_h:
        top = (h - target_h) // 2
        img = img.crop((0, top, w, top + target_h))
    img.thumbnail((1200, 1200))
    out = io.BytesIO()
    img.save(out, "WEBP", quality=80, method=6)
    return out.getvalue()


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
- intro_html: 2 short <p> paragraphs (90-130 words) that use the exact focus keyphrase in the first sentence
- sections: 6-8 H2 sections in a logical order. The last section is "How The Nextwork can help".
  Each brief says exactly what the section must cover (points, examples, checklist or table).
  One H2 contains the focus keyphrase.
- 4-6 FAQs, image prompts and alt texts, 1-2 inline_images with placeholders <!--IMG1-->, <!--IMG2-->
- sources: URLs from the research notes you relied on (may be empty).""", PLAN_SCHEMA)

    html_parts = [plan["intro_html"]]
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
Concrete, practical and specific to {kw['location']}; no repetition of other sections; no filler.
Add at most one natural internal link from the allowed list, preferring ones not used yet
(already used: {', '.join(sorted(used_links)) or 'none'}). {img} {cta}""", SECTION_SCHEMA)
        html_parts.append(part["html"])
        used_links.update(re.findall(rf'href="({re.escape(WP_URL)}[^"]*)"', part["html"]))
        time.sleep(4)  # stay under free-tier requests-per-minute

    post = {k: plan[k] for k in POST_SCHEMA["required"] if k in plan}
    post["content_html"] = "\n".join(html_parts)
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
        feat_bytes = generate_image(post["featured_image_prompt"])
        featured = upload_image(feat_bytes, f"{post['slug']}.webp", post["featured_image_alt"], post["title"])
        for i, im in enumerate(post["inline_images"], 1):
            media = upload_image(generate_image(im["prompt"]), f"{post['slug']}-{i}.webp", im["alt"], im["alt"])
            figure = (f'<figure class="wp-block-image size-large"><img src="{media["source_url"]}" '
                      f'alt="{im["alt"]}" width="1200" loading="lazy"/></figure>')
            content = content.replace(im["placeholder"], figure)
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
    """Give scheduled posts that were saved without an image (image service was down) a featured image."""
    try:
        posts = wp("GET", "posts", params={"status": "future,publish", "per_page": 30,
                                           "_fields": "id,slug,title,featured_media"}).json()
        for p in [p for p in posts if not p.get("featured_media")][:limit]:
            title = re.sub(r"<[^>]+>", "", p["title"]["rendered"])
            img = generate_image(f"Professional editorial photo for a small-business marketing blog post titled "
                                 f"'{title}', Indian small business owner context")
            media = upload_image(img, f"{p['slug']}.webp", title, title)
            wp("POST", f"posts/{p['id']}", json={"featured_media": media["id"]})
            print(f"Backfilled featured image for post {p['id']}")
    except Exception as e:
        print(f"WARNING: image backfill skipped: {e}", file=sys.stderr)


def main() -> int:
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
    # Any failure fails the workflow so GitHub emails an alert. The buffer covers the gap.
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
