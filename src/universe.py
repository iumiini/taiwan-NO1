"""選股名單（universe）。

設計文件第十一章定案的候選池為「N 檔主動型 ETF 持股聯集」，但各投信官網
格式不一、需逐家寫擷取器，是目前最大的工程風險。因此此處把名單抽象成
provider：先以市值排名跑通整條管線，ETF 聯集之後作為第二個 provider
插入即可，管線本身不需改動。

稀有度依設計為「世代內」市值排名，故排名一律在選出的名單內重排，
而非沿用全市場名次。
"""

from __future__ import annotations

import json
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def market_caps(quotes: dict[str, dict], profiles: dict[str, dict]) -> dict[str, float]:
    """市值＝已發行普通股數 × 收盤價。兩個來源都免金鑰。"""
    caps: dict[str, float] = {}
    for symbol, profile in profiles.items():
        quote = quotes.get(symbol)
        if not quote:
            continue
        try:
            shares = float(profile["已發行普通股數或TDR原股發行股數"])
        except (KeyError, TypeError, ValueError):
            continue
        close = quote.get("closePrice")
        if shares > 0 and close:
            caps[symbol] = shares * close
    return caps


def top_market_cap(caps: dict[str, float], size: int) -> list[str]:
    """市值前 N 名。第一版 provider——名單現成、可立即跑通全鏈路。"""
    return [s for s, _ in sorted(caps.items(), key=lambda kv: -kv[1])[:size]]


PROVIDERS = {"top_market_cap": top_market_cap}

UNIVERSE_DIR = DATA_DIR / "universe"


def frozen_path(season: str) -> Path:
    return UNIVERSE_DIR / f"{season}.json"


def caps_from_closes(closes: dict[str, float], profiles: dict[str, dict],
                     tradable: set[str] | None = None) -> dict[str, float]:
    """以指定日期的收盤價重算市值。股本不隨日期變動，沿用最新的公司基本資料。

    `tradable` 為每日行情來源涵蓋的代號集合，用來排除拿得到估值、卻拿不到
    每日行情的板塊。實測 6949 沛爾生醫屬**創新板**——限合格投資人交易，
    一般玩家在現實中買不到，行情快照也沒有它，選進名單只會讓每日結算開天窗。
    """
    caps: dict[str, float] = {}
    for symbol, profile in profiles.items():
        close = closes.get(symbol)
        if not close:
            continue
        if tradable is not None and symbol not in tradable:
            continue
        try:
            shares = float(profile["已發行普通股數或TDR原股發行股數"])
        except (KeyError, TypeError, ValueError):
            continue
        if shares > 0:
            caps[symbol] = shares * close
    return caps


def refresh_plan() -> dict[str, str | None]:
    """要重新選股的賽季 → 選股用的收盤日（None＝執行當晚的最新收盤）。"""
    return json.loads((DATA_DIR / "season_roster.json").read_text())["refresh"]


def previous_roster(season: str) -> dict:
    """本季之前最近一份名單檔。檔名 YYYY-Sn 依字串排序即為時間順序。"""
    earlier = sorted(p for p in UNIVERSE_DIR.glob("*.json") if p.stem < season)
    if not earlier:
        # 寧可失敗不發布，也不要默默重選——重選會讓玩家的怪獸憑空消失。
        raise FileNotFoundError(f"{season} 沒有可沿用的前一季名單")
    return json.loads(earlier[-1].read_text())


def carry_over(season: str) -> list[str]:
    """換季但不換成員：沿用前一季的名單與排名，並存成本季的名單檔。"""
    prev = previous_roster(season)
    frozen_path(season).write_text(json.dumps({
        **prev, "season": season, "carried_from": prev["season"],
    }, ensure_ascii=False, indent=2) + "\n")
    return prev["symbols"]


def resolve_season(season: str, caps: dict[str, float], size: int,
                   market_date: str, provider: str = "top_market_cap",
                   refreeze: bool = False) -> tuple[list[str], bool]:
    """取得本賽季的名單。已凍結就沿用，否則以當次的市場資料凍結存檔。

    名單一旦固定就不再隨每日市值波動變動——設計文件第五章的「名單固定」，
    避免玩家的怪獸今天在圖鑑、明天消失。實測 2026/08/06 與 08/12 相隔六天，
    純市值排名就已經換掉一檔（合庫金掉出、瑞昱進榜）。

    哪一季要重選、用哪天的收盤，由呼叫端依 `refresh_plan()` 決定；換季不等於換成員，
    沒有指定重選的賽季走 `carry_over()`。檔案記錄的是 `market_date`（市場資料日）
    而非系統日期，兩者在收盤後跨日執行時會不同。

    稀有度是世代內市值排名，因此排名順序也一併凍結，不隨股價每日重排。
    回傳 (名單, 是否為本次凍結)。
    """
    path = frozen_path(season)
    if path.exists() and not refreeze:
        return json.loads(path.read_text())["symbols"], False

    symbols = PROVIDERS[provider](caps, size)
    UNIVERSE_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "season": season,
        "provider": provider,
        "size": len(symbols),
        "market_date": market_date,
        "note": "名單與排名以 market_date 當日收盤市值凍結；稀有度依此排名切分金字塔。"
                "之後的賽季沿用這份，直到 data/season_roster.json 指定重選。",
        "symbols": symbols,
    }, ensure_ascii=False, indent=2) + "\n")
    return symbols, True


def load_elements() -> dict:
    return json.loads((DATA_DIR / "elements.json").read_text())


def element_of(symbol: str, industry: str | None, table: dict) -> str:
    """屬性系。逐檔覆寫優先於產業別對照——產業別分不出電信與網通等個案。"""
    if symbol in table["overrides"]:
        return table["overrides"][symbol]
    return table["by_industry"].get(industry or "", table["fallback"])
