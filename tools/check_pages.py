"""檢查詳細頁有沒有講到別家公司。

用真的瀏覽器逐一打開名單內每一檔的 detail.html，看畫面上的文字：
  1. 頁籤標題與內文必須是這一檔（資料沒載入時頁面會退回內嵌的台積電快照）
  2. 不可以出現名單內其他公司的名稱

由來：說明文字曾寫死「台積電」，2026-08-12 起能切換公司後，其他公司的頁面都講錯，
直到 2026-12-25 才修。validate.py 只看資料，看不到這類網頁文案的錯。
只抓得到「講錯公司」，抓不到其他內容錯誤。

用法（需要 pip install playwright 與系統的 Chrome）：
    python3 tools/check_pages.py              # 檢查 site/
    python3 tools/check_pages.py <網站目錄>

CHROME_PATH 可指定瀏覽器執行檔；沒設就用系統安裝的 Chrome。
"""

import json
import os
import re
import sys
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import TimeoutError as PageTimeout
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent

# 說明預設收合，要先展開才讀得到；提示文字與無障礙標籤也一併檢查。
READ_TEXT = """() => {
  document.querySelectorAll("details").forEach(d => { d.open = true; });
  const attrs = [...document.querySelectorAll("[title], [aria-label]")]
    .flatMap(e => [e.getAttribute("title"), e.getAttribute("aria-label")]);
  return [document.body.innerText, ...attrs.filter(Boolean)].join("\\n");
}"""


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def other_names(text: str, own: str, pattern: re.Pattern) -> list:
    """回傳 (別家公司名稱, 所在那一行)。"""
    return [(name, line.strip())
            for line in text.splitlines()
            for name in sorted(set(pattern.findall(line)) - {own})]


def check(site: Path) -> list:
    index = json.loads((site / "data/index.json").read_text())
    species = json.loads((site / "data" / index["files"]["species"]["path"]).read_text())["species"]
    if not species:
        return ["名單是空的，沒有頁面可以檢查"]

    # 長的名稱排前面，避免「台塑化」被當成「台塑」。
    names = sorted((s["name"] for s in species), key=len, reverse=True)
    pattern = re.compile("|".join(map(re.escape, names)))

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(site)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}/detail.html?symbol="

    errors = []
    chrome = os.environ.get("CHROME_PATH")
    with sync_playwright() as p:
        browser = p.chromium.launch(**({"executable_path": chrome} if chrome else {"channel": "chrome"}))
        page = browser.new_page()
        page.set_default_timeout(15000)
        for s in species:
            symbol, name = s["symbol"], s["name"]
            label = f"{symbol} {name}"
            try:
                page.goto(base + symbol, wait_until="load")
                page.wait_for_function("t => document.title.includes(t)", arg=f"No.{label} ")
            except PageTimeout:
                errors.append(f"{label}：頁面沒有顯示這家公司（標題是「{page.title()}」）")
                continue
            text = page.evaluate(READ_TEXT)
            if name not in text:
                errors.append(f"{label}：內文沒有出現自己的名稱")
            for other, line in other_names(text, name, pattern):
                errors.append(f"{label}：講到「{other}」→ {line[:60]}")
        browser.close()
    server.shutdown()
    print(f"檢查了 {len(species)} 家的詳細頁")
    return errors


def main(site: Path) -> int:
    errors = check(site)
    if errors:
        print(f"\n❌ {len(errors)} 個問題：")
        for e in errors:
            print(f"  - {e}")
        return 1
    print("✅ 每一頁都只講自己那一家")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "site"))
