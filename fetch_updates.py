#!/usr/bin/env python3
"""
מלקט אוטומטי חינמי לפעילות פומבית של ראש ממשלת ישראל.
אוסף עדכונים ממקורות RSS פתוחים (Google News בעברית + פידים של חדשות),
מנקה כפילויות, מסווג לקטגוריות, ובאופן אופציונלי מייצר סיכום יומי ניטרלי
באמצעות Gemini API (מסלול חינמי) אם מוגדר GEMINI_API_KEY.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus
from xml.etree import ElementTree as ET

import requests

# -------------------- הגדרות --------------------

PM_NAME = os.environ.get("PM_NAME", "גדי איזנקוט").strip()
PM_ROLE_LABEL = os.environ.get("PM_ROLE_LABEL", "ראש הממשלה").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip()

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

USER_AGENT = "PM-Public-Tracker/1.0 (+https://github.com/)"
TIMEOUT = 15
ISRAEL_TZ = dt.timezone(dt.timedelta(hours=2))  # ניתן להתאים ל-IDT עם zoneinfo אם זמין

try:
    from zoneinfo import ZoneInfo

    ISRAEL_TZ = ZoneInfo("Asia/Jerusalem")
except Exception:
    pass


def build_feeds() -> list[tuple[str, str]]:
    """מקורות RSS חינמיים ופתוחים (ללא מפתחות API)."""
    queries = [
        f'"{PM_NAME}" OR "ראש הממשלה {PM_NAME.split()[-1]}"',
        f'"לשכת ראש הממשלה" OR "משרד ראש הממשלה" {PM_NAME.split()[-1]}',
        '"ישיבת הממשלה" OR "הקבינט המדיני ביטחוני"',
    ]
    feeds: list[tuple[str, str]] = []
    for i, q in enumerate(queries, start=1):
        url = (
            f"https://news.google.com/rss/search?q={quote_plus(q)}"
            "&hl=iw&gl=IL&ceid=IL:he"
        )
        feeds.append((f"Google News ({i})", url))

    # פידים ישירים נוספים של כלי תקשורת בישראל (עם graceful fallback)
    direct_feeds = [
        ("Ynet מבזקים", "https://www.ynet.co.il/Integration/StoryRss2.xml"),
        ("וואלה חדשות", "https://rss.walla.co.il/feed/1"),
        ("מעריב חדשות", "https://www.maariv.co.il/Rss/RssFeedsMivzakiChadashot"),
        ("כאן חדשות", "https://www.kan.org.il/Rss/KanNews.xml"),
    ]
    feeds.extend(direct_feeds)
    return feeds


CATEGORY_RULES: list[tuple[str, list[str]]] = [
    (
        "בטחוני/מדיני",
        [
            "ביטחון",
            "צה\"ל",
            "צבא",
            "מלחמה",
            "טראמפ",
            "ארה\"ב",
            "וושינגטון",
            "סוריה",
            "לבנון",
            "חיזבאללה",
            "חמאס",
            "עזה",
            "איראן",
            "שב\"כ",
            "מוסד",
            "מל\"ל",
            "שבויים",
            "חטופים",
            "נעדרים",
            "הקבינט",
            "שגריר",
            "דיפלומט",
            "גבול",
            "הערכת מצב",
        ],
    ),
    (
        "ממשלה/חקיקה",
        [
            "ישיבת הממשלה",
            "ממשלה",
            "חקיקה",
            "חוק",
            "כנסת",
            "מליאה",
            "ועדה",
            "מינוי",
            "מזכיר הממשלה",
            "מנכ\"ל",
            "יועמ\"ש",
            "בג\"ץ",
            "החלטה",
        ],
    ),
    (
        "סיורים/ביקורים",
        [
            "ביקור",
            "ביקר",
            "סיור",
            "סייר",
            "נפגש",
            "פגישת עבודה",
            "טקס",
            "אירח",
            "נחת",
            "המריא",
            "מאר א-לאגו",
            "הקריה",
            "משרד לביטחון הפנים",
        ],
    ),
    (
        "פוליטי/קואליציה",
        [
            "קואליציה",
            "אופוזיציה",
            "נתניהו",
            "מפלגה",
            "סיעה",
            "פריימריז",
            "מעון",
            "ליכוד",
            "בחירות",
            "תקף",
            "התעמת",
        ],
    ),
    (
        "כלכלה/חברה",
        [
            "תקציב",
            "כלכל",
            "אוצר",
            "יוקר המחיה",
            "מסים",
            "השקעות",
            "מחאה",
            "הסתה",
            "אלימות",
            "חינוך",
            "בריאות",
            "משטרה",
            "כבאות",
        ],
    ),
]


def strip_html(text: str) -> str:
    if not text:
        return ""
    cleaned = re.sub(r"<[^>]+>", " ", text)
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip()


def parse_rss_date(raw: str) -> dt.datetime | None:
    if not raw:
        return None
    from email.utils import parsedate_to_datetime

    try:
        parsed = parsedate_to_datetime(raw.strip())
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(ISRAEL_TZ)
    except Exception:
        return None


def classify(title: str, summary: str) -> str:
    haystack = f"{title} {summary}"
    best_cat = "תקשורת/הצהרות"
    best_score = 0
    for cat, keywords in CATEGORY_RULES:
        score = sum(1 for kw in keywords if kw in haystack)
        if score > best_score:
            best_score = score
            best_cat = cat
    return best_cat


def normalize_title(title: str) -> str:
    t = re.sub(r"\s*[-|–]\s*[^-|–]+$", "", title)  # הסרת שם האתר בסוף כותרת Google News
    t = re.sub(r'[^\w\s"]', " ", t)
    t = re.sub(r"\s+", " ", t).strip().lower()
    return t


def is_relevant(title: str, summary: str) -> bool:
    haystack = f"{title} {summary}"
    last_name = PM_NAME.split()[-1]
    triggers = [PM_NAME, last_name, "לשכת ראש הממשלה", "משרד ראש הממשלה", "רה\"מ", "ראש הממשלה"]
    return any(tok in haystack for tok in triggers)


def extract_source(item_title: str, fallback: str) -> tuple[str, str]:
    """מפצל כותרות כמו 'כותרת - וואלה' לשם מקור נקי."""
    m = re.match(r"^(.*?)\s+[-–]\s+([^-–]{2,35})$", item_title.strip())
    if m and fallback.startswith("Google News"):
        return m.group(1).strip(), m.group(2).strip()
    return item_title.strip(), fallback


def fetch_feed(feed_name: str, url: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT)
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
    except Exception as exc:
        print(f"[warn] failed to fetch {feed_name}: {exc}")
        return items

    for node in root.findall(".//item"):
        raw_title = (node.findtext("title") or "").strip()
        raw_link = (node.findtext("link") or "").strip()
        raw_desc = strip_html(node.findtext("description") or "")
        raw_pub = (node.findtext("pubDate") or "").strip()
        source_el = node.find("source")
        source_name = (source_el.text or "").strip() if source_el is not None else ""

        if not raw_title or not raw_link:
            continue
        title, inferred_source = extract_source(raw_title, feed_name)
        final_source = source_name or inferred_source
        if not is_relevant(title, raw_desc):
            continue

        published_dt = parse_rss_date(raw_pub) or dt.datetime.now(ISRAEL_TZ)
        items.append(
            {
                "id": hashlib.sha1(f"{normalize_title(title)}|{raw_link}".encode("utf-8")).hexdigest()[:12],
                "title": title,
                "summary": raw_desc[:260] if raw_desc and raw_desc != title else "",
                "source": final_source,
                "url": raw_link,
                "published_at": published_dt.isoformat(),
                "date": published_dt.strftime("%Y-%m-%d"),
                "time": published_dt.strftime("%H:%M"),
                "category": classify(title, raw_desc),
                "confidence": "רשמי" if "gov.il" in raw_link else "דיווח תקשורתי",
            }
        )
    return items


def deduplicate(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """מזהה כותרות דומות ושומר את הפריט האיכותי/עדכני ביותר."""
    seen: dict[str, dict[str, Any]] = {}
    for item in sorted(items, key=lambda x: x["published_at"], reverse=True):
        key = normalize_title(item["title"])
        # שימוש ב-6 מילים ראשונות למניעת כפילויות קלות בין אתרים
        tokens = key.split()
        short_key = " ".join(tokens[:6]) if len(tokens) >= 6 else key
        if short_key in seen:
            continue
        seen[short_key] = item
    return list(seen.values())


def generate_summary_with_gemini(date_str: str, items: list[dict[str, Any]]) -> str | None:
    """אופציונלי: אם הוגדר GEMINI_API_KEY חינמי, מסכם את היום ב-2-3 משפטים ניטרליים."""
    if not GEMINI_API_KEY or not items:
        return None
    bullets = "\n".join(
        f"- [{it['time']}] ({it['category']}) {it['title']} — מקור: {it['source']}"
        for it in items[:15]
    )
    prompt = (
        f"אתה עורך חדשות ניטרלי ואובייקטיבי. סכם ב-2 עד 3 משפטים קצרים בעברית ברורה "
        f"את הפעילות הפומבית של {PM_ROLE_LABEL} ({PM_NAME}) ביום {date_str} על סמך הפריטים הבאים בלבד. "
        f"אל תוסיף עובדות שלא מופיעות ברשימה ואל תביע דעה:\n{bullets}"
    )
    endpoint = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent?key={GEMINI_API_KEY}"
    )
    try:
        resp = requests.post(
            endpoint,
            json={"contents": [{"parts": [{"text": prompt}]}]},
            timeout=25,
        )
        resp.raise_for_status()
        data = resp.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        return text
    except Exception as exc:
        print(f"[warn] Gemini summary skipped: {exc}")
        return None


def fallback_summary(date_str: str, items: list[dict[str, Any]]) -> str:
    if not items:
        return f"טרם פורסמו דיווחים פומביים חדשים על פעילות {PM_ROLE_LABEL} בתאריך {date_str}."
    counts: dict[str, int] = {}
    for it in items:
        counts[it["category"]] = counts.get(it["category"], 0) + 1
    top_cats = sorted(counts.items(), key=lambda x: x[1], reverse=True)[:3]
    cats_text = ", ".join(f"{cat} ({cnt})" for cat, cnt in top_cats)
    return (
        f"נמצאו {len(items)} עדכונים פומביים על פעילות {PM_ROLE_LABEL} {PM_NAME} בתאריך {date_str}. "
        f"עיקרי התחומים שדווחו: {cats_text}."
    )


def save_day_file(date_str: str, new_items: list[dict[str, Any]]) -> dict[str, Any]:
    path = DATA_DIR / f"{date_str}.json"
    existing_items: list[dict[str, Any]] = []
    if path.exists():
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
            existing_items = old.get("items", [])
        except Exception:
            existing_items = []

    merged = deduplicate(new_items + existing_items)
    merged.sort(key=lambda x: x["published_at"], reverse=True)

    ai_summary = generate_summary_with_gemini(date_str, merged)
    payload = {
        "date": date_str,
        "pm_name": PM_NAME,
        "pm_role": PM_ROLE_LABEL,
        "updated_at": dt.datetime.now(ISRAEL_TZ).isoformat(),
        "summary_mode": "ai" if ai_summary else "auto",
        "summary": ai_summary or fallback_summary(date_str, merged),
        "count": len(merged),
        "items": merged,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def update_index() -> None:
    day_files = sorted(
        (p for p in DATA_DIR.glob("????-??-??.json")),
        key=lambda p: p.stem,
        reverse=True,
    )
    entries = []
    for p in day_files[:60]:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            entries.append(
                {
                    "date": data["date"],
                    "count": data.get("count", len(data.get("items", []))),
                    "summary": data.get("summary", ""),
                }
            )
        except Exception:
            continue

    index_payload = {
        "pm_name": PM_NAME,
        "pm_role": PM_ROLE_LABEL,
        "updated_at": dt.datetime.now(ISRAEL_TZ).isoformat(),
        "dates": entries,
    }
    (DATA_DIR / "index.json").write_text(
        json.dumps(index_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    if day_files:
        latest_data = json.loads(day_files[0].read_text(encoding="utf-8"))
        (DATA_DIR / "latest.json").write_text(
            json.dumps(latest_data, ensure_ascii=False, indent=2), encoding="utf-8"
        )


def main() -> None:
    all_items: list[dict[str, Any]] = []
    for feed_name, url in build_feeds():
        fetched = fetch_feed(feed_name, url)
        print(f"[info] {feed_name}: {len(fetched)} relevant items")
        all_items.extend(fetched)

    if not all_items:
        print("[info] No new relevant items fetched; keeping existing archive untouched.")
        update_index()
        return

    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in deduplicate(all_items):
        grouped.setdefault(item["date"], []).append(item)

    today_str = dt.datetime.now(ISRAEL_TZ).strftime("%Y-%m-%d")
    cutoff = (dt.datetime.now(ISRAEL_TZ) - dt.timedelta(days=5)).strftime("%Y-%m-%d")

    for date_str, day_items in sorted(grouped.items()):
        if date_str < cutoff:
            continue
        payload = save_day_file(date_str, day_items)
        print(f"[info] saved {date_str}: {payload['count']} items (mode={payload['summary_mode']})")

    if today_str not in grouped and not (DATA_DIR / f"{today_str}.json").exists():
        print(f"[info] no items for today ({today_str}) yet.")

    update_index()
    print("[done] Archive updated.")


if __name__ == "__main__":
    main()
