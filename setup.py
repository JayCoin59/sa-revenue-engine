#!/usr/bin/env python3
"""Interactive setup: collect keys, validate them live, write .env, print GitHub Secrets commands."""
import getpass
import os
import shlex
import smtplib
import sys
import time

import requests

ENV = {}


def ask(name, label, secret=False, required=True, default=None):
    while True:
        prompt = f"{label}{' [' + default + ']' if default else ''}{'' if required else ' (Enter to skip)'}: "
        v = (getpass.getpass(prompt) if secret else input(prompt)).strip() or (default or "")
        if v or not required:
            if v:
                ENV[name] = v
            return v
        print("  Required.")


def check(name, fn):
    try:
        print(f"  OK  {name}: {fn()}")
        return True
    except Exception as e:
        print(f"  FAIL {name}: {str(e)[:160]}")
        return False


def get(url, **kw):
    r = requests.get(url, timeout=30, **kw)
    r.raise_for_status()
    return r


def main():
    print("== Revenue engine setup ==\nKeys are written to .env (git-ignored) and never uploaded by this script.\n")

    print("-- LLM providers (need at least one; all three recommended) --")
    ask("GROQ_API_KEY", "Groq API key", True, False)
    ask("GEMINI_API_KEY", "Gemini API key", True, False)
    ask("HF_API_KEY", "HuggingFace token", True, False)
    if "GROQ_API_KEY" in ENV:
        check("Groq", lambda: f"{len(get('https://api.groq.com/openai/v1/models', headers={'Authorization': 'Bearer ' + ENV['GROQ_API_KEY']}).json()['data'])} models")
    if "GEMINI_API_KEY" in ENV:
        check("Gemini", lambda: f"{len(get('https://generativelanguage.googleapis.com/v1beta/models', headers={'x-goog-api-key': ENV['GEMINI_API_KEY']}).json()['models'])} models")
    if "HF_API_KEY" in ENV:
        check("HuggingFace", lambda: get("https://huggingface.co/api/whoami-v2", headers={"Authorization": "Bearer " + ENV["HF_API_KEY"]}).json()["name"])
    if not any(k in ENV for k in ("GROQ_API_KEY", "GEMINI_API_KEY", "HF_API_KEY")):
        sys.exit("At least one LLM key is required.")

    print("\n-- Telegram --")
    ask("TELEGRAM_BOT_TOKEN", "Bot token from @BotFather", True)
    ask("TELEGRAM_CHAT_ID", "Public channel handle, e.g. @mychannel")
    base = f"https://api.telegram.org/bot{ENV['TELEGRAM_BOT_TOKEN']}"
    check("Telegram bot", lambda: "@" + get(f"{base}/getMe").json()["result"]["username"])
    if input("  Send (and auto-delete) a test message to the channel? [y/N]: ").lower() == "y":
        def tg_test():
            r = requests.post(f"{base}/sendMessage", json={"chat_id": ENV["TELEGRAM_CHAT_ID"], "text": "Setup test - deleting shortly"}, timeout=30)
            r.raise_for_status()
            mid = r.json()["result"]["message_id"]
            time.sleep(3)
            requests.post(f"{base}/deleteMessage", json={"chat_id": ENV["TELEGRAM_CHAT_ID"], "message_id": mid}, timeout=30)
            return "posted and deleted (bot is a channel admin)"
        check("Telegram channel", tg_test)

    print("\n-- Hashnode --")
    ask("HASHNODE_TOKEN", "Hashnode personal access token", True)
    pubs = []

    def hn():
        q = "query{me{username publications(first:10){edges{node{id title}}}}}"
        r = requests.post("https://gql.hashnode.com", json={"query": q}, headers={"Authorization": ENV["HASHNODE_TOKEN"]}, timeout=30).json()
        if r.get("errors"):
            raise RuntimeError(r["errors"][0]["message"])
        me = r["data"]["me"]
        pubs.extend(e["node"] for e in me["publications"]["edges"])
        return f"user {me['username']}, {len(pubs)} publication(s)"
    if check("Hashnode", hn) and pubs:
        for i, p in enumerate(pubs, 1):
            print(f"    {i}. {p['title']} ({p['id']})")
        idx = int(ask("_", "Publication number to publish to", default="1")) - 1
        ENV["HASHNODE_PUBLICATION_ID"] = pubs[idx]["id"]
        ENV.pop("_", None)
    else:
        ask("HASHNODE_PUBLICATION_ID", "Hashnode publication ID (enter manually)")

    print("\n-- Link tracking --")
    prov = ask("SHORTENER", "Shortener (dub/bitly)", default="dub").lower()
    ENV["SHORTENER"] = prov
    if prov == "dub":
        ask("DUB_API_KEY", "Dub.co API key", True)
        check("Dub", lambda: f"reachable ({len(get('https://api.dub.co/links', params={'pageSize': 1}, headers={'Authorization': 'Bearer ' + ENV['DUB_API_KEY']}).json())} link(s) listed)")
    else:
        ask("BITLY_TOKEN", "Bitly access token", True)
        check("Bitly", lambda: get("https://api-ssl.bitly.com/v4/user", headers={"Authorization": "Bearer " + ENV["BITLY_TOKEN"]}).json()["login"])

    print("\n-- Gmail alerts (optional; needs a Google App Password) --")
    if ask("GMAIL_USER", "Gmail address", required=False):
        ask("GMAIL_APP_PASSWORD", "Gmail App Password", True)
        ask("ALERT_TO", "Send alerts to", required=False, default=ENV["GMAIL_USER"])

        def mail():
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
                s.login(ENV["GMAIL_USER"], ENV["GMAIL_APP_PASSWORD"].replace(" ", ""))
            return "login OK"
        ENV["GMAIL_APP_PASSWORD"] = ENV["GMAIL_APP_PASSWORD"].replace(" ", "")
        check("Gmail SMTP", mail)

    with open(".env", "w", encoding="utf-8") as f:
        f.write("".join(f"{k}={v}\n" for k, v in ENV.items()))
    os.chmod(".env", 0o600)
    print("\nWrote .env")

    print("\n== GitHub Secrets ==\nRepo -> Settings -> Secrets and variables -> Actions, or run with the GitHub CLI:\n")
    for k, v in ENV.items():
        print(f"gh secret set {k} --body {shlex.quote(v)}")
    print("\nNext: edit offers.json (real affiliate URLs, set \"active\": true), push to GitHub, "
          "then Actions -> revenue-engine -> Run workflow.")


if __name__ == "__main__":
    main()
