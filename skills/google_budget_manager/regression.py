"""延迟回归系数：把「延迟系数看板」的实测读数折算成各窗口的达标系数。

背景：Google 转化有回归延迟，D1（当天）读数天然低于 D7/D14。若所有窗口都拿同一个
7 天目标去比，当天几乎永远"不达标"，而长期又可能透支。这里用看板里同一天的各延迟天数
读数做归一：

    窗口门槛(门槛_n) = 7天目标 × 读数(Dn) / 读数(D7)

含义：把窗口 n 的实测 ROAS 折算成「7 天口径」的等效 ROAS 再和 1.35 比。
取最近 N 个日期（默认 7 天，样本数 ≥ 2）的中位数，避免单日噪声。

数据源：飞书 Base「延迟系数看板」tblpTQJfTThfcrPe，每行一个延迟天数（当天(D1)…D60），
列为「日期 读数 / 日期 样本数」。读不到时回落到 config 里的静态系数，不阻断扫描。
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from statistics import median
from typing import Any

import requests

SKILL_DIR = Path(__file__).resolve().parent
CACHE_PATH = SKILL_DIR / "delay_factors_cache.json"

BASE_TOKEN = os.environ.get("FEISHU_BASE_TOKEN", "TivqbYjK9a2DRbsfVs7cdlo9nJg")
DELAY_TABLE_ID = os.environ.get("FEISHU_DELAY_TABLE_ID", "tblpTQJfTThfcrPe")

DEFAULT_LOOKBACK_DAYS = 7
MIN_SAMPLES = 2

# 需要哪些延迟天数的读数（键 = 看板行的「延迟天数」文本）
NEEDED_ROWS = {"today": "当天(D1)", "d3": "D3", "d7": "D7", "d14": "D14"}


def _tenant_token() -> str:
    r = requests.post(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        json={"app_id": os.environ["FEISHU_APP_ID"], "app_secret": os.environ["FEISHU_APP_SECRET"]},
        timeout=10,
    )
    r.raise_for_status()
    return r.json()["tenant_access_token"]


def _cell_text(v) -> str:
    if isinstance(v, list):
        return "".join(str(x.get("text") or x.get("name") or "") if isinstance(x, dict) else str(x) for x in v).strip()
    if isinstance(v, dict):
        return str(v.get("text") or v.get("name") or "").strip()
    return str(v or "").strip()


def _num(v) -> float | None:
    try:
        if v in (None, "", "N/A"):
            return None
        if isinstance(v, list):
            v = v[0] if v else None
        return float(v)
    except (TypeError, ValueError):
        return None


def _fetch_rows() -> list[dict[str, Any]]:
    headers = {"Authorization": f"Bearer {_tenant_token()}"}
    url = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{BASE_TOKEN}/tables/{DELAY_TABLE_ID}/records"
    rows: list[dict[str, Any]] = []
    page_token = ""
    while True:
        params = {"page_size": 100}
        if page_token:
            params["page_token"] = page_token
        d = requests.get(url, headers=headers, params=params, timeout=20).json()
        if d.get("code") != 0:
            raise RuntimeError(f"读延迟系数看板失败: {d}")
        data = d.get("data", {}) or {}
        rows.extend(data.get("items", []) or [])
        page_token = data.get("page_token", "") or ""
        if not data.get("has_more"):
            break
    return rows


def compute_readings(rows: list[dict[str, Any]], lookback_days: int = DEFAULT_LOOKBACK_DAYS,
                     min_samples: int = MIN_SAMPLES) -> dict[str, Any]:
    """从看板原始记录算出各延迟天数的中位读数（只取最近 lookback_days 个日期）。"""
    dates: set[str] = set()
    for it in rows:
        for k in (it.get("fields", {}) or {}):
            if k.endswith("读数"):
                dates.add(k[: -len(" 读数")].strip())
    dates = sorted(dates)[-lookback_days:] if dates else []

    readings: dict[str, float] = {}
    used_dates: list[str] = []
    for key, row_name in NEEDED_ROWS.items():
        it = next((r for r in rows if _cell_text((r.get("fields", {}) or {}).get("延迟天数")) == row_name), None)
        if it is None:
            continue
        f = it.get("fields", {}) or {}
        vals: list[float] = []
        for d in dates:
            reading = _num(f.get(f"{d} 读数"))
            samples = _num(f.get(f"{d} 样本数"))
            if reading is None:
                continue
            if samples is not None and samples < min_samples:
                continue
            vals.append(reading)
        if vals:
            readings[key] = round(median(vals), 4)
            if key == "today":
                used_dates = [d for d in dates if _num(f.get(f"{d} 读数")) is not None]

    # 单调化：延迟越久读数只会越高（D1 ≤ D3 ≤ D7 ≤ D14）。中位数会因日期样本差异出现
    # 倒挂（实测 D1 0.835 > D3 0.827），取累积最大值修正，保证当天门槛永远不高于 3 天门槛。
    running: float | None = None
    for key in ("today", "d3", "d7", "d14"):
        if key not in readings:
            continue
        readings[key] = max(readings[key], running) if running is not None else readings[key]
        running = readings[key]
    return {"readings": readings, "dates": used_dates, "lookback_days": lookback_days, "min_samples": min_samples}


def factors_from_readings(readings: dict[str, float]) -> dict[str, float]:
    """窗口系数 = 读数(Dn) / 读数(D7)；缺 D7 时回退 1.0。"""
    d7 = readings.get("d7") or 1.0
    out: dict[str, float] = {}
    for key in ("today", "d3", "d7", "d14"):
        val = readings.get(key)
        out[key] = round((val / d7) if val else 1.0, 4)
    return out


def refresh_cache(lookback_days: int = DEFAULT_LOOKBACK_DAYS) -> dict[str, Any]:
    """拉看板 → 算中位读数 → 写本地缓存（供扫描/日报共用）。"""
    rows = _fetch_rows()
    calc = compute_readings(rows, lookback_days=lookback_days)
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_table": DELAY_TABLE_ID,
        "source": "飞书·延迟系数看板",
        **calc,
        "factors": factors_from_readings(calc["readings"]),
    }
    CACHE_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def load_factors(max_age_days: int = 3) -> dict[str, Any]:
    """读缓存系数；缓存过旧/缺失时返回静态回退（不阻断扫描）。"""
    try:
        payload = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        ts = datetime.fromisoformat(payload["generated_at"])
        age = (datetime.now(timezone.utc) - ts).total_seconds() / 86400
        if age <= max_age_days and payload.get("factors"):
            payload["age_days"] = round(age, 2)
            payload["stale"] = False
            return payload
        payload["stale"] = True
        payload["age_days"] = round(age, 2)
        return payload
    except Exception:
        return {
            "stale": True,
            "age_days": None,
            "readings": {},
            "factors": {"today": 1 / 1.44, "d3": 1.3 / 1.44, "d7": 1.0, "d14": 1.6 / 1.44},
            "source": "static_fallback",
        }


def decimal_factors(factors: dict[str, float] | None = None) -> dict[str, Decimal]:
    f = factors or load_factors()["factors"]
    return {k: Decimal(str(v)) for k, v in f.items()}
