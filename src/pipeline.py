"""每日管線：抓資料 → 怪獸化 → 產出圖鑑 JSON。

流程對應設計文件第六章的零成本架構：

    收盤後排程 → 拉富果 + TWSE → StatMapper 在雲端執行 → 輸出靜態 JSON

輸出至 site/data/，由 GitHub Pages 託管；Unity 遊戲與圖鑑網頁讀同一包資料。
data/ 則是輸入端（平衡參數、屬性對照、財報快取），兩者刻意分離。

用法：
    FUGLE_API_KEY=xxx python3 -m src.pipeline --size 50
    FUGLE_API_KEY=xxx python3 -m src.pipeline --size 10 --skip-ticker
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import statistics
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import fundamentals, indicators, manifest, sources, statmapper, universe

TZ = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
OUT_DIR = ROOT / "site" / "data"
SCHEMA_VERSION = "0.1.0"
SETTLEMENT_HOUR = 19

# 大盤漲跌超過此幅度即切換世界天氣。
WORLD_WEATHER_THRESHOLD = 1.5


@contextlib.contextmanager
def single_instance():
    """避免兩份管線同時執行——實測同時跑會互相覆寫 site/data 的產出。

    鎖檔記錄 PID；若前一次執行被強制中斷留下死鎖，會自動接管。
    """
    lock = ROOT / ".pipeline.lock"
    if lock.exists():
        pid = lock.read_text().strip()
        alive = pid.isdigit() and Path(f"/proc/{pid}").exists()
        if alive:
            raise SystemExit(f"另一份管線正在執行（PID {pid}）。等它結束，或確認後刪除 {lock}")
        print(f"發現殘留鎖檔（PID {pid} 已不存在），接管")
    lock.write_text(str(os.getpid()))
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def _f(value) -> float | None:
    """TWSE 數值為字串，缺值為空字串或 '-'。"""
    if value in (None, "", "-"):
        return None
    try:
        return float(str(value).replace(",", ""))
    except ValueError:
        return None


def season_of(d: datetime) -> str:
    return f"{d.year}-S{(d.month - 1) // 3 + 1}"


def to_ad_period(roc_period: str) -> str:
    """民國期別轉西元，例如 115Q2 → 2026Q2。

    TWSE 一律使用民國年，快取沿用來源格式；對外發布的 JSON 則統一西元，
    與 market_date 等 ISO 日期欄位一致。
    """
    year, quarter = roc_period.split("Q")
    return f"{int(year) + 1911}Q{quarter}"


# --------------------------------------------------------------------------
# 每日層各欄位
# --------------------------------------------------------------------------

def pe_tag(pe: float | None, tags: dict) -> str:
    """身價標籤。EPS 為負時 TWSE 的本益比為 '-'，即神秘系。"""
    if pe is None:
        return "mysterious"
    if pe < tags["undervalued_below"]:
        return "undervalued"
    if pe > tags["popular_above"]:
        return "popular"
    return "fair"


def net_value_shield(pb: float | None, base_hp: int, cfg: dict) -> dict:
    """淨值盾。門檻制——少數派才有盾，好奇心即教育入口。"""
    if pb is None or pb >= cfg["pb_threshold"]:
        return {"tier": "none", "amount": 0}
    tier = "gold" if pb < cfg["gold_threshold"] else "silver"
    depth = (cfg["pb_threshold"] - pb) / cfg["pb_threshold"]
    amount = round(cfg["amount_formula_k"] * depth * base_hp)
    return {"tier": tier, "amount": max(1, amount)}


def multipliers(weather: list[str], has_kd_shield: bool, balance: dict) -> dict:
    """當日乘區。平衡調整在雲端算好後直接下發，玩家不用更新 App。"""
    out = {"crit_rate": balance["battle"]["base_crit_rate"], "damage_taken": 1.0}
    for state in weather:
        for key, value in balance["weather_effects"].get(state, {}).items():
            if key == "crit_rate":
                out["crit_rate"] = value
            elif key == "damage_taken":
                out["damage_taken"] *= value
            else:
                out[key] = round(out.get(key, 1.0) * value, 4)
    if has_kd_shield:
        out["damage_taken"] = round(
            out["damage_taken"] * balance["kd_shield"]["damage_taken"], 4)
    return out


def world_state(index: dict, balance: dict) -> dict:
    change = index.get("changePercent") or 0.0
    weather = ("sunny" if change >= WORLD_WEATHER_THRESHOLD
               else "storm" if change <= -WORLD_WEATHER_THRESHOLD else "normal")
    effects = balance.get("world_weather_effects", {}).get(weather, {})
    return {
        "index": {
            "symbol": index.get("symbol", "IX0001"),
            "name": index.get("name"),
            "close": index.get("closePrice"),
            "change_percent": change,
        },
        "weather": weather,
        "business_light": None,
        **({"multipliers": effects} if effects else {}),
    }


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------

def collect(size: int, skip_ticker: bool, refreeze: bool = False,
            freeze_on: str | None = None) -> tuple[dict, list[str], list[dict]]:
    """抓取所有資料源並彙整成 {代號: 指標}。回傳 (metrics, 名單, 資料源紀錄)。"""
    log = print
    provenance: list[dict] = []

    def note(name: str, endpoint: str, count: int) -> None:
        provenance.append({"name": name, "endpoint": endpoint, "record_count": count})

    log("① 全市場行情快照（免金鑰）…")
    snap = sources.snapshot("TSE")
    quotes = {r["symbol"]: r for r in snap.get("data", [])}
    note("fugle-snapshot-tse", "/snapshot/quotes/TSE", len(quotes))
    log(f"   {len(quotes)} 檔，市場日期 {snap.get('date')}")

    log("② 公司基本資料（股本）…")
    profiles = sources.company_profiles()
    note("twse-company-profile", "/opendata/t187ap03_L", len(profiles))

    caps = universe.market_caps(quotes, profiles)
    season = season_of(datetime.now(TZ))
    market_date = snap.get("date")

    # 名單可指定以過去某一天的收盤價凍結；當日行情仍取最新，兩者用途不同。
    freeze_caps, freeze_date = caps, market_date
    needs_freeze = refreeze or not universe.frozen_path(season).exists()
    # 換季不等於換成員：只有 data/season_roster.json 列出的賽季才重選，其餘沿用前一季。
    if needs_freeze and not (refreeze or freeze_on):
        plan = universe.refresh_plan()
        if season in plan:
            freeze_on = plan[season]
        else:
            universe.carry_over(season)
            needs_freeze = False
            log(f"   {season} 未指定重選，沿用前一季名單")
    if freeze_on and needs_freeze and market_date < freeze_on:
        raise sources.SourceError(
            f"名單要用 {freeze_on} 收盤選出，但行情只到 {market_date}")
    if freeze_on and needs_freeze and freeze_on != market_date:
        log(f"   以 {freeze_on} 收盤價重算市值供凍結…")
        freeze_caps = universe.caps_from_closes(
            sources.closing_prices_on(freeze_on), profiles, tradable=set(quotes))
        freeze_date = freeze_on

    symbols, created = universe.resolve_season(
        season, freeze_caps, size, freeze_date, refreeze=refreeze)
    log(f"③ 賽季 {season} 名單 {len(symbols)} 檔"
        f"（{f'以 {freeze_date} 收盤凍結' if created else '沿用已凍結名單'}）："
        f"{'、'.join(symbols[:6])}…")

    log(f"④ 估值（本益比／殖利率／淨值比，指名 {market_date}）…")
    # 向來源指名目標交易日；原本的 BWIBBU_ALL 給「最新可得」，實測永遠晚一天。
    vals = sources.market_stats_on(market_date)
    note("twse-bwibbu-d", "/rwd/zh/afterTrading/BWIBBU_d", len(vals))

    # 成交金額是輔助資料（供圖鑑排序），抓不到不讓整晚結算中斷：欄位留空、記一筆警告。
    # 日期仍由來源嚴格比對，不會拿別天的數字頂替。
    trades: dict[str, dict] = {}
    trades_error: str | None = None
    try:
        trades = sources.trades_on(market_date)
        note("twse-mi-index", "/rwd/zh/afterTrading/MI_INDEX", len(trades))
    except sources.SourceError as e:
        trades_error = str(e)
        log(f"   ⚠️ 成交金額取不到，本次留空：{e}")

    log("⑤ 月營收與 YoY…")
    revenue = sources.monthly_revenue()
    note("twse-monthly-revenue", "/opendata/t187ap05_L", len(revenue))

    log("⑥ 週轉率（約 6.6 MB，需時較久）…")
    turnover = sources.turnover_ratios()
    note("twse-turnover", "/exchangeReport/FMSRFK_ALL", len(turnover))

    log("⑦ 財報（快取，缺當季則沿用上一季）…")
    fund, fund_warnings = fundamentals.resolve(symbols)
    note("twse-fundamentals-cache", "data/fundamentals", len(fund))

    elements = universe.load_elements()
    metrics: dict[str, dict] = {}

    log(f"⑧ 歷史 K 線與指標（{len(symbols)} 檔，分段抓取）…")
    missing_quote: list[str] = []
    close_mismatch: list[str] = []
    trade_mismatch: list[str] = []
    for i, symbol in enumerate(symbols, 1):
        if symbol not in quotes:
            # 凍結名單的成員可能因下市、暫停交易或轉板而從當日行情消失。
            missing_quote.append(symbol)
            log(f"   ⚠️ {symbol} 不在當日行情中，跳過")
            continue
        rows = sources.candles(symbol)
        if len(rows) < 2:
            log(f"   ⚠️ {symbol} K 線不足，跳過")
            continue
        change_pct = round((rows[0]["close"] / rows[1]["close"] - 1) * 100, 2)
        ind = indicators.compute(rows, change_pct)

        profile = profiles.get(symbol, {})
        rev = revenue.get(symbol, {})
        val = vals.get(symbol, {})
        f = fund.get(symbol, {})
        close = rows[0]["close"]
        pe, pb = val.get("pe"), val.get("pb")
        # 跨來源核對（V-X01）：TWSE 估值表的收盤價應等於富果 K 線收盤價。
        # 不一致代表兩邊不是同一個交易日，淨值比就不能拿來回推每股淨值。
        same_day = (rows[0].get("date") == market_date
                    and val.get("close") is not None
                    and abs(val["close"] - close) < 1e-6)
        if val and not same_day:
            close_mismatch.append(
                f"{symbol}（K 線 {rows[0].get('date')} {close}／"
                f"TWSE {val.get('date')} {val.get('close')}）")

        # 成交金額：TWSE 成交股數必須等於 K 線成交量才採用（V-X03，同 V-X01 的跨來源核對），
        # 否則兩邊不是同一個交易日或統計口徑，寧可留空。
        trade = trades.get(symbol)
        turnover_value = None
        if trade:
            if trade["volume"] == rows[0].get("volume"):
                turnover_value = trade["turnover_value"]
            else:
                trade_mismatch.append(
                    f"{symbol}（K 線量 {rows[0].get('volume')}／TWSE {trade['volume']}）")

        # 空窗期回推：季報未公布時，EPS 與每股淨值改由每日估值端點反推。
        eps = f.get("eps")
        eps_source = "financial_statement"
        if eps is None and pe and pe > 0:
            eps, eps_source = round(close / pe, 2), "derived_from_pe"

        metrics[symbol] = {
            "name": (quotes[symbol].get("name") or profile.get("公司簡稱") or symbol),
            "industry": rev.get("產業別"),
            "element": universe.element_of(symbol, rev.get("產業別"), elements),
            "market_cap": round(caps[symbol]),
            "shares_outstanding": _f(profile.get("已發行普通股數或TDR原股發行股數")),
            # 月營收單位為仟元，統一換算為元。
            "revenue": (r * 1000 if (r := _f(rev.get("營業收入-當月營收"))) else None),
            "revenue_yoy": (round(y, 2)
                            if (y := _f(rev.get("營業收入-去年同月增減(%)"))) is not None
                            else None),
            "eps": eps,
            "eps_source": eps_source,
            "debt_ratio": f.get("debt_ratio"),
            # 回推每股淨值僅限淨值比與收盤價屬同一交易日（S3），否則寧可留空。
            "book_value_per_share": (f.get("book_value_per_share")
                                     or (round(close / pb, 2) if pb and same_day
                                         else None)),
            "fiscal_period": f.get("fiscal_period"),
            "turnover_ratio": _f(turnover.get(symbol, {}).get("TurnoverRatio")),
            "volatility_60d": ind["volatility_60d"],
            "pe": pe, "pb": pb,
            "dividend_yield": val.get("dividend_yield"),
            "valuation_as_of": val.get("date"),
            "dividend_year": val.get("dividend_year"),
            "valuation_fiscal_period": val.get("fiscal_period"),
            "close": close,
            "change_percent": change_pct,
            "turnover_value": turnover_value,
            "candle": rows[0],
            "indicators": ind,
            "special_state": None,
        }
        if i % 10 == 0 or i == len(symbols):
            log(f"   {i}/{len(symbols)}")

    symbols = [s for s in symbols if s in metrics]

    if not skip_ticker:
        log("⑨ 注意股／處置股狀態（逐檔查詢）…")
        for symbol in symbols:
            t = sources.ticker(symbol)
            metrics[symbol]["special_state"] = (
                "detention" if t.get("isDisposition")
                else "hyper_evolution" if t.get("isAttention") else None)
        note("fugle-ticker", "/stock/intraday/ticker", len(symbols))

    if close_mismatch:
        fund_warnings.append(
            f"{len(close_mismatch)} 檔估值表與 K 線收盤價不一致：{'、'.join(close_mismatch)}")

    if trades_error:
        fund_warnings.append(f"成交金額端點取不到，本次 turnover_value 全部留空：{trades_error}")
    if trade_mismatch:
        fund_warnings.append(
            f"{len(trade_mismatch)} 檔成交股數與 K 線不一致，成交金額留空："
            f"{'、'.join(trade_mismatch)}")

    if missing_quote:
        fund_warnings.append(
            f"{len(missing_quote)} 檔不在當日行情中而略過：{'、'.join(missing_quote)}")

    return {"metrics": metrics, "symbols": symbols, "quotes": quotes,
            "market_date": snap.get("date"),
            "fund_warnings": fund_warnings}, symbols, provenance


def build_daily(bundle: dict, species_by_symbol: dict, balance: dict) -> dict:
    metrics, symbols = bundle["metrics"], bundle["symbols"]
    cap_cfg = balance["capture"]
    iv_ranges = balance["iv"]["ranges"]

    # 遭遇權重：同稀有度階層內依週轉率分配，避免與稀有度基礎率打架。
    by_tier: dict[str, list[float]] = {}
    for s in symbols:
        tier = species_by_symbol[s]["rarity"]
        by_tier.setdefault(tier, []).append(metrics[s].get("turnover_ratio") or 0.0)
    tier_median = {t: (statistics.median(v) or 1.0) for t, v in by_tier.items()}

    monsters = []
    for symbol in symbols:
        m = metrics[symbol]
        sp = species_by_symbol[symbol]
        ind = m["indicators"]
        candle = m["candle"]
        quadrant = ind["aura"]["quadrant"]
        state = cap_cfg["aura_state_map"][quadrant]
        shield = ind["kd"]["shield"] if ind["kd"] else False
        median = tier_median[sp["rarity"]] or 1.0
        turnover = m.get("turnover_ratio") or 0.0

        entry = {
            "symbol": symbol,
            "price": {
                "open": candle["open"], "high": candle["high"],
                "low": candle["low"], "close": candle["close"],
                "change_percent": m["change_percent"],
                "volume": candle["volume"],
                **({"turnover_value": m["turnover_value"]}
                   if m.get("turnover_value") is not None else {}),
            },
            "moving_averages": ind["moving_averages"],
            "weather": ind["weather"],
            "aura": ind["aura"],
            "net_value_shield": net_value_shield(
                m["pb"], sp["base_stats"]["hp"], balance["net_value_shield"]),
            "valuation": {
                "pe": m["pe"], "pb": m["pb"],
                "dividend_yield": m["dividend_yield"],
                "pe_tag": pe_tag(m["pe"], balance["valuation_tags"]),
                "market_cap": m["market_cap"],
                "as_of": m["valuation_as_of"],
                "dividend_year": m["dividend_year"],
                "fiscal_period": m["valuation_fiscal_period"],
            },
            "capture": {
                "cost": round(m["close"] * cap_cfg["price_multiplier"], 2),
                "rate_modifier": cap_cfg["state_modifiers"][state],
                "iv_range": dict(iv_ranges[state]),
            },
            "encounter_weight": round(min(3.0, turnover / median) if median else 1.0, 2),
            "special_state": m["special_state"],
            "multipliers": multipliers(ind["weather"], shield, balance),
        }
        if ind["kd"]:
            entry["kd"] = ind["kd"]
        monsters.append(entry)

    now = datetime.now(TZ).replace(microsecond=0)
    # 結算時刻＝「這一包資料所屬交易日」的開獎時間，不是執行當下那一天的。
    # 原本用 now.replace(hour=...)，排程一旦延後到跨日執行（實測 8/31 那輪在
    # 9/1 01:48 才跑），就會標成隔天 19:00 —— 一個還沒發生的未來時間。
    settled = datetime.strptime(bundle["market_date"], "%Y-%m-%d").replace(
        hour=SETTLEMENT_HOUR, tzinfo=TZ)
    return {
        "schema_version": SCHEMA_VERSION,
        "market_date": bundle["market_date"],
        "settled_at": settled.isoformat(),
        "generation": 1,
        "season": season_of(now),
        "world": world_state(sources.market_index(), balance),
        "monsters": monsters,
    }


def run(size: int, skip_ticker: bool, refreeze: bool = False,
        freeze_on: str | None = None) -> int:
    balance = json.loads((DATA_DIR / "balance.json").read_text())
    bundle, symbols, provenance = collect(size, skip_ticker, refreeze, freeze_on)
    if not symbols:
        print("✗ 沒有任何可用資料")
        return 1

    print("⑩ StatMapper 怪獸化…")
    species, warnings = statmapper.build_species(
        bundle["metrics"], symbols, balance)
    species_by_symbol = {s["symbol"]: s for s in species}

    daily = build_daily(bundle, species_by_symbol, balance)
    now = datetime.now(TZ).replace(microsecond=0)
    periods = {bundle["metrics"][s].get("fiscal_period") for s in symbols}
    periods.discard(None)

    species_doc = {
        "schema_version": SCHEMA_VERSION,
        "generation": 1,
        "season": season_of(now),
        "stats_as_of": daily["market_date"],
        **({"fiscal_period": to_ad_period(sorted(periods)[-1])} if periods else {}),
        "species": species,
    }

    derived = [s for s in symbols
               if bundle["metrics"][s]["eps_source"] == "derived_from_pe"]
    if derived:
        warnings.append(
            f"{len(derived)} 檔的 EPS 由收盤價÷本益比回推（季報未公布）")
    warnings += bundle["fund_warnings"]

    print("⑪ 寫出檔案…")
    (OUT_DIR / "daily").mkdir(parents=True, exist_ok=True)
    write = lambda p, o: p.write_text(json.dumps(o, ensure_ascii=False, indent=2) + "\n")
    write(OUT_DIR / "species.json", species_doc)
    write(OUT_DIR / f"daily/{daily['market_date']}.json", daily)
    write(OUT_DIR / "balance.json", balance)

    manifest.build_index(OUT_DIR, daily["market_date"], species_doc,
                         provenance, warnings)

    # 圖鑑頁的內嵌快照供離線與預覽使用，不同步就會顯示舊數字。
    subprocess.run([sys.executable, str(ROOT / "tools/embed_snapshot.py")],
                   check=False)
    # 規格文件由 balance.json 生成，一併重跑確保與程式讀的數值一致。
    subprocess.run([sys.executable, str(ROOT / "tools/gen_spec.py")], check=False)

    print(f"\n✅ 完成：{len(species)} 隻怪獸 → {OUT_DIR}")
    for w in warnings:
        print(f"  ⚠️ {w}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="呆玩W寶貝圖鑑每日管線")
    ap.add_argument("--size", type=int, default=50, help="名單檔數（預設 50）")
    ap.add_argument("--skip-ticker", action="store_true",
                    help="略過注意股／處置股查詢（逐檔請求，較慢）")
    ap.add_argument("--refreeze", action="store_true",
                    help="重新凍結賽季名單（換季或改用其他日期時使用）")
    ap.add_argument("--freeze-on", metavar="YYYY-MM-DD",
                    help="以指定日期的收盤市值凍結名單，預設為執行當日")
    args = ap.parse_args()
    with single_instance():
        return run(args.size, args.skip_ticker, args.refreeze, args.freeze_on)


if __name__ == "__main__":
    sys.exit(main())
