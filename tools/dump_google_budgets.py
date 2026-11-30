"""只读导出：Google 账户 campaign 的日预算，按「预算池(budget resource)」分组列出。
不写任何文件、不改飞书表。"""
import os
from decimal import Decimal
from google.ads.googleads.client import GoogleAdsClient

cfg = {k: os.environ.get(k, "") for k in ["GOOGLE_ADS_DEVELOPER_TOKEN", "GOOGLE_ADS_CLIENT_ID",
        "GOOGLE_ADS_CLIENT_SECRET", "GOOGLE_ADS_REFRESH_TOKEN", "GOOGLE_ADS_LOGIN_CUSTOMER_ID"]}
if not all(cfg.values()):
    raise SystemExit("missing google ads env")
client = GoogleAdsClient.load_from_dict({
    "developer_token": cfg["GOOGLE_ADS_DEVELOPER_TOKEN"],
    "client_id": cfg["GOOGLE_ADS_CLIENT_ID"],
    "client_secret": cfg["GOOGLE_ADS_CLIENT_SECRET"],
    "refresh_token": cfg["GOOGLE_ADS_REFRESH_TOKEN"],
    "login_customer_id": cfg["GOOGLE_ADS_LOGIN_CUSTOMER_ID"],
    "use_proto_plus": True})
svc = client.get_service("GoogleAdsService")
GCIDS = [c.strip() for c in os.environ.get("GOOGLE_ADS_CUSTOMER_IDS", "").split(",") if c.strip()]

for cid in GCIDS:
    labels = {str(r.label.id): r.label.name for r in svc.search(customer_id=cid,
              query="SELECT label.id, label.name FROM label")}
    print(f"### CID {cid} labels={sorted(labels.values())}")
    pools = {}
    rows = svc.search(customer_id=cid, query=(
        "SELECT campaign.id, campaign.name, campaign.status, campaign.labels, "
        "campaign_budget.resource_name, campaign_budget.name, campaign_budget.amount_micros, "
        "campaign_budget.explicitly_shared FROM campaign WHERE campaign.status = 'ENABLED'"))
    for r in rows:
        tags = [labels.get(x.split("/")[-1], "") for x in r.campaign.labels]
        k = "mai" if any("mai" in t for t in tags) else "nonmai"
        b = pools.setdefault(r.campaign_budget.resource_name, {
            "amount": float(Decimal(str(r.campaign_budget.amount_micros)) / Decimal(1_000_000)),
            "name": r.campaign_budget.name,
            "shared": bool(getattr(r.campaign_budget, "explicitly_shared", False)),
            "members": []})
        b["members"].append((r.campaign.id, k, ",".join(tags) or "-", r.campaign.name))
    buckets = {"mai": 0.0, "nonmai": 0.0}
    for res, p in pools.items():
        kinds = {m[1] for m in p["members"]}
        bucket = "mai" if "mai" in kinds else "nonmai"
        buckets[bucket] += p["amount"]
        print(f"POOL|{cid}|{res.split('/')[-1]}|{bucket}|{p['amount']:.2f}|shared={p['shared']}|members={len(p['members'])}|name={p['name']}")
        for m in p["members"]:
            print(f"   CAMP|{m[0]}|{m[1]}|{m[2]}|{m[3]}")
    print(f"SUM|{cid}|mai={buckets['mai']:.2f}|nonmai={buckets['nonmai']:.2f}|pools={len(pools)}")
