# -*- coding: utf-8 -*-
"""只读探针：确认 Meta Ad Account Activities 能否抓到预算变更（含人工手调）。

输出约定：
  ACT| 一行一条事件，便于 grep
  SUM| 每个账户的事件类型计数
  RAW| 首条预算类事件的完整 JSON（确认 extra_data 里有没有 old/new 值）
不写任何表、不改任何预算。
"""
import os, json, time, datetime, collections, requests

TOK = os.environ["META_ACCESS_TOKEN"]
V = os.environ.get("META_API_VERSION", "v21.0")
MB = f"https://graph.facebook.com/{V}"
ACC = [("QMDT", "750289240467952"),
       ("销售三部", "5600626876733411"),
       ("Jelenew+", "1614799860253372")]
DAYS = int(os.environ.get("PROBE_DAYS", "7"))
FIELDS = "event_type,event_time,object_id,object_name,actor_id,actor_name,extra_data,translated_event_type"
BUDGET_TYPES = ("budget", "spend_limit", "bid")


def fetch_activities(aid, since, until):
    url = f"{MB}/act_{aid}/activities"
    params = {"fields": FIELDS, "since": since, "until": until, "limit": 100, "access_token": TOK}
    out, note = [], ""
    pages, nxt = 0, None
    while True:
        try:
            r = requests.get(nxt or url, params=None if nxt else params, timeout=60)
        except Exception as e:
            note = f"REQUEST_ERROR {e}"
            break
        if r.status_code != 200:
            note = f"HTTP {r.status_code} {r.text[:400]}"
            break
        j = r.json()
        out += j.get("data", []) or []
        nxt = (j.get("paging") or {}).get("next")
        pages += 1
        if not nxt or pages >= int(os.environ.get("PROBE_MAX_PAGES", "15")):
            break
    return out, note


def main():
    now = int(time.time())
    since = now - DAYS * 86400
    print("UTC", datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"))
    print(f"WINDOW since={since} until={now} days={DAYS} api={V}")
    for name, aid in ACC:
        print("=" * 70)
        print("ACCOUNT", name, "act_" + aid)
        events, note = fetch_activities(aid, since, now)
        if note:
            print("NOTE|", note)
        print("TOTAL_EVENTS|", len(events))
        cnt = collections.Counter(e.get("event_type", "?") for e in events)
        for k, v in cnt.most_common():
            print(f"SUM| {k} x{v}")
        budget_events = [e for e in events if any(t in (e.get("event_type") or "") for t in BUDGET_TYPES)]
        print("BUDGET_EVENTS|", len(budget_events))
        for e in sorted(events, key=lambda x: x.get("event_time", ""))[:400]:
            et = e.get("event_type", "")
            mark = "*" if any(t in et for t in BUDGET_TYPES) else " "
            print("ACT|%s %s | %s | obj=%s %s | actor=%s(%s) | extra=%s" % (
                mark, e.get("event_time", ""), et,
                e.get("object_id", ""), (e.get("object_name") or "")[:40],
                e.get("actor_name", ""), e.get("actor_id", ""),
                json.dumps(e.get("extra_data"), ensure_ascii=False)[:300]))
        if budget_events:
            print("RAW|", json.dumps(budget_events[-1], ensure_ascii=False)[:1200])


if __name__ == "__main__":
    main()
