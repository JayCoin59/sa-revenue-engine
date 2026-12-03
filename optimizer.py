"""Click telemetry -> bandit-style weight updates, log-based self-healing, exception-only alerts."""
import re
from datetime import timedelta, datetime, timezone

from common import (CONFIG_PATH, LOG_PATH, OFFERS_PATH, STATE_PATH, TS_FMT, db, fetch_clicks,
                    iso, load_json, log, now, parse_iso, save_json, send_alert)


def pull_clicks(conn):
    cutoff = iso(now() - timedelta(hours=48))
    for l in conn.execute("SELECT * FROM links WHERE link_id != ''").fetchall():
        try:
            total = fetch_clicks(l)
        except Exception as e:
            log.warning("CLICKS_FAIL link=%s reason=%s", l["short_url"], str(e)[:100])
            continue
        delta = max(0, total - l["clicks"])
        conn.execute("UPDATE links SET clicks=? WHERE id=?", (total, l["id"]))
        conn.execute("INSERT INTO click_snapshots(ts,link_row,clicks) VALUES(?,?,?)", (iso(), l["id"], total))
        posts = conn.execute("SELECT id FROM posts WHERE link_row=? AND ts>=?", (l["id"], cutoff)).fetchall()
        for p in posts:  # clicks since last snapshot are split across posts using this link in last 48h
            conn.execute("UPDATE posts SET credited_clicks=credited_clicks+? WHERE id=?",
                         (delta / len(posts), p["id"]))
    conn.commit()


def arm_stats(conn, col):
    assert col in ("hook_id", "niche")
    rows = conn.execute(f"SELECT {col} k, COUNT(*) n, COALESCE(SUM(credited_clicks),0) c "
                        f"FROM posts GROUP BY {col}").fetchall()
    return {r["k"]: {"n": r["n"], "c": r["c"]} for r in rows}


def propose(stats, current, o):
    arms = {k: s for k, s in stats.items() if k in current}
    total_n = sum(s["n"] for s in arms.values())
    total_c = sum(s["c"] for s in arms.values())
    if total_n < o["min_total_posts"] or total_c <= 0:
        return {}
    mean = total_c / total_n
    changes = {}
    for k, s in arms.items():
        if s["n"] < o["min_arm_posts"]:
            continue
        rel = ((s["c"] + o["prior_posts"] * mean) / (s["n"] + o["prior_posts"])) / mean
        new = (1 - o["learning_rate"]) * current[k] + o["learning_rate"] * rel
        new = round(min(o["max_weight"], max(o["min_weight"], new)), 3)
        if new != current[k]:
            changes[k] = (current[k], new)
    return changes


def optimize(conn, cfg, state):
    o = cfg["optimizer"]
    last = state.get("last_mutation")
    if last and now() - parse_iso(last) < timedelta(hours=o["hours_between_mutations"]):
        return
    hooks = {h["id"]: h["weight"] for h in cfg["hooks"]}
    niches = {k: v["weight"] for k, v in cfg["niches"].items()}
    hc = propose(arm_stats(conn, "hook_id"), hooks, o)
    nc = propose(arm_stats(conn, "niche"), niches, o)
    if not hc and not nc:
        return
    for h in cfg["hooks"]:
        if h["id"] in hc:
            h["weight"] = hc[h["id"]][1]
    for k in nc:
        cfg["niches"][k]["weight"] = nc[k][1]
    state["last_mutation"] = iso()
    cfg["history"] = (cfg.get("history", []) + [{"ts": iso(), "hooks": hc, "niches": nc}])[-20:]
    log.info("OPTIMIZER_MUTATION hooks=%s niches=%s", hc, nc)
    big = max([abs(n - old) / old for old, n in list(hc.values()) + list(nc.values())] or [0])
    if big >= o["alert_change_threshold"]:
        rows = "".join(f"<tr><td>{k}</td><td>{a}</td><td>{b}</td></tr>"
                       for k, (a, b) in list(hc.items()) + list(nc.items()))
        send_alert("Optimizer changed strategy weights",
                   f"<p>Weights updated from click data:</p><table border=1 cellpadding=4>"
                   f"<tr><th>arm</th><th>old</th><th>new</th></tr>{rows}</table>")


def parse_log(hours=24):
    cutoff = now() - timedelta(hours=hours)
    ok, fail = {}, {}
    if not LOG_PATH.exists():
        return ok, fail
    for line in LOG_PATH.read_text(errors="ignore").splitlines()[-5000:]:
        parts = line.split(" | ", 2)
        if len(parts) < 3:
            continue
        try:
            ts = datetime.strptime(parts[0], TS_FMT).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if ts < cutoff:
            continue
        m = re.match(r"LLMOK provider=(\w+)", parts[2])
        if m:
            ok[m.group(1)] = ok.get(m.group(1), 0) + 1
        m = re.match(r"LLMFAIL provider=(\w+) reason=HTTP (429|5\d\d)", parts[2])
        if m:
            fail[m.group(1)] = fail.get(m.group(1), 0) + 1
    return ok, fail


def heal(cfg):
    o, h = cfg["optimizer"], cfg.setdefault("healing", {})
    if h.get("demoted_at") and now() - parse_iso(h["demoted_at"]) > timedelta(hours=o["demote_restore_hours"]):
        cfg["llm"]["order"] = list(cfg["llm"]["default_order"])
        h["demoted_at"] = None
        log.info("HEAL restored default LLM order")
    ok, fail = parse_log()
    for p, f in fail.items():
        rate = f / (f + ok.get(p, 0))
        if f >= o["heal_min_failures"] and rate >= o["heal_fail_rate"]:
            rl = cfg["rate_limits"].setdefault(p, {"min_interval_sec": 2})
            rl["min_interval_sec"] = min(30, round(max(2, rl["min_interval_sec"]) * 1.5, 1))
            if p in cfg["llm"]["order"] and cfg["llm"]["order"][-1] != p:
                cfg["llm"]["order"].remove(p)
                cfg["llm"]["order"].append(p)
                h["demoted_at"] = iso()
            log.info("HEAL provider=%s fails=%d rate=%.2f -> interval=%ss order=%s",
                     p, f, rate, rl["min_interval_sec"], cfg["llm"]["order"])


def check_milestones(conn, cfg, state):
    offers = {o["id"]: o for o in load_json(OFFERS_PATH, [])}
    conv = cfg["economics"]["assumed_conversion"]
    est = 0.0
    for r in conn.execute("SELECT offer_id, SUM(clicks) c FROM links GROUP BY offer_id"):
        est += (r["c"] or 0) * conv * offers.get(r["offer_id"], {}).get("commission_zar_est", 0)
    done = state.setdefault("milestones_hit", [])
    for m in cfg["economics"]["milestones_zar"]:
        if est >= m and m not in done:
            done.append(m)
            send_alert(f"Milestone: ~R{m:,} estimated cumulative revenue",
                       f"<p>Estimated at {conv:.1%} conversion x configured commission: <b>R{est:,.0f}</b>. "
                       f"This is an estimate from click counts - confirm real payouts in your affiliate dashboards.</p>")


def trim_log(n=3000):
    if LOG_PATH.exists():
        lines = LOG_PATH.read_text(errors="ignore").splitlines()
        if len(lines) > n:
            LOG_PATH.write_text("\n".join(lines[-n:]) + "\n", encoding="utf-8")


def main():
    cfg, state, conn = load_json(CONFIG_PATH, None), load_json(STATE_PATH, {}), db()
    try:
        pull_clicks(conn)
        optimize(conn, cfg, state)
        heal(cfg)
        check_milestones(conn, cfg, state)
    except Exception as e:
        log.error("OPTIMIZER_ERROR %s", e)
    finally:
        save_json(CONFIG_PATH, cfg)
        save_json(STATE_PATH, state)
        trim_log()


if __name__ == "__main__":
    main()
