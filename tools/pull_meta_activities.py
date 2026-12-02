# -*- coding: utf-8 -*-
"""Meta 预算变更流水：拉 Ad Account Activities → 去重 → 写入飞书「预算变更流水」表。

写这张表的目的是让调价引擎知道「真实发生过的每一次预算变更」，包括人在广告后台手调的，
从而让冷却规则（单日次数 / 单日累计幅度 / 连续同向天数）不再只依赖审批表里我们自己执行过的那几条。

去重键：账户|实体ID|事件时间|新预算。重复运行不会产生重复记录。
只读 Meta、只往流水表追加，从不改预算。
"""
import os, json, time, datetime, collections, requests

META_TOK = os.environ["META_ACCESS_TOKEN"]
V = os.environ.get("META_API_VERSION") or "v21.0"
MB = f"https://graph.facebook.com/{V}"
DAYS = int(os.environ.get("ACT_DAYS", "7"))

ACC = [("QMDT", "750289240467952"),
       ("销售三部", "5600626876733411"),
       ("Jelenew+", "1614799860253372")]

FEISHU_BASE = os.environ.get("FEISHU_BASE_TOKEN", "TivqbYjK9a2DRbsfVs7cdlo9nJg")
TABLE_ID = os.environ.get("FEISHU_ACTIVITY_TABLE_ID", "tbla4phD8esSQeXC")

MANUAL_ACTOR_IDS = {"122108605100775303"}          # Ruobing Li
MANUAL_ACTOR_NAMES = {"ruobing li"}
SYSTEM_ACTOR_NAMES = {"meetsocial", "meta", ""}

FIELDS = "event_type,event_time,object_id,object_name,actor_id,actor_name,extra_data"
LEVEL = {"update_campaign_budget": "Campaign",
         "update_ad_set_budget": "AdSet",
         "ad_account_update_spend_limit": "Account"}


# ---------------- Meta ----------------
def fetch(aid, since, until, max_pages=20):
    url = f"{MB}/act_{aid}/activities"
    params = {"fields": FIELDS, "since": since, "until": until, "limit": 200, "access_token": META_TOK}
    out, nxt, pages = [], None, 0
    while True:
        r = requests.get(nxt or url, params=None if nxt else params, timeout=60)
        if r.status_code != 200:
            print(f"WARN| meta {aid} HTTP {r.status_code} {r.text[:200]}")
            break
        j = r.json()
        out += j.get("data", []) or []
        nxt = (j.get("paging") or {}).get("next")
        pages += 1
        if not nxt or pages >= max_pages:
            break
    return out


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


def classify(actor_id, actor_name):
    name = (actor_name or "").strip()
    if str(actor_id) in MANUAL_ACTOR_IDS or name.lower() in MANUAL_ACTOR_NAMES:
        return "人工"
    if name.lower() in SYSTEM_ACTOR_NAMES:
        return "系统"
    return "agent"


def to_cst(iso):
    """'2026-12-01T07:06:15+0000' -> ('2026-12-01 15:06:15'（CST）, 毫秒时间戳)"""
    t = datetime.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%S%z")
    c = t.astimezone(datetime.timezone(datetime.timedelta(hours=8)))
    return c.strftime("%Y-%m-%d %H:%M:%S"), int(c.timestamp() * 1000)


# ---------------- 飞书 ----------------
def tenant_token():
    r = requests.post("https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
                      json={"app_id": os.environ["FEISHU_APP_ID"],
                            "app_secret": os.environ["FEISHU_APP_SECRET"]}, timeout=15)
    r.raise_for_status()
    return r.json()["tenant_access_token"]


def existing_ids(tok):
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{FEISHU_BASE}/tables/{TABLE_ID}/records"
    h = {"Authorization": f"Bearer {tok}"}
    ids, pt = set(), ""
    while True:
        p = {"page_size": 500}
        if pt:
            p["page_token"] = pt
        r = requests.get(url, headers=h, params=p, timeout=30)
        d = r.json()
        if not d.get("ok", d.get("code") == 0):
            print("WARN| read existing failed:", json.dumps(d, ensure_ascii=False)[:300])
            return ids, False
        data = d.get("data", {}) or {}
        for it in data.get("items", []) or []:
            v = (it.get("fields") or {}).get("事件ID")
            if isinstance(v, list) and v:
                v = v[0].get("text") if isinstance(v[0], dict) else v[0]
            if isinstance(v, dict):
                v = v.get("text")
            if v:
                ids.add(str(v))
        pt = data.get("page_token") or ""
        if not data.get("has_more"):
            break
    return ids, True


def write(tok, records):
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{FEISHU_BASE}/tables/{TABLE_ID}/records/batch_create"
    h = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}
    ok = 0
    for i in range(0, len(records), 100):
        chunk = records[i:i + 100]
        r = requests.post(url, headers=h, json={"records": [{"fields": c} for c in chunk]}, timeout=60)
        d = r.json()
        if not d.get("ok", d.get("code") == 0):
            print("WARN| write failed:", json.dumps(d, ensure_ascii=False)[:400])
            break
        ok += len(chunk)
        print(f"WRITE| {ok}/{len(records)}")
    return ok


def main():
    now = int(time.time())
    since = now - DAYS * 86400
    print("UTC", datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"), "window_days", DAYS)

    rows = []
    for name, aid in ACC:
        evs = fetch(aid, since, now)
        print(f"FETCH| {name} events={len(evs)}")
        for e in evs:
            et = e.get("event_type") or ""
            if et not in LEVEL:
                continue
            o, n = amounts(e.get("extra_data"))
            if et == "ad_account_update_spend_limit":
                pct = None
            elif not isinstance(o, float) or not isinstance(n, float) or not o:
                continue
            else:
                pct = round((n - o) / o * 100, 1)
            cst, ms = to_cst(e["event_time"])
            rows.append({
                "事件ID": f"{name}|{e.get('object_id')}|{e['event_time']}|{n}",
                "时间": ms,
                "_cst": cst,
                "账户": name,
                "层级": LEVEL[et],
                "实体ID": str(e.get("object_id") or ""),
                "实体名称": (e.get("object_name") or "")[:120],
                "旧预算USD": o if isinstance(o, float) else 0,
                "新预算USD": n if isinstance(n, float) else 0,
                "幅度%": pct if pct is not None else 0,
                "方向": ("加" if (pct or 0) > 0 else "减"),
                "操作人": e.get("actor_name") or "",
                "来源": classify(e.get("actor_id"), e.get("actor_name")),
                "事件类型": et,
            })

    rows.sort(key=lambda r: r["时间"])
    print("PARSED|", len(rows))
    for r in rows:
        d = {k: r[k] for k in ("账户", "层级", "实体名称", "旧预算USD", "新预算USD", "幅度%", "来源", "操作人")}
        d["时间"] = r["_cst"]
        print("REC|" + json.dumps(d, ensure_ascii=False))

    tok = tenant_token()
    seen, read_ok = existing_ids(tok)
    if not read_ok:
        print("ABORT| 无法读取流水表现有记录，为免重复写入本次不写")
        return
    print("EXISTING|", len(seen))
    new_rows = [r for r in rows if r["事件ID"] not in seen]
    for r in new_rows:
        r.pop("_cst", None)
    print("NEW|", len(new_rows))
    if not new_rows:
        print("DONE| 无新增")
        return
    n = write(tok, new_rows)
    print("DONE| written", n, "of", len(new_rows))


if __name__ == "__main__":
    main()
