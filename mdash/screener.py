"""A 股选股引擎（纯静态产物）：新浪全市场快照 + 同花顺异动榜 + 财报/分红缓存 + 板块轮动联动。

刻意避开东方财富 push2 行情接口（CI 与本机易限流）：
  - 实时行情/估值（PE/PB/市值/换手/成交额）：新浪 Market_Center（并发分页，~3-6 秒）
  - 技术异动信号（半年新高/连涨/持续放量/量价齐升）：同花顺选股榜（经 akshare）
  - 财务质量与红利（ROE/净利同比/行业/股息率）：东财 datacenter（非 push2，磁盘缓存 7 天）
  - 主线轮动联动：复用 rotation.py 的申万 31 行业四象限（领先/改善/转弱/落后）

输出 output/screener.json 和 output/screener_data.js（兼容 file:// 双击与线上静态托管）。
仅供研究，不构成投资建议。
"""
from __future__ import annotations

import json
import math
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import pandas as pd
import requests

from .config import CACHE_DIR, bj_now, bj_ts

SINA_COUNT_URL = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeStockCount"
SINA_LIST_URL = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData"
SINA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36",
    "Referer": "https://vip.stock.finance.sina.com.cn/mkt/",
}

# 东方财富 / 同花顺二级行业名 → 申万一级行业名（关键词兜底映射，用于继承板块轮动四象限）
IND_TO_SW_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("电子", ("半导体", "芯片", "消费电子", "光学光电子", "元件", "电子", "集成电路", "面板", "PCB")),
    ("计算机", ("软件", "IT服务", "计算机", "互联网", "云计算", "信创", "安防")),
    ("通信", ("通信", "电信", "光模块", "网络设备")),
    ("传媒", ("游戏", "影视", "传媒", "出版", "广告", "广电", "文化")),
    ("国防军工", ("军工", "航天", "航空装备", "航海装备", "船舶", "国防")),
    ("电力设备", ("光伏", "风电", "电池", "储能", "电网", "电源", "电机", "电力设备", "电气")),
    ("机械设备", ("机械", "机器人", "机床", "仪器仪表", "自动化", "通用设备", "专用设备", "轨交")),
    ("汽车", ("汽车", "摩托", "交运设备")),
    ("有色金属", ("有色", "贵金属", "黄金", "小金属", "工业金属", "能源金属", "稀土", "铜", "铝")),
    ("煤炭", ("煤炭", "焦炭")),
    ("石油石化", ("石油", "油服", "炼化", "燃气", "石化", "油气")),
    ("基础化工", ("化工", "化肥", "农药", "化纤", "塑料", "橡胶", "化学制品", "化学原料", "非金属材料")),
    ("钢铁", ("钢铁", "特钢", "冶钢")),
    ("建筑材料", ("水泥", "玻璃", "建材", "装修建材", "建筑材料")),
    ("食品饮料", ("白酒", "食品", "饮料", "乳品", "酿酒", "调味", "休闲食品", "啤酒")),
    ("家用电器", ("家电", "白色家电", "黑色家电", "小家电", "厨卫电器", "照明")),
    ("美容护理", ("美容", "化妆品", "个护", "医美")),
    ("商贸零售", ("零售", "百货", "商业", "贸易", "电商", "珠宝")),
    ("社会服务", ("旅游", "酒店", "餐饮", "教育", "景区", "专业服务", "体育")),
    ("纺织服饰", ("纺织", "服装", "服饰", "鞋帽")),
    ("轻工制造", ("造纸", "家居", "包装", "文娱", "轻工")),
    ("农林牧渔", ("农业", "养殖", "种植", "饲料", "渔业", "林业", "农林", "畜牧", "动物保健")),
    ("医药生物", ("医药", "制药", "医疗", "中药", "生物制品", "生物", "器械", "疫苗", "CXO")),
    ("银行", ("银行",)),
    ("非银金融", ("证券", "保险", "券商", "多元金融", "信托", "期货")),
    ("房地产", ("房地产", "地产", "物业", "园区开发")),
    ("公用事业", ("电力", "水电", "火电", "核电", "公用", "水务", "供热")),
    ("交通运输", ("航运", "港口", "航空机场", "机场", "物流", "快递", "铁路", "公路", "公交", "交通")),
    ("建筑装饰", ("建筑", "工程", "基建", "装饰", "园林")),
    ("环保", ("环保", "环境治理", "固废")),
    ("综合", ("综合",)),
]


def _f(v: Any) -> float | None:
    if v is None:
        return None
    try:
        x = float(v)
        return None if (math.isnan(x) or math.isinf(x)) else x
    except (TypeError, ValueError):
        return None


def _market_of(code: str, symbol: str = "") -> str:
    if symbol.startswith("bj") or code.startswith(("8", "4", "92")):
        return "北交"
    if code.startswith("688"):
        return "科创"
    if code.startswith(("300", "301")):
        return "创业"
    if code.startswith("6"):
        return "沪主"
    return "深主"


def map_industry_to_sw(ind: str, sw_quads: dict[str, str]) -> tuple[str, str]:
    """把东方财富/同花顺行业名映射到申万一级行业及轮动象限。返回 (sw_name, quad)。"""
    if not ind or not sw_quads:
        return "", ""
    s = str(ind).strip()
    if s in sw_quads:
        return s, sw_quads[s]
    for sw_name, kws in IND_TO_SW_RULES:
        if sw_name in sw_quads and any(k in s for k in kws):
            return sw_name, sw_quads[sw_name]
    return "", ""


# ------------------------------------------------------------------ 1. 新浪全市场快照
def _sina_get_page(page: int, page_size: int = 100) -> list[dict]:
    last = None
    for attempt in range(3):
        try:
            r = requests.get(
                SINA_LIST_URL,
                params={
                    "page": page, "num": page_size, "sort": "symbol",
                    "asc": 1, "node": "hs_a", "symbol": "", "_s_r_a": "init",
                },
                headers=SINA_HEADERS,
                timeout=15,
            )
            r.raise_for_status()
            txt = r.text.strip()
            if not txt or txt == "null":
                return []
            data = r.json()
            return data if isinstance(data, list) else []
        except Exception as ex:
            last = ex
            time.sleep(0.6 * (attempt + 1))
    raise RuntimeError(f"新浪行情第 {page} 页失败：{last}")


def fetch_sina_spot(max_workers: int = 6) -> tuple[list[dict], str]:
    """并发抓取新浪全市场 A 股快照。返回 (股票列表, 抓取时间)。"""
    total = 5600
    try:
        rc = requests.get(SINA_COUNT_URL, params={"node": "hs_a"}, headers=SINA_HEADERS, timeout=10)
        if rc.ok:
            n = int(str(rc.json()).strip('"'))
            if n > 1000:
                total = n
    except Exception:
        pass

    page_size = 100
    pages = math.ceil(total / page_size) + 1
    by_code: dict[str, dict] = {}
    errors = 0

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {pool.submit(_sina_get_page, p, page_size): p for p in range(1, pages + 1)}
        for fut in as_completed(futs):
            try:
                rows = fut.result()
            except Exception:
                errors += 1
                continue
            for r in rows:
                code = str(r.get("code", "")).strip().zfill(6)
                name = str(r.get("name", "")).strip()
                price = _f(r.get("trade"))
                if not code or not name or price is None or price <= 0:
                    continue
                symbol = str(r.get("symbol", "")).strip().lower()
                pe = _f(r.get("per"))
                pb = _f(r.get("pb"))
                mktcap = _f(r.get("mktcap"))
                nmc = _f(r.get("nmc"))
                amt = _f(r.get("amount"))
                chg = _f(r.get("changepercent"))
                to = _f(r.get("turnoverratio"))
                by_code[code] = {
                    "c": code,
                    "s": symbol,
                    "n": name,
                    "m": _market_of(code, symbol),
                    "st": 1 if ("ST" in name.upper() or "退" in name) else 0,
                    "p": round(price, 2),
                    "chg": round(chg, 2) if chg is not None else 0.0,
                    "amt": round(amt / 1e8, 2) if amt is not None else 0.0,
                    "to": round(to, 2) if to is not None else 0.0,
                    "mv": round(mktcap / 1e4, 1) if mktcap is not None else 0.0,
                    "nmv": round(nmc / 1e4, 1) if nmc is not None else 0.0,
                    "pe": round(pe, 1) if (pe is not None and pe != 0) else None,
                    "pb": round(pb, 2) if (pb is not None and pb != 0) else None,
                }
    if len(by_code) < 500:
        raise RuntimeError(f"新浪全市场快照数量异常偏少：{len(by_code)}（失败页 {errors}）")
    return list(by_code.values()), bj_ts()


# ------------------------------------------------------------------ 2. 同花顺技术异动榜
def fetch_ths_signals() -> tuple[dict[str, list[str]], dict[str, str], str, list[str]]:
    """拉取同花顺 4 类技术信号榜。返回 (code->signals, code->industry, fetched_at, errors)。"""
    import akshare as ak

    tags: dict[str, list[str]] = {}
    inds: dict[str, str] = {}
    errs: list[str] = []

    def add_tag(code: str, tag: str, ind: str = ""):
        code = str(code).strip().zfill(6)
        if not code:
            return
        lst = tags.setdefault(code, [])
        if tag not in lst:
            lst.append(tag)
        if ind and ind != "nan" and code not in inds:
            inds[code] = ind

    jobs = [
        ("半年新高", lambda: ak.stock_rank_cxg_ths(symbol="半年新高")),
        ("连涨", lambda: ak.stock_rank_lxsz_ths()),
        ("持续放量", lambda: ak.stock_rank_cxfl_ths()),
        ("量价齐升", lambda: ak.stock_rank_ljqs_ths()),
    ]
    for label, fn in jobs:
        try:
            df = fn()
            if df is None or not len(df):
                continue
            code_col = "股票代码" if "股票代码" in df.columns else df.columns[1]
            ind_col = "所属行业" if "所属行业" in df.columns else None
            for _, row in df.iterrows():
                ind_val = str(row[ind_col]).strip() if ind_col and pd.notna(row[ind_col]) else ""
                add_tag(row[code_col], label, ind_val)
        except Exception as ex:
            errs.append(f"同花顺{label}：{type(ex).__name__} {str(ex)[:100]}")
    return tags, inds, bj_ts(), errs


# ------------------------------------------------------------------ 3. 财报 ROE 与分红股息率（7 天缓存）
def _candidate_yjbb_dates() -> list[str]:
    """按当前北京日期倒推最近几个季报期（确保优先取已披露完整的主流报告期）。"""
    today = bj_now().date()
    y = today.year
    cands = []
    for yr in (y, y - 1, y - 2):
        for md in ("1231", "0930", "0630", "0331"):
            d = f"{yr}{md}"
            if d <= today.strftime("%Y%m%d"):
                cands.append(d)
    return cands[:6]


def _candidate_fhps_dates() -> list[str]:
    today = bj_now().date()
    y = today.year
    return [f"{y - 1}1231", f"{y}0630", f"{y - 2}1231"]


def fetch_fundamentals(max_age_days: int = 7) -> tuple[dict[str, dict], dict, list[str]]:
    """拉取全市场最新季报（ROE/净利同比/所处行业）与年度分红（股息率），磁盘缓存 7 天。"""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE_DIR / "screener_fin.json"
    if cache_file.exists() and (time.time() - cache_file.stat().st_mtime) < max_age_days * 86400:
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if cached.get("data"):
                meta = {k: cached.get(k, "") for k in ("fetched_at", "yjbb_period", "fhps_period")}
                if not meta["fetched_at"]:
                    meta["fetched_at"] = bj_ts(cache_file.stat().st_mtime)
                return cached["data"], meta, []
        except Exception:
            pass

    import akshare as ak

    data: dict[str, dict] = {}
    meta = {"fetched_at": bj_ts(), "yjbb_period": "", "fhps_period": ""}
    errs: list[str] = []

    # 业绩报表：ROE / 净利同比 / 所处行业
    for d in _candidate_yjbb_dates():
        try:
            df = ak.stock_yjbb_em(date=d)
            if df is not None and len(df) >= 2000:
                meta["yjbb_period"] = d
                for _, r in df.iterrows():
                    code = str(r.get("股票代码", "")).strip().zfill(6)
                    if not code:
                        continue
                    roe = _f(r.get("净资产收益率"))
                    g = _f(r.get("净利润-同比增长"))
                    ind = str(r.get("所处行业", "")).strip() if pd.notna(r.get("所处行业")) else ""
                    rec = data.setdefault(code, {})
                    if roe is not None:
                        rec["roe"] = round(roe, 2)
                    if g is not None:
                        rec["g"] = round(max(-999.0, min(9999.0, g)), 1)
                    if ind and ind != "nan":
                        rec["ind"] = ind
                break
        except Exception as ex:
            errs.append(f"业绩报表({d})：{type(ex).__name__} {str(ex)[:90]}")
            continue

    # 分红配送：股息率（原值可能为小数如 0.0213，自动检测单位转百分比）
    for d in _candidate_fhps_dates():
        try:
            df = ak.stock_fhps_em(date=d)
            if df is not None and len(df) >= 1500 and "现金分红-股息率" in df.columns:
                meta["fhps_period"] = d
                vals = pd.to_numeric(df["现金分红-股息率"], errors="coerce").dropna()
                vals = vals[vals > 0]
                scale = 100.0 if (len(vals) and float(vals.median()) < 0.5) else 1.0
                for _, r in df.iterrows():
                    code = str(r.get("代码", "")).strip().zfill(6)
                    dv = _f(r.get("现金分红-股息率"))
                    if code and dv is not None and dv > 0:
                        data.setdefault(code, {})["div"] = round(dv * scale, 2)
                break
        except Exception as ex:
            errs.append(f"分红数据({d})：{type(ex).__name__} {str(ex)[:90]}")
            continue

    if data:
        meta["fetched_at"] = bj_ts()
        cache_file.write_text(json.dumps({**meta, "data": data}, ensure_ascii=False), encoding="utf-8")
        errs = []  # 成功拿到有效数据就清掉试探期产生的中间报错
    elif cache_file.exists():
        # 网络失败时兜底使用旧缓存
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            meta = {k: cached.get(k, "") for k in ("fetched_at", "yjbb_period", "fhps_period")}
            return cached.get("data", {}), meta, errs
        except Exception:
            pass
    return data, meta, errs


# ------------------------------------------------------------------ 4. 多因子综合打分
def _pct_ranks(values: list[float | None], higher_better: bool = True) -> list[float | None]:
    """对非 None 值算 0-100 百分位排名；None 保持 None。"""
    valid = [(i, v) for i, v in enumerate(values) if v is not None]
    out: list[float | None] = [None] * len(values)
    if not valid:
        return out
    valid.sort(key=lambda x: x[1], reverse=not higher_better)
    n = len(valid)
    denom = max(1, n - 1)
    for rank, (idx, _) in enumerate(valid):
        out[idx] = rank / denom * 100.0
    return out


def score_stocks(stocks: list[dict]) -> list[dict]:
    """给全市场股票打 0-100 综合分（规则完全透明，不含黑盒预测）：
      价值 30%（PE/PB 合理低估）+ 质量 25%（ROE + 净利增速）+ 红利 15%（股息率）+ 动量/主线 30%（技术信号 + 板块轮动）。
    """
    pe_in = [s["pe"] if (not s.get("st") and s.get("pe") is not None and 0 < s["pe"] <= 120) else None for s in stocks]
    pb_in = [s["pb"] if (not s.get("st") and s.get("pb") is not None and 0 < s["pb"] <= 20) else None for s in stocks]
    roe_in = [s.get("roe") if (not s.get("st") and s.get("roe") is not None) else None for s in stocks]
    div_in = [s.get("div") if (not s.get("st") and s.get("div") is not None and s["div"] > 0) else None for s in stocks]

    pe_r = _pct_ranks(pe_in, higher_better=False)
    pb_r = _pct_ranks(pb_in, higher_better=False)
    roe_r = _pct_ranks(roe_in, higher_better=True)
    div_r = _pct_ranks(div_in, higher_better=True)

    sig_bonus = {
        "半年新高": 18,
        "量价齐升": 14,
        "持续放量": 12,
        "连涨": 12,
        "涨停": 8,
    }

    for i, s in enumerate(stocks):
        # 1) 价值分
        vp = [x for x in (pe_r[i], pb_r[i]) if x is not None]
        val_sc = sum(vp) / len(vp) if vp else 20.0
        # 2) 质量分
        q_sc = roe_r[i] if roe_r[i] is not None else 30.0
        g = s.get("g")
        if g is not None:
            q_sc = min(100.0, max(0.0, q_sc + (10.0 if g >= 30 else 5.0 if g > 0 else -10.0 if g < -20 else 0.0)))
        # 3) 红利分
        d_sc = (25.0 + 0.75 * div_r[i]) if div_r[i] is not None else 20.0
        # 4) 动量与主线分
        m_sc = 30.0
        quad = s.get("q", "")
        if quad == "领先":
            m_sc += 20.0
        elif quad == "改善":
            m_sc += 14.0
        elif quad == "转弱":
            m_sc -= 5.0
        for tg in s.get("sig", []):
            m_sc += sig_bonus.get(tg, 0)
        if 1.5 <= s.get("to", 0) <= 15.0 and s.get("chg", 0) > 0:
            m_sc += 6.0
        m_sc = min(100.0, max(0.0, m_sc))

        total = 0.30 * val_sc + 0.25 * q_sc + 0.15 * d_sc + 0.30 * m_sc
        if s.get("st"):
            total = min(total * 0.5, 35.0)
        s["sc"] = round(total, 1)

    stocks.sort(key=lambda x: (-x["sc"], -x.get("amt", 0)))
    return stocks


# ------------------------------------------------------------------ 5. 总入口与落盘
def build_screener(rotation: dict | None = None, zt: pd.DataFrame | None = None) -> tuple[dict, list[str]]:
    """拉取、合并并计算全市场选股快照。返回 (screener_dict, errors)。"""
    errors: list[str] = []
    stocks, spot_ts = fetch_sina_spot()
    ths_tags, ths_inds, sig_ts, sig_errs = fetch_ths_signals()
    errors.extend(sig_errs)
    fin_data, fin_meta, fin_errs = fetch_fundamentals()
    errors.extend(fin_errs)

    # 涨停池合并
    zt_info: dict[str, tuple[int, str]] = {}
    if zt is not None and len(zt):
        code_col = "代码" if "代码" in zt.columns else None
        if code_col:
            for _, r in zt.iterrows():
                c = str(r[code_col]).strip().zfill(6)
                lb = int(_f(r.get("连板数")) or 1)
                ind = str(r.get("所属行业", "")).strip() if pd.notna(r.get("所属行业")) else ""
                zt_info[c] = (lb, ind)

    # 申万行业轮动四象限
    sw_quads: dict[str, str] = {}
    if rotation and "table" in rotation:
        sw_quads = {str(idx): str(row.quad) for idx, row in rotation["table"].iterrows()}

    industries_set: set[str] = set()
    for s in stocks:
        c = s["c"]
        f = fin_data.get(c, {})
        if "roe" in f:
            s["roe"] = f["roe"]
        if "g" in f:
            s["g"] = f["g"]
        if "div" in f:
            s["div"] = f["div"]

        # 行业优先级：财报所处行业 → 同花顺行业 → 涨停池行业
        ind = f.get("ind") or ths_inds.get(c) or (zt_info[c][1] if c in zt_info else "")
        s["ind"] = ind
        if ind:
            industries_set.add(ind)

        sw_name, quad = map_industry_to_sw(ind, sw_quads)
        s["sw"] = sw_name
        s["q"] = quad

        sigs = list(ths_tags.get(c, []))
        if c in zt_info:
            lb = zt_info[c][0]
            sigs.append("涨停")
            if lb >= 2:
                s["lb"] = lb
        s["sig"] = sigs

    score_stocks(stocks)
    analyzed_at = bj_ts()

    # 统计摘要（用于 00 今日定调 与 07 选股头部）
    non_st = [s for s in stocks if not s["st"]]
    n_high = sum(1 for s in non_st if "半年新高" in s["sig"])
    n_vol = sum(1 for s in non_st if "持续放量" in s["sig"] or "量价齐升" in s["sig"])
    n_main = sum(1 for s in non_st if s["q"] in ("领先", "改善") and s["sig"])
    n_val = sum(1 for s in non_st if s.get("pe") and 0 < s["pe"] <= 20 and s.get("pb") and 0 < s["pb"] <= 2.5
                and (s.get("div") or 0) >= 3.0 and (s.get("roe") or 0) >= 8.0)

    top_main = [s["n"] for s in non_st if s["q"] in ("领先", "改善") and s["sig"]][:4]
    verdict = "主线活跃" if n_main >= 60 else ("结构活跃" if n_high >= 50 or n_vol >= 200 else "低估为主")
    takeaway = (
        f"全市场覆盖 {len(stocks)} 只（去 ST {len(non_st)} 只）：半年新高 {n_high} 只，放量/量价齐升 {n_vol} 只，"
        f"低估高股息（PE≤20、PB≤2.5、股息≥3%、ROE≥8%）{n_val} 只，主线强势 {n_main} 只"
        + (f"（如 {'、'.join(top_main)}）" if top_main else "") + "。"
    )

    payload = {
        "fetched_at": spot_ts,
        "signals_fetched_at": sig_ts,
        "fin_fetched_at": fin_meta.get("fetched_at", ""),
        "yjbb_period": fin_meta.get("yjbb_period", ""),
        "fhps_period": fin_meta.get("fhps_period", ""),
        "analyzed_at": analyzed_at,
        "count": len(stocks),
        "summary": {
            "total": len(stocks),
            "non_st": len(non_st),
            "high": n_high,
            "vol": n_vol,
            "main": n_main,
            "val": n_val,
        },
        "verdict": verdict,
        "takeaway": takeaway,
        "industries": sorted(industries_set),
        "stocks": stocks,
    }
    return payload, errors


def write_outputs(payload: dict, out_dir: Path) -> None:
    """写出 output/screener.json 和 output/screener_data.js（供静态页面无 CORS 加载）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    (out_dir / "screener.json").write_text(raw, encoding="utf-8")
    (out_dir / "screener_data.js").write_text(f"window.__SCREENER__={raw};\n", encoding="utf-8")
