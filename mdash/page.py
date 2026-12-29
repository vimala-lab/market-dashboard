"""v3 看板页面：按「定调 → 外部 → 资金 → 盘面 → 结构 → 事件 → 聪明钱 → 选股」8 板块分页组织。

特性：
  1. 每条信息（从今日定调到各板块与事件）均标注抓取时间与分析时间（北京时间）；
  2. 8 板块分页展示，支持移动端左滑/右滑切页、桌面端键盘 ←/→ 与点击跳转；
  3. 内建「07 选股」静态零延迟交互工作台（5 套预设策略 + 多维筛选 + 排序 + CSV 导出）。
"""
from __future__ import annotations

import html
import json
import os
from datetime import datetime, timedelta

from . import charts, fetch, news, screener, story
from .config import DISCLAIMER, FUNDS_13F, OUTPUT_DIR, THEME as T, TOP_N_13F, bj_ts

e = html.escape

# 新闻主题 → 传导到哪一节。页面上按"本期新闻强度"动态排序。
THEMES = [
    ("宏观政策", {"货币政策", "财政政策", "顶层政策"}, "资金面、大盘", "s2"),
    ("监管与托底资金", {"监管", "托市资金", "资本市场制度", "市场异动"}, "盘面情绪", "s3"),
    ("中美与地缘", {"中美与出口管制", "贸易与制裁", "地缘", "汇率"}, "外部环境", "s1"),
    ("美联储与海外数据", {"美联储", "利率决议", "宏观数据"}, "外部环境、资金面", "s1"),
    ("产业与科技催化", {"产业政策", "科技", "行业景气"}, "板块轮动", "s4"),
    ("公司事件", {"个股风险", "并购重组", "业绩", "回购增持", "减持"}, "个股", "s4"),
]

SECTIONS = [  # id, 编号, 标题, 要回答的问题, 判断/时间戳键
    ("s0", "00", "今日定调", "市场现在是冷还是热？", "定调"),
    ("s1", "01", "外部环境", "海外给 A 股的是顺风还是逆风？", "外部"),
    ("s2", "02", "资金面", "钱从哪里来，松还是紧？", "资金"),
    ("s3", "03", "A 股盘面", "市场今天怎么走的？", "盘面"),
    ("s4", "04", "板块结构", "钱去了哪里？", "结构"),
    ("s5", "05", "事件驱动", "为什么会这样动？", "事件"),
    ("s6", "06", "聪明钱", "长线资金在买什么、卖什么？", "聪明钱"),
    ("s7", "07", "选股", "全市场怎么快速筛出好标的？", "选股"),
]


def _short_ts(ts_str: str) -> str:
    """'2026-12-08 08:15:30' -> '12-08 08:15'；短日期原样返回。"""
    s = (ts_str or "").strip()
    if len(s) >= 16 and s[4] == "-":
        return s[5:16]
    return s or "—"


def _full_min(ts_str: str) -> str:
    s = (ts_str or "").strip()
    return s[:16] if len(s) >= 16 else (s or "—")


def _ts_badge(fetched: str, analyzed: str, pub: str = "") -> str:
    parts, tips = [], []
    if pub:
        parts.append(f"发布 {_short_ts(pub)}")
        tips.append(f"发布：{pub}")
    parts.append(f"抓取 {_short_ts(fetched)}")
    parts.append(f"分析 {_short_ts(analyzed)}")
    tips.append(f"抓取：{fetched or '—'}")
    tips.append(f"分析：{analyzed or '—'}（北京时间）")
    return f"<span class='ts-tag' title='{e(' ｜ '.join(tips))}'>{' · '.join(parts)}</span>"


def _pct_str(s, mode="pct", days=30, unit=""):
    c = story.chg(s, days, "pct" if mode == "pct" else "abs")
    if mode == "pct":
        return f"一月 {c:+.1f}%"
    if mode == "bp":
        return f"一月 {int(round(c * 100)):+d}bp"
    if mode == "bp_raw":
        return f"一月 {int(round(c)):+d}bp"
    return f"一月 {c:+.2f}{unit}"


def _table(headers, rows) -> str:
    th = "".join(f"<th>{e(h)}</th>" for h in headers)
    tr = "".join("<tr>" + "".join(f"<td>{e(str(c))}</td>" for c in r) + "</tr>" for r in rows)
    return f"<div class='tbl-wrap'><table><thead><tr>{th}</tr></thead><tbody>{tr}</tbody></table></div>"


# ------------------------------------------------------------------ 图卡
def render(snap: story.Snapshot, do_13f: bool) -> dict:
    """生成全部 PNG，返回 {节: {"imgs": [...], "table": html, "extra": [(标题, png)]}}。"""
    S, out = snap.series, {k[0]: {"imgs": [], "table": "", "extra": []} for k in SECTIONS}
    O = OUTPUT_DIR

    def run(name, fn):
        try:
            fn()
        except Exception as ex:
            snap.errors.append(f"{name}图卡：{type(ex).__name__} {str(ex)[:140]}")
            import traceback
            traceback.print_exc()

    # 00 温度计
    def t0():
        charts.temperature_card(snap.temperature, story.level_word(snap.temperature), snap.gauges, snap.verdicts,
                                snap.asof, O / "temperature.png")
        out["s0"]["imgs"].append("temperature.png")
        out["s0"]["table"] = _table(["分组", "指标", "热度(0-100)", "当前值", "说明"],
                                    [[g["group"], g["name"], f"{g['heat']:.0f}", g["raw"], g["note"]] for g in snap.gauges])
    if snap.gauges:
        run("温度计", t0)

    # 01 外部
    def t1():
        spec = [("标普500", "标普 500", lambda v: f"{v:,.0f}", "pct"), ("纳斯达克", "纳斯达克综合", lambda v: f"{v:,.0f}", "pct"),
                ("VIX", "VIX 波动率", lambda v: f"{v:.1f}", "abs"), ("美债10Y", "美国 10 年国债", lambda v: f"{v:.2f}%", "bp"),
                ("美元指数", "美元广义指数", lambda v: f"{v:.1f}", "pct"),
                ("人民币中间价", "人民币中间价（1 美元）", lambda v: f"{v:.4f}", "pips"),
                ("中美利差", "中美 10 年利差（中−美）", lambda v: f"{v:+.0f}bp", "bp_raw"),
                ("WTI原油", "WTI 原油", lambda v: f"${v:.1f}", "pct")]
        items, rows = [], []
        for k, name, fmt, mode in spec:
            if k not in S:
                continue
            s = S[k]
            ch = (f"一月 {story.chg(s, mode='abs') * 10000:+.0f} 点" if mode == "pips" else _pct_str(s, mode))
            items.append({"s": s, "name": name, "value": fmt(s.iloc[-1]), "change": ch, "zero": k == "中美利差"})
            rows.append([name, s.index[-1].strftime("%Y-%m-%d"), fmt(s.iloc[-1]), ch,
                         f"{story.pct_rank(s):.0f}", _short_ts(snap.src_fetched.get(k, ""))])
        charts.small_multiples(items, O / "external.png", "外部环境", "海外市场、美元与人民币（近一年）",
                               "单位各不相同，每格独立纵轴；右上角为较一个月前的变化",
                               "FRED（S&P、Nasdaq、CBOE、美国财政部、美联储、EIA）、中国银行、中国债券信息网（经 akshare）")
        out["s1"]["imgs"].append("external.png")
        out["s1"]["table"] = _table(["指标", "数据日期", "最新", "较一月前", "近一年分位", "抓取时间"], rows)
    run("外部环境", t1)

    # 02 资金面
    def t2():
        items, rows = [], []
        if "美联储净流动性" in S:
            s = S["美联储净流动性"] / 1e6
            items.append({"s": s, "name": "美联储净流动性（万亿美元）", "value": f"${s.iloc[-1]:.2f}T",
                          "change": f"本周 {(s.iloc[-1] - s.iloc[-2]) * 1000:+.0f}B", "days": 730})
            rows.append(["美联储净流动性", s.index[-1].strftime("%Y-%m-%d"), f"${s.iloc[-1]:.2f}T",
                         items[-1]["change"], _short_ts(snap.src_fetched.get("美联储净流动性", ""))])
        if "Shibor隔夜" in S:
            s = S["Shibor隔夜"]
            items.append({"s": s, "name": "Shibor 隔夜（%）", "value": f"{s.iloc[-1]:.3f}%", "change": _pct_str(s, "bp")})
            rows.append(["Shibor 隔夜", s.index[-1].strftime("%Y-%m-%d"), f"{s.iloc[-1]:.3f}%",
                         items[-1]["change"], _short_ts(snap.src_fetched.get("Shibor隔夜", ""))])
        if "融资余额" in S:
            s = S["融资余额"] / 1e12
            c5 = (s.iloc[-1] - s.iloc[-6]) * 1e4 if len(s) > 6 else 0
            items.append({"s": s, "name": "上交所融资余额（万亿元）", "value": f"{s.iloc[-1]:.3f}",
                          "change": f"5 日 {c5:+.0f} 亿"})
            rows.append(["上交所融资余额", s.index[-1].strftime("%Y-%m-%d"), f"{s.iloc[-1]:.3f} 万亿",
                         items[-1]["change"], _short_ts(snap.src_fetched.get("融资余额", ""))])
        charts.small_multiples(items, O / "liquidity.png", "资金面", "全球美元流动性 → 国内资金利率 → 杠杆资金",
                               "从外到内三层：美联储净流动性 = 总资产 − TGA − 逆回购", "FRED / 美联储 H.4.1、中国外汇交易中心、上交所（经 akshare）",
                               grid=(1, 3), height=5.0)
        out["s2"]["imgs"].append("liquidity.png")
        out["s2"]["table"] = _table(["指标", "数据日期", "最新", "变化", "抓取时间"], rows)
        if snap.h41 is not None:
            charts.fed_liquidity_card(snap.h41, O / "fed_h41.png")
            out["s2"]["extra"].append(("美联储资产负债表拆解（周度）", "fed_h41.png"))
    run("资金面", t2)

    # 03 盘面
    def t3():
        charts.cn_board_card(snap.indices, snap.breadth, snap.zt, snap.zb, snap.asof, snap.takeaways.get("盘面", ""),
                             O / "cn_board.png")
        out["s3"]["imgs"].append("cn_board.png")
        ft = _short_ts(snap.src_fetched.get("指数", ""))
        rows = [[n, df.index[-1].strftime("%Y-%m-%d"), f"{df['close'].iloc[-1]:,.2f}",
                 f"{(df['close'].iloc[-1] / df['close'].iloc[-2] - 1) * 100:+.2f}%", f"{story.pct_rank(df['close']):.0f}", ft]
                for n, df in snap.indices]
        out["s3"]["table"] = _table(["指数", "日期", "收盘", "涨跌幅", "近一年分位", "抓取时间"], rows)
    if snap.indices:
        run("A股盘面", t3)

    # 04 结构：先看轮动（多日），再看今天
    def t4r():
        charts.rotation_card(snap.rotation, O / "rotation.png")
        out["s4"]["imgs"].append("rotation.png")
    if snap.rotation:
        run("板块轮动", t4r)

    def t4():
        charts.sector_quadrant_card(snap.industries, snap.zt, O / "sectors.png")
        out["s4"]["imgs"].append("sectors.png")
        if snap.rotation:
            t = snap.rotation["table"].sort_values("ex5", ascending=False)
            out["s4"]["table"] = _table(["申万行业", "风格", "象限", "一周前", "20日超额", "5日超额", "今日", "拥挤度"],
                                        [[i, r.cluster, r.quad, r.quad_prev, f"{r.ex20:+.1f}%", f"{r.ex5:+.1f}%",
                                          f"{r.r1:+.2f}%", f"{r.crowd:.2f}"] for i, r in t.iterrows()])
        else:
            ind = snap.industries.sort_values("涨跌幅", ascending=False)
            out["s4"]["table"] = _table(["行业", "涨跌幅", "净流入(亿)", "领涨股"],
                                        [[r.板块, f"{r.涨跌幅:+.2f}%", f"{r.净流入:+.2f}", r.领涨股] for r in ind.itertuples()])
    if len(snap.industries):
        run("板块结构", t4)

    # 06 13F
    f13_times: list[str] = []
    if do_13f:
        for cik, name in FUNDS_13F:
            def t6(cik=cik, name=name):
                res = fetch.fund_13f(cik)
                if not res:
                    return
                if res.get("fetched_at"):
                    f13_times.append(res["fetched_at"])
                fn = f"13f_{cik}.png"
                charts.f13_card(name, res, TOP_N_13F, O / fn)
                (out["s6"]["imgs"] if not out["s6"]["imgs"] else out["s6"]["extra"]).append(
                    fn if not out["s6"]["imgs"] else (f"13F：{name}（{res['curr_meta']['period'][:7]}）", fn))
            run(f"13F {name}", t6)
    if f13_times:
        snap.fetched_at["聪明钱"] = max(f13_times)
        snap.analyzed_at["聪明钱"] = bj_ts()
    return out


# ------------------------------------------------------------------ 事件
def _dedupe(items: list[dict]) -> list[dict]:
    """同一事件常被财联社、东方财富各发一次：按去掉来源前缀后的标题前 14 个字去重。"""
    import re
    seen, out = set(), []
    for it in items:
        k = re.sub(r"^财联社\d+月\d+日电[，,]?", "", it["title"])
        k = re.sub(r"\W", "", k)[:14]
        if k not in seen:
            seen.add(k)
            out.append(it)
    return out


def _li(it: dict, analyzed_at: str) -> str:
    title = (f"<a href='{e(it['url'])}' target=_blank rel=noopener>{e(it['title'])}</a>" if it["url"] else e(it["title"]))
    fat = it.get("fetched_at") or ""
    meta = f"{e(it['source'])} · 发布 {e(_short_ts(it['ts']))} · 抓取 {e(_short_ts(fat))} · 分析 {e(_short_ts(analyzed_at))}"
    return f"<li><span class='lv {it['level']}'>{it['level']}</span><div><div class=nt>{title}</div><div class=nm>{meta}</div></div></li>"


def events_html(items7: list[dict], analyzed_at: str) -> tuple[str, str]:
    """items7：近 7 天所有带主题标签、分数 ≥2 的新闻。"""
    items7 = _dedupe(items7)
    cut = news._fmt(news.bj_now() - timedelta(hours=24))
    groups, used = [], set()
    for name, tags, impact, sid in THEMES:
        sel = [it for it in items7 if it["id"] not in used and tags & set(it["tags"].split(","))]
        used |= {it["id"] for it in sel}
        d1 = [it for it in sel if it["ts"] >= cut]
        strength = sum(it["score"] for it in d1[:3]) if d1 else 0.5 * sum(it["score"] for it in sel[:3])
        groups.append((strength, name, impact, sid, d1, sel))
    groups.sort(key=lambda g: -g[0])
    cols, hot, quiet = [], [], []
    for strength, name, impact, sid, d1, sel in groups:
        if d1:
            body, win = "".join(_li(it, analyzed_at) for it in d1[:8]), f"近 24 小时 {len(d1)} 条"
            hot.append(f"{name} {len(d1)}")
        elif sel:
            body = "<li class=empty>近 24 小时无，以下为近 7 天</li>" + "".join(_li(it, analyzed_at) for it in sel[:6])
            win = f"近 7 天 {len(sel)} 条"
            quiet.append(name)
        else:
            body, win = "<li class=empty>近 7 天无</li>", "近 7 天 0 条"
            quiet.append(name)
        cols.append(f"<div class=evcol><div class=evh><b>{e(name)}</b><span class=win>{win}</span>"
                    f"<a href='#{sid}' class=imp>→ 影响{e(impact)}</a></div><ul>{body}</ul></div>")
    top = groups[0][1] if groups and groups[0][0] > 0 else "无"
    lead = (f"本期新闻最集中的是「{top}」。近 24 小时：{'，'.join(hot) or '各主题均无重要新闻'}"
            + (f"；{'、'.join(quiet)}近 24 小时无新消息，显示近 7 天。" if quiet else "。")
            + "主题按本期新闻强度排序，不预设哪一类最重要。")
    return f"<div class=evgrid>{''.join(cols)}</div>", lead


def rotation_why_html(rot: dict, analyzed_at: str) -> str:
    """"为什么轮动到这里"：新轮动方向和主线行业，各配近 7 天相关新闻。"""
    from . import rotation
    rows = []
    pool = news.recent(hours=24 * 7, levels=("P0", "P1", "P2"))
    for ind, q, hits in rotation.why(rot, _dedupe(pool)):
        news_html = "".join(
            f"<div class=nt>· {e(it['title'][:70])} "
            f"<span class=nm>{e(it['source'])} · 发 {e(_short_ts(it['ts']))} · 抓 {e(_short_ts(it.get('fetched_at', '')))} · 析 {e(_short_ts(analyzed_at))}</span></div>"
            for it in hits
        ) or "<div class=nm>近 7 天新闻里没找到直接相关的消息（可能是资金面或补涨驱动）</div>"
        rows.append(f"<li><span class='qd {q}'>{q}</span><b>{e(ind)}</b><div>{news_html}</div></li>")
    if not rows:
        return ""
    return f"<div class=why><div class=evh><b>为什么轮动到这里</b><span class=win>近 7 天相关新闻（关键词匹配）</span></div><ul>{''.join(rows)}</ul></div>"


# ------------------------------------------------------------------ 07 选股工作台 HTML
def screener_html(scr: dict | None) -> str:
    if not scr or not scr.get("stocks"):
        return "<p class=note>选股数据暂未生成（可能本次运行使用了 --no-screener 或行情源暂时不可用）。</p>"
    sm = scr.get("summary", {})
    sub_ts = (
        f"行情抓取：{_full_min(scr.get('fetched_at', ''))}"
        f" ｜ 异动信号抓取：{_full_min(scr.get('signals_fetched_at', ''))}"
        f" ｜ 财报({e(scr.get('yjbb_period') or '—')})/分红({e(scr.get('fhps_period') or '—')})缓存：{_full_min(scr.get('fin_fetched_at', ''))}"
        f" ｜ 分析：{_full_min(scr.get('analyzed_at', ''))}（北京时间）"
    )
    return f"""
<div class=scr-kpis>
  <button type=button class=scr-kpi data-preset=core><span>全市场去ST</span><b>{sm.get('non_st', 0):,}</b><em>综合多因子 Top</em></button>
  <button type=button class=scr-kpi data-preset=main><span>主线强势</span><b class=c-up>{sm.get('main', 0):,}</b><em>轮动领先/改善 + 信号</em></button>
  <button type=button class=scr-kpi data-preset=value><span>低估红利</span><b class=c-acc>{sm.get('val', 0):,}</b><em>PE≤20·PB≤2.5·股息≥3%</em></button>
  <button type=button class=scr-kpi data-preset=vol><span>放量/量价齐升</span><b class=c-pos>{sm.get('vol', 0):,}</b><em>资金异动追踪</em></button>
  <button type=button class=scr-kpi data-preset=high><span>半年新高</span><b class=c-up>{sm.get('high', 0):,}</b><em>趋势突破</em></button>
</div>
<div class=scr-presets id=scr-presets>
  <button type=button class='sp active' data-preset=core>综合精选</button>
  <button type=button class=sp data-preset=main>主线强势</button>
  <button type=button class=sp data-preset=value>低估红利</button>
  <button type=button class=sp data-preset=vol>放量异动</button>
  <button type=button class=sp data-preset=high>半年新高</button>
  <button type=button class=sp data-preset=all>自由全市场</button>
</div>
<div class=scr-bar>
  <input id=scr-q type=search placeholder='搜代码 / 名称 / 行业…'>
  <select id=scr-mkt><option value=''>全部板块</option><option>沪主</option><option>深主</option><option>创业</option><option>科创</option><option>北交</option></select>
  <select id=scr-ind><option value=''>全部行业</option></select>
  <select id=scr-sig>
    <option value=''>全部信号</option>
    <option value='__MAIN__'>主线行业(领先/改善)</option>
    <option value='__VOL__'>放量或量价齐升</option>
    <option value='__ANY__'>任意技术信号</option>
    <option value='半年新高'>半年新高</option>
    <option value='量价齐升'>量价齐升</option>
    <option value='持续放量'>持续放量</option>
    <option value='连涨'>连涨</option>
    <option value='涨停'>今日涨停</option>
  </select>
  <label class=scr-num>PE≤<input id=scr-pe type=number step=1 placeholder='不限'></label>
  <label class=scr-num>PB≤<input id=scr-pb type=number step=0.5 placeholder='不限'></label>
  <label class=scr-num>市值≥<input id=scr-mv type=number step=10 placeholder='亿'></label>
  <label class=scr-num>ROE≥<input id=scr-roe type=number step=1 placeholder='%'></label>
  <label class=scr-num>股息≥<input id=scr-div type=number step=0.5 placeholder='%'></label>
  <label class=scr-chk><input id=scr-nost type=checkbox checked>排ST</label>
  <button type=button id=scr-reset class=scr-btn>重置</button>
  <button type=button id=scr-csv class=scr-btn>导出CSV</button>
</div>
<div class=scr-meta>
  <span id=scr-stat>正在加载全市场选股数据…</span>
  <span class=scr-sub>{sub_ts}</span>
</div>
<div class='tbl-wrap scr-tbl-wrap'>
  <table class=scr-tbl id=scr-tbl>
    <thead><tr>
      <th data-k=c class=al>股票</th>
      <th data-k=ind class=al>行业 / 轮动</th>
      <th data-k=p>现价</th>
      <th data-k=chg>涨跌幅</th>
      <th data-k=amt>成交额(亿)</th>
      <th data-k=to>换手%</th>
      <th data-k=mv>总市值(亿)</th>
      <th data-k=pe>PE</th>
      <th data-k=pb>PB</th>
      <th data-k=roe>ROE%</th>
      <th data-k=g>净利同比%</th>
      <th data-k=div>股息%</th>
      <th data-k=sig class=al>技术信号</th>
      <th data-k=sc class=sort-desc>综合分</th>
    </tr></thead>
    <tbody id=scr-body><tr><td colspan=14 class=scr-empty>加载中…</td></tr></tbody>
  </table>
</div>
<div class=scr-pager>
  <button type=button id=scr-prev class=scr-btn>← 上一页</button>
  <span id=scr-pinfo>第 1 / 1 页</span>
  <button type=button id=scr-next class=scr-btn>下一页 →</button>
</div>
<p class=note>打分透明规则：价值 30%（PE/PB 合理低估）+ 质量 25%（ROE + 净利同比）+ 红利 15%（股息率）+ 动量主线 30%（申万轮动象限 + 同花顺技术异动信号）。点击任意列头可排序，点击股票直达东方财富行情页。{DISCLAIMER}。</p>
"""


# ------------------------------------------------------------------ 页面
def write(snap: story.Snapshot, parts: dict, items: list[dict], items7: list[dict]) -> None:
    now_full = bj_ts()
    now = now_full[:16]
    ts = int(datetime.now().timestamp())
    temp = snap.temperature
    word = story.level_word(temp) if temp == temp else "—"
    tcol = charts.heat_color(temp) if temp == temp else T["muted"]

    # 事件驱动时间
    ev_fetched = max((it.get("fetched_at") or "" for it in items7), default="") or now_full
    ev_analyzed = now_full
    snap.fetched_at["事件"] = ev_fetched
    snap.analyzed_at["事件"] = ev_analyzed
    if "聪明钱" not in snap.fetched_at:
        snap.fetched_at["聪明钱"] = ""
    if "聪明钱" not in snap.analyzed_at:
        snap.analyzed_at["聪明钱"] = now_full

    ev_html, ev_lead = events_html(items7, ev_analyzed)
    leads = dict(snap.takeaways)
    leads["事件"] = ev_lead

    # 定调区：每节一句结论 + 判断标签 + 抓取/分析时间，点击自动切到对应板块
    pts_list = []
    for sid, _, t, _, k in SECTIONS:
        if sid in ("s0", "s6") or not k or k not in leads:
            continue
        f_ts = snap.fetched_at.get(k, "")
        a_ts = snap.analyzed_at.get(k, now_full)
        vd = snap.verdicts.get(k, "事件" if k == "事件" else "")
        pts_list.append(
            f"<li><a href='#{sid}'>{e(t)}</a><span class=vd>{e(vd)}</span>"
            f"<div><p>{e(leads[k])}</p>{_ts_badge(f_ts, a_ts)}</div></li>"
        )
    p0 = [it for it in items if it["level"] == "P0"][:2]
    for it in p0:
        pts_list.append(
            f"<li><a href='#s5'>突发事件</a><span class='vd hot'>P0</span>"
            f"<div><p>{e(it['title'])}</p>{_ts_badge(it.get('fetched_at', ''), ev_analyzed, pub=it.get('ts', ''))}</div></li>"
        )
    hero = f"<ul class=pts>{''.join(pts_list)}</ul>"

    secs, nav = [], []
    total_pages = len(SECTIONS)
    for idx, (sid, num, title, q, k) in enumerate(SECTIONS):
        p = parts.get(sid, {})
        if sid == "s0":
            content = hero + "".join(f"<img src='{f}?v={ts}' alt='{e(title)}' loading=lazy>" for f in p.get("imgs", []))
            lead = f"温度由 {len(snap.gauges)} 个指标合成：每个指标看它在自己近一年区间里的位置，再等权平均。左右滑动或点上方标签切换各板块。"
        elif sid == "s5":
            content, lead = ev_html, leads.get("事件", "")
        elif sid == "s7":
            content, lead = screener_html(snap.screener), leads.get("选股", "")
        else:
            imgs = p.get("imgs", [])
            if not imgs and sid == "s6":
                content = "<p class=note>未设置 SEC_USER_AGENT，13F 暂未启用。</p>"
            else:
                content = "".join(f"<img src='{f}?v={ts}' alt='{e(title)}' loading=lazy>" for f in imgs)
            if sid == "s4" and snap.rotation:
                pos = content.find("<img", 5)
                mid = rotation_why_html(snap.rotation, snap.analyzed_at.get("结构", now_full)) + (
                    f"<p class=lead>{e(snap.takeaways['结构今日'])}</p>" if "结构今日" in snap.takeaways else "")
                content = content[:pos] + mid + content[pos:] if pos > 0 else content + mid
            lead = leads.get(k, "") if k in leads else (
                "13F 为季度数据，最多延迟 45 天，只含美股多头；用来观察长线资金方向，不适合短线。" if sid == "s6" else ""
            )
        extra = "".join(f"<details><summary>展开：{e(t)}</summary><img src='{f}?v={ts}' alt='{e(t)}' loading=lazy></details>"
                        for t, f in p.get("extra", []))
        table = f"<details><summary>查看数据表</summary>{p['table']}</details>" if p.get("table") else ""
        verdict = f"<span class=vd>{e(snap.verdicts[k])}</span>" if k and k in snap.verdicts else ""
        sec_f = snap.fetched_at.get(k, "")
        sec_a = snap.analyzed_at.get(k, now_full)
        sec_ts = f"<div class=sec-ts>{_ts_badge(sec_f, sec_a)}</div>"
        active = " active" if idx == 0 else ""
        secs.append(
            f"<section class='page{active}' id={sid} data-idx={idx} data-title='{e(title)}'>"
            f"<div class=sh><span class=num>{num}</span><div><h2>{e(title)}{verdict}</h2>"
            f"<div class=q>{e(q)}</div>{sec_ts}</div></div>"
            f"{f'<p class=lead>{e(lead)}</p>' if lead else ''}{content}{extra}{table}</section>"
        )
        nav.append(f"<a href='#{sid}' data-idx={idx} class='tab{' active' if idx == 0 else ''}'><i>{num}</i>{e(title)}</a>")

    err = "".join(f"<li>{e(x)}</li>" for x in snap.errors)
    scr_script = f"<script defer src='screener_data.js?v={ts}'></script>" if snap.screener else ""

    js = r"""<script>
(function(){
  const pages = Array.from(document.querySelectorAll('section.page'));
  const tabs  = Array.from(document.querySelectorAll('nav a.tab'));
  const prevB = document.getElementById('pg-prev');
  const nextB = document.getElementById('pg-next');
  const infoE = document.getElementById('pg-info');
  const dotsE = document.getElementById('pg-dots');
  const stage = document.getElementById('pager-stage');
  let cur = 0;

  // 生成页码圆点
  if (dotsE) {
    dotsE.innerHTML = pages.map((p, i) => `<button type=button class='dot${i===0?' active':''}' data-idx=${i} aria-label='${p.dataset.title}'></button>`).join('');
    dotsE.addEventListener('click', ev => {
      const b = ev.target.closest('button.dot');
      if (b) goPage(Number(b.dataset.idx), true);
    });
  }

  function goPage(idx, pushHash){
    if (!pages.length) return;
    idx = Math.max(0, Math.min(pages.length - 1, idx));
    cur = idx;
    pages.forEach((p, i) => p.classList.toggle('active', i === idx));
    tabs.forEach((t, i) => {
      const on = i === idx;
      t.classList.toggle('active', on);
      if (on && t.scrollIntoView) t.scrollIntoView({behavior: 'smooth', inline: 'center', block: 'nearest'});
    });
    if (dotsE) Array.from(dotsE.children).forEach((d, i) => d.classList.toggle('active', i === idx));
    if (prevB) {
      prevB.disabled = idx === 0;
      prevB.textContent = idx > 0 ? '← ' + pages[idx - 1].dataset.title : '← 首页';
    }
    if (nextB) {
      nextB.disabled = idx === pages.length - 1;
      nextB.textContent = idx < pages.length - 1 ? pages[idx + 1].dataset.title + ' →' : '末页 →';
    }
    if (infoE) infoE.textContent = `${idx + 1} / ${pages.length} · ${pages[idx].dataset.title}`;
    if (pushHash) {
      const h = '#' + pages[idx].id;
      if (location.hash !== h) history.replaceState(null, '', h);
    }
    window.scrollTo({top: 0, behavior: 'auto'});
  }

  function goSection(id, pushHash){
    const i = pages.findIndex(p => p.id === id);
    if (i >= 0) goPage(i, pushHash);
  }
  window.goPage = goPage;
  window.goSection = goSection;

  // 拦截所有 #s0 ~ #s7 站内链接
  document.addEventListener('click', ev => {
    const a = ev.target.closest('a[href^="#s"]');
    if (!a) return;
    const id = a.getAttribute('href').slice(1);
    if (pages.some(p => p.id === id)) {
      ev.preventDefault();
      goSection(id, true);
    }
  });
  if (prevB) prevB.addEventListener('click', () => goPage(cur - 1, true));
  if (nextB) nextB.addEventListener('click', () => goPage(cur + 1, true));

  // 键盘左右键切页
  document.addEventListener('keydown', ev => {
    const tag = (document.activeElement && document.activeElement.tagName) || '';
    if (tag === 'INPUT' || tag === 'SELECT' || tag === 'TEXTAREA') return;
    if (ev.key === 'ArrowRight') goPage(cur + 1, true);
    else if (ev.key === 'ArrowLeft') goPage(cur - 1, true);
  });

  // 移动端左右滑动切页（表格横向滚动区/输入框不抢手势）
  let sx = 0, sy = 0, st = 0, blocked = false;
  function isHScrollTarget(el){
    if (!el) return false;
    if (el.closest('input,select,textarea')) return true;
    const wrap = el.closest('.tbl-wrap, nav');
    return !!(wrap && wrap.scrollWidth > wrap.clientWidth + 4);
  }
  if (stage) {
    stage.addEventListener('touchstart', ev => {
      if (ev.touches.length !== 1) { blocked = true; return; }
      blocked = isHScrollTarget(ev.target);
      sx = ev.touches[0].clientX;
      sy = ev.touches[0].clientY;
      st = Date.now();
    }, {passive: true});
    stage.addEventListener('touchend', ev => {
      if (blocked || !ev.changedTouches.length) return;
      const dx = ev.changedTouches[0].clientX - sx;
      const dy = ev.changedTouches[0].clientY - sy;
      const dt = Date.now() - st;
      if (dt < 800 && Math.abs(dx) > 55 && Math.abs(dx) > Math.abs(dy) * 1.4) {
        if (dx < 0) goPage(cur + 1, true);
        else goPage(cur - 1, true);
      }
    }, {passive: true});
  }

  window.addEventListener('hashchange', () => {
    const id = (location.hash || '#s0').slice(1);
    goSection(id, false);
  });
  goSection((location.hash || '#s0').slice(1), false);

  // ================================================================ 07 选股工作台
  function initScreener(){
    const data = window.__SCREENER__;
    const tbody = document.getElementById('scr-body');
    if (!tbody || !data || !Array.isArray(data.stocks)) return;

    const all = data.stocks;
    const $ = id => document.getElementById(id);
    const elQ = $('scr-q'), elMkt = $('scr-mkt'), elInd = $('scr-ind'), elSig = $('scr-sig');
    const elPe = $('scr-pe'), elPb = $('scr-pb'), elMv = $('scr-mv'), elRoe = $('scr-roe'), elDiv = $('scr-div');
    const elNoSt = $('scr-nost'), elStat = $('scr-stat'), elPrev = $('scr-prev'), elNext = $('scr-next'), elPinfo = $('scr-pinfo');

    // 填充行业下拉
    const inds = data.industries || [];
    elInd.innerHTML = '<option value="">全部行业</option>' + inds.map(i => `<option value="${esc(i)}">${esc(i)}</option>`).join('');

    let sortKey = 'sc', sortDir = -1, page = 1, filtered = [];
    const PAGE_SIZE = 50;

    function esc(s){ return String(s ?? '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m])); }
    function fmtNum(v, d=2, sfx=''){ return (v === null || v === undefined || Number.isNaN(v)) ? '—' : Number(v).toFixed(d) + sfx; }
    function numInput(el){ const v = parseFloat(el.value); return Number.isFinite(v) ? v : null; }

    function applyPreset(name){
      document.querySelectorAll('#scr-presets .sp').forEach(b => b.classList.toggle('active', b.dataset.preset === name));
      elQ.value = ''; elMkt.value = ''; elInd.value = ''; elSig.value = '';
      elPe.value = ''; elPb.value = ''; elMv.value = ''; elRoe.value = ''; elDiv.value = '';
      elNoSt.checked = true;
      sortKey = 'sc'; sortDir = -1;
      if (name === 'core') {
        elMv.value = '30'; elRoe.value = '5';
      } else if (name === 'main') {
        elSig.value = '__MAIN__'; sortKey = 'sc'; sortDir = -1;
      } else if (name === 'value') {
        elPe.value = '20'; elPb.value = '2.5'; elRoe.value = '8'; elDiv.value = '3';
        sortKey = 'div'; sortDir = -1;
      } else if (name === 'vol') {
        elSig.value = '__VOL__'; sortKey = 'amt'; sortDir = -1;
      } else if (name === 'high') {
        elSig.value = '半年新高'; sortKey = 'chg'; sortDir = -1;
      }
      page = 1;
      updateSortHeader();
      render();
    }

    function updateSortHeader(){
      document.querySelectorAll('#scr-tbl thead th').forEach(th => {
        th.classList.remove('sort-asc', 'sort-desc');
        if (th.dataset.k === sortKey) th.classList.add(sortDir === 1 ? 'sort-asc' : 'sort-desc');
      });
    }

    function runFilter(){
      const q = elQ.value.trim().toLowerCase();
      const mkt = elMkt.value, ind = elInd.value, sig = elSig.value;
      const maxPe = numInput(elPe), maxPb = numInput(elPb), minMv = numInput(elMv), minRoe = numInput(elRoe), minDiv = numInput(elDiv);
      const noSt = elNoSt.checked;

      filtered = all.filter(s => {
        if (noSt && s.st) return false;
        if (mkt && s.m !== mkt) return false;
        if (ind && s.ind !== ind) return false;
        if (q && !(s.c.includes(q) || s.n.toLowerCase().includes(q) || (s.ind || '').toLowerCase().includes(q))) return false;
        if (sig) {
          const arr = s.sig || [];
          if (sig === '__MAIN__') { if (!((s.q === '领先' || s.q === '改善') && arr.length)) return false; }
          else if (sig === '__VOL__') { if (!(arr.includes('持续放量') || arr.includes('量价齐升'))) return false; }
          else if (sig === '__ANY__') { if (!arr.length) return false; }
          else if (!arr.includes(sig)) return false;
        }
        if (maxPe !== null && !(s.pe !== null && s.pe !== undefined && s.pe > 0 && s.pe <= maxPe)) return false;
        if (maxPb !== null && !(s.pb !== null && s.pb !== undefined && s.pb > 0 && s.pb <= maxPb)) return false;
        if (minMv !== null && !(s.mv >= minMv)) return false;
        if (minRoe !== null && !(s.roe !== null && s.roe !== undefined && s.roe >= minRoe)) return false;
        if (minDiv !== null && !(s.div !== null && s.div !== undefined && s.div >= minDiv)) return false;
        return true;
      });

      filtered.sort((a, b) => {
        let va = a[sortKey], vb = b[sortKey];
        if (sortKey === 'sig') { va = (a.sig || []).length; vb = (b.sig || []).length; }
        const na = va === null || va === undefined || va === '';
        const nb = vb === null || vb === undefined || vb === '';
        if (na && nb) return 0;
        if (na) return 1;
        if (nb) return -1;
        if (typeof va === 'string') return va.localeCompare(vb, 'zh-CN') * sortDir;
        return (va - vb) * sortDir;
      });
    }

    function render(){
      runFilter();
      const pagesN = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
      if (page > pagesN) page = pagesN;
      const slice = filtered.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE);
      elStat.textContent = `命中 ${filtered.length.toLocaleString()} / ${all.length.toLocaleString()} 只（每页 ${PAGE_SIZE} 条）`;
      elPinfo.textContent = `第 ${page} / ${pagesN} 页`;
      elPrev.disabled = page <= 1;
      elNext.disabled = page >= pagesN;

      if (!slice.length) {
        tbody.innerHTML = '<tr><td colspan=14 class=scr-empty>当前筛选条件无匹配标的，请放宽条件或点击「重置」。</td></tr>';
        return;
      }
      tbody.innerHTML = slice.map(s => {
        const chgCls = s.chg > 0 ? 'c-up' : (s.chg < 0 ? 'c-dn' : '');
        const chgTxt = (s.chg >= 0 ? '+' : '') + Number(s.chg).toFixed(2) + '%';
        const qBadge = s.q ? `<span class='qd ${esc(s.q)}'>${esc(s.q)}</span>` : '';
        const sigs = (s.sig || []).map(t => `<span class='st-tg${t==='半年新高'||t==='涨停'?' hot':''}'>${esc(t === '涨停' && s.lb ? s.lb + '连板' : t)}</span>`).join('');
        const href = `https://quote.eastmoney.com/${encodeURIComponent(s.s || s.c)}.html`;
        return `<tr>
          <td class=al><a class=stk-lk href='${href}' target=_blank rel=noopener><b>${esc(s.n)}</b><small>${esc(s.c)} · ${esc(s.m)}</small></a></td>
          <td class=al>${esc(s.ind || '—')} ${qBadge}</td>
          <td>${fmtNum(s.p, 2)}</td>
          <td class='${chgCls}'>${chgTxt}</td>
          <td>${fmtNum(s.amt, 2)}</td>
          <td>${fmtNum(s.to, 2)}</td>
          <td>${fmtNum(s.mv, 1)}</td>
          <td>${fmtNum(s.pe, 1)}</td>
          <td>${fmtNum(s.pb, 2)}</td>
          <td>${fmtNum(s.roe, 1)}</td>
          <td>${s.g !== undefined && s.g !== null ? (s.g >= 0 ? '+' : '') + fmtNum(s.g, 1) : '—'}</td>
          <td>${fmtNum(s.div, 2)}</td>
          <td class=al>${sigs || '<span class=nm>—</span>'}</td>
          <td><b class=sc-v>${fmtNum(s.sc, 1)}</b></td>
        </tr>`;
      }).join('');
    }

    document.querySelectorAll('#scr-presets .sp, .scr-kpi').forEach(b => {
      b.addEventListener('click', () => applyPreset(b.dataset.preset));
    });
    [elQ, elPe, elPb, elMv, elRoe, elDiv].forEach(el => el.addEventListener('input', () => { page = 1; render(); }));
    [elMkt, elInd, elSig, elNoSt].forEach(el => el.addEventListener('change', () => { page = 1; render(); }));
    $('scr-reset').addEventListener('click', () => applyPreset('all'));
    elPrev.addEventListener('click', () => { if (page > 1) { page--; render(); } });
    elNext.addEventListener('click', () => { page++; render(); });

    document.querySelectorAll('#scr-tbl thead th[data-k]').forEach(th => {
      th.addEventListener('click', () => {
        const k = th.dataset.k;
        if (sortKey === k) sortDir *= -1;
        else { sortKey = k; sortDir = (k === 'c' || k === 'ind' || k === 'pe' || k === 'pb') ? 1 : -1; }
        page = 1;
        updateSortHeader();
        render();
      });
    });

    $('scr-csv').addEventListener('click', () => {
      const hdr = ['代码','名称','板块','行业','轮动','现价','涨跌幅%','成交额(亿)','换手%','总市值(亿)','PE','PB','ROE%','净利同比%','股息%','信号','综合分'];
      const rows = filtered.map(s => [
        s.c, s.n, s.m, s.ind || '', s.q || '', s.p, s.chg, s.amt, s.to, s.mv,
        s.pe ?? '', s.pb ?? '', s.roe ?? '', s.g ?? '', s.div ?? '', (s.sig || []).join('|'), s.sc
      ].map(v => '"' + String(v).replace(/"/g, '""') + '"').join(','));
      const blob = new Blob(['\ufeff' + hdr.join(',') + '\n' + rows.join('\n')], {type: 'text/csv;charset=utf-8;'});
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url; a.download = 'screener_export.csv'; a.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    });

    applyPreset('core');
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initScreener);
  else initScreener();
})();
</script>"""

    page = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>财经看板 · 温度 {temp:.0f} {word} · {now}</title>
<style>
:root{{color-scheme:dark}}
*{{box-sizing:border-box}}
body{{margin:0;background:{T['bg']};color:{T['text']};font:15px/1.65 "Microsoft YaHei","PingFang SC","Noto Sans CJK SC",system-ui,sans-serif}}
header{{position:sticky;top:0;z-index:20;background:{T['bg']}f2;backdrop-filter:blur(8px);border-bottom:1px solid {T['panel_edge']}}}
.hb{{max-width:1160px;margin:0 auto;padding:10px 20px;display:flex;align-items:center;gap:12px 16px;flex-wrap:wrap}}
.hb b{{font-size:17px}} .hb .t{{color:{T['muted']};font-size:12.5px}}
nav{{display:flex;gap:4px;overflow-x:auto;scrollbar-width:none;-webkit-overflow-scrolling:touch;width:100%;padding-top:2px}}
nav::-webkit-scrollbar{{display:none}}
nav a.tab{{flex:none;color:{T['text2']};text-decoration:none;font-size:13px;padding:4px 10px;border-radius:7px;transition:background .15s,color .15s}}
nav a.tab i{{font-style:normal;color:{T['accent']};margin-right:4px;font-variant-numeric:tabular-nums}}
nav a.tab:hover{{background:{T['panel']};color:{T['text']}}}
nav a.tab.active{{background:{T['accent']};color:#14161a;font-weight:bold}}
nav a.tab.active i{{color:#14161a}}
main{{max-width:1160px;margin:0 auto;padding:8px 20px 28px;min-height:68vh}}
@keyframes fadeSlide{{from{{opacity:.35;transform:translateY(4px)}}to{{opacity:1;transform:none}}}}
section.page{{display:none;padding:16px 0 8px;animation:fadeSlide .18s ease-out}}
section.page.active{{display:block}}
.sh{{display:flex;gap:14px;align-items:flex-start;margin-bottom:8px}}
.num{{font-size:26px;font-weight:bold;color:{T['accent']};line-height:1;font-variant-numeric:tabular-nums;padding-top:2px}}
h2{{font-size:19px;margin:0;line-height:1.3}} .q{{color:{T['muted']};font-size:13.5px}}
.sec-ts{{margin-top:4px}}
.ts-tag{{display:inline-block;font-size:11.5px;color:{T['muted']};background:{T['panel']};border:1px solid {T['panel_edge']};border-radius:6px;padding:1px 7px;margin-top:4px;font-variant-numeric:tabular-nums}}
.vd{{display:inline-block;margin-left:10px;font-size:12.5px;font-weight:bold;padding:1px 9px;border-radius:10px;background:{T['panel_edge']};color:{T['text']};vertical-align:middle}}
.lead{{font-size:15.5px;color:{T['text']};margin:10px 0 14px;max-width:64em}}
img{{width:100%;display:block;border-radius:10px;border:1px solid {T['panel_edge']};margin:10px 0}}
details{{margin:8px 0;color:{T['text2']}}} summary{{cursor:pointer;font-size:13.5px}}
.tbl-wrap{{overflow-x:auto;-webkit-overflow-scrolling:touch;margin-top:8px}}
table{{border-collapse:collapse;width:100%;font-size:13px;font-variant-numeric:tabular-nums}}
th,td{{border-bottom:1px solid {T['panel_edge']};padding:6px 8px;text-align:right;white-space:nowrap}} th:first-child,td:first-child{{text-align:left}}
th{{color:{T['muted']};font-weight:normal}} a{{color:#86b6ef}} .note{{font-size:12.5px;color:{T['muted']}}}
.htemp{{border:1.5px solid;border-radius:14px;padding:1px 10px;font-size:13px;font-weight:bold;text-decoration:none}}
.pts{{list-style:none;margin:12px 0 4px;padding:6px 18px;background:{T['panel']};border:1px solid {T['panel_edge']};border-radius:12px}}
.pts li{{display:grid;grid-template-columns:6.5em 4.8em 1fr;align-items:baseline;gap:8px;padding:10px 0;border-bottom:1px dashed {T['panel_edge']}}}
.pts li:last-child{{border:0}}
.pts li a{{color:{T['accent']};text-decoration:none;font-weight:bold}}
.pts li p{{margin:0;font-size:14.5px}}
.pts .vd{{margin:0;text-align:center}}
.vd.hot{{background:{T['neg']};color:#14161a}}
.evgrid{{display:grid;grid-template-columns:repeat(2,1fr);gap:12px}}
.evcol{{background:{T['panel']};border:1px solid {T['panel_edge']};border-radius:10px;padding:12px 14px}}
.evh{{display:flex;justify-content:space-between;align-items:baseline;border-bottom:1px solid {T['panel_edge']};padding-bottom:6px}}
.imp{{font-size:12px;text-decoration:none}} .win{{font-size:11.5px;color:{T['muted']};margin-left:auto;margin-right:10px}}
.why{{background:{T['panel']};border:1px solid {T['panel_edge']};border-radius:10px;padding:12px 14px;margin:6px 0 10px}}
.why ul{{list-style:none;margin:0;padding:0}} .why li{{display:grid;grid-template-columns:3.4em 5.5em 1fr;gap:8px;align-items:baseline;padding:7px 0;border-bottom:1px solid {T['panel_edge']}}}
.why li:last-child{{border:0}} .qd{{display:inline-block;font-size:11px;font-weight:bold;border-radius:4px;padding:0 5px;color:#14161a;text-align:center}}
.qd.领先{{background:{T['up']}}} .qd.改善{{background:{T['accent']}}} .qd.转弱{{background:#8a93a3}} .qd.落后{{background:{T['down']}}}
.evcol ul{{list-style:none;margin:0;padding:0;max-height:360px;overflow:auto}}
.evcol li{{display:flex;gap:10px;padding:7px 0;border-bottom:1px solid {T['panel_edge']}}} .evcol li:last-child{{border:0}}
.evcol li.empty{{color:{T['muted']};font-size:13px}}
.lv{{flex:none;font-size:11.5px;font-weight:bold;border-radius:4px;padding:0 6px;height:19px;line-height:19px;margin-top:2px}}
.lv.P0{{background:{T['neg']};color:#14161a}} .lv.P1{{background:{T['accent']};color:#14161a}}
.nt{{font-size:14px}} .nt a{{color:{T['text']};text-decoration:none}} .nt a:hover{{text-decoration:underline}} .nm{{color:{T['muted']};font-size:11.5px;font-variant-numeric:tabular-nums}}
.err{{background:{T['panel']};border:1px solid {T['panel_edge']};border-radius:8px;padding:8px 16px 8px 32px;font-size:12.5px;color:{T['text2']}}}
/* 分页导航条 */
.pager{{max-width:1160px;margin:0 auto;padding:12px 20px 6px;display:flex;align-items:center;justify-content:space-between;gap:10px;border-top:1px solid {T['panel_edge']}}}
.pg-btn{{background:{T['panel']};color:{T['text']};border:1px solid {T['panel_edge']};border-radius:8px;padding:7px 14px;font-size:13.5px;cursor:pointer}}
.pg-btn:hover:not(:disabled){{border-color:{T['accent']};color:{T['accent']}}}
.pg-btn:disabled{{opacity:.38;cursor:not-allowed}}
.pg-mid{{display:flex;flex-direction:column;align-items:center;gap:5px}}
.pg-info{{font-size:13px;color:{T['text2']};font-variant-numeric:tabular-nums}}
.pg-hint{{font-size:11px;color:{T['muted']}}}
.pg-dots{{display:flex;gap:6px}}
.dot{{width:8px;height:8px;border-radius:50%;border:0;padding:0;background:{T['panel_edge']};cursor:pointer}}
.dot.active{{background:{T['accent']};width:18px;border-radius:4px}}
/* 选股工作台 */
.scr-kpis{{display:grid;grid-template-columns:repeat(5,1fr);gap:10px;margin:10px 0 12px}}
.scr-kpi{{text-align:left;background:{T['panel']};border:1px solid {T['panel_edge']};border-radius:10px;padding:10px 12px;color:{T['text']};cursor:pointer;display:flex;flex-direction:column;gap:2px}}
.scr-kpi:hover{{border-color:{T['accent']}}}
.scr-kpi span{{font-size:12px;color:{T['text2']}}} .scr-kpi b{{font-size:22px;font-variant-numeric:tabular-nums;line-height:1.2}} .scr-kpi em{{font-style:normal;font-size:11px;color:{T['muted']}}}
.c-up{{color:{T['up']}}} .c-dn{{color:{T['down']}}} .c-acc{{color:{T['accent']}}} .c-pos{{color:{T['pos']}}}
.scr-presets{{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px}}
.sp{{background:{T['panel']};color:{T['text2']};border:1px solid {T['panel_edge']};border-radius:18px;padding:5px 13px;font-size:13px;cursor:pointer}}
.sp.active{{background:{T['accent']};color:#14161a;border-color:{T['accent']};font-weight:bold}}
.scr-bar{{display:flex;flex-wrap:wrap;gap:8px;align-items:center;background:{T['panel']};border:1px solid {T['panel_edge']};border-radius:10px;padding:10px 12px;margin-bottom:8px}}
.scr-bar input[type=search],.scr-bar select{{background:{T['bg']};color:{T['text']};border:1px solid {T['panel_edge']};border-radius:6px;padding:5px 8px;font-size:13px}}
.scr-bar input[type=search]{{min-width:155px;flex:1}}
.scr-num{{display:inline-flex;align-items:center;gap:4px;font-size:12.5px;color:{T['text2']}}}
.scr-num input{{width:62px;background:{T['bg']};color:{T['text']};border:1px solid {T['panel_edge']};border-radius:6px;padding:4px 6px;font-size:12.5px}}
.scr-chk{{display:inline-flex;align-items:center;gap:4px;font-size:12.5px;color:{T['text2']};cursor:pointer}}
.scr-btn{{background:{T['bg']};color:{T['text']};border:1px solid {T['panel_edge']};border-radius:6px;padding:5px 11px;font-size:12.5px;cursor:pointer}}
.scr-btn:hover:not(:disabled){{border-color:{T['accent']};color:{T['accent']}}}
.scr-btn:disabled{{opacity:.4;cursor:not-allowed}}
.scr-meta{{display:flex;justify-content:space-between;flex-wrap:wrap;gap:6px;font-size:12px;color:{T['muted']};margin:6px 2px}}
.scr-tbl th{{cursor:pointer;user-select:none}} .scr-tbl th:hover{{color:{T['text']}}}
.scr-tbl th.sort-desc::after{{content:' ↓';color:{T['accent']}}}
.scr-tbl th.sort-asc::after{{content:' ↑';color:{T['accent']}}}
.scr-tbl th.al,.scr-tbl td.al{{text-align:left}}
.scr-tbl tbody tr:hover{{background:{T['panel']}}}
.stk-lk{{display:flex;flex-direction:column;text-decoration:none;color:{T['text']};line-height:1.25}}
.stk-lk small{{font-size:11px;color:{T['muted']}}}
.stk-lk:hover b{{color:{T['accent']}}}
.st-tg{{display:inline-block;font-size:11px;padding:1px 6px;border-radius:4px;background:{T['panel_edge']};color:{T['text2']};margin-right:3px}}
.st-tg.hot{{background:{T['up']}33;color:{T['up']};border:1px solid {T['up']}66}}
.sc-v{{color:{T['accent']}}}
.scr-empty{{text-align:center!important;color:{T['muted']};padding:24px!important}}
.scr-pager{{display:flex;align-items:center;justify-content:center;gap:12px;margin:12px 0}}
footer{{color:{T['muted']};font-size:12px;text-align:center;padding:18px 20px 26px;max-width:1160px;margin:0 auto}}
@media (max-width:760px){{
  .evgrid{{grid-template-columns:1fr}}
  .scr-kpis{{grid-template-columns:repeat(2,1fr)}}
  .pts li{{grid-template-columns:auto 1fr}}
  .pts .vd{{justify-self:start}}
  .pts li>div{{grid-column:1/-1}}
  .hb{{padding:8px 14px}} main{{padding:4px 14px 20px}} .pager{{padding:10px 14px}}
  .pg-btn{{padding:6px 10px;font-size:12.5px}}
}}
</style></head><body>
<header><div class=hb><b>财经看板</b><a href='#s0' class=htemp style='border-color:{tcol};color:{tcol}'>温度 {temp:.0f} · {e(word)}</a><span class=t>生成于 {now} 北京时间（共 {total_pages} 页）</span><nav>{''.join(nav)}</nav></div></header>
<main id=pager-stage>{''.join(secs)}{f"<details><summary>数据提示（{len(snap.errors)}）</summary><ul class=err>{err}</ul></details>" if err else ""}</main>
<div class=pager>
  <button type=button id=pg-prev class=pg-btn>← 首页</button>
  <div class=pg-mid>
    <div id=pg-info class=pg-info>1 / {total_pages} · 今日定调</div>
    <div id=pg-dots class=pg-dots></div>
    <div class=pg-hint>手机左右滑动 / 键盘 ← → 切换板块</div>
  </div>
  <button type=button id=pg-next class=pg-btn>外部环境 →</button>
</div>
<footer>{DISCLAIMER}。结论句与选股打分均由数据按固定规则生成，不是预测。<br>数据：新浪财经、同花顺、乐咕乐股、东方财富（涨停池/datacenter 财报）、上交所、中国银行、中国外汇交易中心、财联社、巨潮资讯（经 akshare）；FRED、美联储、SEC EDGAR、联邦公报。</footer>
{scr_script}
{js}
</body></html>"""
    (OUTPUT_DIR / "dashboard.html").write_text(page, encoding="utf-8")
    (OUTPUT_DIR / "index.html").write_text(page, encoding="utf-8")


# ------------------------------------------------------------------ Telegram 文字
def captions(snap: story.Snapshot) -> list[tuple[str, str]]:
    t = snap.temperature
    tk, V = snap.takeaways, snap.verdicts
    head = (f"🌡 <b>[今日定调] {snap.asof} 风险偏好温度 {t:.0f}（{story.level_word(t)}）</b>\n"
            + "\n".join(f"• <b>{k}</b>（{V.get(k, '')}）：{e(tk[k])}" for k in ("外部", "资金", "盘面", "结构") if k in tk)
            + f"\n<i>{DISCLAIMER}</i>")
    out = [("temperature.png", head)]
    for png, k, tag in (("cn_board.png", "盘面", "🇨🇳 A 股盘面"), ("sectors.png", "结构", "📊 板块结构"),
                        ("external.png", "外部", "🌍 外部环境"), ("liquidity.png", "资金", "💧 资金面")):
        if k in tk:
            out.append((png, f"<b>{tag}｜{e(V.get(k, ''))}</b>\n{e(tk[k])}\n<i>{DISCLAIMER}</i>"))
    return [(p, c) for p, c in out if (OUTPUT_DIR / p).exists()]


def build(do_13f: bool = True, telegram: bool = False, slow_news: bool = False, do_screener: bool = True) -> int:
    from .build import digest_text, tg_photo, tg_text
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    snap = story.gather(do_screener=do_screener)
    if snap.screener:
        screener.write_outputs(snap.screener, OUTPUT_DIR)
    if do_13f and not os.environ.get("SEC_USER_AGENT"):
        do_13f = False
    parts = render(snap, do_13f)
    _, nerr = news.collect(slow=slow_news)
    snap.errors += [f"新闻源 {x}" for x in nerr]
    items = news.recent(hours=24)
    items7 = [it for it in news.recent(hours=24 * 7, levels=("P0", "P1", "P2")) if it["tags"] and it["score"] >= 2]
    write(snap, parts, items, items7)
    caps = captions(snap)
    (OUTPUT_DIR / "telegram_captions.json").write_text(
        json.dumps([{"png": p, "caption": c} for p, c in caps], ensure_ascii=False, indent=2), encoding="utf-8")
    n_scr = snap.screener.get("count", 0) if snap.screener else 0
    print(f"已生成 {OUTPUT_DIR / 'index.html'}：温度 {snap.temperature:.0f}，{len(items)} 条要闻，{n_scr} 只选股标的，{len(snap.errors)} 条提示")
    for x in snap.errors:
        print("  提示：", x)
    if telegram:
        for png, cap in caps:
            tg_photo(OUTPUT_DIR / png, cap)
        if items:
            tg_text(digest_text(items))
        print(f"  已推送 Telegram：{len(caps)} 张图卡 + 要闻摘要")
    return 0 if snap.indices or snap.series else 1
