"""Trends -> offer match -> weighted hook -> LLM copy -> tracked link -> Telegram + Hashnode."""
import html
import os
import random
import re
import sys
import xml.etree.ElementTree as ET
from datetime import timedelta, timezone

from common import (FatalLLMError, CONFIG_PATH, OFFERS_PATH, STATE_PATH, db, grab,
                    http, iso, load_json, llm_generate, log, now, parse_iso,
                    save_json, send_alert, strip_urls, get_short_link)

SAST = timezone(timedelta(hours=2))
SYSTEM = ("You are an honest South African affiliate copywriter. Never invent statistics, testimonials, "
          "prices, or guarantees. No guaranteed returns or income claims. Follow the output format exactly.")


# ---------- ingestion ----------
def fetch_trends(cfg):
    topics = []
    for geo in cfg["trends"]["geos"]:
        try:
            r = http("GET", f"https://trends.google.com/trending/rss?geo={geo}",
                     headers={"User-Agent": "Mozilla/5.0"})
            root = ET.fromstring(r.content)
            topics += [i.findtext("title") for i in root.iter("item") if i.findtext("title")]
        except Exception as e:
            log.warning("TRENDS_FAIL geo=%s reason=%s", geo, str(e)[:100])
    return topics[:60] or cfg["trends"]["fallback_topics"]


def weighted(items, weight):
    return random.choices(items, weights=[max(0.01, weight(i)) for i in items])[0]


def pick_offer(offers, topics, cfg, state):
    active = [o for o in offers if o.get("active") and "REPLACE" not in o.get("url", "REPLACE")]
    if not active:
        raise RuntimeError("No active offers with real URLs in offers.json")
    text = " ".join(topics).lower()
    recent = state.get("recent_offers", [])
    scored = []
    for o in active:
        hits = [k for k in o.get("keywords", []) if k.lower() in text]
        w = cfg["niches"].get(o["niche"], {}).get("weight", 1.0) * (1 + len(hits))
        if o["id"] in recent[-4:]:
            w *= 0.3
        scored.append((o, w, hits))
    offer, _, hits = random.choices(scored, weights=[s[1] for s in scored])[0]
    trending = [t for t in topics if hits and hits[0].lower() in t.lower()]
    topic = random.choice(trending) if trending else random.choice(
        offer.get("evergreen_topics") or [offer["name"]])
    return offer, topic


# ---------- generation ----------
def tg_prompt(offer, topic, hook):
    return f"""Write ONE Telegram channel post (max 600 characters) for South African readers.
Topic: {topic}
Product: {offer['name']} - {offer['pitch']}
Hook style: {hook['instruction']}
Rules: no URLs; put the literal token {{{{LINK}}}} where the link goes; max 3 emojis;
end with a one-line call to action; for finance/insurance products add "T&Cs apply".
Return only: <TG>post text</TG>"""


def v_tg(raw):
    t = re.sub(r"```.*?```", "", raw, flags=re.S)
    body = strip_urls(grab("TG", t) or t).strip()
    if "{{LINK}}" not in body:
        body += "\n\n{{LINK}}"
    if not 40 <= len(body) <= 1000:
        raise ValueError("bad length")
    return body


def blog_prompt(offer, topic, hook):
    return f"""Write a ~600-word SEO blog post in Markdown for South African readers.
Topic angle: {topic}
Product: {offer['name']} - {offer['pitch']}
Opening style: {hook['instruction']}
Target a buyer-intent keyword (e.g. "best ...", "... review", "... vs ..."). Use H2 headings, be balanced
and factual, mention one honest drawback. No invented numbers or testimonials. No raw URLs.
Include 2-3 calls to action written as Markdown links exactly like [anchor text]({{{{LINK}}}}).
Return exactly:
<TITLE>title under 100 chars</TITLE>
<TAGS>3 comma-separated tags</TAGS>
<BLOG>markdown body</BLOG>"""


def v_blog(raw):
    title, body = grab("TITLE", raw), strip_urls(grab("BLOG", raw))
    if not title or not body:
        raise ValueError("missing tags")
    if len(body.split()) < 350:
        raise ValueError("too short")
    if body.count("{{LINK}}") < 1:
        body += "\n\n## Next step\n\n[Check the current offer here]({{LINK}})"
    tags = [t.strip() for t in grab("TAGS", raw).split(",") if t.strip()][:4] or ["affiliate"]
    return {"title": title[:120], "body": body, "tags": tags}


# ---------- publishing ----------
def post_telegram(text):
    token, chat = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    r = http("POST", f"https://api.telegram.org/bot{token}/sendMessage",
             json={"chat_id": chat, "text": text, "parse_mode": "HTML"})
    return str(r.json()["result"]["message_id"])


def post_hashnode(title, md, tags):
    q = "mutation P($input: PublishPostInput!){publishPost(input:$input){post{id url}}}"
    slug = lambda t: re.sub(r"[^a-z0-9]+", "-", t.lower()).strip("-") or "tag"
    variables = {"input": {"title": title, "contentMarkdown": md,
                           "publicationId": os.environ["HASHNODE_PUBLICATION_ID"],
                           "tags": [{"slug": slug(t), "name": t} for t in tags]}}
    r = http("POST", "https://gql.hashnode.com",
             headers={"Authorization": os.environ["HASHNODE_TOKEN"]},
             json={"query": q, "variables": variables}).json()
    if r.get("errors"):
        raise RuntimeError(str(r["errors"])[:200])
    p = r["data"]["publishPost"]["post"]
    return p["id"], p["url"]


def record(conn, channel, hook, offer, topic, link, remote_id, remote_url=""):
    conn.execute("INSERT INTO posts(ts,channel,hook_id,niche,offer_id,topic,link_row,remote_id,remote_url) "
                 "VALUES(?,?,?,?,?,?,?,?,?)",
                 (iso(), channel, hook["id"], offer["niche"], offer["id"], topic,
                  link["row_id"], remote_id, remote_url))
    conn.commit()


def main():
    cfg, state, conn = load_json(CONFIG_PATH, None), load_json(STATE_PATH, {}), db()
    offers = load_json(OFFERS_PATH, [])
    exit_code = 0
    try:
        topics = fetch_trends(cfg)
        offer, topic = pick_offer(offers, topics, cfg, state)
        hook = weighted(cfg["hooks"], lambda h: h["weight"])
        log.info("RUN offer=%s hook=%s topic=%s", offer["id"], hook["id"], topic[:60])
        state["recent_offers"] = (state.get("recent_offers", []) + [offer["id"]])[-20:]

        if cfg["publishing"]["telegram_enabled"]:
            try:
                link = get_short_link(conn, offer, "telegram")
                body = llm_generate(tg_prompt(offer, topic, hook), SYSTEM, v_tg, cfg)
                text = html.escape(body).replace("{{LINK}}", link["short_url"])
                text += "\n\n<i>Affiliate link - I may earn a commission at no cost to you.</i>"
                record(conn, "telegram", hook, offer, topic, link, post_telegram(text))
                log.info("PUBLISHED channel=telegram")
            except FatalLLMError:
                raise
            except Exception as e:
                log.error("PUBLISHFAIL channel=telegram reason=%s", str(e)[:150])

        today = now().astimezone(SAST).strftime("%Y-%m-%d")
        if cfg["publishing"]["hashnode_enabled"] and state.get("last_blog_date") != today:
            try:
                link = get_short_link(conn, offer, "hashnode")
                blog = llm_generate(blog_prompt(offer, topic, hook), SYSTEM, v_blog, cfg)
                md = ("> *Disclosure: this article contains affiliate links. "
                      "I may earn a commission at no extra cost to you.*\n\n"
                      + blog["body"].replace("{{LINK}}", link["short_url"]))
                pid, url = post_hashnode(blog["title"], md, blog["tags"])
                record(conn, "hashnode", hook, offer, topic, link, pid, url)
                state["last_blog_date"] = today
                log.info("PUBLISHED channel=hashnode url=%s", url)
            except FatalLLMError:
                raise
            except Exception as e:
                log.error("PUBLISHFAIL channel=hashnode reason=%s", str(e)[:150])
    except FatalLLMError as e:
        log.error("FATAL %s", e)
        last = state.get("last_fatal_alert")
        if not last or now() - parse_iso(last) > timedelta(hours=6):
            send_alert("FATAL: all LLM providers failed",
                       "<p>Groq, Gemini and HuggingFace all failed this run. "
                       "Check <code>execution.log</code> and your API keys/quotas.</p>")
            state["last_fatal_alert"] = iso()
        exit_code = 1
    except Exception as e:
        log.error("RUN_ERROR %s", e)
        exit_code = 1
    finally:
        save_json(STATE_PATH, state)
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
