#!/usr/bin/env python3
"""
ভূরাজনীতি নিউজ এজেন্ট (প্রতি ৫ মিনিট)
- feeds.txt-এর সূত্রগুলো থেকে নতুন খবর আনে
- ফ্রি AI দিয়ে একই ঘটনার খবর একসাথে করে বাংলায় সারাংশ বানায়
  (মধ্যপ্রাচ্য, আমেরিকা, দক্ষিণ এশিয়াকে বেশি গুরুত্ব দেয়)
- আগে পাঠানো ঘটনা আবার পাঠায় না; নতুন তথ্য থাকলে "আপডেট" হিসেবে পাঠায়
- কতগুলো আলাদা সূত্রে খবরটা এসেছে তা কোড নিজে গুনে লেবেল দেয়
- আপনার Telegram-এ পাঠায়

শুধু Python-এর বিল্ট-ইন লাইব্রেরি ব্যবহার করে, কিছু ইনস্টল করতে হয় না।
লোকাল টেস্ট:  python news_agent.py --dry-run   (Telegram-এ না পাঠিয়ে স্ক্রিনে দেখায়)
"""
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

BASE = os.path.dirname(os.path.abspath(__file__))
FEEDS_FILE = os.path.join(BASE, "feeds.txt")
SEEN_FILE = os.path.join(BASE, "seen.json")

MAX_AGE_HOURS = float(os.getenv("MAX_AGE_HOURS", "2"))    # এর চেয়ে পুরোনো খবর বাদ
TOP_STORIES = int(os.getenv("TOP_STORIES", "5"))          # প্রতিবার সর্বোচ্চ কতটা খবর
MAX_ITEMS_TO_AI = int(os.getenv("MAX_ITEMS_TO_AI", "60"))
MEMORY_HOURS = 12            # এত ঘণ্টার মধ্যে পাঠানো ঘটনা আবার পাঠাবে না
ERROR_NOTICE_EVERY = 2 * 3600  # AI কাজ না করলে সর্বোচ্চ প্রতি ২ ঘণ্টায় একবার জানাবে

# ফ্রি AI মডেল, একটা কাজ না করলে পরেরটা চেষ্টা করবে। কমা দিয়ে নিজের তালিকাও দেওয়া যায়।
DEFAULT_MODELS = "gemma-3-27b-it,gemini-3.1-flash-lite,gemini-flash-latest"
MODELS = [m.strip() for m in (os.getenv("GEMINI_MODEL") or DEFAULT_MODELS).split(",") if m.strip()]

DHAKA = timezone(timedelta(hours=6))
UA = "Mozilla/5.0 (compatible; GeoNewsDigest/1.1)"


# ---------- ফিড আনা ও পড়া ----------

def load_feeds():
    feeds = []
    with open(FEEDS_FILE, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "|" not in line:
                continue
            name, url = [p.strip() for p in line.split("|", 1)]
            url = urllib.parse.quote(url, safe=":/?&=%+#")  # বাংলা অক্ষর, স্পেস এনকোড
            feeds.append((name, url))
    return feeds


def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _local(tag):
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _parse_date(text):
    if not text:
        return None
    text = text.strip()
    try:
        d = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d


def _clean(text, limit=None):
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    if limit and len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0] + "…"
    return text


def parse_feed(xml_bytes, source):
    """RSS, Atom ও RDF — তিন ধরনের ফিডই পড়ে।"""
    root = ET.fromstring(xml_bytes)
    items = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        title = link = desc = date = ""
        for ch in el:
            name = _local(ch.tag)
            if name == "title":
                title = ch.text or ""
            elif name == "link":
                href = ch.get("href")
                if href and ch.get("rel") in (None, "alternate"):
                    link = link or href
                elif ch.text:
                    link = link or ch.text.strip()
            elif name in ("description", "summary", "content") and not desc:
                desc = ch.text or ""
            elif name in ("pubdate", "published", "updated", "date") and not date:
                date = ch.text or ""
        title = _clean(title)
        if not title or not link:
            continue
        items.append({
            "source": source,
            "title": title,
            "link": link.strip(),
            "desc": _clean(desc, 200),
            "date": _parse_date(date),
        })
    return items


def fetch_all(feeds):
    all_items, failed = [], []
    for name, url in feeds:
        try:
            got = parse_feed(http_get(url), name)
            print(f"[ok] {name}: {len(got)}টি খবর")
            all_items.extend(got)
        except Exception as e:  # একটা সূত্র কাজ না করলে বাকিগুলো চলবে
            print(f"[ব্যর্থ] {name}: {e}", file=sys.stderr)
            failed.append(name)
    return all_items, failed


# ---------- মনে রাখা (কোন খবর/ঘটনা আগে পাঠানো হয়েছে) ----------

def item_id(it):
    return hashlib.sha1(it["link"].encode("utf-8")).hexdigest()[:16]


def load_state():
    try:
        with open(SEEN_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    if "links" not in data:  # পুরোনো ফরম্যাট
        data = {"links": {k: v for k, v in data.items() if isinstance(v, (int, float))}}
    data.setdefault("stories", [])
    data.setdefault("last_error_notice", 0)
    return data


def save_state(state):
    now = time.time()
    state["links"] = {k: v for k, v in state["links"].items() if v > now - 3 * 86400}
    state["stories"] = [s for s in state["stories"] if s["ts"] > now - MEMORY_HOURS * 3600][-60:]
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=0, sort_keys=True)


def select_new(items, seen_links):
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=MAX_AGE_HOURS)
    out, ids = [], set()
    for it in items:
        iid = item_id(it)
        if iid in seen_links or iid in ids:
            continue
        if it["date"] and it["date"] < cutoff:
            continue
        ids.add(iid)
        it["id"] = iid
        out.append(it)
    out.sort(key=lambda x: x["date"] or now, reverse=True)
    return out


# ---------- AI দিয়ে বাছাই ও বাংলা সারাংশ ----------

PROMPT = """তুমি একজন ভূরাজনীতি নিউজ ডেস্কের সহকারী। নিচে বিভিন্ন আন্তর্জাতিক সূত্রের একদম নতুন খবরের তালিকা, প্রতিটার আগে একটা নম্বর।

কাজ:
1. শুধু ভূরাজনীতি সংক্রান্ত খবর বাছো: দেশগুলোর সম্পর্ক, যুদ্ধ ও সংঘাত, কূটনীতি, নিষেধাজ্ঞা, নির্বাচন ও ক্ষমতার পরিবর্তন, আন্তর্জাতিক বাণিজ্য ও জ্বালানি রাজনীতি, সামরিক জোট। খেলা, বিনোদন, স্থানীয় অপরাধ, আবহাওয়া বাদ।
2. সবচেয়ে বেশি গুরুত্ব দাও এই তিন অঞ্চলকে: মধ্যপ্রাচ্য, আমেরিকা (বিশেষ করে যুক্তরাষ্ট্রের রাজনীতি ও পররাষ্ট্রনীতি), দক্ষিণ এশিয়া (বাংলাদেশ, ভারত, পাকিস্তান, মিয়ানমার, আফগানিস্তান, শ্রীলঙ্কা, নেপাল)। অন্য অঞ্চলের খবর শুধু খুব বড় বৈশ্বিক ঘটনা হলে নেবে।
3. একই ঘটনা নিয়ে কয়েকটা খবর থাকলে একটা স্টোরিতে একসাথে করো।
4. সর্বোচ্চ {top}টি স্টোরি দাও, গুরুত্ব অনুযায়ী সাজিয়ে। ভালো ভূরাজনৈতিক খবর না থাকলে খালি তালিকা দাও; জোর করে খবর বানাবে না।

আগে পাঠানো স্টোরি (গত কয়েক ঘণ্টায়):
{previous}
নতুন কোনো খবর যদি এগুলোর কোনোটার একই ঘটনা হয় আর তাতে নতুন গুরুত্বপূর্ণ তথ্য না থাকে, বাদ দাও। নতুন গুরুত্বপূর্ণ তথ্য থাকলে is_update: true দিয়ে শুধু নতুন অংশটা লেখো।

প্রতিটা স্টোরির জন্য:
- region_bn: "মধ্যপ্রাচ্য", "আমেরিকা", "দক্ষিণ এশিয়া" অথবা "বিশ্ব" — এর একটা
- title_bn: বাংলায় সংক্ষিপ্ত শিরোনাম
- summary_bn: ২-৩ বাক্যে কী ঘটেছে। শুধু তালিকার শিরোনাম ও বিবরণে যা আছে তাই লিখবে, নিজের থেকে কোনো তথ্য, সংখ্যা বা উদ্ধৃতি যোগ করবে না। কোনো দাবি একটা পক্ষের হলে "অমুক দাবি করেছে" লিখবে।
- item_ids: এই স্টোরির খবরগুলোর নম্বর (সংখ্যার তালিকা)
- is_update: আগে পাঠানো ঘটনার আপডেট হলে true, নইলে false
- why_bn: বাংলাদেশ বা দক্ষিণ এশিয়ার জন্য কেন গুরুত্বপূর্ণ হতে পারে, এক বাক্যে
- angle_bn: পেজে পোস্ট লেখার জন্য একটা বিশ্লেষণের প্রশ্ন বা অ্যাঙ্গেল, এক বাক্যে

শুধু JSON দেবে, আর কিছু না, এই রূপে:
{{"stories": [{{"region_bn": "", "title_bn": "", "summary_bn": "", "item_ids": [1, 2], "is_update": false, "why_bn": "", "angle_bn": ""}}]}}

নতুন খবরের তালিকা:
{items}
"""


def build_prompt(items, previous_titles):
    lines = []
    for i, it in enumerate(items, 1):
        line = f"[{i}] ({it['source']}) {it['title']}"
        if it["desc"] and it["desc"].lower() not in it["title"].lower():
            line += f" — {it['desc']}"
        lines.append(line)
    prev = "\n".join(f"- {t}" for t in previous_titles) or "(কিছু না)"
    return PROMPT.format(top=TOP_STORIES, previous=prev, items="\n".join(lines))


def _extract_json(text):
    text = re.sub(r"\x60{3}(?:json)?", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("AI-এর উত্তরে JSON নেই")
    return json.loads(text[start:end + 1])


def call_model(model, prompt, api_key):
    gen = {"temperature": 0.2}
    if model.startswith("gemini"):
        gen["responseMimeType"] = "application/json"
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}],
                       "generationConfig": gen}).encode("utf-8")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    req = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json", "x-goog-api-key": api_key})
    with urllib.request.urlopen(req, timeout=90) as r:
        data = json.load(r)
    parts = data["candidates"][0]["content"]["parts"]
    stories = _extract_json("".join(p.get("text", "") for p in parts)).get("stories", [])
    if not isinstance(stories, list):
        raise ValueError("stories তালিকা নয়")
    return stories


def ask_ai(items, previous_titles, api_key):
    prompt = build_prompt(items, previous_titles)
    errors = []
    for model in MODELS:
        for attempt in range(2):
            try:
                stories = call_model(model, prompt, api_key)
                print(f"AI মডেল: {model}, স্টোরি: {len(stories)}")
                return stories
            except urllib.error.HTTPError as e:
                msg = e.read()[:200].decode("utf-8", "replace")
                errors.append(f"{model}: HTTP {e.code} {msg}")
                if e.code in (429, 500, 503) and attempt == 0:
                    time.sleep(8)
                    continue
                break
            except Exception as e:
                errors.append(f"{model}: {e}")
                if attempt == 0:
                    continue
                break
    raise RuntimeError(" | ".join(errors[-3:]))


# ---------- মেসেজ তৈরি ----------

def publisher(it):
    """কোন প্রকাশক (BBC, Guardian…) — একই প্রকাশকের কয়েকটা ফিড একটা সূত্র ধরা হবে।"""
    host = urllib.parse.urlparse(it["link"]).netloc.lower()
    if host.endswith("news.google.com") and " - " in it["title"]:
        name = it["title"].rsplit(" - ", 1)[1]
    else:
        parts = [p for p in host.split(".") if p not in ("www", "feeds", "rss", "m")]
        if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net", "gov") and len(parts[-1]) == 2:
            name = parts[-3]
        elif len(parts) >= 2:
            name = parts[-2]
        else:
            name = host
    return re.sub(r"[^a-z0-9]", "", name.lower()) or it["source"]


REGION_ICON = {"মধ্যপ্রাচ্য": "🕌", "আমেরিকা": "🇺🇸", "দক্ষিণ এশিয়া": "🌏", "বিশ্ব": "🌍"}


def format_stories(stories, items):
    blocks, sent_titles = [], []
    for s in stories[:TOP_STORIES]:
        if not isinstance(s, dict):
            continue
        ids = [i for i in s.get("item_ids", []) if isinstance(i, int) and 1 <= i <= len(items)]
        refs = [items[i - 1] for i in ids]
        if not refs:
            continue  # কোনো আসল খবরের সাথে মেলে না এমন স্টোরি বাদ
        title = str(s.get("title_bn", "")).strip()
        region = str(s.get("region_bn", "বিশ্ব")).strip()
        sources = {publisher(r) for r in refs}
        if len(sources) >= 2:
            tag = f"✅ {len(sources)}টি আলাদা সূত্রে এসেছে"
        else:
            tag = "⚠️ একটি মাত্র সূত্র — পোস্টের আগে যাচাই করুন"
        first = f"{REGION_ICON.get(region, '🌍')} {region}"
        if s.get("is_update") is True:
            first += " · 🔄 আপডেট"
        b = [first, f"📰 {title}", tag, "", str(s.get("summary_bn", "")).strip()]
        if s.get("why_bn"):
            b.append(f"\n📍 গুরুত্ব: {str(s['why_bn']).strip()}")
        if s.get("angle_bn"):
            b.append(f"✍️ পোস্টের অ্যাঙ্গেল: {str(s['angle_bn']).strip()}")
        b.append("\n🔗 মূল খবর:")
        shown = set()
        for r in refs:
            if publisher(r) in shown or len(shown) >= 3:
                continue
            shown.add(publisher(r))
            label, headline = r["source"], r["title"]
            if "news.google.com" in r["link"] and " - " in headline:
                headline, label = headline.rsplit(" - ", 1)
            b.append(f"• {label}: {headline}\n  {r['link']}")
        blocks.append("\n".join(b))
        sent_titles.append(title)
    return blocks, sent_titles


def format_plain(items, limit=10):
    lines = []
    for it in items[:limit]:
        lines.append(f"• ({it['source']}) {it['title']}\n  {it['link']}")
    return "\n".join(lines)


# ---------- Telegram ----------

def chunk(blocks, limit=3800):
    msgs, cur = [], ""
    for b in blocks:
        if len(b) > limit:
            b = b[:limit] + "…"
        if cur and len(cur) + len(b) + 2 > limit:
            msgs.append(cur)
            cur = b
        else:
            cur = f"{cur}\n\n━━━━━━━━━━\n\n{b}" if cur else b
    if cur:
        msgs.append(cur)
    return msgs


def send_telegram(token, chat_id, text):
    data = urllib.parse.urlencode({
        "chat_id": chat_id, "text": text, "disable_web_page_preview": "true"}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()


def deliver(msgs, dry, token, chat_id):
    for m in msgs:
        if dry:
            print("\n" + "=" * 40 + "\n" + m)
        else:
            send_telegram(token, chat_id, m)
            time.sleep(1)


# ---------- মূল কাজ ----------

def main():
    dry = "--dry-run" in sys.argv
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "")
    api_key = os.getenv("GEMINI_API_KEY", "")
    if not dry and not (token and chat_id):
        sys.exit("TELEGRAM_BOT_TOKEN ও TELEGRAM_CHAT_ID সেট করা নেই (README দেখুন)।")

    state = load_state()
    items, failed = fetch_all(load_feeds())
    new = select_new(items, state["links"])[:MAX_ITEMS_TO_AI]
    print(f"নতুন খবর: {len(new)}টি")
    if not new:
        print("নতুন কিছু নেই।")
        return

    now = time.time()
    time_str = datetime.now(DHAKA).strftime("%I:%M %p")
    previous = [s["title"] for s in state["stories"]]

    try:
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY সেট করা নেই")
        stories = ask_ai(new, previous, api_key)
    except Exception as e:
        # AI কাজ না করলে খবরগুলো "দেখা হয়েছে" ধরা হবে না, পরের বার আবার চেষ্টা হবে।
        print(f"AI ব্যর্থ: {e}", file=sys.stderr)
        if now - state["last_error_notice"] > ERROR_NOTICE_EVERY:
            note = (f"⚠️ AI সারাংশ কাজ করছে না ({time_str})\nকারণ: {str(e)[:300]}\n"
                    f"README-র 'সমস্যা হলে' অংশ দেখুন। আপাতত শিরোনামগুলো:\n\n{format_plain(new)}")
            deliver(chunk([note]), dry, token, chat_id)
            state["last_error_notice"] = now
            if not dry:
                save_state(state)
        return

    blocks, sent_titles = format_stories(stories, new)
    if blocks:
        head = f"🌍 ভূরাজনীতি আপডেট — {time_str}"
        msgs = chunk(blocks)
        msgs[0] = f"{head}\n\n{msgs[0]}"
        deliver(msgs, dry, token, chat_id)
        print(f"পাঠানো হয়েছে: {len(blocks)}টি স্টোরি")
    else:
        print("নতুন গুরুত্বপূর্ণ ভূরাজনৈতিক খবর নেই, মেসেজ পাঠানো হলো না।")

    for it in new:
        state["links"][it["id"]] = now
    state["stories"].extend({"title": t, "ts": now} for t in sent_titles)
    if not dry:
        save_state(state)


if __name__ == "__main__":
    main()
