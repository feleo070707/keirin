"""
競輪レースカード画像生成ツール
─────────────────────────────────────
タブ区切り（コピペ）の出走表テキストを受け取り、
1レース1枚のPNG画像にレンダリングする。
"""
from __future__ import annotations
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional
from PIL import Image, ImageDraw, ImageFont

# core から LP 計算関数をインポート(画像描画時にラインLPを表示するため)
try:
    from keirin_analyzer_core import calculate_lp as _core_calculate_lp
except ImportError:
    _core_calculate_lp = None

# ──────────────────────────────────────────────
# 競輪標準7色 (車番→(背景, 文字))
# ──────────────────────────────────────────────
KEIRIN_COLORS = {
    1: ("#FFFFFF", "#111111"),  # 白
    2: ("#1A1A1A", "#FFFFFF"),  # 黒
    3: ("#E11D48", "#FFFFFF"),  # 赤
    4: ("#1D4ED8", "#FFFFFF"),  # 青
    5: ("#FACC15", "#111111"),  # 黄
    6: ("#16A34A", "#FFFFFF"),  # 緑
    7: ("#F97316", "#FFFFFF"),  # 橙
    8: ("#EC4899", "#FFFFFF"),  # 桃
    9: ("#7C3AED", "#FFFFFF"),  # 紫
}

# FLR(脚力評価)カラー（S→C-を暖→寒系のグラデで）
RATING_COLORS = {
    "S":  "#B91C1C",
    "A+": "#DC2626",
    "A":  "#EA580C",
    "A-": "#F59E0B",
    "B+": "#16A34A",
    "B":  "#0EA5E9",
    "B-": "#0284C7",
    "C+": "#475569",
    "C":  "#64748B",
    "C-": "#94A3B8",
    "-":  "#9CA3AF",
    "落車": "#7F1D1D",   # 暗赤色 (dark red)
    "失格": "#7F1D1D",   # 念のため同色対応
    "欠場": "#52525B",   # 暗灰
}

import os
import sys


def _find_jp_font(bold: bool = False) -> str:
    """Windows / macOS / Linux で日本語フォントを自動検出。
    ボールド指定があればボールド系を優先するが、無ければレギュラーで代用。"""
    candidates: list[str] = []

    if sys.platform == "win32":
        win_fonts = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
        bold_files = ["YuGothB.ttc", "meiryob.ttc", "msgothic.ttc"]
        reg_files  = ["YuGothM.ttc", "YuGothR.ttc", "meiryo.ttc", "msgothic.ttc"]
        names = bold_files + reg_files if bold else reg_files
        candidates += [os.path.join(win_fonts, n) for n in names]

    elif sys.platform == "darwin":
        bold_files = [
            "/System/Library/Fonts/ヒラギノ角ゴシック W6.ttc",
            "/System/Library/Fonts/ヒラギノ角ゴシック W8.ttc",
        ]
        reg_files = [
            "/System/Library/Fonts/ヒラギノ角ゴシック W3.ttc",
            "/System/Library/Fonts/ヒラギノ角ゴシック W4.ttc",
            "/System/Library/Fonts/Hiragino Sans GB.ttc",
        ]
        candidates += (bold_files + reg_files) if bold else reg_files

    else:  # Linux
        if bold:
            candidates += [
                "/usr/share/fonts/opentype/noto/NotoSansCJK-Black.ttc",
                "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            ]
        candidates += [
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc",
            "/usr/share/fonts/truetype/fonts-japanese-gothic.ttf",
        ]

    for c in candidates:
        if os.path.exists(c):
            return c

    raise FileNotFoundError(
        "日本語フォントが見つかりません。Yu Gothic / メイリオ / Hiragino / Noto CJK の"
        "いずれかが必要です。手動で JP_FONT / JP_FONT_BOLD に絶対パスを設定してください。"
    )


JP_FONT      = _find_jp_font(bold=False)
JP_FONT_BOLD = _find_jp_font(bold=True)


# ──────────────────────────────────────────────
# データモデル
# ──────────────────────────────────────────────
@dataclass
class Player:
    car_no: int
    name: str
    rating: str         # 脚力評価 (S/A+/A/.../C-)
    kyaku: str = "-"    # 脚質プロファイル ("逃捲", "差マ", etc.)
    s_rate: str = "-"   # S率 (Start Rate, "20.5%" 形式 / 全選手対象、レース内合計100%)
    pps: str = "-"      # PPS (Player Power Score, 0-100 の文字列表示)
    fcp: str = "-"      # FCP (Front Control Probability, "40.0%" 形式 / 番手・3番手は "-")
    win_pred: str   = "-"  # 予測勝率 ("20.5%" 形式)
    place_pred: str = "-"  # 予測3連対率 ("45.2%" 形式)
    scratched: bool = False  # 欠車フラグ (True なら出走表で「欠」表示)
    prefecture: str = ""    # 都道府県 (LP の結束ボーナス計算用、別途 player_info でも表示)
    # 選手名と脚質の間に表示する情報(上段=県/階級、下段=年齢/期)
    # 例: ("大阪 SS", "35歳 100期") の上下2段
    info_upper: str = ""  # 上段: "大阪 SS" 形式
    info_lower: str = ""  # 下段: "35歳 100期" 形式


@dataclass
class Race:
    venue: str
    race_no: int
    race_class: str           # "Ａ級 チャレンジ一般" など
    distance_m: int           # 1525
    bank_m: int               # 500
    line_formation: str       # "541/2/736"
    players: List[Player] = field(default_factory=list)
    # 拡張フィールド (winticket 由来情報。任意項目)
    race_name: str = ""       # "五稜郭杯争奪戦" 等の大会名
    grade: str = ""           # "G1" "G3" "FI" など
    start_time: str = ""      # "15:25"
    close_time: str = ""      # "15:20"


# ──────────────────────────────────────────────
# パーサ
# ──────────────────────────────────────────────
# ヘッダー1行目: "場名 NR ..." (Rで始まる場番号を必須認識)
HEADER_RE = re.compile(r"^(?P<venue>\S+?)\s+(?P<no>\d+)R\b(?P<rest>.*)$")
# 距離・バンク (ヘッダー1行目末尾 または 情報2行目どちらでも可)
DIST_BANK_RE = re.compile(r"\(?\s*(\d{3,4})\s*m\s*/\s*(\d{3,4})\s*mバンク\s*\)?")
# グレード
GRADE_RE = re.compile(r"\b(GP|G[123]|FII|FI|F[12])\b")
# 級別 (S級/A級/L級 + 細分類: 一予選/二予選/選抜/特選/特別 等)
CLASS_RE = re.compile(r"[SALＳＡＬ]級[^\s\t　]*")
# 発走・締切時刻 (情報2行目で取得)
START_RE = re.compile(r"発走\s*(\d{1,2}:\d{2})")
CLOSE_RE = re.compile(r"締切\s*(\d{1,2}:\d{2})")


def _parse_header_extra(rest: str) -> dict:
    """ヘッダー1行目のRest部分 ("R番"以降) からクラス/距離/バンク/グレード/大会名を抽出"""
    out = {
        "race_class": "?",
        "distance_m": 0,
        "bank_m": 0,
        "grade": "",
        "race_name": "",
    }
    work = rest

    # 距離+バンク
    m = DIST_BANK_RE.search(work)
    if m:
        out["distance_m"] = int(m.group(1))
        out["bank_m"]     = int(m.group(2))
        work = work[:m.start()] + " " + work[m.end():]

    # グレード
    m = GRADE_RE.search(work)
    if m:
        out["grade"] = m.group(1).upper()
        work = work[:m.start()] + " " + work[m.end():]

    # 級別
    m = CLASS_RE.search(work)
    if m:
        out["race_class"] = m.group(0).translate(str.maketrans("ＳＡＬ", "SAL"))
        work = work[:m.start()] + " " + work[m.end():]

    # 残りを大会名として連結
    parts = [p.strip() for p in re.split(r"\t+|\s{2,}", work) if p.strip()]
    out["race_name"] = " ".join(parts)
    return out


def parse_races(text: str) -> List[Race]:
    """ペーストされた複数レースのテキストをRaceのリストにパース。

    対応フォーマット:
      旧1行ヘッダー: "函館 1R\tS級選抜\t(2025m / 400mバンク)"
      新2行ヘッダー: "函館 1R\t五稜郭杯争奪戦\tG3\tS級選抜"
                     "(2025m / 400mバンク)\t発走 15:25\t締切 15:20"
    """
    races: List[Race] = []
    cur: Optional[Race] = None
    state = "search_header"
    # state遷移: search_header → after_header_line → expect_line → expect_table_head → in_table

    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip():
            continue

        m = HEADER_RE.match(line.strip())
        if m:
            if cur is not None:
                races.append(cur)
            extra = _parse_header_extra(m["rest"])
            cur = Race(
                venue=m["venue"],
                race_no=int(m["no"]),
                race_class=extra["race_class"],
                distance_m=extra["distance_m"],
                bank_m=extra["bank_m"],
                line_formation="",
                race_name=extra["race_name"],
                grade=extra["grade"],
            )
            state = "after_header_line"
            continue

        if cur is None:
            continue

        # ヘッダー直後行 → 情報2行目の可能性 (距離・バンクや発走/締切が含まれていれば吸収)
        if state == "after_header_line":
            absorbed = False
            if cur.distance_m == 0:
                m_db = DIST_BANK_RE.search(line)
                if m_db:
                    cur.distance_m = int(m_db.group(1))
                    cur.bank_m     = int(m_db.group(2))
                    absorbed = True
            elif DIST_BANK_RE.search(line):
                # 1行目に既に入っていても、もう一度書かれている可能性も許容
                absorbed = True
            m_s = START_RE.search(line)
            if m_s:
                cur.start_time = m_s.group(1)
                absorbed = True
            m_c = CLOSE_RE.search(line)
            if m_c:
                cur.close_time = m_c.group(1)
                absorbed = True
            if absorbed:
                state = "expect_line"
                continue
            # 情報2行目ではなく、いきなり「ライン並び」行の可能性
            state = "expect_line"
            # fall through

        if state == "expect_line" and "ライン並び" in line:
            parts = re.split(r"\t+|\s{2,}", line.strip())
            if len(parts) >= 2:
                cur.line_formation = parts[1].strip()
            state = "expect_table_head"
            continue

        if state == "expect_table_head" and line.lstrip().startswith("車番"):
            state = "in_table"
            continue

        if state == "in_table":
            parts = [p.strip() for p in re.split(r"\t+|\s{2,}", line.strip()) if p.strip()]
            if len(parts) < 3:
                continue
            # 車番列が「欠」(欠車) or 数字 かを判定
            first = parts[0]
            is_scratched = (first == "欠")
            if not (first.isdigit() or is_scratched):
                continue

            # 行フォーマット(最新・選手情報列付き 11要素):
            #   車番 / 選手名 / 情報 / 脚質 / S率 / FCP / 勝率 / 3連対率 / PPS / FLR / 県
            #   ※「情報」列は「上段|下段」形式 (例: "大阪 SS|35歳 100期")
            #     上段=県名+階級、下段=年齢+期 を上下2段で表示する。
            #     描画時は選手名の右、脚質の左に2段表示。
            #   ※県は LP の結束ボーナス計算用で描画には使わない。
            # 既存互換:
            #   10要素: 車番/選手名/脚質/S率/FCP/勝率/3連対率/PPS/FLR/県 (情報列無し)
            #   9要素:  車番/選手名/脚質/FCP/勝率/3連対率/PPS/FLR/県 (S率無し)
            #   8要素:  車番/選手名/脚質/FCP/勝率/3連対率/PPS/FLR
            #   6要素:  車番/選手名/脚質/FCP/PPS/FLR (勝率/3連対率無し)
            #   5要素:  車番/選手名/脚質/PPS/FLR (FCP無し)
            #   4要素:  車番/選手名/脚質/FLR (PPS/FCP無し)
            #   3要素:  車番/選手名/FLR (PPS/FCP/脚質無し)
            win_str   = "-"
            place_str = "-"
            prefecture = ""
            s_rate_str = "-"
            info_upper_str = ""
            info_lower_str = ""
            if len(parts) >= 11:
                # 11列フォーマット(新): 車番/選手名/情報/脚質/S率/FCP/勝率/3連対率/PPS/FLR/県
                info_combined = parts[2]
                # "上段|下段" を分割
                if "|" in info_combined:
                    info_upper_str, info_lower_str = info_combined.split("|", 1)
                else:
                    info_upper_str = info_combined
                kyaku_str  = parts[3]
                s_rate_str = parts[4]
                fcp_str    = parts[5]
                win_str    = parts[6]
                place_str  = parts[7]
                pps_str    = parts[8]
                rating     = parts[9]
                prefecture = parts[10]
            elif len(parts) >= 10:
                # 10列フォーマット(旧): 車番/選手名/脚質/S率/FCP/勝率/3連対率/PPS/FLR/県
                kyaku_str  = parts[2]
                s_rate_str = parts[3]
                fcp_str    = parts[4]
                win_str    = parts[5]
                place_str  = parts[6]
                pps_str    = parts[7]
                rating     = parts[8]
                prefecture = parts[9]
            elif len(parts) >= 9:
                # 9列フォーマット(旧): 車番/選手名/脚質/FCP/勝率/3連対率/PPS/FLR/県
                kyaku_str = parts[2]
                fcp_str   = parts[3]
                win_str   = parts[4]
                place_str = parts[5]
                pps_str   = parts[6]
                rating    = parts[7]
                prefecture = parts[8]
            elif len(parts) >= 8:
                # 8列フォーマット: 車番/選手名/脚質/FCP/勝率/3連対率/PPS/FLR
                kyaku_str = parts[2]
                fcp_str   = parts[3]
                win_str   = parts[4]
                place_str = parts[5]
                pps_str   = parts[6]
                rating    = parts[7]
            elif len(parts) >= 6:
                # 6列フォーマット: 車番/選手名/脚質/FCP/PPS/FLR
                kyaku_str = parts[2]
                fcp_str   = parts[3]
                pps_str   = parts[4]
                rating    = parts[5]
            elif len(parts) == 5:
                # 5列: parts[2]=脚質, parts[3]=PPS, parts[4]=FLR (FCP無し)
                kyaku_str = parts[2]
                fcp_str   = "-"
                pps_str   = parts[3]
                rating    = parts[4]
            elif len(parts) == 4:
                # 4列: 車番/選手名/脚質/FLR
                kyaku_str = parts[2]
                fcp_str   = "-"
                pps_str   = "-"
                rating    = parts[3]
            else:
                # 3列: 車番/選手名/FLR
                kyaku_str = "-"
                fcp_str   = "-"
                pps_str   = "-"
                rating    = parts[2]

            # 欠車選手の車番は、直前の選手の車番+1 を推測値として保持(描画ソート用)
            # 描画時は scratched=True なので「欠」と表示される
            if is_scratched:
                if cur.players:
                    last_car = max(p.car_no for p in cur.players)
                    car_no_int = last_car + 1
                else:
                    car_no_int = 0  # 先頭が欠車のレアケース
            else:
                car_no_int = int(first)

            cur.players.append(
                Player(car_no=car_no_int, name=parts[1],
                       rating=rating, kyaku=kyaku_str,
                       s_rate=s_rate_str, pps=pps_str, fcp=fcp_str,
                       win_pred=win_str, place_pred=place_str,
                       scratched=is_scratched,
                       prefecture=prefecture,
                       info_upper=info_upper_str,
                       info_lower=info_lower_str)
            )

    if cur is not None:
        races.append(cur)
    return races


# ──────────────────────────────────────────────
# ライン並び解析
#   "541/2/736"       → [[5,4,1],[2],[7,3,6]]
#   "1(59)7/62/3/84"  → [[1,"(",5,9,")",7],[6,2],[3],[8,4]]
# ──────────────────────────────────────────────
def parse_lines(formation: str) -> List[List]:
    """各ラインを token のリストとして返す。
    token は int (車番) または "(" / ")" の文字。"""
    if not formation:
        return []
    # 全角 （） を半角 () に揃える
    f = formation.replace("（", "(").replace("）", ")")
    result: List[List] = []
    for seg in f.split("/"):
        seg = seg.strip()
        if not seg:
            continue
        tokens: List = []
        for ch in seg:
            if ch.isdigit():
                tokens.append(int(ch))
            elif ch in "()":
                tokens.append(ch)
        if tokens:
            result.append(tokens)
    return result


# ──────────────────────────────────────────────
# 画像生成
# ──────────────────────────────────────────────
def build_race_image(race: Race) -> Image.Image:
    """Raceから画像オブジェクト(PIL Image)を構築。保存はしない。"""
    W = 1440  # 選手情報列追加+各列を均等間隔(130px)で配置
    PAD = 32
    n = max(1, len(race.players))
    # 110(header) + 210(line section + LP表示) + 80(table header) + n*60(rows) + 24(bottom margin)
    H = 110 + 210 + 80 + n * 60 + 24
    img = Image.new("RGB", (W, H), "#F8FAFC")
    draw = ImageDraw.Draw(img)

    f_title    = ImageFont.truetype(JP_FONT_BOLD, 38)
    f_event    = ImageFont.truetype(JP_FONT_BOLD, 24)   # レース名+グレード
    f_subtitle = ImageFont.truetype(JP_FONT, 22)
    f_section  = ImageFont.truetype(JP_FONT_BOLD, 22)
    f_th       = ImageFont.truetype(JP_FONT_BOLD, 22)
    f_td       = ImageFont.truetype(JP_FONT, 26)
    f_name     = ImageFont.truetype(JP_FONT_BOLD, 28)
    f_carno    = ImageFont.truetype(JP_FONT_BOLD, 32)
    f_line     = ImageFont.truetype(JP_FONT_BOLD, 30)
    f_slash    = ImageFont.truetype(JP_FONT_BOLD, 44)  # ／ 専用 (太字)

    # ── ヘッダー帯 ──
    draw.rectangle([0, 0, W, 110], fill="#0F172A")
    # ヘッダー上半分の中央線。タイトル・レース名・グレードバッジを
    # すべてこの y を中心に水平揃えする
    CENTER_Y = 38
    title = f"{race.venue} {race.race_no}R"
    draw.text((PAD, CENTER_Y), title, font=f_title,
              fill="#FFFFFF", anchor="lm")

    # タイトル右の余白に大会名 + グレードを表示
    title_w = draw.textlength(title, font=f_title)
    event_x = PAD + title_w + 28

    if race.race_name:
        draw.text((event_x, CENTER_Y), race.race_name,
                  font=f_event, fill="#FFFFFF", anchor="lm")
        event_x += draw.textlength(race.race_name, font=f_event) + 12

    if race.grade:
        # グレードをバッジ風に表示
        grade_styles = {
            "GP":  ("#FFC107", "#0F172A"),  # 金   / 黒
            "G1":  ("#DC2626", "#FFFFFF"),  # 赤   / 白
            "G2":  ("#7C3AED", "#FFFFFF"),  # 紫   / 白
            "G3":  ("#84CC16", "#0F172A"),  # 黄緑 / 黒
            "F1":  ("#F97316", "#FFFFFF"),  # 橙   / 白
            "FI":  ("#F97316", "#FFFFFF"),
            "F2":  ("#38BDF8", "#0F172A"),  # 水色 / 黒
            "FII": ("#38BDF8", "#0F172A"),
        }
        grade_color, text_color = grade_styles.get(race.grade, ("#64748B", "#FFFFFF"))
        gw = max(46, int(draw.textlength(race.grade, font=f_event)) + 16)
        gh = 30
        gy_top = CENTER_Y - gh // 2
        gy_bot = gy_top + gh
        draw.rounded_rectangle([event_x, gy_top, event_x + gw, gy_bot],
                               radius=6, fill=grade_color)
        draw.text((event_x + gw / 2, CENTER_Y), race.grade,
                  font=f_event, fill=text_color, anchor="mm")

    # ── サブタイトル行 ──
    # クラス名・距離・バンク・発走時刻・締切時刻 すべて白色強調で統一
    # 区切りは縦棒バー (|)
    SUB_Y = 82  # サブタイトル中心線
    sub_x = PAD
    f_sub_bold = ImageFont.truetype(JP_FONT_BOLD, 23)

    def _draw_sub_separator():
        """縦区切りバーを描画して sub_x を進める"""
        nonlocal sub_x
        draw.line([(sub_x, SUB_Y - 9), (sub_x, SUB_Y + 9)],
                  fill="#475569", width=1)
        sub_x += 16

    is_first = True

    # クラス名
    if race.race_class and race.race_class != "?":
        draw.text((sub_x, SUB_Y), race.race_class,
                  font=f_sub_bold, fill="#FFFFFF", anchor="lm")
        sub_x += draw.textlength(race.race_class, font=f_sub_bold) + 16
        is_first = False

    # 距離 / バンク
    if race.distance_m and race.bank_m:
        if not is_first:
            _draw_sub_separator()
        dist_text = f"{race.distance_m}m / {race.bank_m}mバンク"
        draw.text((sub_x, SUB_Y), dist_text,
                  font=f_sub_bold, fill="#FFFFFF", anchor="lm")
        sub_x += draw.textlength(dist_text, font=f_sub_bold) + 16
        is_first = False

    # 発走時刻
    if race.start_time:
        if not is_first:
            _draw_sub_separator()
        start_text = f"発走 {race.start_time}"
        draw.text((sub_x, SUB_Y), start_text,
                  font=f_sub_bold, fill="#FFFFFF", anchor="lm")
        sub_x += draw.textlength(start_text, font=f_sub_bold) + 16
        is_first = False

    # 締切時刻
    if race.close_time:
        if not is_first:
            _draw_sub_separator()
        close_text = f"締切 {race.close_time}"
        draw.text((sub_x, SUB_Y), close_text,
                  font=f_sub_bold, fill="#FFFFFF", anchor="lm")

    # ── ライン並びセクション ──
    y = 140
    draw.text((PAD, y), "ライン並び", font=f_section, fill="#0F172A")
    y += 38
    lines = parse_lines(race.line_formation)

    # ─ LP表示の準備 ─
    # 車番 → (PPS, FLRランク, 県) のマップを作成(後で各ラインのLPを計算)
    # FLR と 県を渡すことで「直近調子」と「ライン結束」が反映される
    pps_by_car = {}
    flr_by_car = {}
    pref_by_car = {}
    for p in race.players:
        try:
            pps_val = float(p.pps) if p.pps and p.pps != "-" else None
        except (TypeError, ValueError):
            pps_val = None
        if pps_val is not None:
            pps_by_car[p.car_no] = pps_val
            flr_by_car[p.car_no] = p.rating or '-'
            # 県は Player.prefecture (LP結束ボーナス用、PNG/PDF表示には使わない)
            pref_by_car[p.car_no] = p.prefecture or ""

    x = PAD
    box, gap = 56, 8
    paren_w = 22  # 括弧1文字あたりの確保幅
    # 各ライングループの (start_x, end_x, lp値) を記録
    line_geometries = []
    for li, group in enumerate(lines):
        group_start_x = x
        # グループ内の車番のみ抽出 (括弧トークンを除外)
        group_cars = [tok for tok in group if isinstance(tok, int)]
        # LP 計算(PPS 順 = ライン先頭→末尾の順序)
        # FLR + 県を渡して、最新ロジック(FLR補正 + 結束ボーナス)を反映
        if _core_calculate_lp is not None and group_cars:
            pps_list = [pps_by_car.get(c) for c in group_cars]
            flr_list = [flr_by_car.get(c, '-') for c in group_cars]
            line_prefs = [pref_by_car.get(c, '') for c in group_cars if pref_by_car.get(c)]
            lp_val = _core_calculate_lp(pps_list, flr_list=flr_list, line_prefs=line_prefs)
        else:
            lp_val = None

        for tok in group:
            if isinstance(tok, int):
                car = tok
                bg, fg = KEIRIN_COLORS.get(car, ("#E5E7EB", "#111111"))
                draw.rounded_rectangle([x, y, x + box, y + box], radius=10,
                                       fill=bg, outline="#0F172A", width=2)
                draw.text((x + box / 2, y + box / 2), str(car),
                          font=f_carno, fill=fg, anchor="mm")
                x += box + gap
            else:
                # "(" / ")" を太字で描画
                draw.text((x + paren_w / 2, y + box / 2), tok,
                          font=f_slash, fill="#0F172A", anchor="mm",
                          stroke_width=2, stroke_fill="#0F172A")
                x += paren_w + gap
        group_end_x = x - gap  # 末尾の余分なgapを差し引き
        line_geometries.append((group_start_x, group_end_x, lp_val))

        if li < len(lines) - 1:
            # ライン区切り「／」: stroke_width で更に太く
            slash_w = 36
            draw.text((x + slash_w / 2, y + box / 2), "／",
                      font=f_slash, fill="#0F172A", anchor="mm",
                      stroke_width=2, stroke_fill="#0F172A")
            x += slash_w + gap

    # ─ LP 表示(各ライン車番の下) ─
    # ライン並び車番の下に LP 値を中央配置で描画
    f_lp = ImageFont.truetype(JP_FONT_BOLD, 20)
    f_lp_label = ImageFont.truetype(JP_FONT, 13)
    lp_y = y + box + 8   # 車番の下に 8px のマージン
    for start_x, end_x, lp_val in line_geometries:
        if lp_val is None:
            continue
        center_x = (start_x + end_x) / 2
        # LP値による色分け (PPS と同じ基準)
        if   lp_val >= 90: lp_bg, lp_fg = "#DDD6FE", "#5B21B6"   # 紫
        elif lp_val >= 80: lp_bg, lp_fg = "#FECACA", "#991B1B"   # 赤
        elif lp_val >= 70: lp_bg, lp_fg = "#FED7AA", "#9A3412"   # 橙
        elif lp_val >= 60: lp_bg, lp_fg = "#FEF08A", "#854D0E"   # 黄
        elif lp_val >= 50: lp_bg, lp_fg = "#BBF7D0", "#166534"   # 緑
        else:              lp_bg, lp_fg = "#E5E7EB", "#374151"   # 灰
        # LPバッジ(角丸長方形、車番の下に中央配置)
        lp_text = f"LP {lp_val}"
        lp_text_w = draw.textlength(lp_text, font=f_lp)
        badge_w = lp_text_w + 18
        badge_h = 28
        badge_x0 = center_x - badge_w / 2
        badge_x1 = center_x + badge_w / 2
        draw.rounded_rectangle([badge_x0, lp_y, badge_x1, lp_y + badge_h],
                               radius=14, fill=lp_bg)
        draw.text((center_x, lp_y + badge_h / 2), lp_text,
                  font=f_lp, fill=lp_fg, anchor="mm")

    # ── 出走表セクション ──
    # ライン並び(車番56px + LP28px + マージン) の分、当初270 → 320 に下げる
    y = 320
    draw.text((PAD, y), "出走表", font=f_section, fill="#0F172A")
    y += 36

    # 列レイアウト (左から: 車番 → 選手名 → 選手情報 → 脚質 → S率 → FCP → 勝率 → 3連対率 → PPS → FLR)
    # 横幅W=1440: 選手情報列を選手名と脚質の間に配置。
    # 脚質～FLR の7バッジは130px間隔で均等配置(コンパクトな視認性)
    col_x = {
        "car":     PAD + 24,         # =56  車番バッジ中心
        "name":    PAD + 130,        # =162 選手名 左揃え (5文字×28px=140px、終端302)
        "info":    PAD + 300,        # =332 県/階級・年齢/期 左揃え (info幅110px、右端442、名前と非重なり)
        "kyaku":   W - PAD - 898,    # =510 脚質バッジ中心 (info右端から余白37)
        "s_rate":  W - PAD - 768,    # =640 S率 バッジ中心 (間隔130)
        "fcp":     W - PAD - 638,    # =770 FCP バッジ中心 (間隔130)
        "win":     W - PAD - 508,    # =900 勝率 バッジ中心 (間隔130)
        "place":   W - PAD - 378,    # =1030 3連対率 バッジ中心 (間隔130)
        "pps":     W - PAD - 248,    # =1160 PPS バッジ中心 (間隔130)
        "rating":  W - PAD - 166,    # =1242 FLR バッジ左端 (中心=1290、間隔130)
    }
    row_h = 60
    # ヘッダー行: 各バッジの中心座標に揃える
    info_header_w = draw.textlength("県/階級", font=f_th)
    info_header_x = col_x["info"]  # 左揃え
    kyaku_header_w = draw.textlength("脚質", font=f_th)
    kyaku_header_x = col_x["kyaku"] - kyaku_header_w / 2
    s_rate_header_w = draw.textlength("S率", font=f_th)
    s_rate_header_x = col_x["s_rate"] - s_rate_header_w / 2
    fcp_header_w = draw.textlength("FCP", font=f_th)
    fcp_header_x = col_x["fcp"] - fcp_header_w / 2
    win_header_w = draw.textlength("勝率", font=f_th)
    win_header_x = col_x["win"] - win_header_w / 2
    place_header_w = draw.textlength("3連対率", font=f_th)
    place_header_x = col_x["place"] - place_header_w / 2
    pps_header_w = draw.textlength("PPS", font=f_th)
    pps_header_x = col_x["pps"] - pps_header_w / 2
    # FLR バッジは左端基準なので、ヘッダーも バッジ中心 (= rx0 + rw/2 = col_x["rating"] + 48) に揃える
    flr_badge_w = 96
    flr_badge_center_x = col_x["rating"] + flr_badge_w / 2
    flr_header_w = draw.textlength("FLR", font=f_th)
    flr_header_x = flr_badge_center_x - flr_header_w / 2

    draw.rectangle([PAD, y, W - PAD, y + 44], fill="#E2E8F0")
    draw.text((col_x["car"] - 8, y + 10), "車番",     font=f_th, fill="#0F172A")
    draw.text((col_x["name"],     y + 10), "選手名",   font=f_th, fill="#0F172A")
    draw.text((info_header_x,     y + 10), "県/階級",  font=f_th, fill="#0F172A")
    draw.text((kyaku_header_x,    y + 10), "脚質",     font=f_th, fill="#0F172A")
    draw.text((s_rate_header_x,   y + 10), "S率",      font=f_th, fill="#0F172A")
    draw.text((fcp_header_x,      y + 10), "FCP",      font=f_th, fill="#0F172A")
    draw.text((win_header_x,      y + 10), "勝率",     font=f_th, fill="#0F172A")
    draw.text((place_header_x,    y + 10), "3連対率",  font=f_th, fill="#0F172A")
    draw.text((pps_header_x,      y + 10), "PPS",      font=f_th, fill="#0F172A")
    draw.text((flr_header_x,      y + 10), "FLR",      font=f_th, fill="#0F172A")
    y += 44

    # 脚質バッジ用フォント (本文より少し小さめ)
    f_kyaku = ImageFont.truetype(JP_FONT_BOLD, 19)
    # PPS用フォント
    f_pps = ImageFont.truetype(JP_FONT_BOLD, 20)
    # FCP用フォント
    f_fcp = ImageFont.truetype(JP_FONT_BOLD, 18)
    # S率用フォント (FCPと同じサイズ)
    f_s_rate = ImageFont.truetype(JP_FONT_BOLD, 18)
    # 選手情報用フォント (上段=県/階級 18px太字, 下段=年齢/期 15px細字)
    f_info_upper = ImageFont.truetype(JP_FONT_BOLD, 18)
    f_info_lower = ImageFont.truetype(JP_FONT, 15)

    # ── FCP%値 → 順位マップ作成 (色分け用) ──
    # 数値として解釈できる選手のみソート対象。"-" や空文字は除外。
    fcp_ranks = {}  # car_no → rank (1=最高%)
    fcp_pcts = []
    for pl in race.players:
        sv = (pl.fcp or "").rstrip("%").strip()
        if not sv or sv == "-":
            continue
        try:
            fcp_pcts.append((pl.car_no, float(sv)))
        except (TypeError, ValueError):
            continue
    # FCP% 降順、同点は車番昇順
    fcp_pcts.sort(key=lambda t: (-t[1], t[0]))
    for rank, (car, _) in enumerate(fcp_pcts, start=1):
        fcp_ranks[car] = rank

    # FCP 順位 → バッジ色 (赤/橙/黄/緑/対象外灰)
    FCP_RANK_COLORS = {
        1: ("#FECACA", "#991B1B"),  # 赤 (最高%)
        2: ("#FED7AA", "#9A3412"),  # 橙
        3: ("#FEF08A", "#854D0E"),  # 黄
    }
    FCP_DEFAULT_COLOR = ("#BBF7D0", "#166534")  # 緑 (4位以下)
    FCP_NONE_COLOR    = ("#E5E7EB", "#9CA3AF")  # 灰 (番手・3番手)

    for p in sorted(race.players, key=lambda x: x.car_no):
        # ── 欠車選手: 車番位置に「欠」バッジ、他カラムは灰色 "-" ──
        if p.scratched:
            # 行背景(縞)を薄くグレーアウト
            draw.rectangle([PAD, y, W - PAD, y + row_h], fill="#F8FAFC")

            # 車番位置に「欠」バッジ(灰色)
            badge = 44
            bx0, by0 = col_x["car"] - 8, y + (row_h - badge) // 2
            draw.rounded_rectangle([bx0, by0, bx0 + badge, by0 + badge], radius=8,
                                   fill="#E5E7EB", outline="#94A3B8", width=2)
            draw.text((bx0 + badge / 2, by0 + badge / 2), "欠",
                      font=f_carno, fill="#64748B", anchor="mm")

            # 選手名(やや薄色)
            draw.text((col_x["name"], y + row_h / 2), p.name,
                      font=f_name, fill="#94A3B8", anchor="lm")

            # 選手情報列(欠車は「-」)
            draw.text((col_x["info"], y + row_h / 2), "-",
                      font=f_info_upper, fill="#94A3B8", anchor="lm")

            # 脚質/FCP/PPS/FLR は全て灰色 "-"
            DASH_BG = "#E5E7EB"
            DASH_FG = "#94A3B8"
            # 脚質列
            kw, kh = 62, 30
            kx = col_x["kyaku"] - kw / 2
            ky_ = y + (row_h - kh) / 2
            draw.rounded_rectangle([kx, ky_, kx + kw, ky_ + kh], radius=8, fill=DASH_BG)
            draw.text((col_x["kyaku"], y + row_h / 2 - 1), "-",
                      font=f_kyaku, fill=DASH_FG, anchor="mm")
            # S率列
            srw, srh = 78, 32
            srx = col_x["s_rate"] - srw / 2
            sry_ = y + (row_h - srh) / 2
            draw.rounded_rectangle([srx, sry_, srx + srw, sry_ + srh], radius=8, fill=DASH_BG)
            draw.text((col_x["s_rate"], y + row_h / 2 - 1), "-",
                      font=f_s_rate, fill=DASH_FG, anchor="mm")
            # FCP列
            sw, sh = 78, 32
            sx = col_x["fcp"] - sw / 2
            sy_ = y + (row_h - sh) / 2
            draw.rounded_rectangle([sx, sy_, sx + sw, sy_ + sh], radius=8, fill=DASH_BG)
            draw.text((col_x["fcp"], y + row_h / 2 - 1), "-",
                      font=f_fcp, fill=DASH_FG, anchor="mm")
            # 勝率列
            ww, wh = 78, 32
            wx = col_x["win"] - ww / 2
            wy_ = y + (row_h - wh) / 2
            draw.rounded_rectangle([wx, wy_, wx + ww, wy_ + wh], radius=8, fill=DASH_BG)
            draw.text((col_x["win"], y + row_h / 2 - 1), "-",
                      font=f_fcp, fill=DASH_FG, anchor="mm")
            # 3連対率列
            plw, plh = 78, 32
            plx = col_x["place"] - plw / 2
            ply_ = y + (row_h - plh) / 2
            draw.rounded_rectangle([plx, ply_, plx + plw, ply_ + plh], radius=8, fill=DASH_BG)
            draw.text((col_x["place"], y + row_h / 2 - 1), "-",
                      font=f_fcp, fill=DASH_FG, anchor="mm")
            # PPS列
            pw, ph = 62, 32
            px = col_x["pps"] - pw / 2
            py_ = y + (row_h - ph) / 2
            draw.rounded_rectangle([px, py_, px + pw, py_ + ph], radius=8, fill=DASH_BG)
            draw.text((col_x["pps"], y + row_h / 2 - 1), "-",
                      font=f_pps, fill=DASH_FG, anchor="mm")
            # FLR列(灰色バッジ)
            rx0 = col_x["rating"]
            rw, rh = 96, 36
            ry0 = y + (row_h - rh) // 2
            draw.rounded_rectangle([rx0, ry0, rx0 + rw, ry0 + rh], radius=18, fill=DASH_BG)
            draw.text((rx0 + rw / 2, ry0 + rh / 2), "-",
                      font=f_th, fill=DASH_FG, anchor="mm")

            y += row_h
            continue

        # 行背景(縞)
        if p.car_no % 2 == 0:
            draw.rectangle([PAD, y, W - PAD, y + row_h], fill="#FFFFFF")
        else:
            draw.rectangle([PAD, y, W - PAD, y + row_h], fill="#F1F5F9")

        # 車番バッジ
        bg, fg = KEIRIN_COLORS.get(p.car_no, ("#E5E7EB", "#111111"))
        badge = 44
        bx0, by0 = col_x["car"] - 8, y + (row_h - badge) // 2
        draw.rounded_rectangle([bx0, by0, bx0 + badge, by0 + badge], radius=8,
                               fill=bg, outline="#0F172A", width=2)
        draw.text((bx0 + badge / 2, by0 + badge / 2), str(p.car_no),
                  font=f_carno, fill=fg, anchor="mm")

        # 選手名
        draw.text((col_x["name"], y + row_h / 2), p.name,
                  font=f_name, fill="#0F172A", anchor="lm")

        # 選手情報(2段: 上段=県+階級, 下段=年齢+期)
        # SS級は階級を赤系で強調、それ以外は標準色
        info_upper_text = (p.info_upper or "").strip()
        info_lower_text = (p.info_lower or "").strip()
        if info_upper_text:
            # SS級の場合は強調色(濃いオレンジ)
            upper_color = "#C2410C" if " SS" in (" " + info_upper_text) else "#0F172A"
            # 上段(2段の上): row_h=60 で 上から row_h*0.25 あたりに配置
            draw.text((col_x["info"], y + row_h * 0.30), info_upper_text,
                      font=f_info_upper, fill=upper_color, anchor="lm")
        if info_lower_text:
            # 下段: row_h*0.70 あたりに配置
            draw.text((col_x["info"], y + row_h * 0.70), info_lower_text,
                      font=f_info_lower, fill="#64748B", anchor="lm")

        # 脚質バッジ — 先行系(逃/捲)は橙、後位系(差/マ)は青で色分け
        kyaku_text = p.kyaku if p.kyaku and p.kyaku != "-" else "-"
        if any(c in kyaku_text for c in ("逃", "捲")):
            kyaku_bg = "#FED7AA"   # 橙背景
            kyaku_fg = "#C2410C"   # 濃橙文字
        elif any(c in kyaku_text for c in ("差", "マ")):
            kyaku_bg = "#BFDBFE"   # 青背景
            kyaku_fg = "#1E40AF"   # 濃青文字
        else:
            kyaku_bg = "#E5E7EB"
            kyaku_fg = "#374151"
        kw, kh = 62, 30
        kx = col_x["kyaku"] - kw / 2
        ky = y + (row_h - kh) / 2
        draw.rounded_rectangle([kx, ky, kx + kw, ky + kh], radius=15,
                               fill=kyaku_bg)
        draw.text((col_x["kyaku"], y + row_h / 2 - 2), kyaku_text,
                  font=f_kyaku, fill=kyaku_fg, anchor="mm")

        # S率 バッジ (スタート取り率% 全選手合計100%)
        # 値に応じた色分け: 25+ 赤, 18-25 橙, 12-18 黄, 6-12 緑, <6 灰
        s_rate_text = p.s_rate if p.s_rate and p.s_rate != "-" else "-"
        if s_rate_text == "-":
            s_rate_bg, s_rate_fg = "#E5E7EB", "#9CA3AF"
        else:
            try:
                sv_num = float(s_rate_text.rstrip("%").strip())
            except (TypeError, ValueError):
                sv_num = -1
            if sv_num >= 25:
                s_rate_bg, s_rate_fg = "#FECACA", "#991B1B"  # 赤
            elif sv_num >= 18:
                s_rate_bg, s_rate_fg = "#FED7AA", "#9A3412"  # 橙
            elif sv_num >= 12:
                s_rate_bg, s_rate_fg = "#FEF08A", "#854D0E"  # 黄
            elif sv_num >= 6:
                s_rate_bg, s_rate_fg = "#BBF7D0", "#166534"  # 緑
            else:
                s_rate_bg, s_rate_fg = "#E5E7EB", "#6B7280"  # 灰
        srw, srh = 78, 32
        srx = col_x["s_rate"] - srw / 2
        sry_ = y + (row_h - srh) / 2
        draw.rounded_rectangle([srx, sry_, srx + srw, sry_ + srh], radius=8,
                               fill=s_rate_bg)
        draw.text((col_x["s_rate"], y + row_h / 2 - 1), s_rate_text,
                  font=f_s_rate, fill=s_rate_fg, anchor="mm")

        # FCP バッジ (主導権確率 = 先行確率 0-100%)
        # ライン先頭・単騎のみ表示、番手以降は "-" (灰色)
        # 順位ベース色分け: 1位 赤 / 2位 橙 / 3位 黄 / 4位以下 緑
        fcp_text = p.fcp if p.fcp and p.fcp != "-" else "-"
        if fcp_text == "-":
            fcp_bg, fcp_fg = FCP_NONE_COLOR
        else:
            rank = fcp_ranks.get(p.car_no)
            if rank in FCP_RANK_COLORS:
                fcp_bg, fcp_fg = FCP_RANK_COLORS[rank]
            else:
                fcp_bg, fcp_fg = FCP_DEFAULT_COLOR
        sw, sh = 78, 32
        sx = col_x["fcp"] - sw / 2
        sy_ = y + (row_h - sh) / 2
        draw.rounded_rectangle([sx, sy_, sx + sw, sy_ + sh], radius=8,
                               fill=fcp_bg)
        draw.text((col_x["fcp"], y + row_h / 2 - 1), fcp_text,
                  font=f_fcp, fill=fcp_fg, anchor="mm")

        # 勝率 バッジ (予測勝率% 全選手合計100%)
        # 値に応じた色分け: 30+ 紫, 20-30 赤, 15-20 橙, 10-15 黄, 5-10 緑, <5 灰
        win_text = p.win_pred if p.win_pred and p.win_pred != "-" else "-"
        win_bg = "#E5E7EB"; win_fg = "#374151"
        try:
            win_val = float(win_text.rstrip('%'))
            if win_val >= 30:   win_bg, win_fg = "#DDD6FE", "#5B21B6"  # 紫
            elif win_val >= 20: win_bg, win_fg = "#FECACA", "#991B1B"  # 赤
            elif win_val >= 15: win_bg, win_fg = "#FED7AA", "#9A3412"  # 橙
            elif win_val >= 10: win_bg, win_fg = "#FEF08A", "#854D0E"  # 黄
            elif win_val >= 5:  win_bg, win_fg = "#BBF7D0", "#166534"  # 緑
            else:               win_bg, win_fg = "#E5E7EB", "#374151"  # 灰
        except (TypeError, ValueError):
            pass
        ww, wh = 78, 32
        wx = col_x["win"] - ww / 2
        wy_ = y + (row_h - wh) / 2
        draw.rounded_rectangle([wx, wy_, wx + ww, wy_ + wh], radius=8,
                               fill=win_bg)
        draw.text((col_x["win"], y + row_h / 2 - 1), win_text,
                  font=f_fcp, fill=win_fg, anchor="mm")

        # 3連対率 バッジ (予測3連対率% 全選手合計300%)
        # 値に応じた色分け: 70+ 紫, 55-70 赤, 40-55 橙, 25-40 黄, 15-25 緑, <15 灰
        place_text = p.place_pred if p.place_pred and p.place_pred != "-" else "-"
        place_bg = "#E5E7EB"; place_fg = "#374151"
        try:
            place_val = float(place_text.rstrip('%'))
            if place_val >= 70:   place_bg, place_fg = "#DDD6FE", "#5B21B6"  # 紫
            elif place_val >= 55: place_bg, place_fg = "#FECACA", "#991B1B"  # 赤
            elif place_val >= 40: place_bg, place_fg = "#FED7AA", "#9A3412"  # 橙
            elif place_val >= 25: place_bg, place_fg = "#FEF08A", "#854D0E"  # 黄
            elif place_val >= 15: place_bg, place_fg = "#BBF7D0", "#166534"  # 緑
            else:                 place_bg, place_fg = "#E5E7EB", "#374151"  # 灰
        except (TypeError, ValueError):
            pass
        plw, plh = 78, 32
        plx = col_x["place"] - plw / 2
        ply_ = y + (row_h - plh) / 2
        draw.rounded_rectangle([plx, ply_, plx + plw, ply_ + plh], radius=8,
                               fill=place_bg)
        draw.text((col_x["place"], y + row_h / 2 - 1), place_text,
                  font=f_fcp, fill=place_fg, anchor="mm")

        # PPS バッジ (0-100の絶対実力値)
        # PPS値に応じた色分け: 90+ 紫, 80-89 赤, 70-79 橙, 60-69 黄, 50-59 緑, <50 灰
        pps_text = p.pps if p.pps and p.pps != "-" else "-"
        pps_bg = "#E5E7EB"   # デフォルト灰
        pps_fg = "#374151"
        try:
            pps_val = float(pps_text)
            if pps_val >= 90:   pps_bg, pps_fg = "#DDD6FE", "#5B21B6"  # 紫
            elif pps_val >= 80: pps_bg, pps_fg = "#FECACA", "#991B1B"  # 赤
            elif pps_val >= 70: pps_bg, pps_fg = "#FED7AA", "#9A3412"  # 橙
            elif pps_val >= 60: pps_bg, pps_fg = "#FEF08A", "#854D0E"  # 黄
            elif pps_val >= 50: pps_bg, pps_fg = "#BBF7D0", "#166534"  # 緑
            else:               pps_bg, pps_fg = "#E5E7EB", "#374151"  # 灰
        except (TypeError, ValueError):
            pass
        pw, ph = 62, 32
        px = col_x["pps"] - pw / 2
        py_ = y + (row_h - ph) / 2
        draw.rounded_rectangle([px, py_, px + pw, py_ + ph], radius=8,
                               fill=pps_bg)
        draw.text((col_x["pps"], y + row_h / 2 - 1), pps_text,
                  font=f_pps, fill=pps_fg, anchor="mm")

        # FLR(脚力評価)バッジ (右側)
        rate_color = RATING_COLORS.get(p.rating, "#64748B")
        rx0 = col_x["rating"]
        rw, rh = 96, 36
        ry0 = y + (row_h - rh) // 2
        draw.rounded_rectangle([rx0, ry0, rx0 + rw, ry0 + rh], radius=18,
                               fill=rate_color)
        draw.text((rx0 + rw / 2, ry0 + rh / 2), p.rating,
                  font=f_th, fill="#FFFFFF", anchor="mm")

        y += row_h

    return img


# ──────────────────────────────────────────────
# 保存ヘルパ
# ──────────────────────────────────────────────
def render_race_card(race: Race, out_path: Path) -> Path:
    """Raceを単一PNGに保存"""
    img = build_race_image(race)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, "PNG")
    return out_path


# ──────────────────────────────────────────────
# 一括変換 (PNG群 / PDF結合)
# ──────────────────────────────────────────────
ProgressCb = "Optional[callable]"  # callable(i, n, race) — 進捗用フック

def text_to_images(text: str, out_dir: Path,
                   progress=None) -> List[Path]:
    """テキストから N枚のPNGを個別に出力。
    progress: 各レース処理直前に呼ばれる callable(i, total, race)"""
    races = parse_races(text)
    paths = []
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for i, r in enumerate(races, start=1):
        if progress:
            progress(i, len(races), r)
        fname = f"{r.venue}_{r.race_no:02d}R.png"
        p = out_dir / fname
        build_race_image(r).save(p, "PNG")
        paths.append(p)
    return paths


def text_to_pdf(text: str, out_pdf: Path,
                progress=None) -> Path:
    """テキストから全レースを1つのPDFに結合(各レース=1ページ)。"""
    races = parse_races(text)
    if not races:
        raise ValueError("レースが検出できませんでした")
    images: List[Image.Image] = []
    for i, r in enumerate(races, start=1):
        if progress:
            progress(i, len(races), r)
        # PDF保存用にRGB化
        images.append(build_race_image(r).convert("RGB"))
    out_pdf = Path(out_pdf)
    out_pdf.parent.mkdir(parents=True, exist_ok=True)
    images[0].save(
        out_pdf, "PDF", resolution=150.0,
        save_all=True, append_images=images[1:],
    )
    return out_pdf


# ──────────────────────────────────────────────
# CLI / 動作確認
# ──────────────────────────────────────────────
if __name__ == "__main__":
    import sys
    args = sys.argv[1:]
    pdf_mode = False
    if "--pdf" in args:
        pdf_mode = True
        args.remove("--pdf")
    if len(args) >= 1:
        src = Path(args[0]).read_text(encoding="utf-8")
    else:
        src = sys.stdin.read()
    out = Path(args[1]) if len(args) >= 2 else Path("./out")

    def cb(i, n, r):
        print(f"  [{i:2d}/{n}] {r.venue} {r.race_no}R  ({len(r.players)}車立て)")

    if pdf_mode:
        if out.is_dir() or out.suffix == "":
            out = out / "races.pdf"
        p = text_to_pdf(src, out, progress=cb)
        print(f"\nPDF出力: {p}")
    else:
        paths = text_to_images(src, out, progress=cb)
        print(f"\nPNG {len(paths)}枚を出力: {out}")