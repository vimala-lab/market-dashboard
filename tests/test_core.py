import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mdash import fetch, news  # noqa: E402

XML = b"""<?xml version="1.0"?><informationTable xmlns="http://www.sec.gov/edgar/document/thirteenf/informationtable">
<infoTable><nameOfIssuer>ACME CORP</nameOfIssuer><titleOfClass>COM</titleOfClass><cusip>000000001</cusip>
<value>2000</value><shrsOrPrnAmt><sshPrnamt>100</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt></infoTable>
<infoTable><nameOfIssuer>ACME CORP</nameOfIssuer><titleOfClass>COM</titleOfClass><cusip>000000001</cusip>
<value>1000</value><shrsOrPrnAmt><sshPrnamt>50</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt></infoTable>
<infoTable><nameOfIssuer>ACME CORP</nameOfIssuer><titleOfClass>CALL</titleOfClass><cusip>000000001</cusip>
<value>500</value><shrsOrPrnAmt><sshPrnamt>10</sshPrnamt><sshPrnamtType>SH</sshPrnamtType></shrsOrPrnAmt><putCall>Call</putCall></infoTable>
</informationTable>"""


def test_parse_merges_same_cusip_and_keeps_options_separate():
    df = fetch.parse_info_table(XML)
    stock = df[df.put_call == ""].iloc[0]
    assert stock.shares == 150 and stock.value == 3000
    assert (df.put_call == "CALL").sum() == 1


def test_diff_tags_and_flow():
    curr = pd.DataFrame([{"cusip": "A", "put_call": "", "name": "NEW CO", "cls": "", "shares": 10, "value": 100},
                         {"cusip": "B", "put_call": "", "name": "MORE CO", "cls": "", "shares": 20, "value": 200}])
    prev = pd.DataFrame([{"cusip": "B", "put_call": "", "name": "MORE CO", "cls": "", "shares": 10, "value": 90},
                         {"cusip": "C", "put_call": "", "name": "GONE CO", "cls": "", "shares": 5, "value": 50}])
    d = fetch.diff_13f(curr, prev).set_index("cusip")
    assert d.loc["A", "tag"] == "新进" and d.loc["A", "flow"] == 100
    assert d.loc["B", "tag"] == "加仓" and d.loc["B", "flow"] == 100  # 10 股 × 本季价 10
    assert d.loc["C", "tag"] == "清仓" and d.loc["C", "flow"] == -50


def test_classify_levels():
    assert news.classify("央行宣布降准0.5个百分点")[0] == "P0"
    assert news.classify("某公司收到证监会立案调查通知书")[0] == "P1"
    assert news.classify("某地举办文化节")[0] == "P2"
    # 英文里的 "maintain" 不应被当成 AI
    assert "科技" not in news.classify("Board will maintain the current stance")[2]


def test_net_liquidity(monkeypatch):
    idx = pd.to_datetime(["2026-11-18", "2026-11-25"])
    data = {"WALCL": [100, 110], "WDTGAL": [10, 30], "WLRRAL": [5, 5], "WRBWFRBL": [50, 50]}
    monkeypatch.setattr(fetch, "fred_series", lambda sid: pd.Series(data[sid], index=idx, name=sid))
    df = fetch.h41_frame({"assets": ("WALCL", ""), "reserves": ("WRBWFRBL", ""), "tga": ("WDTGAL", ""), "rrp": ("WLRRAL", "")})
    assert list(df["net_liq"]) == [85, 75]


def test_monetary_rules_china_only_and_routine_downgraded():
    from mdash.news import classify
    assert classify("央行宣布降准0.5个百分点")[0] == "P0"
    assert classify("LPR报价出炉：1年期维持3.0%")[0] == "P1"
    assert "货币政策" not in classify("交易员押注美联储最快于2027年底降息")[2]


def test_rotation_quadrants():
    import numpy as np
    import pandas as pd
    from mdash import rotation
    days = pd.bdate_range("2026-01-01", periods=70)
    names = list(rotation.CLUSTER_OF)[:31]
    rows = []
    for k, n in enumerate(names):
        drift = 0.004 if n == "电子" else (-0.004 if n == "银行" else 0.0)
        px = 1000 * np.cumprod(1 + drift + np.sin(np.arange(70) / 7 + k) * 0.001)
        if n == "煤炭":  # 前弱后强 = 改善
            px = 1000 * np.cumprod(np.r_[np.full(64, 0.99), np.full(6, 1.005)])
        rows += [{"发布日期": d, "指数名称": n, "收盘指数": v, "成交额占比": 1.0} for d, v in zip(days, px)]
    rot = rotation.analyze(pd.DataFrame(rows))
    t = rot["table"]
    assert t.loc["电子", "quad"] == "领先"
    assert t.loc["煤炭", "quad"] == "改善"
    assert t.loc["银行", "ex20"] < 0
    assert rot["verdict"] in ("主线延续", "温和轮动", "高低切换")


def test_screener_scoring_and_sw_mapping():
    from mdash import screener
    sw_quads = {"电子": "领先", "非银金融": "改善", "银行": "落后"}
    assert screener.map_industry_to_sw("半导体", sw_quads) == ("电子", "领先")
    assert screener.map_industry_to_sw("证券", sw_quads) == ("非银金融", "改善")
    assert screener.map_industry_to_sw("银行", sw_quads) == ("银行", "落后")

    stocks = [
        {"c": "600001", "s": "sh600001", "n": "优质主线", "m": "沪主", "st": 0, "p": 20.0, "chg": 3.2,
         "amt": 12.5, "to": 4.0, "mv": 300.0, "nmv": 280.0, "pe": 12.0, "pb": 1.4,
         "roe": 18.0, "g": 35.0, "div": 4.2, "ind": "半导体", "q": "领先", "sig": ["半年新高", "量价齐升"]},
        {"c": "000002", "s": "sz000002", "n": "高估弱势", "m": "深主", "st": 0, "p": 15.0, "chg": -2.0,
         "amt": 1.0, "to": 0.8, "mv": 50.0, "nmv": 50.0, "pe": 95.0, "pb": 10.0,
         "roe": 1.5, "g": -30.0, "div": 0.0, "ind": "银行", "q": "转弱", "sig": []},
        {"c": "000003", "s": "sz000003", "n": "*ST风险", "m": "深主", "st": 1, "p": 2.0, "chg": 5.0,
         "amt": 0.5, "to": 2.0, "mv": 20.0, "nmv": 20.0, "pe": 10.0, "pb": 1.0,
         "roe": 20.0, "g": 50.0, "div": 5.0, "ind": "半导体", "q": "领先", "sig": ["涨停"]},
    ]
    ranked = screener.score_stocks(stocks)
    assert ranked[0]["c"] == "600001"
    assert ranked[0]["sc"] > ranked[1]["sc"]
    st_row = [r for r in ranked if r["c"] == "000003"][0]
    assert st_row["sc"] <= 35.0


def test_page_pagination_timestamps_and_screener(tmp_path, monkeypatch):
    from mdash import page, story
    monkeypatch.setattr(page, "OUTPUT_DIR", tmp_path)
    snap = story.Snapshot(
        temperature=55.0,
        takeaways={"外部": "海外中性。", "资金": "资金平稳。", "盘面": "涨多跌少。", "结构": "温和轮动。", "选股": "全市场 1 只。"},
        verdicts={"外部": "中性", "资金": "平稳", "盘面": "涨多跌少", "结构": "温和轮动", "选股": "结构活跃"},
        fetched_at={"定调": "2026-12-08 08:10:00", "外部": "2026-12-08 08:05:00", "资金": "2026-12-08 08:06:00",
                    "盘面": "2026-12-08 08:07:00", "结构": "2026-12-08 08:08:00", "选股": "2026-12-08 08:09:00"},
        analyzed_at={"定调": "2026-12-08 08:11:00", "外部": "2026-12-08 08:11:00", "资金": "2026-12-08 08:11:00",
                     "盘面": "2026-12-08 08:11:00", "结构": "2026-12-08 08:11:00", "选股": "2026-12-08 08:11:00"},
        screener={"fetched_at": "2026-12-08 08:09:00", "signals_fetched_at": "2026-12-08 08:09:30",
                  "fin_fetched_at": "2026-12-08 08:00:00", "yjbb_period": "20260930", "fhps_period": "20251231",
                  "analyzed_at": "2026-12-08 08:11:00", "count": 1,
                  "summary": {"total": 1, "non_st": 1, "high": 1, "vol": 0, "main": 1, "val": 1},
                  "industries": ["电子"], "stocks": [{"c": "600519", "n": "测试股"}]},
    )
    parts = {sid: {"imgs": [], "table": "", "extra": []} for sid, *_ in page.SECTIONS}
    items = [{"id": "1", "source": "财联社", "title": "测试P0突发", "url": "", "ts": "2026-12-08 08:00:00",
              "fetched_at": "2026-12-08 08:01:00", "level": "P0", "score": 9, "tags": "货币政策"}]
    page.write(snap, parts, items, items)
    html_txt = (tmp_path / "index.html").read_text(encoding="utf-8")
    for sid in ("s0", "s1", "s2", "s3", "s4", "s5", "s6", "s7"):
        assert f"id={sid} " in html_txt
    assert "抓取 12-08 08:05 · 分析 12-08 08:11" in html_txt
    assert "发布 12-08 08:00 · 抓取 12-08 08:01 · 分析" in html_txt
    assert "touchstart" in html_txt and "screener_data.js" in html_txt and "id=scr-tbl" in html_txt
