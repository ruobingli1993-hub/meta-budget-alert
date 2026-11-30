import os, json, requests, datetime
TOK = os.environ["META_ACCESS_TOKEN"]; V = os.environ.get("META_API_VERSION", "v20.0")
MB = f"https://graph.facebook.com/{V}"
ACC = [("QMDT", "750289240467952"), ("销售三部", "5600626876733411"), ("Jelenew+", "1614799860253372")]
def get(path, params):
    p = dict(params); p["access_token"] = TOK
    out = []
    while True:
        r = requests.get(f"{MB}/{path}", params=p, timeout=60)
        if r.status_code != 200:
            print("ERR", path, r.status_code, r.text[:300]); return out
        j = r.json(); out += j.get("data", [])
        nxt = j.get("paging", {}).get("next")
        if not nxt: return out
        p = None; path = nxt; 
        # 直接对 next URL 取数
        r = requests.get(nxt, timeout=60); j = r.json(); out += j.get("data", [])
        nxt = j.get("paging", {}).get("next")
        while nxt:
            r = requests.get(nxt, timeout=60); j = r.json(); out += j.get("data", []); nxt = j.get("paging", {}).get("next")
        return out
print("UTC", datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"))
for name, aid in ACC:
    print("=" * 60); print("ACCOUNT", name, "act_" + aid)
    tot = 0.0
    for c in get(f"act_{aid}/campaigns", {"fields": "name,status,effective_status,daily_budget,lifetime_budget,objective", "limit": 200}):
        db = float(c.get("daily_budget") or 0) / 100
        print("CAMP| %-55s | status=%-12s eff=%-20s daily=%8.2f" % ((c.get("name") or "")[:55], c.get("status"), c.get("effective_status"), db))
        if c.get("effective_status") == "ACTIVE": tot += db
    print("-- adsets")
    for a in get(f"act_{aid}/adsets", {"fields": "name,status,effective_status,daily_budget,campaign{name}", "limit": 500}):
        ad = float(a.get("daily_budget") or 0) / 100
        cn = (a.get("campaign") or {}).get("name", "")
        print("ADSET| %-45s | camp=%-40s | status=%-12s eff=%-20s daily=%8.2f" % ((a.get("name") or "")[:45], cn[:40], a.get("status"), a.get("effective_status"), ad))
        if a.get("effective_status") == "ACTIVE": tot += ad
    print("ACCT TOTAL(ACTIVE only) = %.2f" % tot)
