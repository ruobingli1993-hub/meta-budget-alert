# -*- coding: utf-8 -*-
"""只读探针 v2：Meta Ad Account Activities —— 预算变更事件 + 近 3 天全事件 + 留存窗口。

输出约定（便于 grep）：
  ACT|   全事件一行（近 RECENT_DAYS）
  BUD|   预算类事件，带解析后的 USD 旧值/新值/幅度/操作人
  SUM|   事件类型计数
  OLDEST| 该账户 activities 能回溯到的最早事件时间（判断留存窗口）
不写任何表、不改任何预算。
"""
import os, json, time, datetime, collections, requests

TOK = os.environ["META_ACCESS_TOKEN"]
V = os.environ.get("META_API_VERSION") or "v21.0"
MB = f"https://graph.facebook.com/{V}"
ACC = [("QMDT", "750289240467952"),
       ("销售三部", "5600626876733411"),
       ("Jelenew+", "1614799860253372")]
DAYS = int(os.environ.get("PROBE_DAYS", "7"))
RECENT_DAYS = int(os.environ.get("PROBE_RECENT_DAYS", "3"))
FIELDS = "event_type,event_time,object_id,object_name,actor_id,actor_name,extra_data,translated_event_type"


def fetch(aid, since, until, max_pages=20):
    url = f"{MB}/act_{aid}/activities"
    params = {"fields": FIELDS, "since": since, "until": until, "limit": 200, "access_token": TOK}
    out, note, nxt, pages = [], "", None, 0
    while True:
        try:
            r = requests.get(nxt or url, params=None if nxt else params, timeout=60)
        except Exception as e:
            note = f"REQUEST_ERROR {e}"; break
        if r.status_code != 200:
            note = f"HTTP {r.status_code} {r.text[:400]}"; break
        j = r.json()
        out += j.get("data", []) or []
        nxt = (j.get("paging") or {}).get("next")
        pages += 1
        if not nxt or pages >= max_pages:
            break
    return out, note


def load_extra(ex):
    j = ex
    for _ in range(3):
        if isinstance(j, str):
            try:
                j = json.loads(j)
            except Exception:
                return {}
        else:
            break
    return j if isinstance(j, dict) else {}


def amounts(ex):
    """从 extra_data 里取出 旧值/新值（美分→美元）。"""
    j = load_extra(ex)

    def pick(x, which):
        if isinstance(x, dict):
            if which in x:
                return x[which]
            for k in ("old_value", "new_value"):
                if k in x:
                    return x[k]
            return None
        return x

    o, n = pick(j.get("old_value"), "old_value"), pick(j.get("new_value"), "new_value")
    f = lambda v: round(v / 100.0, 2) if isinstance(v, (int, float)) else None
    return f(o), f(n)


def main():
    now = int(time.time())
    print("UTC", datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"), "api", V)
    for name, aid in ACC:
        print("=" * 70); print("ACCOUNT", name, "act_" + aid)
        ev, note = fetch(aid, now - DAYS * 86400, now)
        if note:
            print("NOTE|", note)
        print("TOTAL_EVENTS|", len(ev))
        for k, v in collections.Counter(e.get("event_type", "?") for e in ev).most_common():
            print(f"SUM| {k} x{v}")

        # 全事件（近 RECENT_DAYS），紧凑一行
        recent = [e for e in ev if e.get("event_time", "") >= datetime.datetime.utcfromtimestamp(
            now - RECENT_DAYS * 86400).strftime("%Y-%m-%dT%H:%M:%S")]
        for e in sorted(recent, key=lambda x: x.get("event_time", "")):
            print("ACT| %s | %s | obj=%s %s | actor=%s" % (
                e.get("event_time"), e.get("event_type"), e.get("object_id"),
                (e.get("object_name") or "")[:38], e.get("actor_name")))

        # 预算类事件，带金额
        for e in sorted(ev, key=lambda x: x.get("event_time", "")):
            if "budget" not in (e.get("event_type") or "") and "spend_limit" not in (e.get("event_type") or ""):
                continue
            o, n = amounts(e.get("extra_data"))
            pct = f"{(n - o) / o * 100:+.1f}%" if isinstance(o, float) and isinstance(n, float) and o else ""
            print("BUD| %s | %-28s | obj=%s | %-34s | %s -> %s | %s | actor=%s | extra=%s" % (
                e.get("event_time"), e.get("event_type"), e.get("object_id"),
                (e.get("object_name") or "")[:34], o, n, pct, e.get("actor_name"),
                json.dumps(load_extra(e.get("extra_data")), ensure_ascii=False)[:220]))

        # 留存窗口：往回 120 天只取最早几条
        far, note2 = fetch(aid, now - 120 * 86400, now - DAYS * 86400, max_pages=2)
        if far:
            times = sorted(x.get("event_time", "") for x in far)
            print("OLDEST|", times[0], "| count_in_120d_beyond_7d=", len(far))
        else:
            print("OLDEST| none", note2)


if __name__ == "__main__":
    main()
