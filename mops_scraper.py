#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MOPS 台灣公開資訊觀測站 - 財務報表自動化爬蟲（優化版）

功能：
  - 批次模式（batch）：從 CSV 讀取任務清單，自動爬取全部報表
  - 互動模式（interactive）：手動輸入公司代碼、年度、季別、報表類型
  - 檢查模式（check）：比對已下載檔案，列出缺失的報表
  - 重跑模式（retry）：只重跑上次失敗的任務

優化項目：
  1. requests.Session 連線重用 + cookie 保持
  2. 進度批次存檔（每 N 筆存一次，降低磁碟 I/O）
  3. Ctrl+C 優雅中斷（攔截信號，存好進度再結束）
  4. 失敗任務輸出為 CSV（可直接餵回重跑）
  5. 全域速率限制（跨執行緒共用節流閥）
  6. 表格解析過濾雜訊（跳過列數太少的非報表表格）
  7. logging 模組（可控制等級 + 同時寫入 log 檔）
  8. 偵測「查無資料」等 MOPS 的 HTML 錯誤回應
"""

import os
import csv
import json
import random
import time
import signal
import sys
import argparse
import threading
import logging
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from bs4 import BeautifulSoup
import pandas as pd


# ============================================================
# 全域設定
# ============================================================

URLS = [
    "https://mops.twse.com.tw/mops/web/t164sb03",  # 1: 資產負債表
    "https://mops.twse.com.tw/mops/web/t164sb04",  # 2: 綜合損益表
    "https://mops.twse.com.tw/mops/web/t164sb05",  # 3: 現金流量表
    "https://mops.twse.com.tw/mops/web/t164sb06",  # 4: 權益變動表
]

REPORT_TYPES = ["資產負債表", "綜合損益表", "現金流量表", "權益變動表"]

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:121.0) "
    "Gecko/20100101 Firefox/121.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.2 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36 Edg/119.0.0.0",
]

# MOPS 回傳 HTML 中常見的錯誤訊息關鍵字
MOPS_ERROR_PATTERNS = [
    "查無資料",
    "查無所需資料",
    "資料庫中查無需求資料",
    "沒有符合條件的資料",
    "請輸入公司代號",
]

DEFAULT_OUTPUT_DIR = "output"
DEFAULT_PROGRESS_FILE = "completed_tasks.json"
DEFAULT_FAILED_CSV = "failed_tasks.csv"
DEFAULT_LOG_FILE = "scraper.log"
DEFAULT_MAX_WORKERS = 3
DEFAULT_DELAY_MIN = 2.0
DEFAULT_DELAY_MAX = 5.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_DELAY = 10.0
DEFAULT_SAVE_EVERY = 20           # 每完成 N 筆存一次進度

# 執行緒安全的鎖和旗標
_progress_lock = threading.Lock()
_rate_lock = threading.Lock()     # [優化5] 全域速率限制用的鎖
_last_request_time = 0.0          # [優化5] 上一次請求的時間戳
_shutdown_flag = threading.Event()  # [優化3] Ctrl+C 信號旗標


# ============================================================
# [優化7] logging 設定
# ============================================================

def setup_logging(log_file=DEFAULT_LOG_FILE, verbose=False):
    """設定 logging：同時輸出到終端和 log 檔。"""
    log_level = logging.DEBUG if verbose else logging.INFO

    logger = logging.getLogger("mops")
    logger.setLevel(log_level)

    # 終端 handler
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(log_level)
    console.setFormatter(logging.Formatter("%(message)s"))

    # 檔案 handler（包含時間戳記，方便事後檢查）
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(message)s",
                          datefmt="%Y-%m-%d %H:%M:%S")
    )

    logger.addHandler(console)
    logger.addHandler(file_handler)
    return logger


log = logging.getLogger("mops")


# ============================================================
# [優化3] Ctrl+C 優雅中斷
# ============================================================

def signal_handler(signum, frame):
    """攔截 Ctrl+C，設定關閉旗標讓執行緒自行結束。"""
    log.warning("\n收到中斷信號，正在安全停止（等待進行中的任務完成）...")
    _shutdown_flag.set()


# ============================================================
# [優化5] 全域速率限制
# ============================================================

def global_rate_limit(min_interval):
    """
    跨執行緒的全域節流：確保任意兩次請求之間
    至少間隔 min_interval 秒。
    """
    global _last_request_time
    with _rate_lock:
        now = time.time()
        elapsed = now - _last_request_time
        if elapsed < min_interval:
            time.sleep(min_interval - elapsed)
        _last_request_time = time.time()


# ============================================================
# 進度追蹤（斷點續爬）
# ============================================================

def load_completed_tasks(file_path):
    """從 JSON 載入已完成的任務 ID。"""
    if os.path.exists(file_path):
        with open(file_path, "r", encoding="utf-8") as f:
            return set(json.load(f))
    return set()


def save_completed_tasks(completed_set, file_path):
    """[優化2] 將進度存入 JSON（執行緒安全）。"""
    with _progress_lock:
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(sorted(completed_set), f, ensure_ascii=False, indent=2)


def make_task_id(company_code, year, season, report_type):
    return f"{company_code}_{year}_{season}_{report_type}"


def make_filename(company_code, year, season, report_type_index):
    return f"{company_code}_{year}_{season}_{REPORT_TYPES[report_type_index]}.csv"


# ============================================================
# [優化4] 失敗任務輸出為可重跑的 CSV
# ============================================================

def save_failed_tasks_csv(failed_list, output_path):
    """
    把失敗的任務存成跟原始任務清單同格式的 CSV，
    這樣可以直接用 batch -c failed_tasks.csv 重跑。
    """
    if not failed_list:
        return
    with open(output_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=["company_code", "year", "season", "report_type"])
        writer.writeheader()
        writer.writerows(failed_list)
    log.info(f"失敗任務已寫入 → {output_path}（可直接用 batch -c 重跑）")


# ============================================================
# [優化1] 建立共用 Session
# ============================================================

def create_session():
    """建立 requests.Session，啟用連線重用和 cookie 保持。"""
    session = requests.Session()
    # 預設的 headers（每次請求時 User-Agent 還會隨機替換）
    session.headers.update({
        "Referer": "https://mops.twse.com.tw/mops/web/t164sb03",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    })
    return session


# ============================================================
# 網頁抓取
# ============================================================

def build_post_data(company_code, year, season):
    """建立 POST 表單資料。年份自動轉為民國年。"""
    return {
        "encodeURIComponent": "1",
        "step": "1",
        "firstin": "1",
        "off": "1",
        "TYPEK": "sii",
        "isnew": "false",
        "co_id": str(company_code),
        "year": str(int(year) - 1911),
        "season": str(season),
    }


def fetch_page(session, url, post_data, delay_min, max_retries=3, retry_delay=10.0):
    """
    [優化1] 用共用 Session 發送請求。
    [優化5] 請求前先通過全域速率限制。
    [優化8] 回傳前檢查 MOPS 的錯誤訊息。
    """
    for attempt in range(1, max_retries + 1):
        # [優化3] 若收到中斷信號，立刻停止
        if _shutdown_flag.is_set():
            return None

        try:
            # [優化5] 全域節流：保證請求間隔
            global_rate_limit(delay_min)

            # 每次隨機換 User-Agent
            session.headers["User-Agent"] = random.choice(USER_AGENTS)

            resp = session.post(url, data=post_data, timeout=30)
            resp.raise_for_status()

            html_text = resp.text
            soup = BeautifulSoup(html_text, "html.parser")

            # [優化8] 檢查 MOPS 是否回傳錯誤訊息
            page_text = soup.get_text()
            for pattern in MOPS_ERROR_PATTERNS:
                if pattern in page_text:
                    log.warning(f"  MOPS 回應「{pattern}」，此筆無資料。")
                    return None  # 不需要重試，確實沒有資料

            return soup

        except requests.exceptions.HTTPError as e:
            log.warning(f"  HTTP 錯誤: {e}（第 {attempt}/{max_retries} 次）")
        except requests.exceptions.ConnectionError as e:
            log.warning(f"  連線錯誤: {e}（第 {attempt}/{max_retries} 次）")
        except requests.exceptions.Timeout:
            log.warning(f"  請求逾時（第 {attempt}/{max_retries} 次）")
        except Exception as e:
            log.warning(f"  未知錯誤: {e}（第 {attempt}/{max_retries} 次）")

        if attempt < max_retries:
            wait = retry_delay + random.uniform(0, 5)
            log.info(f"  等待 {wait:.1f} 秒後重試...")
            time.sleep(wait)

    log.error("  已達最大重試次數，放棄。")
    return None


# ============================================================
# [優化6] HTML 表格解析（過濾雜訊）
# ============================================================

def parse_financial_table(soup):
    """
    解析財務報表表格。
    優先找 class='hasBorder'；找不到時用所有表格，
    但跳過列數太少的表格（通常是導覽列或頁尾）。
    """
    # 優先使用 hasBorder
    table = soup.find("table", class_="hasBorder")
    if table:
        tables = [table]
    else:
        # fallback：取所有表格，但過濾掉太小的
        all_tables = soup.find_all("table")
        tables = [t for t in all_tables if len(t.find_all("tr")) >= 3]

    if not tables:
        return []

    data = []
    for tbl in tables:
        for row in tbl.find_all("tr"):
            cols = row.find_all(["th", "td"])
            row_data = []
            for col in cols:
                colspan = int(col.get("colspan", 1))
                text = col.text.strip().replace(",", "")
                text = text.replace("％", "").replace("%", "")
                row_data.extend([text] * colspan)
            # 跳過全空列
            if any(cell != "" for cell in row_data):
                data.append(row_data)

    return data


def normalize_table(data):
    """每列欄位數對齊。"""
    if not data:
        return []
    max_cols = max(len(row) for row in data)
    for row in data:
        if len(row) < max_cols:
            row.extend([""] * (max_cols - len(row)))
    return data


def to_dataframe(data):
    """二維陣列轉 DataFrame，第一列當欄位名。"""
    if len(data) < 2:
        return None
    data = normalize_table(data)
    return pd.DataFrame(data[1:], columns=data[0])


# ============================================================
# 批次模式
# ============================================================

def process_single_task(session, task, output_dir, completed_tasks,
                        delay_min, max_retries, retry_delay):
    """處理單一爬取任務（在執行緒中執行）。"""
    # [優化3] 若收到中斷信號，直接返回
    if _shutdown_flag.is_set():
        return "skipped", task, None

    company_code = task["company_code"]
    year = task["year"]
    season = task["season"]
    report_type = int(task["report_type"])
    report_idx = report_type - 1

    task_id = make_task_id(company_code, year, season, report_type)
    filename = make_filename(company_code, year, season, report_idx)
    filepath = os.path.join(output_dir, filename)

    # 已完成 → 跳過
    if task_id in completed_tasks or os.path.exists(filepath):
        with _progress_lock:
            completed_tasks.add(task_id)
        return "skipped", task, filename

    log.info(f"[爬取] {filename} ...")

    soup = fetch_page(session, URLS[report_idx],
                      build_post_data(company_code, year, season),
                      delay_min, max_retries, retry_delay)
    if not soup:
        return "failed", task, filename

    data = parse_financial_table(soup)
    if not data:
        log.warning(f"  {filename} 解析不到表格")
        return "failed", task, filename

    df = to_dataframe(data)
    if df is None or df.empty:
        log.warning(f"  {filename} DataFrame 為空")
        return "failed", task, filename

    df.to_csv(filepath, index=False, encoding="utf_8_sig")
    log.info(f"  [完成] → {filepath}")

    with _progress_lock:
        completed_tasks.add(task_id)

    # 隨機附加延遲（在全域節流之上再加一些隨機性）
    time.sleep(random.uniform(0, 1.0))
    return "success", task, filename


def run_batch_mode(args):
    """批次模式主函式。"""
    csv_path = args.csv
    output_dir = args.output
    progress_file = args.progress
    max_workers = args.workers
    delay_min = args.delay_min
    max_retries = args.retries
    retry_delay = args.retry_delay
    save_every = args.save_every

    os.makedirs(output_dir, exist_ok=True)

    # 讀取任務
    tasks = []
    with open(csv_path, "r", newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            tasks.append(row)

    total = len(tasks)
    completed_tasks = load_completed_tasks(progress_file)

    log.info(f"任務總數：{total}")
    log.info(f"已完成：{len(completed_tasks)}")
    log.info(f"輸出目錄：{output_dir}")
    log.info(f"執行緒數：{max_workers}")
    log.info(f"最小請求間隔：{delay_min} 秒")
    log.info(f"每 {save_every} 筆存一次進度")
    log.info("-" * 60)

    stats = {"success": 0, "skipped": 0, "failed": 0}
    failed_task_list = []   # [優化4] 收集失敗的原始 task dict
    unsaved_count = 0       # [優化2] 距離上次存檔又完成了幾筆

    # [優化3] 註冊 Ctrl+C 處理器
    original_handler = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, signal_handler)

    # [優化1] 每個執行緒用自己的 Session（Session 本身非執行緒安全）
    thread_local = threading.local()

    def get_session():
        if not hasattr(thread_local, "session"):
            thread_local.session = create_session()
        return thread_local.session

    def worker(task):
        return process_single_task(
            get_session(), task, output_dir, completed_tasks,
            delay_min, max_retries, retry_delay
        )

    try:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(worker, task): task for task in tasks}

            for i, future in enumerate(as_completed(futures), 1):
                # [優化3] 若已收到中斷信號，取消剩餘任務
                if _shutdown_flag.is_set():
                    for f in futures:
                        f.cancel()
                    break

                try:
                    result, task_data, filename = future.result()
                    stats[result] += 1
                    if result == "failed":
                        failed_task_list.append(task_data)
                    if result == "success":
                        unsaved_count += 1
                except Exception as e:
                    stats["failed"] += 1
                    log.error(f"  [例外] 未預期錯誤: {e}")

                # [優化2] 每 save_every 筆存一次進度
                if unsaved_count >= save_every:
                    save_completed_tasks(completed_tasks, progress_file)
                    unsaved_count = 0

                # 定期印進度
                if i % 50 == 0:
                    log.info(
                        f">>> 進度：{i}/{total} "
                        f"(成功 {stats['success']} / 跳過 {stats['skipped']} "
                        f"/ 失敗 {stats['failed']})"
                    )

    except KeyboardInterrupt:
        log.warning("強制中斷。")
    finally:
        # [優化3] 不管怎樣都存一次進度
        save_completed_tasks(completed_tasks, progress_file)
        signal.signal(signal.SIGINT, original_handler)

    log.info("")
    log.info("=" * 60)
    log.info("批次爬取完成！")
    log.info(f"  成功：{stats['success']}")
    log.info(f"  跳過：{stats['skipped']}")
    log.info(f"  失敗：{stats['failed']}")
    log.info("=" * 60)

    # [優化4] 失敗的任務存成可重跑的 CSV
    if failed_task_list:
        save_failed_tasks_csv(failed_task_list, DEFAULT_FAILED_CSV)


# ============================================================
# 互動模式
# ============================================================

def run_interactive_mode(args):
    """互動模式主函式。"""
    output_dir = args.output
    os.makedirs(output_dir, exist_ok=True)
    session = create_session()  # [優化1]

    while True:
        print("\n" + "=" * 50)
        choice = input("是否繼續查詢？(y/n): ").strip().lower()
        if choice == "n":
            print("程式結束。")
            break

        company_code = input("請輸入公司代碼（如 2330）: ").strip()
        year = input("請輸入年度（西元年，如 2023）: ").strip()
        season_input = input("請輸入季別（1/2/3/4），輸入 5 爬全年: ").strip()

        print("報表類型：")
        for i, name in enumerate(REPORT_TYPES, 1):
            print(f"  {i} - {name}")
        report_input = input("請選擇（1-4）: ").strip()

        if report_input not in ["1", "2", "3", "4"]:
            print("[錯誤] 報表類型無效。")
            continue

        report_idx = int(report_input) - 1
        seasons = ["01", "02", "03", "04"] if season_input == "5" else [season_input]

        all_data = []
        first_header = True

        for season in seasons:
            print(f"  正在爬取 Q{season} ...")
            soup = fetch_page(session, URLS[report_idx],
                              build_post_data(company_code, year, season),
                              delay_min=1.0)
            if soup:
                data = parse_financial_table(soup)
                if data:
                    if first_header:
                        all_data.extend(data)
                        first_header = False
                    else:
                        all_data.extend(data[2:])
                else:
                    print(f"  [警告] Q{season} 沒有解析到資料")
            else:
                print(f"  [警告] Q{season} 請求失敗")

            time.sleep(random.uniform(1, 3))

        if not all_data:
            print("[錯誤] 沒有獲取到任何資料。")
            continue

        df = to_dataframe(all_data)
        if df is None or df.empty:
            print("[錯誤] 資料轉換失敗。")
            continue

        season_label = "ALL" if season_input == "5" else season_input
        filename = f"{company_code}_{year}_{season_label}_{REPORT_TYPES[report_idx]}.csv"
        filepath = os.path.join(output_dir, filename)
        df.to_csv(filepath, index=False, encoding="utf_8_sig")
        print(f"[完成] → {filepath}")

    session.close()


# ============================================================
# 檢查模式
# ============================================================

def run_check_mode(args):
    """檢查模式：列出缺失檔案。"""
    csv_path = args.csv
    output_dir = args.output

    if not os.path.exists(output_dir):
        log.error(f"目錄 {output_dir} 不存在。先跑一次 batch 或手動建立。")
        return

    downloaded = set(os.listdir(output_dir))
    missing = []
    missing_tasks = []
    total = 0

    with open(csv_path, "r", newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            total += 1
            idx = int(row["report_type"]) - 1
            filename = make_filename(row["company_code"], row["year"],
                                     row["season"], idx)
            if filename not in downloaded:
                missing.append(filename)
                missing_tasks.append(row)

    log.info(f"任務總數：{total}")
    log.info(f"已下載：{total - len(missing)}")
    log.info(f"缺失：{len(missing)}")

    if missing:
        log.info("\n缺失（前 50 個）：")
        for name in missing[:50]:
            log.info(f"  {name}")
        if len(missing) > 50:
            log.info(f"  ... 還有 {len(missing) - 50} 個")

        # [優化4] 缺失清單也存成可重跑的 CSV
        save_failed_tasks_csv(missing_tasks, "missing_tasks.csv")
    else:
        log.info("\n全部已下載！")


# ============================================================
# 命令列入口
# ============================================================

def build_parser():
    parser = argparse.ArgumentParser(
        description="MOPS 財務報表自動化爬蟲（優化版）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
使用範例：
  # 批次爬取
  python mops_scraper.py batch -c companies_all_reports_2016_2019_.csv

  # 自訂參數
  python mops_scraper.py batch -c tasks.csv -o data -w 2 --delay-min 3

  # 只重跑上次失敗的任務
  python mops_scraper.py batch -c failed_tasks.csv

  # 互動模式
  python mops_scraper.py interactive

  # 檢查缺失（缺失清單會自動存成 missing_tasks.csv）
  python mops_scraper.py check -c companies.csv -o output

  # 查看詳細 debug 訊息
  python mops_scraper.py batch -c tasks.csv -v
        """,
    )

    parser.add_argument("-v", "--verbose", action="store_true", help="顯示 DEBUG 等級的詳細訊息")

    sub = parser.add_subparsers(dest="mode", help="執行模式")

    # batch
    p_b = sub.add_parser("batch", help="批次爬取")
    p_b.add_argument("-c", "--csv", required=True, help="任務 CSV")
    p_b.add_argument("-o", "--output", default=DEFAULT_OUTPUT_DIR, help="輸出目錄")
    p_b.add_argument("-p", "--progress", default=DEFAULT_PROGRESS_FILE, help="進度記錄檔")
    p_b.add_argument("-w", "--workers", type=int, default=DEFAULT_MAX_WORKERS, help="執行緒數 (預設 3)")
    p_b.add_argument("--delay-min", type=float, default=DEFAULT_DELAY_MIN, help="最小請求間隔秒 (預設 2)")
    p_b.add_argument("--retries", type=int, default=DEFAULT_MAX_RETRIES, help="重試次數 (預設 3)")
    p_b.add_argument("--retry-delay", type=float, default=DEFAULT_RETRY_DELAY, help="重試等待秒 (預設 10)")
    p_b.add_argument("--save-every", type=int, default=DEFAULT_SAVE_EVERY, help="每 N 筆存進度 (預設 20)")

    # interactive
    p_i = sub.add_parser("interactive", help="互動查詢")
    p_i.add_argument("-o", "--output", default=DEFAULT_OUTPUT_DIR, help="輸出目錄")

    # check
    p_c = sub.add_parser("check", help="檢查缺失")
    p_c.add_argument("-c", "--csv", required=True, help="任務 CSV")
    p_c.add_argument("-o", "--output", default=DEFAULT_OUTPUT_DIR, help="輸出目錄")

    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()

    if args.mode is None:
        parser.print_help()
        print("\n請選擇模式：batch / interactive / check")
        return

    # [優化7] 初始化 logging
    global log
    log = setup_logging(
        log_file=DEFAULT_LOG_FILE,
        verbose=getattr(args, "verbose", False)
    )

    log.info("=" * 60)
    log.info("  MOPS 財務報表自動化爬蟲（優化版）")
    log.info(f"  模式：{args.mode}")
    log.info(f"  時間：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    log.info("=" * 60)

    if args.mode == "batch":
        run_batch_mode(args)
    elif args.mode == "interactive":
        run_interactive_mode(args)
    elif args.mode == "check":
        run_check_mode(args)


if __name__ == "__main__":
    main()
