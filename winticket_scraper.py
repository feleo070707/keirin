"""
winticket_scraper.py — WINTICKET (winticket.jp) からの競輪レースデータ取得

設計方針:
- netkeirin_scraper.py と同じ外部インターフェース
  - fetch_race_result(race_id, sleep) → dict
  - fetch_day(date, venue, races, sleep, cache) → {race_no: dict}
  - fetch_day_parallel(...)
  - fetch_narabi_yoso(race_id) → list
- race_id は既存と同じ "YYYYMMDDVVNN" 形式を維持
- 内部で discovery API を使って kaisai_id + day_index を解決

URLパターン:
  出走表 : /keirin/{slug}/racecard/{kaisai_id}/{day}/{race_no}
  結果   : /keirin/{slug}/raceresult/{kaisai_id}/{day}/{race_no}
  Discovery: /keirin/racecard (今日の開催一覧)
"""

from __future__ import annotations
import os
import re
import json
import time
import sqlite3
import pickle
import threading
import concurrent.futures
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Tuple, Union, Any
from urllib.parse import urljoin

import requests
import pandas as pd
from bs4 import BeautifulSoup


# =============================================================
# 会場マップ (JKA標準コード ↔ winticketスラグ)
# =============================================================
VENUE_CODE = {
    "函館": "11", "青森": "12", "いわき平": "13",
    "弥彦": "21", "前橋": "22", "取手": "23", "宇都宮": "24",
    "大宮": "25", "西武園": "26", "京王閣": "27", "立川": "28",
    "松戸": "31", "千葉": "32", "川崎": "34", "平塚": "35",
    "小田原": "36", "伊東": "37", "伊東温泉": "37", "静岡": "38",
    "名古屋": "42", "岐阜": "43", "大垣": "44", "豊橋": "45",
    "富山": "46", "松阪": "47", "四日市": "48",
    "福井": "51", "奈良": "53", "向日町": "54", "和歌山": "55", "岸和田": "56",
    "玉野": "61", "広島": "62", "防府": "63",
    "高松": "71", "小松島": "73", "高知": "74", "松山": "75",
    "小倉": "81", "久留米": "83", "武雄": "84", "佐世保": "85",
    "別府": "86", "熊本": "87",
}

# 会場コード → URLスラグ
SLUG_BY_CODE: Dict[str, str] = {
    "11": "hakodate", "12": "aomori", "13": "iwakidaira",
    "21": "yahiko", "22": "maebashi", "23": "toride", "24": "utsunomiya",
    "25": "omiya", "26": "seibuen", "27": "keiokaku", "28": "tachikawa",
    "31": "matsudo", "32": "chiba", "34": "kawasaki", "35": "hiratsuka",
    "36": "odawara", "37": "ito", "38": "shizuoka",
    "42": "nagoya", "43": "gifu", "44": "ogaki", "45": "toyohashi",
    "46": "toyama", "47": "matsusaka", "48": "yokkaichi",
    "51": "fukui", "53": "nara", "54": "mukomachi", "55": "wakayama", "56": "kishiwada",
    "61": "tamano", "62": "hiroshima", "63": "hofu",
    "71": "takamatsu", "73": "komatsushima", "74": "kochi", "75": "matsuyama",
    "81": "kokura", "83": "kurume", "84": "takeo", "85": "sasebo",
    "86": "beppu", "87": "kumamoto",
}

CODE_BY_SLUG: Dict[str, str] = {v: k for k, v in SLUG_BY_CODE.items()}

BASE = "https://www.winticket.jp"
DEFAULT_SLEEP = 0.2   # WINTICKETは大規模インフラなので短めでOK (旧: 0.7)
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ja,en-US;q=0.9",
}

# HTTPコネクションを再利用するためのSession(TCP接続を毎回張り直さない → 30〜50%高速化)
_session_local = threading.local()
def _get_session() -> requests.Session:
    """スレッドごとに独立した Session を返す(requests.Session はスレッドセーフではない)"""
    if not hasattr(_session_local, "session"):
        s = requests.Session()
        s.headers.update(HEADERS)
        # HTTP keep-alive + リトライ無し
        adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=8)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        _session_local.session = s
    return _session_local.session


def _http_get(url: str, timeout: int = 15) -> requests.Response:
    """Session 経由の GET(コネクション再利用)"""
    return _get_session().get(url, timeout=timeout)


# =============================================================
# race_id ユーティリティ
# =============================================================
def build_race_id(date: str, venue: str, race_no: int) -> str:
    """date='YYYYMMDD', venue=会場名 or 場コード, race_no=1〜12 → 'YYYYMMDDVVNN'"""
    code = VENUE_CODE.get(venue, venue)
    return f"{date}{code}{int(race_no):02d}"


def parse_race_id(race_id: str) -> Tuple[str, str, int]:
    """'YYYYMMDDVVNN' → (date_str, venue_code, race_no)"""
    m = re.match(r"^(\d{8})(\d{2})(\d{2})$", race_id)
    if not m:
        raise ValueError(f"Invalid race_id: {race_id}")
    return m.group(1), m.group(2), int(m.group(3))


# =============================================================
# discovery: /keirin/racecard で kaisai_id+day_index を取得
# =============================================================
class KaisaiResolver:
    """
    (date, venue_code) → (kaisai_id, day_index, slug) の解決と永続キャッシュ。

    キャッシュ: ./winticket_kaisai_cache.json
      {
        "20260513_73": {"kaisai_id": "2026051373", "day": 1, "slug": "komatsushima"},
        "20260514_73": {"kaisai_id": "2026051373", "day": 2, "slug": "komatsushima"},
        "20260515_73": {"kaisai_id": "2026051373", "day": 3, "slug": "komatsushima"},
        ...
      }
    """
    CACHE_FILE = "winticket_kaisai_cache.json"

    def __init__(self):
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._load()

    def _load(self):
        if os.path.exists(self.CACHE_FILE):
            try:
                with open(self.CACHE_FILE, encoding="utf-8") as f:
                    self._cache = json.load(f)
            except Exception as e:
                print(f"[WARN] kaisai cache読み込み失敗: {e}")
                self._cache = {}

    def _save(self):
        try:
            with open(self.CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump(self._cache, f, ensure_ascii=False, indent=1)
        except Exception as e:
            print(f"[WARN] kaisai cache保存失敗: {e}")

    def get(self, date: str, venue_code: str) -> Optional[Dict[str, Any]]:
        """キャッシュから取得(なければNone)"""
        key = f"{date}_{venue_code}"
        return self._cache.get(key)

    def put(self, date: str, venue_code: str, kaisai_id: str, day: int, slug: str):
        key = f"{date}_{venue_code}"
        with self._lock:
            self._cache[key] = {"kaisai_id": kaisai_id, "day": day, "slug": slug}
            self._save()

    def resolve(self, date: str, venue_code: str,
                sleep: float = DEFAULT_SLEEP) -> Optional[Dict[str, Any]]:
        """
        指定日・場の kaisai_id + day_index を取得。
        まずキャッシュ → discovery API → ヒューリスティック の順に試す。
        """
        # 1. キャッシュヒット
        hit = self.get(date, venue_code)
        if hit:
            return hit

        slug = SLUG_BY_CODE.get(venue_code)
        if not slug:
            print(f"[WARN] unknown venue_code: {venue_code}")
            return None

        # 2. discovery: /keirin/racecard を叩いて今日の全開催を取得 → そこから解決
        #    実は date_param に対応しているか不明。試して、結果を全部キャッシュに入れる
        try:
            results = self._discover_for_date(date, sleep=sleep)
            if results:
                # date+venue_codeで該当を返す
                for rec in results:
                    self.put(date, rec["venue_code"], rec["kaisai_id"], rec["day"], rec["slug"])
                hit = self.get(date, venue_code)
                if hit:
                    return hit
        except Exception as e:
            print(f"[WARN] discovery失敗 {date} {venue_code}: {e}")

        # 3. ヒューリスティック: kaisai_id を試行
        #    パターン: kaisai_id = (date - n)+venue_code, day_index = n+1
        #    keirinの開催は通常1〜6日。安全側で6日まで遡る
        for offset in range(0, 6):
            try:
                meeting_start = (datetime.strptime(date, "%Y%m%d")
                                 - timedelta(days=offset)).strftime("%Y%m%d")
                candidate_kaisai = f"{meeting_start}{venue_code}"
                day_index = offset + 1
                url = f"{BASE}/keirin/{slug}/racecard/{candidate_kaisai}/{day_index}/1"
                res = _http_get(url, timeout=10)
                time.sleep(sleep)
                if res.status_code == 200 and self._page_is_valid(res.text, date):
                    self.put(date, venue_code, candidate_kaisai, day_index, slug)
                    return {"kaisai_id": candidate_kaisai, "day": day_index, "slug": slug}
            except Exception as e:
                print(f"[WARN] probe失敗 offset={offset}: {e}")

        return None

    def _discover_for_date(self, date: str, sleep: float) -> List[Dict[str, Any]]:
        """/keirin/racecard/{date} を叩いてその日の開催情報リストを取得 (メモリキャッシュあり)"""
        # メモリキャッシュ (同一セッション内で同じ日付は1回しか叩かない)
        if not hasattr(self, "_discovery_cache"):
            self._discovery_cache = {}
        if date in self._discovery_cache:
            return self._discovery_cache[date]

        today = datetime.now().strftime("%Y%m%d")
        if date == today:
            url = f"{BASE}/keirin/racecard"
        else:
            url = f"{BASE}/keirin/racecard/{date}"

        res = _http_get(url, timeout=15)
        time.sleep(sleep)
        if res.status_code != 200:
            self._discovery_cache[date] = []
            return []

        records = self._parse_discovery(res.text)
        self._discovery_cache[date] = records
        return records

    @staticmethod
    def _parse_discovery(html: str) -> List[Dict[str, Any]]:
        """
        discoveryページHTMLをパース → 開催情報リスト返却

        各カード(`CardHeader___Wrapper` 構造)から以下を抽出:
          - 会場スラグ / 名前
          - kaisai_id, day_index, venue_code
          - 開催期間 (開始日 〜 終了日) → day_label の生成に使用
          - グレード (F1/F2/G3 など)
        """
        soup = BeautifulSoup(html, "html.parser")
        results: List[Dict[str, Any]] = []
        seen = set()

        pattern = re.compile(r"^/keirin/([a-z]+)/racecard/(\d{10})/(\d+)/\d+$")

        # 各カード単位で走査
        cards = soup.find_all(class_=lambda c: c and "CardHeader___Wrapper" in c)

        # 会場リンク用パターン (/keirin/{slug}/racecard または /keirin/{slug}/...)
        venue_link_pattern = re.compile(r"^/keirin/([a-z]+)/racecard$")

        for card_header in cards:
            # CardHeader 内の会場名リンクから「このカードが本来扱う slug」を取得
            # 例: /keirin/utsunomiya/racecard → slug='utsunomiya'
            title_link = card_header.find("a", href=venue_link_pattern)
            header_slug = ""
            if title_link:
                m_title = venue_link_pattern.match(title_link.get("href", ""))
                if m_title:
                    header_slug = m_title.group(1)

            # カードのルート(=次の親のStack要素)を探す
            card_root = card_header.parent
            while card_root is not None:
                # racecard リンクを含む祖先を探す
                if card_root.find("a", href=pattern):
                    break
                card_root = card_root.parent
            if card_root is None:
                continue

            # 会場名取得(後述でslugから再決定するが、フォールバック用)
            venue_name = title_link.get_text(strip=True).replace("競輪", "") if title_link else ""

            # グレード
            grade = ""
            grade_svg = card_header.find(attrs={"aria-label": re.compile(r"^(F[12]|G[123])$")})
            if grade_svg:
                grade = grade_svg.get("aria-label", "")

            # レースリンクから kaisai_id, day, slug, レース番号を取得
            # 注意: 「最近のレース」セクションでは card_root が広く取られすぎ、
            # 別のカードのレースリンクと time タグを巻き込むケースがある。
            # そのため、CardHeader の slug と race_links の slug が一致するかで判定し、
            # 不一致なら「最近のレース」セクションの誤マッチなのでスキップする。
            race_links = card_root.find_all("a", href=pattern)
            kaisai_id = day = slug = None
            race_numbers: List[int] = []
            for a in race_links:
                m = pattern.match(a["href"])
                if m:
                    link_slug = m.group(1)
                    # header_slug がある場合、race_link の slug と一致するもののみ採用
                    if header_slug and link_slug != header_slug:
                        continue
                    if not kaisai_id:
                        slug = link_slug
                        kaisai_id = m.group(2)
                        day = int(m.group(3))
                    # 末尾のレース番号を抽出
                    try:
                        rn = int(a["href"].rstrip("/").split("/")[-1])
                        race_numbers.append(rn)
                    except (ValueError, IndexError):
                        pass

            if not kaisai_id or not slug:
                continue

            # 期間 (開始日〜終了日) — race_link の slug でフィルタした安全な範囲で取得
            # まず、card_header から自分の card_root の中で、対象 slug のレースリンクの近くにある
            # time タグだけを抽出する。これにより、誤って巻き込まれた他カードの time を排除。
            start_date = end_date = None
            # 対象 slug のレースリンクの祖先を辿り、その近傍にある time タグを取得
            relevant_time_tags: List = []
            for a in race_links:
                m = pattern.match(a["href"])
                if m and m.group(1) == slug:
                    # このリンクから祖先を辿って time タグを含む最小のブロックを探す
                    parent = a.parent
                    depth = 0
                    while parent is not None and depth < 8:
                        ts = parent.find_all("time")
                        if ts:
                            relevant_time_tags.extend(ts)
                            break
                        parent = parent.parent
                        depth += 1
            # 重複除去しつつ、最古〜最新を取得
            seen_datetimes = set()
            unique_dates: List = []
            for t in relevant_time_tags:
                dt_str = t.get("datetime", "")
                if dt_str and dt_str not in seen_datetimes:
                    seen_datetimes.add(dt_str)
                    parsed = _parse_iso_date(dt_str)
                    if parsed:
                        unique_dates.append(parsed)
            if unique_dates:
                start_date = min(unique_dates)
                end_date = max(unique_dates)

            # フォールバック: 関連 time が取れなかった場合は card_root から取る(従来動作)
            if not start_date or not end_date:
                time_tags = card_root.find_all("time")
                if len(time_tags) >= 2:
                    start_date = _parse_iso_date(time_tags[0].get("datetime", ""))
                    end_date = _parse_iso_date(time_tags[-1].get("datetime", ""))
                elif len(time_tags) == 1:
                    start_date = end_date = _parse_iso_date(time_tags[0].get("datetime", ""))

            # 開催期間日数
            total_days = None
            if start_date and end_date:
                total_days = (end_date - start_date).days + 1

            venue_code = kaisai_id[-2:]
            key = (slug, kaisai_id, day)
            if key in seen:
                continue
            seen.add(key)

            # 会場名は slug から正引きで確定する(HTML内の find は同一構造内で誤マッチする
            # ケースがあるため、確実な kaisai_id 由来の slug を真実の情報源とする)
            # SLUG_BY_CODE: code → slug、VENUE_CODE: name → code なので逆引き
            confirmed_venue_name = ""
            for nm, cd in VENUE_CODE.items():
                if cd == venue_code:
                    confirmed_venue_name = nm
                    break
            # slug でも検証(SLUG_BY_CODE[code] == slug であるべき)
            expected_slug = SLUG_BY_CODE.get(venue_code, "")
            if expected_slug and slug != expected_slug:
                # slug と venue_code が一致しない異常ケース → slugを優先
                # (将来 SLUG_BY_CODE に未登録の場が出てきた場合などのため)
                pass
            # 確定した会場名を採用(失敗時はHTMLから取った venue_name にフォールバック)
            if confirmed_venue_name:
                venue_name = confirmed_venue_name

            # day_label 生成
            if day == 1:
                day_label = "初日"
            elif total_days and day == total_days:
                day_label = "最終日"
            else:
                day_label = f"{day}日目"

            results.append({
                "slug": slug,
                "kaisai_id": kaisai_id,
                "day": day,
                "day_label": day_label,
                "total_days": total_days,
                "venue_code": venue_code,
                "venue_name": venue_name,
                "grade": grade,
                "race_numbers": sorted(set(race_numbers)),  # 実在するレース番号
            })

        return results

    @staticmethod
    def _page_is_valid(html: str, expected_date: str) -> bool:
        """ヒューリスティック検証: ページに期待日付が含まれているか"""
        # expected_date: "YYYYMMDD" → "YYYY年M月D日" or "YYYY-MM-DD" or "MM/DD" などで検索
        dt = datetime.strptime(expected_date, "%Y%m%d")
        date_patterns = [
            dt.strftime("%Y年%-m月%-d日") if hasattr(dt, "strftime") else "",
            dt.strftime("%Y-%m-%d"),
            dt.strftime("%-m月%-d日"),
        ]
        # Windows互換のため strftime("%-m") が使えないかも → 単純な文字列マッチも追加
        date_patterns += [f"{dt.year}年{dt.month}月{dt.day}日"]
        for p in date_patterns:
            if p and p in html:
                return True
        return False


# モジュールレベルのシングルトン
_resolver = KaisaiResolver()


def resolve_race_url(race_id: str, sleep: float = DEFAULT_SLEEP) -> Optional[Dict[str, str]]:
    """
    race_id ('YYYYMMDDVVNN') → 関連URLを構築。
    Returns: {"racecard": str, "raceresult": str, "slug": str, "kaisai_id": str, "day": int, "race_no": int}
    """
    date, venue_code, race_no = parse_race_id(race_id)
    info = _resolver.resolve(date, venue_code, sleep=sleep)
    if not info:
        return None

    slug = info["slug"]
    kaisai_id = info["kaisai_id"]
    day = info["day"]

    base_path = f"/keirin/{slug}"
    return {
        "racecard":   f"{BASE}{base_path}/racecard/{kaisai_id}/{day}/{race_no}",
        "raceresult": f"{BASE}{base_path}/raceresult/{kaisai_id}/{day}/{race_no}",
        "slug": slug,
        "kaisai_id": kaisai_id,
        "day": day,
        "race_no": race_no,
    }


# =============================================================
# 並び予想パーサー
# =============================================================
def parse_narabi_winticket(html_or_soup) -> Tuple[List[Union[int, List[int]]], Dict[int, str]]:
    """
    winticket の並び予想 HTML をパース → (lines, marks)

    Returns:
        lines: [[3, [4,5], [7,2]], [1], [6]] のような構造
        marks: {} (winticketの結果ページには印が無いので空)
               racecard ページから取得する場合は別関数で
    """
    if isinstance(html_or_soup, str):
        soup = BeautifulSoup(html_or_soup, "html.parser")
    else:
        soup = html_or_soup

    # LinePrediction セクションを探す。複数存在する場合(本体+sticky)は最初のものを使う
    group = soup.find(class_=lambda c: c and "BibGroup___Wrapper" in c)
    if not group:
        return [], {}

    lines: List[List[Union[int, List[int]]]] = [[]]
    in_competing = False
    competing_group: List[int] = []

    for child in group.find_all(recursive=False):
        aria_label = child.get("aria-label", "") or ""

        if "ライン区切り" in aria_label or aria_label == "区切り":
            if in_competing and competing_group:
                lines[-1].append(competing_group)
                competing_group = []
                in_competing = False
            lines.append([])
            continue

        if "競り開始" in aria_label:
            in_competing = True
            competing_group = []
            continue

        if "競り終了" in aria_label:
            if competing_group:
                lines[-1].append(competing_group)
            competing_group = []
            in_competing = False
            continue

        # 車番(Bib___Wrapper)
        bib = child.find(class_=lambda c: c and "Bib___Wrapper" in c)
        if bib:
            bib_label = bib.get("aria-label", "") or ""
            if bib_label.endswith("番"):
                try:
                    car_no = int(bib_label[:-1])
                except ValueError:
                    continue
                if in_competing:
                    competing_group.append(car_no)
                else:
                    lines[-1].append(car_no)

    lines = [ln for ln in lines if ln]
    return lines, {}  # marks空


def parse_marks_from_racecard(html: str) -> Dict[int, str]:
    """
    racecard ページの AI列 から印を抽出。
    aria-label="本命"/"対抗"/"単穴"/"連下" を 車番→印マークに変換。
    """
    AI_LABELS = {"本命": "◎", "対抗": "○", "単穴": "▲", "連下": "△"}
    soup = BeautifulSoup(html, "html.parser")
    marks: Dict[int, str] = {}

    # 行 (tr) を走査して、車番セルと AI セルを紐付け
    for tr in soup.find_all("tr"):
        # 車番取得
        bib = tr.find(class_=lambda c: c and "Bib___Wrapper" in c)
        if not bib:
            continue
        bib_label = bib.get("aria-label", "") or ""
        if not bib_label.endswith("番"):
            continue
        try:
            car_no = int(bib_label[:-1])
        except ValueError:
            continue

        # AI予想印(svg title)を探す
        ai_svg = tr.find("svg", attrs={"width": "16px", "height": "16px"})
        if ai_svg:
            title = ai_svg.find("title")
            if title and title.text in AI_LABELS:
                marks[car_no] = AI_LABELS[title.text]

    return marks


def format_narabi(lines) -> str:
    """構造を文字列に: [[3,[4,5],[7,2]],[1],[6]] → '3(45)(72)/1/6'"""
    parts = []
    for line in lines:
        items = []
        for it in line:
            if isinstance(it, list):
                items.append("(" + "".join(str(x) for x in it) + ")")
            else:
                items.append(str(it))
        parts.append("".join(items))
    return "/".join(parts)


def _count_cars_in_lines(lines) -> int:
    n = 0
    for line in lines:
        for it in line:
            if isinstance(it, list):
                n += len(it)
            else:
                n += 1
    return n


# =============================================================
# レース情報パーサー
# =============================================================
def parse_race_info(html: str) -> Dict[str, Any]:
    """
    racecard or raceresult ページからレース情報を抽出。

    Returns:
        {
            "class": "Ａ級一般",
            "race_name": "オッズパーク杯",
            "grade": "F2",
            "distance": 1625,
            "laps": 4,
            "weather": "晴",
            "temperature": 24.0,
            "wind": "東1.0m/s",
            "start_time": "08:40",
            "venue": "武雄",
        }
    """
    soup = BeautifulSoup(html, "html.parser")
    info: Dict[str, Any] = {}

    # ヘッダー全体のテキストを取得して正規表現で抽出
    # 武雄1Rのヘッダー: "1Rオッズパーク杯F2モーニングA級一般発走 08:40 締切 08:35 2026年5月15日 1,625m (4周) 晴 24.0℃ 東1.0m/s"
    header_button = soup.find("button", {"id": "race-detail-header"})
    if header_button:
        header_text = header_button.get_text(" ", strip=True)
    else:
        h1 = soup.find("h1")
        if h1:
            header_text = h1.get_text(" ", strip=True)
        else:
            # fallback: HTML 全体(部分HTMLでも動かすため)
            header_text = soup.get_text(" ", strip=True)

    # グレード (aria-label="F2"/"F1"/"G3" など)
    grade_svg = soup.find("svg", attrs={"aria-label": re.compile(r"^(F[12]|G[123])$")})
    if not grade_svg:
        # span の aria-label でも探す
        grade_span = soup.find(attrs={"aria-label": re.compile(r"^(F[12]|G[123])$")})
        if grade_span:
            info["grade"] = grade_span.get("aria-label", "")
    else:
        info["grade"] = grade_svg.get("aria-label", "")

    # 距離 & 周回数: "1,625m (4周)" を抽出
    m = re.search(r"([\d,]+)\s*m\s*\(\s*(\d+)\s*周\s*\)", header_text)
    if m:
        info["distance"] = int(m.group(1).replace(",", ""))
        info["laps"] = int(m.group(2))

    # 発走時刻
    m = re.search(r"発走\s*(\d{1,2}:\d{2})", header_text)
    if m:
        info["start_time"] = m.group(1)

    # 締切時刻
    m_close = re.search(r"締切\s*(\d{1,2}:\d{2})", header_text)
    if m_close:
        info["close_time"] = m_close.group(1)

    # 級別/クラス: "A級一般" "A級特選" "S級予選" "S級準決" "S級決勝" "L級ガールズ..."
    m = re.search(r"([SALＳＡＬ][級][^発締\s]*)", header_text)
    if m:
        info["class"] = m.group(1).strip()

    # 天気 (aria-label="晴"/"曇"/"雨")
    weather_svg = soup.find(attrs={"aria-label": re.compile(r"^(晴|曇|雨|雪)$")})
    if weather_svg:
        info["weather"] = weather_svg.get("aria-label", "")

    # 気温
    m = re.search(r"([\d.]+)\s*℃", header_text)
    if m:
        info["temperature"] = float(m.group(1))

    # 風向風速 (例: "東1.0m/s")
    m = re.search(r"([東西南北][東西南北]?)\s*([\d.]+)\s*m\s*/\s*s", header_text)
    if m:
        info["wind"] = f"{m.group(1)}{m.group(2)}m/s"

    # 大会名 (Race_GroupName 相当)
    # 方針1: ヘッダー内の "lxiT" クラスを持つ span (WINTICKET ヘッダーの大会名表示)
    #       例: <span class="...lxiT">スピードチャンネル・スカパー杯</span>
    # 方針2: パンくずリンクから抽出 (フォールバック)
    race_name = ""
    name_span = soup.find("span", class_=lambda c: c and "lxiT" in c)
    if name_span:
        candidate = name_span.get_text(strip=True)
        if candidate and not re.match(r"^\d+R$", candidate) and "級" not in candidate:
            race_name = candidate

    if not race_name:
        breadcrumb_link = soup.find("a", href=re.compile(r"/racecard/\d{10}\?index=\d+$"))
        if breadcrumb_link:
            cand = breadcrumb_link.get_text(strip=True)
            cand = re.sub(r"（[^）]*）", "", cand).strip()
            if cand:
                race_name = cand

    if race_name:
        info["race_name"] = race_name

    # 会場名 (パンくず or タイトルから)
    venue_link = soup.find("a", href=re.compile(r"^/keirin/[a-z]+$"))
    if venue_link:
        info["venue"] = venue_link.get_text(strip=True).replace("競輪", "")

    return info


# =============================================================
# 着順テーブル パーサー (raceresult ページ)
# =============================================================
def parse_result_table(html: str) -> pd.DataFrame:
    """
    raceresult ページから着順テーブルを抽出。

    DataFrame カラム:
        着順, 車番, 選手名, 県, 級別, 年齢, 期, 着差, 上り, 決まり手, SB
    """
    soup = BeautifulSoup(html, "html.parser")
    rows: List[Dict[str, Any]] = []
    seen_cars = set()

    # ----- 着順テーブル発見 (3段階フォールバック) -----
    target_table = None
    agari_pattern = re.compile(r"\b(\d{1,2}\.\d)\b")  # 上がりタイム = X.Y or XX.Y

    # 戦略1: thead に "上り" "上がり" を含むテーブル
    for table in soup.find_all("table"):
        thead = table.find("thead")
        if not thead:
            continue
        ths = thead.find_all("th")
        header_texts = [th.get_text(" ", strip=True) for th in ths]
        # 「上り」「上がり」を含むヘッダーがあるか(部分一致)
        if any(("上り" in h or "上がり" in h) for h in header_texts):
            target_table = table
            break

    # 戦略2: tbody に Bib + 上がりタイム形式(N.N)を含むテーブル
    if not target_table:
        for table in soup.find_all("table"):
            tbody = table.find("tbody")
            if not tbody:
                continue
            has_bib = bool(tbody.find(class_=lambda c: c and "Bib___Wrapper" in c))
            if not has_bib:
                continue
            # tbody内のテキストに上がりタイム形式があるか
            tbody_text = tbody.get_text(" ", strip=True)
            if agari_pattern.search(tbody_text):
                target_table = table
                break

    if not target_table:
        return pd.DataFrame()

    tbody = target_table.find("tbody")
    if not tbody:
        return pd.DataFrame()

    for tr in tbody.find_all("tr"):
        tds = tr.find_all("td")
        # 失格・落車などは <td> が 3個 (着/車/選手名colspan=5)、
        # 通常選手は 7個 (着/車/選手名/着差/上り/決/SB)
        # 最低3個(着/車/選手名)があれば処理対象とする
        if len(tds) < 3:
            continue

        # 車番 (tr内の Bib___Wrapper)
        bib = tr.find(class_=lambda c: c and "Bib___Wrapper" in c)
        car_no = None
        if bib:
            try:
                car_no = int(bib.get("aria-label", "").replace("番", ""))
            except ValueError:
                pass
        if car_no is None or car_no in seen_cars:
            continue
        seen_cars.add(car_no)

        # 着順 (1列目テキスト)
        rank_text = tds[0].get_text(strip=True)

        # 選手名 (cyclist リンク) と player_id
        a = tr.find("a", href=re.compile(r"/keirin/cyclist/(\d+)"))
        player_name = a.get_text(strip=True) if a else ""
        player_id = ""
        if a:
            m_pid = re.search(r"/cyclist/(\d+)", a["href"])
            if m_pid:
                player_id = m_pid.group(1)

        # tr 全テキスト
        full_row = tr.get_text(" ", strip=True)

        # 県・級・年齢・期
        pref, kyu, age, period = "", "", None, None
        # 通常パターン: 県/外国 + 階級 + 年齢 + 期
        m = re.search(r"(\S+?)\s+([SALＳＡＬ](?:[1-3]|S|Ｓ)?)\s+(\d+)\s*歳\s+(\d+)\s*期", full_row)
        if m:
            pref = m.group(1)
            kyu = m.group(2).translate(str.maketrans("ＳＡＬ", "SAL"))
            age = int(m.group(3))
            period = int(m.group(4))
        else:
            # 外国人選手など期がないパターン (例: "外国 S2 29歳")
            m2 = re.search(r"(\S+?)\s+([SALＳＡＬ](?:[1-3]|S|Ｓ)?)\s+(\d+)\s*歳", full_row)
            if m2:
                pref = m2.group(1)
                kyu = m2.group(2).translate(str.maketrans("ＳＡＬ", "SAL"))
                age = int(m2.group(3))
                period = None

        # 上がりタイム: 全テキストから X.Y 形式の最初のマッチ
        agari = None
        m_agari = agari_pattern.search(full_row)
        if m_agari:
            try:
                agari = float(m_agari.group(1))
            except ValueError:
                pass

        # 着差・決まり手・SB は td 末尾位置から取得 (td が 7個未満ならスキップ)
        # 通常行: tds[3]=着差, tds[4]=上り, tds[5]=決, tds[6]=SB
        # 失格行: td が 3個しかない (着差/上り/決/SB は欠落)
        if len(tds) >= 7:
            chakusa = tds[-4].get_text(strip=True)
            kimari = tds[-2].get_text(strip=True)
            sb = tds[-1].get_text(strip=True)
        else:
            chakusa = ""
            kimari = ""
            sb = ""

        if len(chakusa) > 15 or "歳" in chakusa or "期" in chakusa:
            chakusa = ""
        valid_kimari = {"逃", "捲", "差", "マ", "ﾏ", "追", "", "—"}
        if kimari and kimari not in valid_kimari and not all(c in "逃捲差マﾏ追—" for c in kimari):
            kimari = ""

        # ──────────────────────────────────────────
        # 落車・失格・欠場・棄権・事故・妨害失格の検知
        # WINTICKET ではこれらは着順カラム or tr 全テキストに
        # 1文字 (落/故/失/欠/棄/妨/他/取/中) または
        # 複数文字 (落車/失格/欠場/棄権/事故/他事故/妨害失格/途中棄権) で現れる
        #
        # 区別:
        #   - 落/失/欠/棄/妨/取/中  → リタイア系 (上がりタイムなし)
        #   - 故/他/事故/他事故      → 接触あり (上がりタイム保持の可能性あり、補正対象)
        # ──────────────────────────────────────────
        status = ""
        is_dnf = False  # Did Not Finish: リタイアなら True

        # 着順カラムが数字でない場合 → status扱い (1文字表示)
        if rank_text and not re.match(r"^\d+$", rank_text):
            # リタイア系1文字: 落(落車) 失(失格) 欠(欠場) 棄(棄権) 妨(妨害失格) 取(取消) 中(中止)
            if any(k in rank_text for k in ("落", "失", "欠", "棄", "妨", "取", "中")):
                status = rank_text
                rank_text = ""
                is_dnf = True
            # 接触系1文字: 故(事故) 他(他事故・他選手の事故に巻き込まれ)
            elif any(k in rank_text for k in ("故", "他")):
                status = rank_text
                rank_text = ""
                # is_dnf=False を維持 (走り切ったケースあり)

        # tr 全文からも検知 (リタイア系を優先)
        if not status:
            for kw in ("落車", "失格", "欠場", "棄権", "妨害失格", "途中棄権", "取消"):
                if kw in full_row and kw not in player_name:
                    status = kw
                    is_dnf = True
                    break

        # 接触系の検知 (走り切ったケースもあるので最後)
        if not is_dnf and not status:
            for kw in ("他事故", "事故"):  # 長い方を優先マッチ
                if kw in full_row and kw not in player_name:
                    status = kw
                    break

        # リタイア系のみ上がりタイム・着差・決まり手をクリア
        if is_dnf:
            agari = None
            chakusa = ""
            kimari = ""

        rows.append({
            # ===== GUI 互換キー (_build_data_from_scraped が参照) =====
            "着":         rank_text,
            "車番":       str(car_no),
            "選手名":     player_name,
            "選手ID":     player_id,           # ← 必須(DB主キー)
            "階級":       kyu,                  # ← GUIは"階級"を見る
            "上り":       agari,
            "着差":       chakusa,
            "決まり手":   kimari,
            "SB":         sb,
            # winticket では S(スタート赤板先頭)・B(バック先頭)を SB 列に表示。
            # 旧 netkeirin の H/B 列も同じ意味なので、ここで SB → H/B にマップ。
            # B のみ → "B"、S のみ → "H"(ホーム先頭相当として扱う)、SB両方 → "HB"。
            "H/B":        ("HB" if ("S" in sb and "B" in sb)
                          else "B" if "B" in sb
                          else "H" if "S" in sb
                          else ""),
            "個人状況":   status,
            # ===== 補助カラム (後方互換) =====
            "着順":       rank_text,
            "級別":       kyu,
            "県":         pref,
            "年齢":       age,
            "期":         period,
        })

    return pd.DataFrame(rows)


# =============================================================
# 出走表 (racecard) パーサー — レース未確定時の選手情報用
# =============================================================
def parse_simple_entry_from_racecard(html: str) -> pd.DataFrame:
    """
    racecard ページから「車番+選手名」だけを最低限取り出す(基本情報パース失敗時の保険)。
    出走表ページには簡易テーブル(枠/車/選手名)と基本情報テーブルの2つがあり、
    どちらかから取れれば成立する。

    DataFrame カラム: 車番, 選手名
    """
    soup = BeautifulSoup(html, "html.parser")
    seen_cars: Dict[int, str] = {}

    # すべての Bib___Wrapper を走査
    for bib in soup.find_all(class_=lambda c: c and "Bib___Wrapper" in c):
        bib_label = bib.get("aria-label", "") or ""
        if not bib_label.endswith("番"):
            continue
        try:
            car_no = int(bib_label.replace("番", ""))
        except ValueError:
            continue

        # 同じ tr 内から選手名取得
        tr = bib.find_parent("tr")
        if tr is None:
            continue
        # まず <a href="/cyclist/..."> を探す(基本情報テーブル)
        a = tr.find("a", href=re.compile(r"/keirin/cyclist/\d+"))
        if a:
            name = a.get_text(strip=True)
        else:
            # 簡易テーブル: 行の最後の td テキスト
            tds = tr.find_all("td")
            name = tds[-1].get_text(strip=True) if tds else ""
            # ライン予想内の Bib も拾ってしまうので、選手名らしくない場合は除外
            if not name or len(name) < 2 or len(name) > 10:
                continue

        # フルネームの方を優先(後の行で 染谷幸喜 > 染谷幸 のような場合)
        if car_no in seen_cars and len(seen_cars[car_no]) >= len(name):
            continue
        seen_cars[car_no] = name

    rows = []
    for c, n in sorted(seen_cars.items()):
        rows.append({
            "着": "",
            "車番": str(c),
            "選手名": n,
            "選手ID": "",
            "階級": "",
            "上り": None,
            "着差": "",
            "決まり手": "",
            "SB": "",
            "H/B": "",
            "個人状況": "",
            "着順": "",
            "級別": "",
            "県": "",
            "年齢": None,
            "期": None,
        })
    return pd.DataFrame(rows)


def parse_player_info_from_racecard(html: str) -> pd.DataFrame:
    """
    racecard ページから選手詳細情報を抽出 (基本情報タブ)。

    実HTMLでは選手名セルが <a>染谷幸喜</a>千葉 S2 37歳 111期 のように
    span無しのテキストになっているため、tr全体から正規表現で抽出する。

    DataFrame カラム: 車番, 選手名, 県, 級別, 年齢, 期, 競走得点, 脚質, ギヤ倍率, コメント
    """
    soup = BeautifulSoup(html, "html.parser")
    rows: List[Dict[str, Any]] = []
    seen_cars = set()  # 同じ車番が複数テーブルに登場するので重複除去

    # 選手リンクを起点として走査
    for a in soup.find_all("a", href=re.compile(r"/keirin/cyclist/\d+")):
        tr = a.find_parent("tr")
        if tr is None:
            continue

        # 車番 (tr内の Bib___Wrapper)
        bib = tr.find(class_=lambda c: c and "Bib___Wrapper" in c)
        car_no = None
        scratched = False  # 欠車フラグ
        if bib:
            bib_label = bib.get("aria-label", "") or ""
            try:
                car_no = int(bib_label.replace("番", ""))
            except ValueError:
                # "欠車" "欠場" のようなラベルなら欠車として扱う
                if "欠" in bib_label:
                    scratched = True
        # fallback: aria-labelがない場合、tr内の "N番" テキストから抽出
        if car_no is None:
            for el in tr.find_all(attrs={"aria-label": re.compile(r"^\d+番$")}):
                try:
                    car_no = int(el.get("aria-label", "").replace("番", ""))
                    break
                except ValueError:
                    pass
        # 欠車選手の車番を「枠番」セル (tr内の最初の数字td) から推測
        # WINTICKET の出走表は1〜7車制なので 枠番=車番(7車制以外でもズレは1〜2)
        # 厳密性より「欠車選手の存在を記録する」ことを優先
        if scratched and car_no is None:
            for td in tr.find_all("td"):
                txt = td.get_text(strip=True)
                if txt.isdigit() and 1 <= int(txt) <= 9:
                    car_no = int(txt)
                    break

        if car_no is None or car_no in seen_cars:
            continue

        player_name = a.get_text(strip=True)

        # tr 全体のテキストから選手所属情報を抽出
        full_row = tr.get_text(" ", strip=True)

        pref, kyu, age, period = "", "", None, None
        # 通常パターン: 県/外国 + 階級 + 年齢 + 期
        m = re.search(r"(\S+?)\s+([SALＳＡＬ](?:[1-3]|S|Ｓ)?)\s+(\d+)\s*歳\s+(\d+)\s*期", full_row)
        if m:
            pref = m.group(1)
            kyu = m.group(2).translate(str.maketrans("ＳＡＬ", "SAL"))
            age = int(m.group(3))
            period = int(m.group(4))
        else:
            # 外国人選手など期がないパターン (例: "外国 S2 29歳")
            m2 = re.search(r"(\S+?)\s+([SALＳＡＬ](?:[1-3]|S|Ｓ)?)\s+(\d+)\s*歳", full_row)
            if m2:
                pref = m2.group(1)
                kyu = m2.group(2).translate(str.maketrans("ＳＡＬ", "SAL"))
                age = int(m2.group(3))
                period = None

        # この行が「基本情報テーブル」の行か、簡易テーブルの行かを判定
        # 基本情報行はAI/競走得点/脚質などのデータが揃っている
        # → 競走得点(2桁.2桁)の存在をもって基本情報とみなす
        score = None
        m_score = re.search(r"\b(\d{2,3}\.\d{2})\b", full_row)
        if m_score:
            try:
                score = float(m_score.group(1))
            except ValueError:
                pass

        # 脚質: 逃/捲/差/追/両/マ (列ヘッダー「脚」直下の単一文字セル)
        kyaku = ""
        for td in tr.find_all("td"):
            t = td.get_text(strip=True)
            if t in {"逃", "捲", "差", "追", "両", "マ"}:
                kyaku = t
                break

        # ギヤ倍率: 3.92, 4.00 など
        gear = ""
        m_gear = re.search(r"\b([34]\.\d{2})\b", full_row)
        if m_gear:
            gear = m_gear.group(1)

        # コメント: BasicBody___Comment クラス
        cmt_span = tr.find(class_=lambda c: c and "BasicBody___Comment" in c)
        comment = cmt_span.get_text(strip=True) if cmt_span else ""

        # ─────────────────────────────────────────
        # SPI算出用データ抽出 (td列位置から取得)
        # WINTICKET の出走表テーブル列順:
        #   [枠][車][選手名][AI][競走得点][S][H][B][脚][逃][捲][差][マ]
        #   [1着][2着][3着][着外][勝率][2連対率][3連対率][ギヤ倍率][コメント]
        # 競走得点(列4)を起点に相対位置で取得すると堅牢
        # ─────────────────────────────────────────
        s_count, h_count, b_count = None, None, None
        nige_count, makuri_count, sashi_count, mark_count = None, None, None, None
        rank1, rank2, rank3, rank_out = None, None, None, None
        win_rate, ren_rate2, ren_rate3 = None, None, None

        all_tds = tr.find_all("td")

        # 競走得点を含むtdのインデックスを起点とする
        # ⚠ float→str 比較は "111.10" → "111.1" となるバグがあるため、
        #   数値同士の比較で照合する
        score_td_idx = None
        for idx, td in enumerate(all_tds):
            t = td.get_text(strip=True)
            m_s = re.match(r"^\d{2,3}\.\d{2}$", t)
            if m_s:
                td_score = float(m_s.group(0))
                if score is not None:
                    # 既存scoreと一致するtdを探す(数値比較)
                    if abs(td_score - score) < 0.001:
                        score_td_idx = idx
                        break
                else:
                    # scoreが未取得なら、最初の競走得点パターンを採用
                    score = td_score
                    score_td_idx = idx
                    break

        def _safe_int(td_text):
            t = td_text.strip()
            if not t or t == "-" or t == "—":
                return None
            try:
                return int(t)
            except ValueError:
                return None

        def _safe_float(td_text):
            t = td_text.strip()
            if not t or t == "-" or t == "—":
                return None
            try:
                return float(t)
            except ValueError:
                return None

        if score_td_idx is not None:
            # 競走得点の次から順に S/H/B/[脚]/逃/捲/差/マ/1着/2着/3着/着外/勝率/2連/3連
            # 各オフセット位置を取得 (列が無ければ None のまま)
            def _td_at(offset):
                i = score_td_idx + offset
                return all_tds[i].get_text(strip=True) if i < len(all_tds) else ""

            s_count     = _safe_int(_td_at(1))   # S
            h_count     = _safe_int(_td_at(2))   # H
            b_count     = _safe_int(_td_at(3))   # B
            # offset 4 = 脚質 (既に取得済み)
            nige_count  = _safe_int(_td_at(5))   # 逃
            makuri_count= _safe_int(_td_at(6))   # 捲
            sashi_count = _safe_int(_td_at(7))   # 差
            mark_count  = _safe_int(_td_at(8))   # マ
            rank1       = _safe_int(_td_at(9))   # 1着
            rank2       = _safe_int(_td_at(10))  # 2着
            rank3       = _safe_int(_td_at(11))  # 3着
            rank_out    = _safe_int(_td_at(12))  # 着外
            win_rate    = _safe_float(_td_at(13))  # 勝率
            ren_rate2   = _safe_float(_td_at(14))  # 2連対率
            ren_rate3   = _safe_float(_td_at(15))  # 3連対率


        # ※ 旧実装では「競走得点が無い行は簡易テーブルとして除外」していたが、
        # ガールズや A級新人戦では競走得点が空欄/別フォーマットの場合があるため、
        # 選手名と車番が揃っていれば採用する方針に変更。
        # 重複は seen_cars で除外。

        # 同じ車番で複数行マッチした場合、競走得点ありの行を優先 (基本情報テーブル)
        # → 先に簡易テーブル行を入れた場合、後で score 付き行が来たら上書きする
        existing_idx = None
        for i, r in enumerate(rows):
            if r["車番"] == str(car_no):
                existing_idx = i
                break

        if existing_idx is not None:
            # 既存行がある: 既存の score が None で今回の score がある場合のみ上書き
            if rows[existing_idx].get("競走得点") is None and score is not None:
                pass  # この後の append 処理で上書きするので一旦削除
                rows.pop(existing_idx)
            else:
                # 既存の方が情報量多い or 同等 → 今回はスキップ
                continue

        seen_cars.add(car_no)
        # player_id 抽出
        player_id = ""
        m_pid = re.search(r"/cyclist/(\d+)", a["href"]) if a else None
        if m_pid:
            player_id = m_pid.group(1)

        rows.append({
            # ===== GUI 互換キー =====
            "着":         "",                    # レース未確定なので空
            "車番":       str(car_no),
            "選手名":     player_name,
            "選手ID":     player_id,
            "階級":       kyu,
            "上り":       None,                  # レース前なので無し
            "着差":       "",
            "決まり手":   "",
            "SB":         "",
            "H/B":        "",
            "個人状況":   "欠車" if scratched else "",
            # ===== 補助カラム =====
            "着順":       "",
            "級別":       kyu,
            "県":         pref,
            "年齢":       age,
            "期":         period,
            "競走得点":   score,
            "脚質":       kyaku,
            "ギヤ倍率":   gear,
            "コメント":   comment,
            "欠車":       scratched,
            # ===== SPI 算出用データ =====
            "S回数":      s_count,
            "H回数":      h_count,
            "B回数":      b_count,
            "逃回数":     nige_count,
            "捲回数":     makuri_count,
            "差回数":     sashi_count,
            "マ回数":     mark_count,
            "1着回数":    rank1,
            "2着回数":    rank2,
            "3着回数":    rank3,
            "着外回数":   rank_out,
            "勝率":       win_rate,
            "2連対率":    ren_rate2,
            "3連対率":    ren_rate3,
        })

    # 結果を車番順にソート
    rows.sort(key=lambda r: int(r["車番"]))
    return pd.DataFrame(rows)


def _df_to_players(df: pd.DataFrame, racecard_html: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    結果/出走表 DataFrame と racecard HTML から GUI 用 players リスト(辞書配列)を構築。
    netkeirin_scraper との後方互換のためのキー名:
        car_no, name, player_id, prefecture, class, age, period,
        agari, rank, kimari, sb, chakusa, score, kyaku, gear, comment
    """
    players: List[Dict[str, Any]] = []
    if df is None or df.empty:
        return players

    for _, row in df.iterrows():
        try:
            car_no = int(row.get("車番", 0))
        except (ValueError, TypeError):
            continue
        if not car_no:
            continue

        def _safe(v, default=""):
            if v is None:
                return default
            try:
                if pd.isna(v):
                    return default
            except (TypeError, ValueError):
                pass
            return v

        players.append({
            "car_no":     car_no,
            "name":       _safe(row.get("選手名"), ""),
            "player_id":  "",  # 後段でHTMLから補完
            "prefecture": _safe(row.get("県"), ""),
            "class":      _safe(row.get("級別"), ""),
            "age":        _safe(row.get("年齢"), None),
            "period":     _safe(row.get("期"), None),
            "agari":      _safe(row.get("上り"), None),
            "rank":       _safe(row.get("着順"), ""),
            "kimari":     _safe(row.get("決まり手"), ""),
            "sb":         _safe(row.get("SB"), ""),
            "chakusa":    _safe(row.get("着差"), ""),
            "score":      _safe(row.get("競走得点"), None),
            "kyaku":      _safe(row.get("脚質"), ""),
            "gear":       _safe(row.get("ギヤ倍率"), ""),
            "comment":    _safe(row.get("コメント"), ""),
            # 欠車フラグ
            "scratched":  bool(row.get("欠車", False)) if row.get("欠車", False) is not None else False,
            "status":     _safe(row.get("個人状況"), ""),
            # PPS算出用 (出走表テーブルから取得済み)
            "nige_count":   _safe(row.get("逃回数"), None),
            "makuri_count": _safe(row.get("捲回数"), None),
            "sashi_count":  _safe(row.get("差回数"), None),
            "rank1":        _safe(row.get("1着回数"), None),
            "rank2":        _safe(row.get("2着回数"), None),
            "rank3":        _safe(row.get("3着回数"), None),
            "rank_out":     _safe(row.get("着外回数"), None),
            "win_rate":     _safe(row.get("勝率"), None),
            "ren2_rate":    _safe(row.get("2連対率"), None),
            "ren3_rate":    _safe(row.get("3連対率"), None),
            # FCP(主導権確率) 算出用
            "h_count":      _safe(row.get("H回数"), None),
            "b_count":      _safe(row.get("B回数"), None),
            # S率(スタート取り率) 算出用
            "s_count":      _safe(row.get("S回数"), None),
            "pref":         _safe(row.get("県"), ""),
        })

    # racecard HTMLから player_id を補完
    if racecard_html:
        try:
            soup = BeautifulSoup(racecard_html, "html.parser")
            pid_by_car: Dict[int, str] = {}
            for a in soup.find_all("a", href=re.compile(r"/keirin/cyclist/\d+")):
                tr = a.find_parent("tr")
                if tr is None:
                    continue
                bib = tr.find(class_=lambda c: c and "Bib___Wrapper" in c)
                if not bib:
                    continue
                try:
                    car_no = int(bib.get("aria-label", "").replace("番", ""))
                except ValueError:
                    continue
                m_pid = re.search(r"/cyclist/(\d+)", a["href"])
                if m_pid and car_no not in pid_by_car:
                    pid_by_car[car_no] = m_pid.group(1)

            for p in players:
                if p["car_no"] in pid_by_car:
                    p["player_id"] = pid_by_car[p["car_no"]]
        except Exception as e:
            print(f"[WARN] player_id補完失敗: {e}")

    # 車番順にソート
    players.sort(key=lambda p: p["car_no"])
    return players


def _normalize_race_info(info: Dict[str, Any]) -> Dict[str, Any]:
    """race_info のキー名を GUI 期待形式に正規化"""
    out = dict(info)
    # distance → distance_m
    if "distance" in out and "distance_m" not in out:
        out["distance_m"] = out["distance"]
    # bank → bank_m (既にbank_mがあれば優先)
    if "bank" in out and "bank_m" not in out:
        out["bank_m"] = out["bank"]
    return out


# =============================================================
# ResultCache (SQLite)
# =============================================================
class ResultCache:
    """レース結果のSQLiteキャッシュ。スレッドセーフ。"""

    def __init__(self, db_path: str = "keirin_results.db"):
        self.db_path = db_path
        self._local = threading.local()
        self._init_schema()

    def _conn(self) -> sqlite3.Connection:
        if not hasattr(self._local, "conn") or self._local.conn is None:
            self._local.conn = sqlite3.connect(
                self.db_path,
                timeout=30,
                check_same_thread=False,
            )
            self._local.conn.execute("PRAGMA journal_mode=WAL")
        return self._local.conn

    def _init_schema(self):
        conn = self._conn()
        conn.execute(
            "CREATE TABLE IF NOT EXISTS races ("
            "  race_id TEXT PRIMARY KEY, "
            "  data BLOB NOT NULL, "
            "  updated_at TEXT NOT NULL"
            ")"
        )
        conn.commit()

    def get(self, race_id: str) -> Optional[dict]:
        conn = self._conn()
        row = conn.execute(
            "SELECT data FROM races WHERE race_id = ?", (race_id,)
        ).fetchone()
        if not row:
            return None
        try:
            return pickle.loads(row[0])
        except Exception as e:
            print(f"[WARN] cache unpickle失敗 {race_id}: {e}")
            return None

    def put(self, race_id: str, data: dict):
        conn = self._conn()
        blob = pickle.dumps(data, protocol=pickle.HIGHEST_PROTOCOL)
        now = datetime.now().isoformat(timespec="seconds")
        conn.execute(
            "INSERT OR REPLACE INTO races(race_id, data, updated_at) VALUES (?, ?, ?)",
            (race_id, blob, now),
        )
        conn.commit()

    def delete(self, race_id: str) -> bool:
        """単一race_idのキャッシュを削除。削除した場合 True を返す。"""
        conn = self._conn()
        cur = conn.execute("DELETE FROM races WHERE race_id = ?", (race_id,))
        conn.commit()
        return cur.rowcount > 0

    def delete_by_date_venue(self, date: str, venue_code: str) -> int:
        """指定日付+場コードに該当する全レースをまとめて削除。削除件数を返す。

        Args:
            date: 'YYYYMMDD' (8桁)
            venue_code: '24' のような2桁の場コード

        Returns:
            削除されたレース件数
        """
        # race_id 形式: YYYYMMDDVVNN (date + venue_code + race_no)
        prefix = f"{date}{venue_code}"  # 10桁プレフィックス
        conn = self._conn()
        cur = conn.execute(
            "DELETE FROM races WHERE race_id LIKE ?",
            (prefix + "%",)
        )
        conn.commit()
        return cur.rowcount

    def delete_by_date(self, date: str) -> int:
        """指定日付の全場のキャッシュを削除。削除件数を返す。"""
        conn = self._conn()
        cur = conn.execute(
            "DELETE FROM races WHERE race_id LIKE ?",
            (date + "%",)
        )
        conn.commit()
        return cur.rowcount

    def list_cached(self) -> List[Tuple[str, str]]:
        """キャッシュ内の全 (race_id, updated_at) 一覧を返す。"""
        conn = self._conn()
        rows = conn.execute(
            "SELECT race_id, updated_at FROM races ORDER BY race_id"
        ).fetchall()
        return [(r[0], r[1]) for r in rows]

    def summary_by_date_venue(self) -> List[Dict[str, Any]]:
        """キャッシュを 日付+場 単位で集計して返す (削除UI用)。

        Returns:
            [{'date': 'YYYYMMDD', 'venue_code': 'VV', 'venue_name': '宇都宮',
              'race_count': 12, 'latest_update': 'YYYY-MM-DD HH:MM:SS'}, ...]
            日付の新しい順にソート済み
        """
        # 場コード→場名の逆引きマップ
        code_to_name: Dict[str, str] = {}
        for name, code in VENUE_CODE.items():
            # 同コード(伊東/伊東温泉)の場合、短い名前を採用
            if code not in code_to_name or len(name) < len(code_to_name[code]):
                code_to_name[code] = name

        conn = self._conn()
        rows = conn.execute(
            "SELECT substr(race_id, 1, 8) AS date, "
            "       substr(race_id, 9, 2) AS venue_code, "
            "       COUNT(*) AS race_count, "
            "       MAX(updated_at) AS latest_update "
            "FROM races "
            "GROUP BY date, venue_code "
            "ORDER BY date DESC, venue_code ASC"
        ).fetchall()

        result = []
        for date, vcode, cnt, latest in rows:
            result.append({
                "date": date,
                "venue_code": vcode,
                "venue_name": code_to_name.get(vcode, f"場{vcode}"),
                "race_count": cnt,
                "latest_update": latest,
            })
        return result

    def close(self):
        if hasattr(self._local, "conn") and self._local.conn:
            try:
                self._local.conn.close()
            except Exception:
                pass
            self._local.conn = None


# =============================================================
# 結果取得 (fetch_race_result)
# =============================================================
def fetch_race_result(race_id: str, sleep: float = DEFAULT_SLEEP,
                       fetch_marks: bool = False) -> dict:
    """
    指定 race_id のレース結果+情報を取得。

    Args:
        sleep: 各HTTPリクエスト後の待機秒数
        fetch_marks: True なら印(◎○▲△)取得のため racecard も追加取得(2リクエスト)
                     False(デフォルト)なら raceresult 1枚だけ。脚力評価には印は不要なので
                     高速化のため通常はFalseを推奨。

    Returns:
        {race_id, race_info, result(DataFrame), lines, marks}
    """
    urls = resolve_race_url(race_id, sleep=sleep)
    if not urls:
        raise RuntimeError(f"URL解決失敗: race_id={race_id}")

    result_df = pd.DataFrame()
    race_info: Dict[str, Any] = {}
    lines: List = []
    marks: Dict[int, str] = {}

    # ----- 1. raceresult を取得 (メインリクエスト) -----
    raceresult_html = None
    try:
        res = _http_get(urls["raceresult"], timeout=15)
        time.sleep(sleep)
        if res.status_code == 200:
            raceresult_html = res.text
            try:
                result_df = parse_result_table(raceresult_html)
            except Exception as e:
                print(f"[WARN] result table parse失敗 {race_id}: {e}")
            try:
                race_info = parse_race_info(raceresult_html)
            except Exception as e:
                print(f"[WARN] race info parse失敗 {race_id}: {e}")
            try:
                lines, _ = parse_narabi_winticket(raceresult_html)
            except Exception as e:
                print(f"[WARN] narabi parse失敗 {race_id}: {e}")
    except Exception as e:
        print(f"[WARN] raceresult取得失敗 {race_id}: {e}")

    # ----- 2. racecard 取得は必要時のみ -----
    # 結果未公開(=raceresultが空)、印取得指定、または並びが不完全な場合のみ
    expected_cars = len(result_df) if not result_df.empty else 0
    narabi_complete = (_count_cars_in_lines(lines) >= expected_cars and expected_cars > 0)
    need_racecard = (
        result_df.empty           # 結果未公開で選手情報が必要
        or fetch_marks            # 印取得が明示的に要求された
        or not narabi_complete    # 並びが取れていない/不完全
    )

    if need_racecard:
        try:
            res = _http_get(urls["racecard"], timeout=15)
            time.sleep(sleep)
            if res.status_code == 200:
                racecard_html = res.text
                # 印 (要求時のみ)
                if fetch_marks:
                    try:
                        marks = parse_marks_from_racecard(racecard_html)
                    except Exception as e:
                        print(f"[WARN] marks parse失敗 {race_id}: {e}")
                # 並び補完
                if not narabi_complete:
                    try:
                        lines_card, _ = parse_narabi_winticket(racecard_html)
                        if _count_cars_in_lines(lines_card) > _count_cars_in_lines(lines):
                            lines = lines_card
                    except Exception as e:
                        print(f"[WARN] narabi from card失敗 {race_id}: {e}")
                # レース情報 補完
                if not race_info.get("class"):
                    try:
                        info_from_card = parse_race_info(racecard_html)
                        for k, v in info_from_card.items():
                            race_info.setdefault(k, v)
                    except Exception as e:
                        print(f"[WARN] race info from card失敗 {race_id}: {e}")
                # 結果空なら選手情報で代替
                if result_df.empty:
                    try:
                        result_df = parse_player_info_from_racecard(racecard_html)
                    except Exception as e:
                        print(f"[WARN] player info parse失敗 {race_id}: {e}")
                # それでも空なら最低限の車番+選手名フォールバック
                if result_df.empty:
                    try:
                        result_df = parse_simple_entry_from_racecard(racecard_html)
                        if not result_df.empty:
                            print(f"[INFO] {race_id} 簡易フォールバックで車番+選手名のみ取得")
                    except Exception as e:
                        print(f"[WARN] simple entry parse失敗 {race_id}: {e}")
        except Exception as e:
            print(f"[WARN] racecard取得失敗 {race_id}: {e}")

    if result_df.empty:
        raise RuntimeError(f"結果未公開もしくは選手情報取得失敗: race_id={race_id}")

    venue_code = race_id[8:10]
    race_info.setdefault("bank_m", BANK_LENGTH_BY_CODE.get(venue_code, 400))
    race_info = _normalize_race_info(race_info)

    # 結果完成度フラグ: 上がりタイムあり=結果完了
    has_results = ("上り" in result_df.columns and
                   result_df["上り"].notna().any())
    race_info["_has_result"] = has_results
    race_info["_narabi_attempted"] = True

    # GUI が期待する players リスト (辞書配列) を構築
    players = _df_to_players(result_df, racecard_html=locals().get("racecard_html"))

    return {
        "race_id":   race_id,
        "race_info": race_info,
        "result":    result_df,   # 後方互換用
        "players":   players,     # ← GUI が参照する
        "lines":     lines,
        "marks":     marks,
    }


def fetch_narabi_yoso(race_id: str, sleep: float = DEFAULT_SLEEP) -> List:
    """並び予想だけ取得 (キャッシュ補完用)"""
    urls = resolve_race_url(race_id, sleep=sleep)
    if not urls:
        return []
    # racecard を優先 (より早期に並びが確定する)
    for url_key in ("racecard", "raceresult"):
        try:
            res = _http_get(urls[url_key], timeout=15)
            time.sleep(sleep)
            if res.status_code == 200:
                lines, _ = parse_narabi_winticket(res.text)
                if lines:
                    return lines
        except Exception as e:
            print(f"[WARN] narabi yoso取得失敗 {race_id} {url_key}: {e}")
    return []


# 全国のバンク周長(主要会場)
BANK_LENGTH_BY_CODE = {
    "11": 400, "12": 400, "13": 400, "21": 400, "22": 335, "23": 400,
    "24": 500, "25": 500, "26": 400, "27": 400, "28": 400, "31": 333,
    "32": 500, "34": 400, "35": 400, "36": 400, "37": 333, "38": 400,
    "42": 400, "43": 400, "44": 400, "45": 400, "46": 333, "47": 400,
    "48": 400, "51": 400, "53": 400, "54": 400, "55": 400, "56": 400,
    "61": 400, "62": 400, "63": 333, "71": 400, "73": 400, "74": 500,
    "75": 400, "81": 400, "83": 400, "84": 400, "85": 400, "86": 400,
    "87": 400,
}


def _filter_existing_races(date: str, venue_code: str,
                            requested_races: List[int],
                            sleep: float) -> List[int]:
    """
    requested_races のうち、その日・その場で実在するレース番号だけを返す。
    discovery 失敗時は requested_races をそのまま返す(フォールバック)。
    """
    try:
        records = _resolver._discover_for_date(date, sleep=sleep)
        for rec in records:
            if rec["venue_code"] == venue_code and rec.get("race_numbers"):
                available = set(rec["race_numbers"])
                return sorted(set(requested_races) & available)
    except Exception as e:
        print(f"[WARN] race番号フィルタ失敗 {date} {venue_code}: {e}")
    return list(requested_races)


# =============================================================
# 1日まるごと取得 (シーケンシャル)
# =============================================================
def fetch_day(date: str, venue: str,
              races=range(1, 13),
              sleep: float = DEFAULT_SLEEP,
              cache: Optional[ResultCache] = None,
              progress_cb=None) -> dict:
    """
    1開催日のレースを一括取得。
    Returns: {race_no: result_dict}

    progress_cb: callable (current, total) → None   (任意・進捗通知用)
    """
    out = {}
    venue_code = VENUE_CODE.get(venue, venue)
    # 実在レース番号でフィルタ (存在しないR への無駄アクセスを排除)
    race_list = _filter_existing_races(date, venue_code, list(races), sleep)
    total = len(race_list)

    if total == 0:
        return out

    for i, r in enumerate(race_list, start=1):
        race_id = build_race_id(date, venue_code, r)

        # キャッシュ確認 (不完全データなら再取得)
        if cache:
            cached = cache.get(race_id)
            if cached:
                cached_has_result = cached.get("race_info", {}).get("_has_result", None)
                if cached_has_result is None:
                    agari_cnt = sum(1 for p in cached.get("players", []) if p.get("agari"))
                    cached_has_result = agari_cnt > 0
                if cached_has_result:
                    # 完全キャッシュ → そのまま使用
                    before_cars = _count_cars_in_lines(cached.get("lines", []))
                    cached = _enhance_narabi_if_incomplete(race_id, cached, sleep)
                    after_cars = _count_cars_in_lines(cached.get("lines", []))
                    if after_cars != before_cars:
                        cache.put(race_id, cached)
                    out[r] = cached
                    if progress_cb:
                        try:
                            progress_cb(i, total)
                        except Exception as e:
                            print(f"[WARN] progress_cb例外: {e}")
                    continue
                # 不完全キャッシュ → fall through で再取得

        try:
            data = fetch_race_result(race_id, sleep=sleep)
            data.setdefault("race_info", {})["_narabi_attempted"] = True
            out[r] = data
            if cache:
                cache.put(race_id, data)
        except Exception as e:
            msg = str(e)
            if "結果未公開" in msg or "URL解決失敗" in msg:
                print(f"[INFO] {race_id} {msg}")
            else:
                print(f"[WARN] {race_id} 取得失敗: {e}")

        if progress_cb:
            try:
                progress_cb(i, total)
            except Exception as e:
                print(f"[WARN] progress_cb例外: {e}")
    return out


def fetch_day_parallel(date: str, venue: str,
                       races=range(1, 13),
                       sleep: float = DEFAULT_SLEEP,
                       max_workers: int = 4,
                       cache: Optional[ResultCache] = None,
                       progress_cb=None) -> dict:
    """
    progress_cb: callable (current, total) → None   (任意・進捗通知用)
    """
    out: Dict[int, Any] = {}
    venue_code = VENUE_CODE.get(venue, venue)
    # 実在レース番号でフィルタ (存在しないR への無駄アクセスを排除)
    race_list = _filter_existing_races(date, venue_code, list(races), sleep)
    total = len(race_list)
    done_count = [0]
    done_lock = threading.Lock()

    if total == 0:
        return out

    def report():
        if progress_cb:
            with done_lock:
                done_count[0] += 1
                c = done_count[0]
            try:
                progress_cb(c, total)
            except Exception as e:
                print(f"[WARN] progress_cb例外: {e}")

    def worker(r: int):
        race_id = build_race_id(date, venue_code, r)

        # キャッシュ確認
        if cache:
            try:
                cached = cache.get(race_id)
                if cached:
                    # 不完全キャッシュ判定: 上がりタイム無しは「結果なし」とみなして再取得を許可
                    cached_has_result = cached.get("race_info", {}).get("_has_result", None)
                    if cached_has_result is None:
                        # 旧バージョン形式 → players の agari で判定
                        agari_cnt = sum(1 for p in cached.get("players", []) if p.get("agari"))
                        cached_has_result = agari_cnt > 0
                    if not cached_has_result:
                        # 不完全キャッシュ → 削除して再取得
                        pass  # fall through to fresh fetch
                    else:
                        # 完全キャッシュ → そのまま返す
                        before_cars = _count_cars_in_lines(cached.get("lines", []))
                        cached = _enhance_narabi_if_incomplete(race_id, cached, sleep)
                        after_cars = _count_cars_in_lines(cached.get("lines", []))
                        if after_cars != before_cars:
                            cache.put(race_id, cached)
                        report()
                        return r, cached
            except Exception as e:
                print(f"[WARN] cache read R{r}: {e}")

        try:
            data = fetch_race_result(race_id, sleep=sleep)
            data.setdefault("race_info", {})["_narabi_attempted"] = True
            if cache:
                try:
                    cache.put(race_id, data)
                except Exception as e:
                    print(f"[WARN] cache write R{r}: {e}")
            report()
            return r, data
        except Exception as e:
            msg = str(e)
            if "結果未公開" in msg or "URL解決失敗" in msg:
                print(f"[INFO] {race_id} {msg}")
            else:
                print(f"[WARN] {race_id} 取得失敗: {e}")
            report()
            return r, None

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [executor.submit(worker, r) for r in race_list]
        for fut in concurrent.futures.as_completed(futures):
            r, data = fut.result()
            if data is not None:
                out[r] = data

    return out


def _enhance_narabi_if_incomplete(race_id: str, cached: dict,
                                   sleep: float = DEFAULT_SLEEP) -> dict:
    """
    キャッシュデータの並びが不完全なら、再取得して補完。
    `_narabi_attempted` フラグで重複試行を防止。
    """
    if not cached:
        return cached

    if cached.get("race_info", {}).get("_narabi_attempted", False):
        return cached

    df = cached.get("result")
    expected = len(df) if df is not None and hasattr(df, "__len__") else 0
    got = _count_cars_in_lines(cached.get("lines", []))

    if got >= expected and got > 0:
        cached.setdefault("race_info", {})["_narabi_attempted"] = True
        return cached

    # racecard から再取得
    try:
        fresh_lines = fetch_narabi_yoso(race_id, sleep=sleep)
        if _count_cars_in_lines(fresh_lines) > got:
            cached["lines"] = fresh_lines
    except Exception as e:
        print(f"[WARN] {race_id} cache補完失敗: {e}")

    cached.setdefault("race_info", {})["_narabi_attempted"] = True
    return cached


# =============================================================
# 出走表のみ取得 (結果未公開時用)
# =============================================================
def fetch_entry(race_id: str, sleep: float = DEFAULT_SLEEP) -> dict:
    """
    出走表 (racecard) ページから情報を取得 (結果テーブルなしでも可)。
    fetch_race_result と同じ dict 形式を返す。
    """
    urls = resolve_race_url(race_id, sleep=sleep)
    if not urls:
        raise RuntimeError(f"URL解決失敗: race_id={race_id}")

    res = _http_get(urls["racecard"], timeout=15)
    time.sleep(sleep)
    if res.status_code != 200:
        raise RuntimeError(f"racecard取得失敗 status={res.status_code}: {race_id}")

    html = res.text
    race_info = parse_race_info(html)
    marks = parse_marks_from_racecard(html)
    lines, _ = parse_narabi_winticket(html)
    result_df = parse_player_info_from_racecard(html)

    # 基本情報パース失敗時のフォールバック
    if result_df.empty:
        result_df = parse_simple_entry_from_racecard(html)

    venue_code = race_id[8:10]
    race_info.setdefault("bank_m", BANK_LENGTH_BY_CODE.get(venue_code, 400))
    race_info = _normalize_race_info(race_info)

    players = _df_to_players(result_df, racecard_html=html)

    return {
        "race_id":   race_id,
        "race_info": race_info,
        "result":    result_df,
        "players":   players,
        "lines":     lines,
        "marks":     marks,
    }


def fetch_entry_day_parallel(date: str, venue: str,
                              races=range(1, 13),
                              sleep: float = DEFAULT_SLEEP,
                              max_workers: int = 4,
                              cache: Optional[ResultCache] = None,
                              progress_cb=None) -> dict:
    """1日分の出走表を並列取得 (キャッシュ非対応、毎回最新を取りに行く)。

    progress_cb: callable (current, total) → None   (任意・進捗通知用)
    """
    out: Dict[int, Any] = {}
    venue_code = VENUE_CODE.get(venue, venue)
    # 実在レース番号でフィルタ
    race_list = _filter_existing_races(date, venue_code, list(races), sleep)
    total = len(race_list)
    done_count = [0]
    done_lock = threading.Lock()

    if total == 0:
        return out

    def report():
        if progress_cb:
            with done_lock:
                done_count[0] += 1
                c = done_count[0]
            try:
                progress_cb(c, total)
            except Exception as e:
                print(f"[WARN] progress_cb例外: {e}")

    def worker(r: int):
        race_id = build_race_id(date, venue_code, r)
        try:
            data = fetch_entry(race_id, sleep=sleep)
            report()
            return r, data
        except Exception as e:
            msg = str(e)
            if "URL解決失敗" in msg:
                print(f"[INFO] {race_id} {msg}")
            else:
                print(f"[WARN] {race_id} 出走表取得失敗: {e}")
            report()
            return r, None

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [executor.submit(worker, r) for r in race_list]
        for fut in concurrent.futures.as_completed(futures):
            r, data = fut.result()
            if data is not None:
                out[r] = data
    return out


def _parse_iso_date(iso_str: str) -> Optional[datetime]:
    """ISO形式 '2026-05-12T15:00:00.000Z' → JST datetime (date部のみ意味あり)"""
    if not iso_str:
        return None
    try:
        # UTC基準のtimeがあるので、JST(+9)に変換した日付を返す
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        # JST変換
        jst = dt + timedelta(hours=9)
        return jst.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    except Exception:
        return None


def _fetch_tomorrow_panel_venues(date: str, sleep: float = DEFAULT_SLEEP) -> List[Dict[str, Any]]:
    """
    WINTICKETトップページの「明日のレース」パネル(`panel-keirin-race-tomorrow`)から
    開催情報を抽出する補助関数。

    通常の `/keirin/racecard/{date}` (discovery) には、発走時刻未確定の会場が載らないため、
    トップページの「明日タブ」を補助的に参照して、補完する。

    URL: https://www.winticket.jp/keirin
    パネル形式: `<a href="/keirin/{slug}/racecard/{kaisai_id}?index={day}">`

    Args:
        date: "YYYYMMDD" 形式の日付 (明日を表す日付)
        sleep: HTTP取得後の待機時間

    Returns:
        会場情報のリスト [{venue_code, slug, kaisai_id, day, venue_name, grade}, ...]
        取得失敗時は空リスト
    """
    venues: List[Dict[str, Any]] = []
    try:
        # WINTICKETのトップページ(`/keirin`)を取得
        # ここに「今日のレース」「明日のレース」のタブパネルが含まれる
        url = f"{BASE}/keirin"
        res = _http_get(url, timeout=15)
        time.sleep(sleep)
        if res.status_code != 200:
            return []
        soup = BeautifulSoup(res.text, "html.parser")
        # 明日タブのパネル
        panel = soup.find(id="panel-keirin-race-tomorrow")
        if not panel:
            return []
        # 各カードから情報抽出: <a href="/keirin/{slug}/racecard/{10桁}?index={day}">
        pattern = re.compile(r"^/keirin/([a-z]+)/racecard/(\d{10})\?index=(\d+)")
        # 各カードの構造: 会場名のリンクと、racecard ボタンのリンクが両方ある
        # racecard ボタンのリンクから kaisai_id を取得
        race_buttons = panel.find_all("a", href=pattern)
        seen_codes = set()
        for a in race_buttons:
            m = pattern.match(a.get("href", ""))
            if not m:
                continue
            slug, kaisai_id, day_str = m.group(1), m.group(2), m.group(3)
            try:
                day = int(day_str)
            except ValueError:
                continue
            venue_code = kaisai_id[-2:]
            if venue_code in seen_codes:
                continue
            seen_codes.add(venue_code)
            # 会場名を slug から逆引き
            venue_name = ""
            for nm, cd in VENUE_CODE.items():
                if cd == venue_code:
                    venue_name = nm
                    break
            if not venue_name:
                venue_name = slug
            # グレード取得は同カード内の SVG title から(可能なら)
            grade = ""
            # 各カード(同じ親内のCellWrapper)からグレードを探す
            card = a
            for _ in range(8):  # 上位8階層まで遡る
                if card is None:
                    break
                card = card.parent
                if card is None:
                    break
                grade_svg = card.find(attrs={"aria-label": re.compile(r"^(F[12]|G[123])$")}) if hasattr(card, "find") else None
                if grade_svg:
                    grade = grade_svg.get("aria-label", "")
                    break
            venues.append({
                "slug": slug,
                "kaisai_id": kaisai_id,
                "day": day,
                "venue_code": venue_code,
                "venue_name": venue_name,
                "grade": grade,
                "day_label": "",  # 明日パネルからは取れないので空
                "total_days": None,
            })
    except Exception as e:
        print(f"[WARN] _fetch_tomorrow_panel_venues失敗 {date}: {e}")
    return venues


# =============================================================
# 開催情報の一覧取得 (プルダウン用)
# =============================================================
def fetch_kaisai_venues(date: str, sleep: float = DEFAULT_SLEEP) -> List[Dict[str, Any]]:
    """
    指定日に開催されている全会場を返す (GUI互換形式)。
    Returns: [{
        'name': '小松島',           # 会場名(漢字)
        'code': '73',
        'slug': 'komatsushima',
        'kaisai_id': '2026051373',
        'day': 3,
        'day_label': '最終日',      # '初日'/'2日目'/'最終日'
        'total_days': 3,
        'grade': 'F1',
    }, ...]
    """
    venues_info: List[Dict[str, Any]] = []
    try:
        records = _resolver._discover_for_date(date, sleep=sleep)
        for rec in records:
            # 会場名: discovery で取れていればそれを優先、なければVENUE_CODEから逆引き
            venue_name = rec.get("venue_name") or ""
            if not venue_name:
                for nm, code in VENUE_CODE.items():
                    if code == rec["venue_code"]:
                        venue_name = nm
                        break
                if not venue_name:
                    venue_name = rec["slug"]

            venues_info.append({
                "name": venue_name,
                "code": rec["venue_code"],
                "slug": rec["slug"],
                "kaisai_id": rec["kaisai_id"],
                "day": rec["day"],
                "day_label": rec.get("day_label", ""),
                "total_days": rec.get("total_days"),
                "grade": rec.get("grade", ""),
            })
            # 同時にキャッシュにも入れておく
            _resolver.put(date, rec["venue_code"], rec["kaisai_id"], rec["day"], rec["slug"])
    except Exception as e:
        print(f"[WARN] fetch_kaisai_venues失敗 {date}: {e}")

    # 重複除去 (同じvenue_codeで複数dayが返る可能性あり、最新dayを優先)
    seen: Dict[str, Dict[str, Any]] = {}
    for v in venues_info:
        key = v["code"]
        if key not in seen or v["day"] > seen[key]["day"]:
            seen[key] = v

    # === 「明日のレース」パネルから不足分を補う ===
    # WINTICKETの /keirin/racecard/{date} には発走時刻未確定の会場が載らないことがある
    # トップページの「明日タブ」から取れる場合は、そこから補完する
    today = datetime.now().strftime("%Y%m%d")
    tomorrow = (datetime.strptime(today, "%Y%m%d") + timedelta(days=1)).strftime("%Y%m%d")
    if date == tomorrow:
        try:
            panel_venues = _fetch_tomorrow_panel_venues(date, sleep=sleep)
            for pv in panel_venues:
                code = pv["venue_code"]
                if code in seen:
                    continue  # 既に discovery で取れているのでスキップ
                # 補助情報として追加
                seen[code] = {
                    "name": pv["venue_name"],
                    "code": code,
                    "slug": pv["slug"],
                    "kaisai_id": pv["kaisai_id"],
                    "day": pv["day"],
                    "day_label": pv.get("day_label", f"{pv['day']}日目"),
                    "total_days": pv.get("total_days"),
                    "grade": pv.get("grade", ""),
                }
                # キャッシュにも入れておく
                _resolver.put(date, code, pv["kaisai_id"], pv["day"], pv["slug"])
                print(f"[INFO] 明日パネルから補完: {pv['venue_name']} ({code})")
        except Exception as e:
            print(f"[WARN] 明日パネルからの補完失敗: {e}")

    return list(seen.values())


def fetch_kaisai_day_label(date: str, venue: str,
                            sleep: float = DEFAULT_SLEEP) -> str:
    """
    指定日・場の '初日'/'N日目'/'最終日' ラベルを返す。
    discovery で取得した total_days と比較して最終日も正確に判定。
    """
    venue_code = VENUE_CODE.get(venue, venue)

    # まず discovery 経由で正確な day_label を取得
    try:
        records = _resolver._discover_for_date(date, sleep=sleep)
        for rec in records:
            if rec["venue_code"] == venue_code:
                return rec.get("day_label", "")
    except Exception as e:
        print(f"[WARN] fetch_kaisai_day_label失敗 {date} {venue}: {e}")

    # フォールバック: キャッシュの day 番号から簡易判定
    info = _resolver.resolve(date, venue_code, sleep=sleep)
    if not info:
        return ""
    day = info["day"]
    if day == 1:
        return "初日"
    return f"{day}日目"


# =============================================================
# ヘルパー: ラインを平坦化
# =============================================================
def flatten_line(line) -> List[int]:
    """[3, [4, 5]] → [3, 4, 5]"""
    out: List[int] = []
    for item in line:
        if isinstance(item, list):
            out.extend(item)
        else:
            out.append(item)
    return out


# =============================================================
# 互換性のための alias / 後方互換関数
# =============================================================
def parse_narabi_with_marks(html: str) -> Dict[str, Any]:
    """
    netkeirin版と同じ戻り値形式に合わせるラッパー。
    Returns: {"lines": [...], "marks": {車番: 印}}
    """
    lines, _ = parse_narabi_winticket(html)
    marks = parse_marks_from_racecard(html)
    return {"lines": lines, "marks": marks}