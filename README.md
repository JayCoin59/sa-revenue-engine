# 1. Business Model & ZAR Unit Economics

**Model:** free-tier affiliate content engine. Telegram channel (reach + repeat clicks) plus one daily Hashnode SEO article (slow-compounding buyer-intent traffic), monetised through SA finance/insurance/mobile CPA offers and recurring SaaS commissions.

**Formula:** Daily visitors x CTR x conversion x average commission = ZAR/day

| Channel | Daily reach | CTR | Clicks |
|---|---|---|---|
| Telegram (4 posts/day) | 6,000 post views | 3% | 180 |
| Hashnode SEO | 600 visits | 5% | 30 |
| **Total** | | | **210** |

210 clicks x 2.5% conversion = 5.25 conversions/day
5.25 x R190 average commission = **~R997/day (~R30,000/month)**

**Read this honestly.** This is the *required* operating point for R1,000/day, not a forecast. Reaching 6,000 daily Telegram views means roughly 5,000-10,000 engaged subscribers, and SEO traffic takes 3-6+ months to build. A brand-new channel earns approximately R0 at first. The engine automates posting and testing; audience growth is the bottleneck. Commission figures (R150-R300) are placeholders: replace `commission_zar_est` in `offers.json` with your real rates. Revenue milestone emails are *estimates* (clicks x assumed conversion), since free link trackers do not report conversions.

# 2. Account & API Checklist

| Service | Signup | Copy |
|---|---|---|
| GitHub | https://github.com/signup | Create a private/public repo, push this folder |
| Groq | https://console.groq.com/keys | `GROQ_API_KEY` |
| Google AI Studio | https://aistudio.google.com/apikey | `GEMINI_API_KEY` |
| HuggingFace | https://huggingface.co/settings/tokens | `HF_API_KEY` (token with Inference permission) |
| Telegram | https://t.me/BotFather -> `/newbot` | `TELEGRAM_BOT_TOKEN`; create a public channel, add the bot as admin, `TELEGRAM_CHAT_ID=@yourchannel` |
| Hashnode | https://hashnode.com (create blog), token at https://hashnode.com/settings/developer | `HASHNODE_TOKEN`; setup.py finds `HASHNODE_PUBLICATION_ID` |
| Dub.co | https://app.dub.co/register -> Settings -> API Keys | `DUB_API_KEY` (set `SHORTENER=dub`) |
| Bitly (alternative) | https://bitly.com/a/sign_up -> Profile -> Access token | `BITLY_TOKEN` (set `SHORTENER=bitly`) |
| OfferForge | Sign up on the network's own site (URL not verified by me) | Paste your affiliate links into `offers.json`, set `"active": true` |
| Gmail alerts | https://myaccount.google.com/apppasswords (needs 2FA) | `GMAIL_USER`, `GMAIL_APP_PASSWORD`, `ALERT_TO` |

## Run it
1. `pip install -r requirements.txt && python setup.py`
2. Edit `offers.json`; push to GitHub; add the secrets setup.py prints.
3. Actions -> revenue-engine -> Run workflow. Schedule: 06:00, 10:00, 14:00, 18:00 SAST.

## Notes
- Free link-shortener plans cap link creation, so the engine reuses **one tracked link per offer per channel**, falling back to a direct UTM link if creation fails. Clicks are credited to posts from the previous 48h, so attribution is approximate. Verify current free-tier limits.
- GitHub may pause scheduled workflows after ~60 days without repo activity; the state commits normally prevent this, but check occasionally.
- Posts carry affiliate disclosures (required by ASA/FTC-style rules). Skim AI output periodically; spammy auto-content can get channels and blogs suspended.
