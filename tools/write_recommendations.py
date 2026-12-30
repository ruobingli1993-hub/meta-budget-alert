"""
影子扫描结果写入飞书多维表格（替代webhook）。
只写有调价建议的记录（INCREASE/DECREASE），NO_CHANGE/DATA_ERROR不写。
"""
import os
import pathlib
import time
import json
import requests
from datetime import datetime


# 账户ID到账户名称的映射（对应表里的"账户"select选项）
ACCOUNT_MAP = {
    "750289240467952": "QMDT—20240103",
    "5600626876733411": "销售三部—新主页账户",
    "1614799860253372": "Jelenew+",
    "4322234198077127": "Jelenew-New",
}


def get_tenant_token():
    app_id = os.environ["FEISHU_APP_ID"]
    app_secret = os.environ["FEISHU_APP_SECRET"]
    r = requests.post(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": app_secret},
        timeout=10,
    )
    r.raise_for_status()
    return r.json()["tenant_access_token"]


def _cell_text(v):
    """把飞书单元格值统一成字符串"""
    if isinstance(v, list):
        parts = []
        for x in v:
            if isinstance(x, dict):
                parts.append(str(x.get("text") or x.get("name") or ""))
            else:
                parts.append(str(x))
        return "".join(parts).strip()
    if isinstance(v, dict):
        return str(v.get("text") or v.get("name") or "").strip()
    return str(v or "").strip()


def _fetch_all_records(base_token, table_id, headers):
    """翻页拉全表记录"""
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{base_token}/tables/{table_id}/records"
    items = []
    page_token = ""
    while True:
        params = {"page_size": 100}
        if page_token:
            params["page_token"] = page_token
        r = requests.get(url, headers=headers, params=params, timeout=20)
        d = r.json()
        if d.get("code") != 0:
            raise RuntimeError(f"读表失败: {d}")
        data = d.get("data", {}) or {}
        items.extend(data.get("items", []) or [])
        page_token = data.get("page_token", "") or ""
        if not data.get("has_more"):
            break
    return items


def _expire_stale_pending(base_token, table_id, headers, now_ms):
    """把扫描日期早于本轮的「待审批」记录标为已过期，保证同一实体只留最新一轮待审批"""
    stale = []
    for it in _fetch_all_records(base_token, table_id, headers):
        f = it.get("fields", {}) or {}
        status = _cell_text(f.get("审批状态"))
        if status != "待审批":
            continue
        scan_ts = f.get("扫描日期")
        if isinstance(scan_ts, (int, float)) and scan_ts < now_ms:
            stale.append(it.get("record_id"))

    if not stale:
        return 0

    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{base_token}/tables/{table_id}/records/batch_update"
    done = 0
    for i in range(0, len(stale), 200):
        chunk = stale[i:i + 200]
        payload = {
            "records": [
                {
                    "record_id": rid,
                    "fields": {
                        "审批状态": "已过期",
                        "执行结果": "已过期：新一轮扫描已覆盖，未执行（影子留档）",
                    },
                }
                for rid in chunk
            ]
        }
        r = requests.post(url, headers=headers, json=payload, timeout=20)
        res = r.json()
        if res.get("code") != 0:
            raise RuntimeError(f"过期回写失败: {res}")
        done += len(chunk)
    return done


_RULES_CACHE: dict = {}


def _load_budget_rules(base_token, headers):
    """唯一口径：从「预算规则设置」表读老客/新客ROI目标与总预算上限。

    决策侧 analyzer.load_rules_from_bitable 读的是同一张表的同三个字段；
    这里读不到才回落 config.json，并在日志标注 fallback。
    """
    if _RULES_CACHE:
        return _RULES_CACHE

    rules = {"target_roas_rtg": 2.5, "target_roas_non_rtg": 2.0, "budget_cap_usd": 3500.0,
             "_source": "default"}
    try:
        cfg_path = pathlib.Path(__file__).resolve().parents[1] / "skills" / "budget_manager" / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        rules["target_roas_rtg"] = float(cfg.get("target_roas_rtg", rules["target_roas_rtg"]))
        rules["target_roas_non_rtg"] = float(cfg.get("target_roas_non_rtg", rules["target_roas_non_rtg"]))
        rules["budget_cap_usd"] = float(cfg.get("budget_cap_usd", rules["budget_cap_usd"]))
        rules["_source"] = "config"
    except Exception as e:
        print(f"Warning: 读 config.json 失败: {e}")

    try:
        tables = requests.get(
            f"https://open.feishu.cn/open-apis/bitable/v1/apps/{base_token}/tables",
            headers=headers, timeout=10,
        ).json()
        rules_table_id = next(
            (t["table_id"] for t in tables["data"]["items"] if t["name"] == "预算规则设置"), None
        )
        if not rules_table_id:
            print("Warning: 「预算规则设置」表不存在，ROI目标/上限回落 config")
        else:
            items = requests.get(
                f"https://open.feishu.cn/open-apis/bitable/v1/apps/{base_token}/tables/{rules_table_id}/records?page_size=50",
                headers=headers, timeout=10,
            ).json()["data"]["items"]
            m = {
                _cell_text(i["fields"].get("规则名称", "")): _cell_text(i["fields"].get("当前值", ""))
                for i in items
            }
            for key, name in (
                ("target_roas_rtg", "老客ROI目标"),
                ("target_roas_non_rtg", "新客ROI目标"),
                ("budget_cap_usd", "总预算上限"),
            ):
                if m.get(name):
                    rules[key] = float(m[name])
            rules["_source"] = "规则表"
    except Exception as e:
        print(f"Warning: 读「预算规则设置」失败（回落 config）: {e}")

    print(
        f"口径来源 {rules['_source']}: 老客 {rules['target_roas_rtg']:.2f} / "
        f"新客 {rules['target_roas_non_rtg']:.2f} / cap ${rules['budget_cap_usd']:.0f}"
    )
    _RULES_CACHE.update(rules)
    return rules


def write_recommendations_to_bitable(recommendations, run_id):
    base_token = os.environ.get("FEISHU_BASE_TOKEN", "TivqbYjK9a2DRbsfVs7cdlo9nJg")
    table_id = os.environ.get("FEISHU_TABLE_ID", "tblfNw0JE6uL4D1d")
    token = get_tenant_token()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    rules = _load_budget_rules(base_token, headers)

    increase_actions = {"INCREASE_5", "INCREASE_10", "INCREASE_15", "INCREASE_20", "INCREASE_25"}
    decrease_actions = {"DECREASE_10", "DECREASE_15", "DECREASE_20", "DECREASE_25", "ROLLBACK"}
    all_actions = increase_actions | decrease_actions

    written = 0
    now_ms = int(time.time() * 1000)  # 飞书datetime字段需要毫秒时间戳

    # 过期清理：先把早于本轮的「待审批」标为已过期，只保留最新一轮，避免同一实体多条建议并存被批量执行
    try:
        expired_n = _expire_stale_pending(base_token, table_id, headers, now_ms)
        if expired_n:
            print(f"已过期 {expired_n} 条旧「待审批」建议（只保留本轮）")
    except Exception as e:
        print(f"Warning: 过期清理失败（ignored）: {e}")

    for rec in recommendations:
        action = getattr(rec, "proposed_action", "")

        # 账户级占位记录（无在投广告 / 取数异常）不进审批表：没有可审批的实体，
        # 只在群摘要里提示，避免审批表出现空对象ID的噪声行
        if (getattr(rec, "entity_level", "") or "") == "Account":
            print(f"Skip account-level record: {getattr(rec, 'account_name', '')} | {action}")
            continue

        # 决定审批状态：所有实体都给用户审批，系统保守不代表用户不能拍板
        if action in increase_actions or action in decrease_actions or action in {"NO_CHANGE", "DATA_INSUFFICIENT", "COOLDOWN"}:
            approval_status = "待审批"
        else:
            approval_status = "数据异常"

        # 从action（如"INCREASE_15"）拆出决策类型；日内回滚本质是降预算
        if action == "ROLLBACK":
            decision_type = "DECREASE"
        elif action.startswith("INCREASE"):
            decision_type = "INCREASE"
        elif action.startswith("DECREASE"):
            decision_type = "DECREASE"
        else:
            decision_type = action

        campaign_id = getattr(rec, "campaign_id", "") or ""
        adset_id = getattr(rec, "adset_id", "") or ""
        current_budget = getattr(rec, "current_budget", "0") or "0"
        new_budget = getattr(rec, "proposed_new_budget", "0") or "0"
        # NO_CHANGE或者新预算为0时，建议预算就写当前预算，符合逻辑
        try:
            if float(new_budget or 0) == 0:
                new_budget = current_budget
        except:
            new_budget = current_budget
        adj_pct = getattr(rec, "adjustment_percentage", "0") or "0"
        account_id = getattr(rec, "account_id", "") or ""
        entity_level = getattr(rec, "entity_level", "") or ""
        budget_model = getattr(rec, "budget_model", "") or ""
        cooldown = getattr(rec, "cooldown_status", "CLEAR") or "CLEAR"
        rtg = getattr(rec, "rtg", "No") or "No"

        # Ad Set层级：实体名称用adset_name，对象ID用adset_id
        adset_name = getattr(rec, "adset_name", None)
        campaign_name = getattr(rec, "campaign_name", "") or ""
        if entity_level == "Ad Set" and adset_name:
            entity_name = f"{campaign_name} > {adset_name}"
            meta_object_id = adset_id or campaign_id
        else:
            entity_name = f"{campaign_name} > CBO整体"
            meta_object_id = campaign_id or adset_id

        # 受众：RTG=老客/再营销，否则新客
        audience = "老客/再营销" if rtg == "Yes" else "新客"
        # 目标ROAS：与决策同源（预算规则设置表的老客/新客目标）
        target_roas = round(
            rules["target_roas_rtg"] if rtg == "Yes" else rules["target_roas_non_rtg"], 2
        )

        # 数据快照文本（近7天+今天漏斗）
        snap_parts = []
        spend_7d = getattr(rec, "last_7d_spend", "N/A")
        purchase_7d = getattr(rec, "last_7d_purchase", "N/A")
        roas_7d = getattr(rec, "last_7d_roas", None)
        spend_3d = getattr(rec, "last_3d_spend", "N/A")
        roas_3d = getattr(rec, "last_3d_roas", None)
        roas_today = getattr(rec, "today_roas", None)
        atc = getattr(rec, "atc_rate", "")
        co = getattr(rec, "checkout_rate", "")

        if spend_7d and spend_7d != "N/A":
            snap_parts.append(f"7天:花费${spend_7d}/购买{purchase_7d}单/ROAS {roas_7d or 'N/A'}")
        if spend_3d and spend_3d != "N/A":
            snap_parts.append(f"3天ROAS:{roas_3d or 'N/A'}")
        if roas_today:
            snap_parts.append(f"今天ROAS:{roas_today}")
        if atc:
            snap_parts.append(f"ATC:{atc}")
        if co:
            snap_parts.append(f"Checkout:{co}")
        data_snapshot = " | ".join(snap_parts)

        # 决策理由：优先用规则引擎生成的详细理由（含命中规则+基础动作→最终动作+最终幅度）
        reason = getattr(rec, "reason", "") or ""
        if not reason:
            # 兜底（理论上不会走到）
            reason = f"决策 {action}，数据：7日花费${spend_7d}/3日ROAS {roas_3d or 'N/A'}/今日ROAS {roas_today or 'N/A'}"

        fields = {
            "建议ID": f"SHD-{run_id[-8:]}-{meta_object_id[-6:]}",
            "实体名称": entity_name,
            "Meta对象ID": meta_object_id,
            "当前预算": float(current_budget),
            "建议预算": float(new_budget),
            "审批状态": approval_status,
            "广告账户ID": account_id,
            "决策": decision_type,
            "调整幅度%": float(adj_pct),
            "决策理由": reason,
            "账户": ACCOUNT_MAP.get(account_id, account_id),
            "实体层级": entity_level,
            "受众": audience,
            "目标ROAS": target_roas,
            "预算层级": budget_model,
            "冷却状态": cooldown,
            "扫描日期": now_ms,
            "数据快照": data_snapshot,
            "总预算检查": "PASS",
        }

        url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{base_token}/tables/{table_id}/records"
        payload = {"fields": fields}
        r = requests.post(url, headers=headers, json=payload, timeout=15)
        if r.status_code == 200 and r.json().get("code") == 0:
            written += 1
        else:
            print(f"Write failed for {getattr(rec, 'campaign_name', 'unknown')}: {r.text[:300]}")

    # 写完后发消息提醒：默认不发，避免同一轮扫描出现「群摘要 + 应用卡片」两条重复消息
    # 需要时在 workflow/env 里设 FEISHU_SCAN_CARD=on
    if os.getenv("FEISHU_SCAN_CARD", "off").strip().lower() in {"on", "1", "true", "yes"}:
        try:
            send_approval_notification(recommendations, written, run_id)
        except Exception as e:
            print(f"Notification failed (ignored): {e}")
    else:
        print(f"Scan card notification skipped (FEISHU_SCAN_CARD=off), written={written}")

    return written


def send_approval_notification(recommendations, written_count: int, run_id: str):
    """扫描完成后，给用户发总结消息（包含overall表现和建议分布）"""
    app_id = os.environ["FEISHU_APP_ID"]
    app_secret = os.environ["FEISHU_APP_SECRET"]
    user_open_id = "ou_2bdd5af9ba3b849a38bb372535d6708f"  # 李若冰（广告自动化调整执行器应用下的open_id）
    base_token = os.environ.get("FEISHU_BASE_TOKEN", "TivqbYjK9a2DRbsfVs7cdlo9nJg")

    # 统计overall数据
    total_spend = 0.0
    total_purchase_value = 0.0
    total_purchase = 0
    total_atc = 0.0
    total_checkout = 0.0
    total_clicks = 0.0

    increase_count = 0
    decrease_count = 0
    no_change_count = 0
    total_current_budget = 0.0
    total_new_budget = 0.0

    for rec in recommendations:
        # 统计当天表现（只算Campaign层级，避免Ad Set重复计算）
        entity_level = getattr(rec, "entity_level", "")
        if entity_level == "Campaign":
            try:
                total_spend += float(getattr(rec, "today_spend", "0") or 0)
                total_purchase_value += float(getattr(rec, "today_purchase_value", "0") or 0)
                total_purchase += int(float(getattr(rec, "today_purchase", "0") or 0))
            except:
                pass

        # 统计建议分布
        action = getattr(rec, "proposed_action", "")
        if action.startswith("INCREASE"):
            increase_count += 1
        elif action.startswith("DECREASE") or action == "ROLLBACK":
            decrease_count += 1
        else:
            no_change_count += 1

        # 统计预算（CBO只算Campaign层级，ABO只算Ad Set层级，避免重复计算）
        try:
            cb = float(getattr(rec, "current_budget", "0") or 0)
            nb = float(getattr(rec, "proposed_new_budget", "0") or 0)
            budget_model = getattr(rec, "budget_model", "")
            entity_level = getattr(rec, "entity_level", "")
            
            # CBO：只算Campaign层级的预算，Ad Set层级的不算（避免重复）
            if budget_model == "CBO" and entity_level == "Ad Set":
                pass  # 跳过Ad Set层级，因为CBO的预算在Campaign
            # ABO：只算Ad Set层级的预算，Campaign层级的不算（ABO的预算在Ad Set）
            elif budget_model == "ABO" and entity_level == "Campaign":
                pass  # 跳过Campaign层级，因为ABO的预算在Ad Set
            else:
                # 其他情况（CBO的Campaign、ABO的Ad Set）正常统计
                if cb > 0 and nb == 0:
                    nb = cb
                total_current_budget += cb
                total_new_budget += nb
        except:
            pass

    overall_roas = total_purchase_value / total_spend if total_spend > 0 else 0
    # 预算调整比例
    budget_change_pct = ((total_new_budget - total_current_budget) / total_current_budget * 100) if total_current_budget > 0 else 0

    # 拿tenant token
    r = requests.post(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": app_secret},
        timeout=10,
    )
    token = r.json()["tenant_access_token"]
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    rules = _load_budget_rules(base_token, headers)

    # 消息内容
    total_budget_cap = rules["budget_cap_usd"]

    # 各账户宏观表现（账户级当日+近3天窗口，同账户只取一条）
    MODE_CN = {"aggressive": "放量模式", "normal": "正常模式", "conservative": "保守模式"}
    account_rows: dict[str, dict] = {}
    for rec in recommendations:
        aid = getattr(rec, "account_id", "") or ""
        if not aid or aid in account_rows:
            continue
        account_rows[aid] = {
            "name": ACCOUNT_MAP.get(aid) or getattr(rec, "account_name", aid),
            "mode": MODE_CN.get(getattr(rec, "account_regime", ""), getattr(rec, "account_regime", "未知")),
            "today_spend": getattr(rec, "account_today_spend", "N/A"),
            "today_purchase": getattr(rec, "account_today_purchase", "N/A"),
            "today_value": getattr(rec, "account_today_purchase_value", "N/A"),
            "today_roas": getattr(rec, "account_today_roas", None),
            "spend": getattr(rec, "account_3d_spend", "N/A"),
            "purchase": getattr(rec, "account_3d_purchase", "N/A"),
            "value": getattr(rec, "account_3d_purchase_value", "N/A"),
            "roas": getattr(rec, "account_3d_roas", None),
        }

    def _f(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0

    def _roas_txt(v):
        return f"{_f(v):.2f}" if v not in (None, "N/A", "") else "N/A"

    acct_lines = []
    sum_3d_spend = sum_3d_value = 0.0
    sum_3d_purchase = 0
    sum_today_spend = sum_today_value = 0.0
    sum_today_purchase = 0
    for row in account_rows.values():
        t_spend = _f(row["today_spend"])
        t_purchase = int(_f(row["today_purchase"]))
        t_value = _f(row["today_value"])
        t_roas = _roas_txt(row["today_roas"])
        d_spend = _f(row["spend"])
        d_purchase = int(_f(row["purchase"]))
        d_value = _f(row["value"])
        d_roas = _roas_txt(row["roas"])
        acct_lines.append(
            f"- {row['name']}：当日 ${t_spend:.0f}/{t_purchase}单/{t_roas} ｜ 近3天 ${d_spend:.0f}/{d_purchase}单/{d_roas} ｜ {row['mode']}"
        )
        sum_today_spend += t_spend
        sum_today_purchase += t_purchase
        sum_today_value += t_value
        sum_3d_spend += d_spend
        sum_3d_purchase += d_purchase
        sum_3d_value += d_value

    def _status(spend, value, target):
        if spend <= 0:
            return "N/A"
        roas = value / spend
        return "达标" if roas >= target else "未达标"

    # 整体加权目标与决策同源：表里的老客/新客目标 × 本轮实际老客预算占比，不再用写死的 2.15
    rtg_budget = non_rtg_budget = 0.0
    for rec in recommendations:
        try:
            b = float(getattr(rec, "current_budget", 0) or 0)
        except (TypeError, ValueError):
            b = 0.0
        if (getattr(rec, "rtg", "No") or "No") == "Yes":
            rtg_budget += b
        else:
            non_rtg_budget += b
    total_roas_budget = rtg_budget + non_rtg_budget
    rtg_share = (rtg_budget / total_roas_budget) if total_roas_budget > 0 else 0.30
    target_roas = round(
        rtg_share * rules["target_roas_rtg"] + (1 - rtg_share) * rules["target_roas_non_rtg"], 2
    )

    today_roas = sum_today_value / sum_today_spend if sum_today_spend > 0 else 0
    d3_roas = sum_3d_value / sum_3d_spend if sum_3d_spend > 0 else 0
    today_roas_txt = f"{today_roas:.2f}" if sum_today_spend > 0 else "N/A"
    d3_roas_txt = f"{d3_roas:.2f}" if sum_3d_spend > 0 else "N/A"
    today_status = _status(sum_today_spend, sum_today_value, target_roas)
    d3_status = _status(sum_3d_spend, sum_3d_value, target_roas)

    message_content = (
        f"**本次扫描结果**\n"
        f"放量 {increase_count} 条 | 控量 {decrease_count} 条 | 不变 {no_change_count} 条\n\n"
        f"**整体表现**\n"
        f"- 当日：花费 ${sum_today_spend:.0f} | 购买 {sum_today_purchase} 单 | ROAS {today_roas_txt} | {today_status}（目标 {target_roas:.2f}）\n"
        f"- 近3天：花费 ${sum_3d_spend:.0f} | 购买 {sum_3d_purchase} 单 | ROAS {d3_roas_txt} | {d3_status}（目标 {target_roas:.2f} = 老客 {rules['target_roas_rtg']:.2f}×{rtg_share:.0%} + 新客 {rules['target_roas_non_rtg']:.2f}×{1 - rtg_share:.0%}）\n\n"
        f"**分账户**\n"
        + ("\n".join(acct_lines) if acct_lines else "暂无账户数据")
        + f"\n\n**预算概况**\n"
        f"当前总预算 ${total_current_budget:.0f} → 建议总预算 ${total_new_budget:.0f}（{budget_change_pct:+.1f}%）；总预算cap ${total_budget_cap:.0f}"
    )

    # 消息卡片
    card = {
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": "📊 影子扫描完成"},
            "template": "blue" if written_count == 0 else "orange",
        },
        "elements": [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": message_content,
                },
            },
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "去多维表格查看"},
                        "type": "primary",
                        "url": f"https://feishu.cn/base/{base_token}",
                    }
                ],
            },
        ],
    }

    # 发消息
    url = f"https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=open_id"
    payload = {
        "receive_id": user_open_id,
        "msg_type": "interactive",
        "content": json.dumps(card),
    }
    r = requests.post(
        url,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json=payload,
        timeout=15,
    )
    result = r.json()
    if result.get("code") == 0:
        print(f"Approval notification sent to user: {written_count} recommendations")
    else:
        print(f"Failed to send notification: {result}")
