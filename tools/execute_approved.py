"""
GitHub Actions 执行器：轮询飞书审批表，执行已同意的调价建议。

流程：
1. 拿飞书 tenant_access_token
2. 查询审批表中「审批状态=已同意」的记录
3. 对每条记录：
   a. 先标记为「执行中」（防止重复执行）
   b. 复算安全门禁（地板、总预算上限、单次幅度均读「预算规则设置」表）
   c. 调Meta API改预算
   d. 回写「已执行」+ 执行结果
4. 全部完成
"""

import os
import json
import sys
import time
import uuid
import requests
from datetime import datetime

# 以 `python tools/execute_approved.py` 运行时 sys.path[0] 是 tools/，
# 把仓库根加进来才能复用 config.ACCOUNT_CONFIGS 与 tools.budget_rules（唯一口径）。
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 执行器的依赖只有 requests；config.py 顶层 import 了 python-dotenv，
# 这里补一个空壳，避免为了读账户清单去改工作流依赖。
try:
    import dotenv  # noqa: F401
except ImportError:
    import types as _types
    _dotenv = _types.ModuleType("dotenv")
    _dotenv.load_dotenv = lambda *a, **k: None
    sys.modules["dotenv"] = _dotenv

from config import ACCOUNT_CONFIGS  # noqa: E402
from tools.budget_rules import load_budget_rules  # noqa: E402

# 本地测试用：自动加载同目录上级的.env
try:
    _env_path = os.path.join(os.path.dirname(__file__), "..", ".env")
    with open(_env_path, encoding="utf-8") as _f:
        for _line in _f:
            _line = _line.strip()
            if "=" in _line and not _line.startswith("#"):
                _k, _v = _line.split("=", 1)
                os.environ.setdefault(_k.strip(), _v.strip())
except FileNotFoundError:
    pass

# 补默认值（本地测试）
os.environ.setdefault("FEISHU_BASE_TOKEN", "TivqbYjK9a2DRbsfVs7cdlo9nJg")
os.environ.setdefault("FEISHU_TABLE_ID", "tblfNw0JE6uL4D1d")

# ========== 配置（从GitHub Secrets读取） ==========
FEISHU_APP_ID = os.environ["FEISHU_APP_ID"]
FEISHU_APP_SECRET = os.environ["FEISHU_APP_SECRET"]
BASE_TOKEN = os.environ["FEISHU_BASE_TOKEN"]
TABLE_ID = os.environ["FEISHU_TABLE_ID"]
META_ACCESS_TOKEN = os.environ["META_ACCESS_TOKEN"]
META_API_VERSION = "v21.0"

# 安全门禁（默认值仅作兜底，实际以「预算规则设置」表为准）
BUDGET_FLOOR_USD = 80.0       # 地板：低于$80不动
MAX_CHANGE_PCT = 0.30         # 单次变动最多±30%（规则表「24h内最高调整幅度」）


def get_budget_rules():
    """读「预算规则设置」表（与扫描侧同一份口径）。

    读不到表时返回 config 兜底值，由调用方按动作决定是否继续：
    加预算必须 source == "规则表"，否则拒绝执行（fail-closed）。
    """
    return load_budget_rules(BASE_TOKEN)


def meta_list(path, params):
    """分页拉 Meta 列表接口"""
    out = []
    url = f"https://graph.facebook.com/{META_API_VERSION}/{path}"
    q = dict(params)
    q["access_token"] = META_ACCESS_TOKEN
    while url:
        r = requests.get(url, params=q, timeout=20)
        r.raise_for_status()
        body = r.json()
        out.extend(body.get("data", []))
        url = (body.get("paging") or {}).get("next")
        q = None  # next 里已带完整 query
    return out


def get_total_budget_usd():
    """当前总预算 = 扫描范围内（performance）账户所有 ACTIVE 层级的日预算之和。

    与 analyzer.preview 同口径：campaign.daily_budget 与 adset.daily_budget 直接相加
    （CBO 的预算在 campaign、ABO 在 adset，不会重复）。
    """
    total = 0.0
    perf_type = get_budget_rules().get("performance_account_type", "performance")
    for acc in ACCOUNT_CONFIGS:
        if acc.account_type != perf_type:
            continue
        for c in meta_list(f"act_{acc.account_id}/campaigns",
                           {"fields": "daily_budget,effective_status", "limit": 200}):
            if c.get("effective_status") == "ACTIVE" and c.get("daily_budget"):
                total += float(c["daily_budget"]) / 100
        for a in meta_list(f"act_{acc.account_id}/adsets",
                           {"fields": "daily_budget,effective_status", "limit": 500}):
            if a.get("effective_status") == "ACTIVE" and a.get("daily_budget"):
                total += float(a["daily_budget"]) / 100
    print(f"  当前总预算（Meta 实时，ACTIVE 合计）= ${total:.2f}")
    return total


def get_tenant_token():
    """获取飞书 tenant_access_token"""
    r = requests.post(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        json={"app_id": FEISHU_APP_ID, "app_secret": FEISHU_APP_SECRET},
        timeout=10,
    )
    r.raise_for_status()
    return r.json()["tenant_access_token"]


def send_feishu_message(token, text):
    """发飞书消息给指定用户"""
    user_open_id = "ou_2bdd5af9ba3b849a38bb372535d6708f"
    url = "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=open_id"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    payload = {
        "receive_id": user_open_id,
        "msg_type": "text",
        "content": json.dumps({"text": text}),
    }
    r = requests.post(url, headers=headers, json=payload, timeout=10)
    r.raise_for_status()
    return r.json()


def list_records_by_status(token, status):
    """分页拉全表，本地过滤指定状态（表内记录可能超过100条，必须翻页）"""
    headers = {"Authorization": f"Bearer {token}"}
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{BASE_TOKEN}/tables/{TABLE_ID}/records"
    result = []
    page_token = None
    while True:
        params = {"page_size": 100}
        if page_token:
            params["page_token"] = page_token
        r = requests.get(url, headers=headers, params=params, timeout=15)
        r.raise_for_status()
        data = r.json().get("data", {})
        for it in data.get("items", []):
            st = it["fields"].get("审批状态", "")
            if isinstance(st, list) and st:
                st = st[0].get("text", "")
            if st == status:
                result.append(it)
        if not data.get("has_more"):
            break
        page_token = data.get("page_token")
        if not page_token:
            break
    return result


def update_record(token, record_id, fields):
    """更新一条记录"""
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{BASE_TOKEN}/tables/{TABLE_ID}/records/{record_id}"
    headers = {"Authorization": f"Bearer {token}"}
    payload = {"fields": fields}
    r = requests.put(url, headers=headers, json=payload, timeout=10)
    r.raise_for_status()
    return r.json()


def meta_get_budget(entity_id):
    """从Meta实时拉当前预算（单位：美分）"""
    url = f"https://graph.facebook.com/{META_API_VERSION}/{entity_id}"
    params = {"fields": "daily_budget,name", "access_token": META_ACCESS_TOKEN}
    r = requests.get(url, params=params, timeout=15)
    r.raise_for_status()
    d = r.json()
    return int(d.get("daily_budget", 0)), d.get("name", "")


def meta_update_budget(entity_id, target_cents):
    """调Meta API改预算"""
    url = f"https://graph.facebook.com/{META_API_VERSION}/{entity_id}"
    data = {"daily_budget": str(target_cents), "access_token": META_ACCESS_TOKEN}
    r = requests.post(url, data=data, timeout=15)
    r.raise_for_status()
    result = r.json()
    # 检查body里有没有error（Meta经常返回200但body里有error）
    if "error" in result:
        raise Exception(f"Meta API错误: {result['error'].get('message', str(result['error']))}")
    return result


def get_record(token, record_id):
    """读取单条记录"""
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{BASE_TOKEN}/tables/{TABLE_ID}/records/{record_id}"
    headers = {"Authorization": f"Bearer {token}"}
    r = requests.get(url, headers=headers, timeout=10)
    r.raise_for_status()
    return r.json().get("data", {}).get("record", {})


def check_gates(current_usd, suggested_usd, rules_cfg):
    """复算安全门禁：地板 / 总预算上限（仅加预算）/ 单次幅度，任一不过就 raise。

    rules_cfg 必须来自「预算规则设置」表；表读不到时加预算直接拒绝（fail-closed）。
    """
    floor_usd = float(rules_cfg["min_budget_floor"])
    budget_cap = float(rules_cfg["budget_cap_usd"])
    max_change_pct = float(rules_cfg["max_change_pct"])

    if suggested_usd < floor_usd:
        raise ValueError(f"建议预算 ${suggested_usd:.2f} 低于地板 ${floor_usd:.0f}，跳过")

    # 只有加预算才卡总预算cap，减预算不卡
    if suggested_usd > current_usd:
        if rules_cfg.get("source") != "规则表":
            raise RuntimeError("「预算规则设置」表读取失败，无法确认总预算上限，本次不加预算（fail-closed）")
        total_current = get_total_budget_usd()
        new_total = total_current + (suggested_usd - current_usd)
        if new_total > budget_cap:
            raise ValueError(f"加预算后总预算约 ${new_total:.0f} 超过上限 ${budget_cap:.0f}，跳过")

    change_pct = abs(suggested_usd - current_usd) / current_usd if current_usd > 0 else 0
    if change_pct > max_change_pct:
        raise ValueError(f"变动幅度 {change_pct:.1%} 超过最大 {max_change_pct:.0%}，跳过")


def execute_one(token, record):
    """执行单条调价建议"""
    rid = record["record_id"]
    f = record["fields"]

    sug_id = f.get("建议ID", "")
    entity_id = f.get("Meta对象ID", "")
    current_usd = float(f.get("当前预算", 0))
    suggested_usd = float(f.get("建议预算", 0))
    entity_name = f.get("实体名称", "")

    print(f"\n=== 执行: {sug_id} ===")
    print(f"  实体: {entity_name} ({entity_id})")

    # 0) 执行前复核：用户可能刚把状态改成已拒绝/已过期，此时不应再动
    try:
        pre = get_record(token, rid)
        pre_status = json.dumps(pre.get("fields", {}).get("审批状态", ""), ensure_ascii=False)
        if "已同意" not in pre_status:
            print(f"  跳过：当前审批状态已变为 {pre_status}，不再执行")
            return
    except Exception as e:
        print(f"  状态复核失败（继续）: {e}")

    # 0.1) 抢占锁：多条审批可能同时触发多个run，只有最终写入的uuid能通过复核，避免重复调价
    lock_id = uuid.uuid4().hex
    update_record(token, rid, {
        "审批状态": "执行中",
        "执行结果": f"LOCK:{lock_id}",
    })
    time.sleep(1.5)
    try:
        cur = get_record(token, rid)
        cur_txt = json.dumps(cur.get("fields", {}).get("执行结果", ""), ensure_ascii=False)
    except Exception as e:
        print(f"  锁复核失败（继续执行）: {e}")
        cur_txt = lock_id
    if lock_id not in cur_txt:
        print(f"  跳过：已被其他并发执行任务接单")
        return
    print(f"  当前: ${current_usd:.2f} → 建议: ${suggested_usd:.2f}")

    # 1) 锁复核通过，标记为已接单
    update_record(token, rid, {
        "审批状态": "执行中",
        "执行结果": "已接单，正在调用Meta API...",
    })

    # 读口径（唯一来源）
    rules_cfg = get_budget_rules()

    try:
        # 2) 复算安全门禁
        check_gates(current_usd, suggested_usd, rules_cfg)

        # 3) 实时拉Meta当前预算（防止影子扫描后预算已变）
        live_cents, live_name = meta_get_budget(entity_id)
        live_usd = live_cents / 100
        print(f"  Meta实时: ${live_usd:.2f}")

        # 如果实时预算已经和目标差不多，直接跳过
        if abs(live_usd - suggested_usd) < 1.0:
            note = f"实时预算已是 ${live_usd:.2f}，与目标 ${suggested_usd:.2f} 一致，跳过"
            update_record(token, rid, {
                "审批状态": "已执行",
                "执行结果": note,
                "执行时间": int(time.time() * 1000),
            })
            print(f"  ⏭️  {note}")
            return

        # 4) 真调Meta
        target_cents = int(suggested_usd * 100)
        result = meta_update_budget(entity_id, target_cents)
        print(f"  ✅ Meta返回: {json.dumps(result)[:200]}")
        
        # 5) 验证：再拉一次Meta预算，确认真的改了
        time.sleep(2)  # 等2秒让Meta生效
        verify_cents, verify_name = meta_get_budget(entity_id)
        verify_usd = verify_cents / 100
        print(f"  验证Meta预算: ${verify_usd:.2f}")
        
        if abs(verify_usd - suggested_usd) > 1.0:
            raise Exception(f"验证失败：Meta预算还是 ${verify_usd:.2f}，没改成 ${suggested_usd:.2f}")

        # 6) 回写「已执行」
        update_record(token, rid, {
            "审批状态": "已执行",
            "执行结果": f"成功：${current_usd:.2f} → ${suggested_usd:.2f}（验证后 ${verify_usd:.2f}）",
            "执行时间": int(time.time() * 1000),
        })
        print(f"  ✅ 已回写飞书")

    except Exception as e:
        err = f"失败: {str(e)}"
        print(f"  ❌ {err}")
        update_record(token, rid, {
            "审批状态": "执行失败",
            "执行结果": err,
            "执行时间": int(time.time() * 1000),
        })


def main():
    print(f"=== 调价执行器启动 {datetime.now().isoformat()} ===")

    # --record-id：只处理指定记录（飞书审批触发时用，避免多个并发run重复执行）
    target_record_id = None
    if "--record-id" in sys.argv:
        idx = sys.argv.index("--record-id")
        if idx + 1 < len(sys.argv):
            target_record_id = sys.argv[idx + 1].strip() or None
    if target_record_id:
        print(f"指定记录模式：record_id={target_record_id}")

    token = get_tenant_token()
    print(f"飞书token获取成功")

    success_count = 0
    fail_count = 0
    success_list = []
    fail_list = []

    # 执行已同意的
    approved = list_records_by_status(token, "已同意")
    if target_record_id:
        approved = [r for r in approved if r.get("record_id") == target_record_id]
        print(f"找到「已同意」记录（限定本条）：{len(approved)} 条")
    else:
        print(f"找到 {len(approved)} 条「已同意」记录")
    for rec in approved:
        try:
            execute_one(token, rec)
            success_count += 1
            f = rec["fields"]
            cur = float(f.get("当前预算", 0) or 0)
            new = float(f.get("建议预算", 0) or 0)
            delta = ((new - cur) / cur * 100) if cur > 0 else 0.0
            success_list.append(
                f"{f.get('实体名称', '?')}: 当前 ${cur:.0f} → 建议 ${new:.0f}（{delta:+.1f}%）"
            )
        except Exception as e:
            print(f"  ❌ 单条执行异常: {e}")
            fail_count += 1
            f = rec["fields"]
            fail_list.append(f"{f.get('实体名称', '?')}: {str(e)[:80]}")

    # 发消息
    if success_count > 0 or fail_count > 0:
        try:
            cap_txt = f"${float(get_budget_rules()['budget_cap_usd']):.0f}"
        except Exception:
            cap_txt = "未读到（规则表读取失败）"
        msg = f"=== 调价执行完成 ===\n"
        msg += f"成功: {success_count} 条\n"
        if success_list:
            for s in success_list:
                msg += f"  ✅ {s}\n"
        if fail_count > 0:
            msg += f"\n失败: {fail_count} 条\n"
            for f in fail_list:
                msg += f"  ❌ {f}\n"
        msg += f"\n【预算】总预算 cap {cap_txt}"
        try:
            send_feishu_message(token, msg)
            print(f"  已发飞书消息")
        except Exception as e:
            print(f"  发消息失败: {e}")

    print(f"\n=== 执行完成 ===")


if __name__ == "__main__":
    main()
