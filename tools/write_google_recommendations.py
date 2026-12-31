"""Google 影子建议写入飞书审批表（复用 Meta 同一张表，「来源」=Google）。

与 Meta `write_recommendations.py` 平级独立：
- 过期清理只作用于「来源」=Google 的旧待审批，不误伤 Meta 待审批；
- 字段映射按 Google campaign 级建议对象；
- 影子阶段只写审批表，不调用任何 Google Ads 写操作。
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from decimal import Decimal

import requests

BASE_TOKEN = os.environ.get("FEISHU_BASE_TOKEN", "TivqbYjK9a2DRbsfVs7cdlo9nJg")
# Google 单独一张表「调价审批-google」；不用 FEISHU_TABLE_ID（那是指向 Meta 表的环境变量）
TABLE_ID = os.environ.get("FEISHU_TABLE_GOOGLE_ID", "tblZixay57tfk25f")
USER_OPEN_ID = "ou_2bdd5af9ba3b849a38bb372535d6708f"

INCREASE_ACTIONS = {"INCREASE_10", "INCREASE_15", "INCREASE_20", "INCREASE_25", "INCREASE_5"}
DECREASE_ACTIONS = {"DECREASE_10", "DECREASE_15", "DECREASE_20", "DECREASE_25"}
ADJUST_ACTIONS = INCREASE_ACTIONS | DECREASE_ACTIONS
# 不进审批表的规则：口径外渠道（Demand Gen/Video/Display）+ 既非 MAI 也非我方直管。
NO_WRITE_RULES = {"third_party_managed", "out_of_scope"}
PENDING_ACTIONS = ADJUST_ACTIONS | {"NO_CHANGE", "DATA_INSUFFICIENT", "COOLDOWN"}
# MAI 线只留值得看的条目：我方有动作，或我方建议不动但 MAI 动了 ≥10% 且有当天花费。
# MAI 每天早上会整批 -5.6% 微调，全写进来会淹没审批表。
MAI_WRITE_ACTIONS = ADJUST_ACTIONS
MAI_NOTABLE_PCT = 10.0
MAI_NOTABLE_TODAY_SPEND = 10.0


def _mai_notable(rec) -> bool:
    action = getattr(rec, "proposed_action", "")
    if action in MAI_WRITE_ACTIONS:
        return True
    try:
        pct = abs(float(getattr(rec, "mai_pct", "") or 0))
        spend = float(getattr(rec, "today_spend", "0") or 0)
    except (TypeError, ValueError):
        return False
    return pct >= MAI_NOTABLE_PCT and spend >= MAI_NOTABLE_TODAY_SPEND


def get_tenant_token() -> str:
    r = requests.post(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        json={
            "app_id": os.environ["FEISHU_APP_ID"],
            "app_secret": os.environ["FEISHU_APP_SECRET"],
        },
        timeout=10,
    )
    r.raise_for_status()
    return r.json()["tenant_access_token"]


def _cell_text(v) -> str:
    if isinstance(v, list):
        return "".join(
            str(x.get("text") or x.get("name") or "") if isinstance(x, dict) else str(x)
            for x in v
        ).strip()
    if isinstance(v, dict):
        return str(v.get("text") or v.get("name") or "").strip()
    return str(v or "").strip()


def _fetch_all_records(headers: dict) -> list[dict]:
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{BASE_TOKEN}/tables/{TABLE_ID}/records"
    items: list[dict] = []
    page_token = ""
    while True:
        params = {"page_size": 100}
        if page_token:
            params["page_token"] = page_token
        d = requests.get(url, headers=headers, params=params, timeout=20).json()
        if d.get("code") != 0:
            raise RuntimeError(f"读表失败: {d}")
        data = d.get("data", {}) or {}
        items.extend(data.get("items", []) or [])
        page_token = data.get("page_token", "") or ""
        if not data.get("has_more"):
            break
    return items


def _scan_to_ms(scan_ts) -> int | None:
    """扫描日期归一化为 epoch 毫秒；兼容写入的毫秒时间戳与回读的 ISO 字符串。解析失败返回 None。"""
    if isinstance(scan_ts, (int, float)):
        return int(scan_ts)
    if isinstance(scan_ts, str) and scan_ts.strip():
        try:
            dt = datetime.fromisoformat(scan_ts)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except ValueError:
            return None
    return None


def _expire_stale_pending(headers: dict, now_ms: int, source: str = "Google") -> int:
    """把本轮之前、同来源的「待审批」记录标为已过期，只保留最新一轮。"""
    stale: list[str] = []
    for it in _fetch_all_records(headers):
        f = it.get("fields", {}) or {}
        if _cell_text(f.get("审批状态")) != "待审批":
            continue
        if _cell_text(f.get("来源")) != source:
            continue  # 只清理本来源，不误伤另一平台待审批
        old_ms = _scan_to_ms(f.get("扫描日期"))
        if old_ms is not None and old_ms < now_ms:
            stale.append(it.get("record_id"))

    if not stale:
        return 0

    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{BASE_TOKEN}/tables/{TABLE_ID}/records/batch_update"
    done = 0
    for i in range(0, len(stale), 200):
        chunk = stale[i : i + 200]
        payload = {
            "records": [
                {
                    "record_id": rid,
                    "fields": {"审批状态": "已过期", "执行结果": "已过期：新一轮扫描已覆盖，未执行（影子留档）"},
                }
                for rid in chunk
            ]
        }
        res = requests.post(url, headers=headers, json=payload, timeout=20).json()
        if res.get("code") != 0:
            raise RuntimeError(f"过期回写失败: {res}")
        done += len(chunk)
    return done


def _to_float(v, default: float = 0.0) -> float:
    try:
        if v in (None, "", "N/A"):
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def write_google_recommendations(recommendations: list, run_id: str) -> int:
    token = get_tenant_token()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    now_ms = int(time.time() * 1000)

    try:
        expired = _expire_stale_pending(headers, now_ms, source="Google")
        if expired:
            print(f"已过期 {expired} 条旧 Google「待审批」建议（只保留本轮）")
    except Exception as e:
        print(f"Warning: Google 过期清理失败（ignored）: {e}")

    written = 0
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{BASE_TOKEN}/tables/{TABLE_ID}/records"

    for rec in recommendations:
        action = getattr(rec, "proposed_action", "")
        rule = getattr(rec, "matched_rule", "")
        # 代理运营（无自有标签）与口径外渠道不进审批表；其余判断结果都进表留档。
        if rule in NO_WRITE_RULES:
            continue
        is_mai = getattr(rec, "management", "自有") == "MAI"
        if is_mai and not _mai_notable(rec):
            continue  # MAI 线只留值得对照的条目
        if is_mai:
            approval_status = "仅核对"
        else:
            approval_status = "待审批" if action in PENDING_ACTIONS else "数据异常"

        if action.startswith("INCREASE"):
            decision_type = "INCREASE"
        elif action.startswith("DECREASE"):
            decision_type = "DECREASE"
        else:
            decision_type = action

        campaign_id = getattr(rec, "campaign_id", "") or ""
        current_budget = _to_float(getattr(rec, "current_budget", "0"))
        new_budget = _to_float(getattr(rec, "proposed_new_budget", "0"))
        if new_budget == 0:
            new_budget = current_budget
        adj_pct = _to_float(getattr(rec, "adjustment_percentage", "0"))
        account_id = getattr(rec, "account_id", "") or ""
        account_name = getattr(rec, "account_name", account_id)
        is_brand = bool(getattr(rec, "is_brand", False))
        cooldown = getattr(rec, "cooldown_status", "CLEAR") or "CLEAR"
        target_roas = getattr(rec, "target_roas_current", None)
        reason = getattr(rec, "reason", "") or ""

        snap_parts = []
        if getattr(rec, "last_7d_spend", "N/A") != "N/A":
            snap_parts.append(
                f"7天:花费${getattr(rec, 'last_7d_spend')}/购买{getattr(rec, 'last_7d_purchase')}单/ROAS {getattr(rec, 'last_7d_roas') or 'N/A'}"
            )
        if getattr(rec, "last_14d_spend", "N/A") not in ("N/A", "", None):
            snap_parts.append(
                f"14天:花费${getattr(rec, 'last_14d_spend')}/购买{getattr(rec, 'last_14d_purchase')}单/ROAS {getattr(rec, 'last_14d_roas') or 'N/A'}"
            )
        if getattr(rec, "last_3d_spend", "N/A") != "N/A":
            snap_parts.append(f"3天ROAS:{getattr(rec, 'last_3d_roas') or 'N/A'}")
        if getattr(rec, "today_roas", None):
            snap_parts.append(f"今天ROAS:{getattr(rec, 'today_roas')}")
        data_snapshot = " | ".join(snap_parts)

        fields = {
            "建议ID": f"SHD-G{'M' if is_mai else ''}-{run_id[-8:]}-{campaign_id[-6:]}",
            "实体名称": getattr(rec, "campaign_name", "") or "",
            "Google对象ID": campaign_id,
            "当前预算": current_budget,
            "建议预算": new_budget,
            "审批状态": approval_status,
            "广告账户ID": account_id,
            "决策": decision_type,
            "调整幅度%": adj_pct,
            "决策理由": reason,
            "账户": account_name,
            "实体层级": "Campaign",
            "受众": "品牌" if is_brand else "新客",
            "预算层级": "UNKNOWN",
            "冷却状态": cooldown,
            "扫描日期": now_ms,
            "数据快照": data_snapshot,
            "总预算检查": "PASS",
            "来源": "Google",
            "管理方": getattr(rec, "management", "自有"),
        }
        if getattr(rec, "mai_verdict", ""):
            fields["MAI对照"] = f"{rec.mai_verdict}｜{getattr(rec, 'mai_detail', '')}"
        if target_roas not in (None, "", "N/A"):
            fields["目标ROAS"] = _to_float(target_roas)

        res = requests.post(url, headers=headers, json={"fields": fields}, timeout=15)
        if res.status_code == 200 and res.json().get("code") == 0:
            written += 1
        else:
            print(f"Write failed for {getattr(rec, 'campaign_name', 'unknown')}: {res.text[:300]}")

    try:
        send_google_notification(recommendations, written, run_id)
    except Exception as e:
        print(f"Notification failed (ignored): {e}")

    return written


def _f(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def send_google_notification(recommendations: list, written_count: int, run_id: str) -> None:
    increase = decrease = no_change = 0
    mai_rows = own_rows = 0
    mai_verdicts: dict[str, int] = {}
    budget_seen: dict[str, float] = {}
    budget_delta = 0.0
    sum_today_spend = sum_today_value = 0.0
    sum_today_purchase = 0
    sum_3d_spend = sum_3d_value = 0.0
    sum_3d_purchase = 0
    account_rows: dict[str, dict] = {}

    for rec in recommendations:
        action = getattr(rec, "proposed_action", "")
        if getattr(rec, "management", "自有") == "MAI" and not _mai_notable(rec):
            continue  # MAI 不值得对照的条目不写表，也不计入摘要
        if getattr(rec, "management", "自有") == "MAI" and action in ADJUST_ACTIONS:
            mai_rows += 1
            v = getattr(rec, "mai_verdict", "") or "未对照"
            mai_verdicts[v] = mai_verdicts.get(v, 0) + 1
        elif getattr(rec, "management", "自有") != "MAI":
            own_rows += 1
        if action in INCREASE_ACTIONS:
            increase += 1
        elif action in DECREASE_ACTIONS:
            decrease += 1
        else:
            no_change += 1

        cur = _f(getattr(rec, "current_budget", "0"))
        nb = _f(getattr(rec, "proposed_new_budget", "0"))
        res = getattr(rec, "budget_resource", "") or getattr(rec, "campaign_id", "")
        # 口径外渠道（Demand Gen / Video / Display 等上层中层广告）一期不调价，
        # 其预算、花费、转化不计入整体 ROAS 汇总与 cap，只留痕观察。
        in_scope = getattr(rec, "within_scope", True)
        if in_scope:
            budget_seen[res] = cur  # 共享预算去重，当前预算只计一次
            budget_delta += (nb if nb else cur) - cur

            aid = getattr(rec, "account_id", "") or ""
            if aid and aid not in account_rows:
                account_rows[aid] = {
                    "name": getattr(rec, "account_name", aid),
                    "today_spend": getattr(rec, "today_spend", "N/A"),
                    "today_purchase": getattr(rec, "today_purchase", "N/A"),
                    "today_value": getattr(rec, "today_purchase_value", "N/A"),
                    "today_roas": getattr(rec, "today_roas", None),
                    "spend": getattr(rec, "last_3d_spend", "N/A"),
                    "purchase": getattr(rec, "last_3d_purchase", "N/A"),
                    "value": getattr(rec, "last_3d_purchase_value", "N/A"),
                    "roas": getattr(rec, "last_3d_roas", None),
                }

            sum_today_spend += _f(getattr(rec, "today_spend", "0"))
            sum_today_value += _f(getattr(rec, "today_purchase_value", "0"))
            sum_today_purchase += int(_f(getattr(rec, "today_purchase", "0")))
            sum_3d_spend += _f(getattr(rec, "last_3d_spend", "0"))
            sum_3d_value += _f(getattr(rec, "last_3d_purchase_value", "0"))
            sum_3d_purchase += int(_f(getattr(rec, "last_3d_purchase", "0")))

    def roas_txt(v) -> str:
        return f"{_f(v):.2f}" if v not in (None, "N/A", "") else "N/A"

    target_roas = 1.2
    try:
        import pathlib

        cfg_path = pathlib.Path(__file__).resolve().parents[1] / "skills" / "google_budget_manager" / "config.json"
        target_roas = float(json.loads(cfg_path.read_text(encoding="utf-8")).get("target_roas_nonbrand", 1.2))
    except Exception:
        pass

    today_roas = sum_today_value / sum_today_spend if sum_today_spend > 0 else 0
    d3_roas = sum_3d_value / sum_3d_spend if sum_3d_spend > 0 else 0
    today_status = "达标" if sum_today_spend > 0 and today_roas >= target_roas else ("N/A" if sum_today_spend <= 0 else "未达标")
    d3_status = "达标" if sum_3d_spend > 0 and d3_roas >= target_roas else ("N/A" if sum_3d_spend <= 0 else "未达标")

    acct_lines = []
    for row in account_rows.values():
        acct_lines.append(
            f"- {row['name']}：当日 ${_f(row['today_spend']):.0f}/{int(_f(row['today_purchase']))}单/{roas_txt(row['today_roas'])} ｜ "
            f"近3天 ${_f(row['spend']):.0f}/{int(_f(row['purchase']))}单/{roas_txt(row['roas'])}"
        )

    total_current = sum(budget_seen.values())
    total_new = total_current + budget_delta
    budget_change = ((total_new - total_current) / total_current * 100) if total_current > 0 else 0
    message = (
        f"**本次扫描结果（Google）**\n"
        f"放量 {increase} 条 | 控量 {decrease} 条 | 不变 {no_change} 条\n"
        f"自有待审批 {own_rows} 条 ｜ MAI 仅核对 {mai_rows} 条"
        + (f"（{'，'.join(f'{k} {v}' for k, v in mai_verdicts.items())}）" if mai_verdicts else "")
        + "\n\n"
        f"**整体表现**\n"
        f"- 当日：花费 ${sum_today_spend:.0f} | 购买 {sum_today_purchase} 单 | ROAS {roas_txt(today_roas) if sum_today_spend > 0 else 'N/A'} | {today_status}\n"
        f"- 近3天：花费 ${sum_3d_spend:.0f} | 购买 {sum_3d_purchase} 单 | ROAS {roas_txt(d3_roas) if sum_3d_spend > 0 else 'N/A'} | {d3_status}（目标 {target_roas:.2f}）\n\n"
        f"**分账户**\n"
        + ("\n".join(acct_lines) if acct_lines else "暂无账户数据")
        + f"\n\n**预算概况**\n"
        f"当前总预算 ${total_current:.0f} → 建议总预算 ${total_new:.0f}（{budget_change:+.1f}%）；总预算cap $3,500（两账户合计）"
    )

    card = {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": "📊 Google 影子扫描完成"}, "template": "orange"},
        "elements": [
            {"tag": "div", "text": {"tag": "lark_md", "content": message}},
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "去多维表格查看"},
                        "type": "primary",
                        "url": f"https://feishu.cn/base/{BASE_TOKEN}",
                    }
                ],
            },
        ],
    }

    token = get_tenant_token()
    res = requests.post(
        "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=open_id",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json={"receive_id": USER_OPEN_ID, "msg_type": "interactive", "content": json.dumps(card)},
        timeout=15,
    ).json()
    if res.get("code") == 0:
        print(f"Google approval notification sent: {written_count} recommendations")
    else:
        print(f"Failed to send Google notification: {res}")
