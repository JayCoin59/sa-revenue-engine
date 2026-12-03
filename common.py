"""Shared helpers: config/state/db, HTTP retry, LLM fallback router, link shortener, alerts."""
import json
import logging
import os
import re
import smtplib
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests
from tenacity import (retry, retry_if_exception_type, stop_after_attempt,
                      wait_random_exponential)

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "state.json"
OFFERS_PATH = ROOT / "offers.json"
DB_PATH = ROOT / "metrics.db"
LOG_PATH = ROOT / "execution.log"
TS_FMT = "%Y-%m-%dT%H:%M:%SZ"

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except ImportError:
    pass

_fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s", TS_FMT)
_fmt.converter = time.gmtime
log = logging.getLogger("engine")
if not log.handlers:
    log.setLevel(logging.INFO)
    for h in (logging.FileHandler(LOG_PATH, encoding="utf-8"), logging.StreamHandler(sys.stdout)):
        h.setFormatter(_fmt)
        log.addHandler(h)


# ---------- time / json ----------
def now():
    return datetime.now(timezone.utc)


def iso(dt=None):
    return (dt or now()).strftime(TS_FMT)


def parse_iso(s):
    return datetime.strptime(s, TS_FMT).replace(tzinfo=timezone.utc)


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    Path(path).write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


# ---------- database ----------
SCHEMA = """
CREATE TABLE IF NOT EXISTS links(
  id INTEGER PRIMARY KEY, offer_id TEXT, channel TEXT, provider TEXT,
  link_id TEXT, short_url TEXT, long_url TEXT, clicks INTEGER DEFAULT 0,
  UNIQUE(offer_id, channel));
CREATE TABLE IF NOT EXISTS posts(
  id INTEGER PRIMARY KEY, ts TEXT, channel TEXT, hook_id TEXT, niche TEXT,
  offer_id TEXT, topic TEXT, link_row INTEGER, remote_id TEXT, remote_url TEXT,
  credited_clicks REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS click_snapshots(
  id INTEGER PRIMARY KEY, ts TEXT, link_row INTEGER, clicks INTEGER);
"""


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


# ---------- HTTP with exponential backoff ----------
class Retryable(Exception):
    pass


class FatalLLMError(Exception):
    pass


@retry(retry=retry_if_exception_type((Retryable, requests.ConnectionError, requests.Timeout)),
       wait=wait_random_exponential(multiplier=2, max=30),
       stop=stop_after_attempt(4), reraise=True)
def http(method, url, **kw):
    kw.setdefault("timeout", 60)
    r = requests.request(method, url, **kw)
    if r.status_code == 429 or r.status_code >= 500:
        raise Retryable(f"HTTP {r.status_code}")
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
    return r


# ---------- LLM providers ----------
def _openai_style(url, key, model, system, prompt):
    r = http("POST", url, headers={"Authorization": f"Bearer {key}"}, json={
        "model": model, "temperature": 0.8, "max_tokens": 2500,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]})
    return r.json()["choices"][0]["message"]["content"]


def _groq(prompt, system, model, key):
    return _openai_style("https://api.groq.com/openai/v1/chat/completions", key, model, system, prompt)


def _hf(prompt, system, model, key):
    return _openai_style("https://router.huggingface.co/v1/chat/completions", key, model, system, prompt)


def _gemini(prompt, system, model, key):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    r = http("POST", url, headers={"x-goog-api-key": key}, json={
        "system_instruction": {"parts": [{"text": system}]},
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.8, "maxOutputTokens": 2500}})
    return r.json()["candidates"][0]["content"]["parts"][0]["text"]


PROVIDERS = {"groq": _groq, "gemini": _gemini, "huggingface": _hf}
PROVIDER_KEYS = {"groq": "GROQ_API_KEY", "gemini": "GEMINI_API_KEY", "huggingface": "HF_API_KEY"}
_last_call = {}


def _throttle(provider, cfg):
    gap = cfg["rate_limits"].get(provider, {}).get("min_interval_sec", 0)
    wait = _last_call.get(provider, 0) + gap - time.time()
    if wait > 0:
        time.sleep(wait)
    _last_call[provider] = time.time()


def llm_generate(prompt, system, validator, cfg):
    """Try providers in config order. `validator(raw)` must return parsed output or raise ValueError."""
    for p in cfg["llm"]["order"]:
        key = os.environ.get(PROVIDER_KEYS[p])
        if not key:
            continue
        for _ in range(2):  # one re-ask if the output is malformed
            try:
                _throttle(p, cfg)
                raw = PROVIDERS[p](prompt, system, cfg["llm"]["models"][p], key)
                out = validator(raw)
                log.info("LLMOK provider=%s", p)
                return out
            except ValueError as e:
                log.warning("LLMFAIL provider=%s reason=malformed:%s", p, str(e)[:80])
            except Exception as e:  # network / HTTP / schema errors -> next provider
                log.warning("LLMFAIL provider=%s reason=%s", p, str(e)[:120])
                break
    raise FatalLLMError("All LLM providers failed")


# ---------- sanitizers ----------
URL_RE = re.compile(r"https?://[^\s)\]>]+")
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(https?://[^)]+\)")


def grab(tag, text):
    m = re.search(rf"<{tag}>(.*?)</{tag}>", text, re.S | re.I)
    return m.group(1).strip() if m else ""


def strip_urls(text):
    """LLM may never invent URLs: only our {{LINK}} placeholder survives."""
    return URL_RE.sub("", MD_LINK_RE.sub(r"\1", text))


# ---------- link shortener / click telemetry ----------
def add_utm(url, channel, offer_id):
    u = urlparse(url)
    q = dict(parse_qsl(u.query))
    q.update({"utm_source": channel, "utm_medium": "auto", "utm_campaign": offer_id})
    return urlunparse(u._replace(query=urlencode(q)))


def get_short_link(conn, offer, channel):
    """One tracked link per (offer, channel), cached; free tiers cap link creation.
    Falls back to the direct UTM link if the shortener fails."""
    row = conn.execute("SELECT * FROM links WHERE offer_id=? AND channel=?",
                       (offer["id"], channel)).fetchone()
    if row:
        return {"row_id": row["id"], "short_url": row["short_url"]}
    long_url = add_utm(offer["url"], channel, offer["id"])
    provider = os.environ.get("SHORTENER", "dub").lower()
    try:
        if provider == "dub":
            r = http("POST", "https://api.dub.co/links",
                     headers={"Authorization": f"Bearer {os.environ['DUB_API_KEY']}"},
                     json={"url": long_url}).json()
            link_id, short = r["id"], r["shortLink"]
        else:
            r = http("POST", "https://api-ssl.bitly.com/v4/shorten",
                     headers={"Authorization": f"Bearer {os.environ['BITLY_TOKEN']}"},
                     json={"long_url": long_url}).json()
            link_id, short = r["id"], r["link"]
        cur = conn.execute("INSERT INTO links(offer_id,channel,provider,link_id,short_url,long_url) "
                           "VALUES(?,?,?,?,?,?)", (offer["id"], channel, provider, link_id, short, long_url))
        conn.commit()
        return {"row_id": cur.lastrowid, "short_url": short}
    except Exception as e:
        log.warning("SHORTENER_FAIL provider=%s reason=%s (using direct link)", provider, str(e)[:120])
        return {"row_id": None, "short_url": long_url}


def fetch_clicks(link):
    if link["provider"] == "dub":
        r = http("GET", "https://api.dub.co/links/info", params={"linkId": link["link_id"]},
                 headers={"Authorization": f"Bearer {os.environ['DUB_API_KEY']}"}).json()
        return int(r.get("clicks", 0))
    r = http("GET", f"https://api-ssl.bitly.com/v4/bitlinks/{link['link_id']}/clicks/summary",
             params={"unit": "month", "units": -1},
             headers={"Authorization": f"Bearer {os.environ['BITLY_TOKEN']}"}).json()
    return int(r.get("total_clicks", 0))


# ---------- alerts ----------
def send_alert(subject, body_html):
    user, pw = os.environ.get("GMAIL_USER"), os.environ.get("GMAIL_APP_PASSWORD")
    to = os.environ.get("ALERT_TO") or user
    if not (user and pw):
        log.error("ALERT_SKIPPED (Gmail not configured): %s", subject)
        return False
    msg = MIMEText(body_html, "html", "utf-8")
    msg["Subject"], msg["From"], msg["To"] = f"[RevEngine] {subject}", user, to
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(user, pw)
            s.sendmail(user, [to], msg.as_string())
        log.info("ALERT_SENT %s", subject)
        return True
    except Exception as e:
        log.error("ALERT_FAILED %s", e)
        return False
