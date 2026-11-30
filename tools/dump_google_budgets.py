"""只读导出：Google 账户里 campaign 的日预算明细（按 mai / nonmai 标签分桶）。
不写任何文件、不改飞书表。"""
import os
from decimal import Decimal
from google.ads.googleads.client import GoogleAdsClient

cfg = {k: os.environ.get(k, "") for k in ["GOOGLE_ADS_DEVELOPER_TOKEN", "GOOGLE_ADS_CLIENT_ID",
        "GOOGLE_ADS_CLIENT_SECRET", "GOOGLE_ADS_REFRESH_TOKEN", "GOOGLE_ADS_LOGIN_CUSTOMER_ID"]}
if not all(cfg.values()):
    raise SystemExit("missing google ads env")
client = GoogleAdsClient.load_from_dict({**cfg, "use_proto_plus": True})
svc = client.get_service("GoogleAdsService")
GCIDS = [c.strip() for c in os.environ.get("GOOGLE_ADS_CUSTOMER_IDS", "").split(",") if c.strip()]

for cid in GCIDS:
    labels = {str(r.label.id): r.label.name for r in svc.search(customer_id=cid,
              query="SELECT label.id, label.name FROM label")}
    print(f"### CID {cid} labels={sorted(labels.values())}")
    buckets = {"mai": 0.0, "nonmai": 0.0, "none": 0.0}
    cnt = {"mai": 0, "nonmai": 0, "none": 0}
    seen = set()
    rows = svc.search(customer_id=cid, query=(
        "SELECT campaign.id, campaign.name, campaign.status, campaign.labels, "
        "campaign_budget.resource_name, campaign_budget.amount_micros, "
        "campaign_budget.explicitly_shared FROM campaign WHERE campaign.status = 'ENABLED'"))
    for r in rows:
        tags = [labels.get(x.split("/")[-1], "") for x in r.campaign.labels]
        k = "mai" if any("mai" in t for t in tags) else "nonmai"
        bud = float(Decimal(str(r.campaign_budget.amount_micros)) / Decimal(1_000_000))
        shared = getattr(r.campaign_budget, "explicitly_shared", False)
        bkey = r.campaign_budget.resource_name
        dup = bkey in seen
        seen.add(bkey)
        if not dup:
            buckets[k] += bud
            cnt[k] += 1
        print(f"CAMP|{cid}|{k}|{r.campaign.id}|{bud:.2f}|shared={shared}|dup={dup}|tags={','.join(tags) or '-'}|{r.campaign.name}")
    print(f"SUM|{cid}|mai={buckets['mai']:.2f} ({cnt['mai']} campaigns)|nonmai={buckets['nonmai']:.2f} ({cnt['nonmai']})")
