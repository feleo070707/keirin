"""
keirin_analyzer_core.py - 競輪FLR(脚力評価)の評価ロジック(純粋関数群)

GUIから独立してテスト可能なロジック層。
GUIは UI に専念し、評価計算・分類・ランク変換はここに集約する。
"""

import re
from typing import Optional


# =====================================================================
# 設定値:基本補正係数
# =====================================================================
CORRECTION_MAP = {
    'nige_leader': -0.7,        # 純粋逃げ(B取得・先行) or 捲られて力尽きた逃げ
    'makuri_b_leader': -0.5,    # 捲りでB取得 (B取った後に捲った=長く踏んだ捲り、逃げと捲りの中間)
    'makuri_leader': -0.3,      # 通常の捲り(B無し、後方から仕掛けて先頭)
    'ban_te': 0.0,
    'third': -0.1,
    'fourth_plus': -0.2,
    'tanki': -0.4,
    'others': -0.2,
    'bank_333': 0.0,
    'bank_400': 0.0,
    'bank_500': 0.0,
}


PACE_CORRECTION = {
    'slow_pace_bonus': -0.25,
    'fast_pace_penalty': +0.25,
    'escape_line_bonus': -0.20,
    'b_line_bonus': -0.15,
    'contact_bonus': -0.15,
}


# 過去評価と直近1走のブレンド重み(EMA係数)
# weight=0.7: 過去FLR 70% : 直近1走 30%
# - 一般的なEMA標準値、競輪選手の実力安定性をバランスよく反映
# - 直近1走の好不調を程々に反映しつつ、たまたまの結果でブレすぎない
HISTORY_WEIGHT = 0.7

# 絶対評価ハイブリッド合成の重み (絶対:相対)
# 0.0 = 完全相対(従来), 1.0 = 完全絶対
# 0.4 推奨: 当日のバンクコンディション補正を残しつつ絶対基準で軸を作る
DEFAULT_ABSOLUTE_WEIGHT = 0.4


CIRCLE_NUM_MAP = str.maketrans({
    '①': '1', '②': '2', '③': '3', '④': '4', '⑤': '5',
    '⑥': '6', '⑦': '7', '⑧': '8', '⑨': '9',
    '0': '0', '1': '1', '2': '2', '3': '3', '4': '4',
    '5': '5', '6': '6', '7': '7', '8': '8', '9': '9',
})


# =====================================================================
# 競輪場×クラス別 基準上がりタイム表 (絶対評価用)
# =====================================================================
# 42場 × 4クラス = 168件
# キー: (venue_code: int, class_group: str)
# クラスグループ: 'S' (S級戦) / 'A12' (A12班戦) / 'A3' (チャレンジ) / 'girls' (ガールズ)
# 値: 過去実績の平均上がりタイム(秒)
#
# バンク長の違いがそのまま反映されている:
#   - 333mバンク (#22前橋等): 9-10秒台
#   - 400mバンク (#11函館等): 11秒台
#   - 500mバンク (#24宇都宮等): 14-15秒台
#
# これにより、競輪場特性とクラス差を絶対基準で吸収できる
BASE_TIME_TABLE = {
    # 333mバンク (高速)
    (11, 'S'): 11.68, (11, 'A12'): 11.98, (11, 'A3'): 12.16, (11, 'girls'): 12.60,  # 函館
    (12, 'S'): 11.65, (12, 'A12'): 11.93, (12, 'A3'): 12.13, (12, 'girls'): 12.57,  # 青森
    (13, 'S'): 11.75, (13, 'A12'): 12.01, (13, 'A3'): 12.19, (13, 'girls'): 12.61,  # いわき平
    (21, 'S'): 11.59, (21, 'A12'): 11.91, (21, 'A3'): 12.12, (21, 'girls'): 12.54,  # 弥彦
    (22, 'S'):  9.74, (22, 'A12'):  9.99, (22, 'A3'): 10.16, (22, 'girls'): 10.33,  # 前橋 (333m)
    (23, 'S'): 11.69, (23, 'A12'): 12.00, (23, 'A3'): 12.28, (23, 'girls'): 12.57,  # 取手
    (24, 'S'): 14.31, (24, 'A12'): 14.74, (24, 'A3'): 15.08, (24, 'girls'): 15.56,  # 宇都宮 (500m)
    (25, 'S'): 14.40, (25, 'A12'): 14.76, (25, 'A3'): 15.04, (25, 'girls'): 15.52,  # 大宮 (500m)
    (26, 'S'): 11.67, (26, 'A12'): 12.07, (26, 'A3'): 12.25, (26, 'girls'): 12.57,  # 西武園
    (27, 'S'): 11.67, (27, 'A12'): 12.00, (27, 'A3'): 12.23, (27, 'girls'): 12.63,  # 京王閣
    (28, 'S'): 11.78, (28, 'A12'): 12.05, (28, 'A3'): 12.27, (28, 'girls'): 12.56,  # 立川
    (31, 'S'):  9.90, (31, 'A12'): 10.19, (31, 'A3'): 10.34, (31, 'girls'): 10.52,  # 松戸 (333m)
    (34, 'S'): 11.68, (34, 'A12'): 12.02, (34, 'A3'): 12.33, (34, 'girls'): 12.63,  # 川崎
    (35, 'S'): 11.61, (35, 'A12'): 11.95, (35, 'A3'): 12.14, (35, 'girls'): 12.44,  # 平塚
    (36, 'S'):  9.86, (36, 'A12'): 10.15, (36, 'A3'): 10.35, (36, 'girls'): 10.41,  # 小田原 (333m)
    (37, 'S'):  9.93, (37, 'A12'): 10.16, (37, 'A3'): 10.31, (37, 'girls'): 10.49,  # 伊東 (333m)
    (38, 'S'): 11.70, (38, 'A12'): 11.92, (38, 'A3'): 12.13, (38, 'girls'): 12.51,  # 静岡
    (42, 'S'): 11.56, (42, 'A12'): 11.92, (42, 'A3'): 12.13, (42, 'girls'): 12.51,  # 名古屋
    (43, 'S'): 11.61, (43, 'A12'): 11.98, (43, 'A3'): 12.17, (43, 'girls'): 12.47,  # 岐阜
    (44, 'S'): 11.67, (44, 'A12'): 12.01, (44, 'A3'): 12.24, (44, 'girls'): 12.55,  # 大垣
    (45, 'S'): 11.82, (45, 'A12'): 12.03, (45, 'A3'): 12.25, (45, 'girls'): 12.62,  # 豊橋
    (46, 'S'):  9.85, (46, 'A12'): 10.11, (46, 'A3'): 10.25, (46, 'girls'): 10.48,  # 富山 (333m)
    (47, 'S'): 11.64, (47, 'A12'): 11.95, (47, 'A3'): 12.20, (47, 'girls'): 12.51,  # 松阪
    (48, 'S'): 11.69, (48, 'A12'): 11.97, (48, 'A3'): 12.17, (48, 'girls'): 12.59,  # 四日市
    (51, 'S'): 11.59, (51, 'A12'): 11.98, (51, 'A3'): 12.19, (51, 'girls'): 12.54,  # 福井
    (53, 'S'):  9.88, (53, 'A12'): 10.12, (53, 'A3'): 10.28, (53, 'girls'): 10.42,  # 奈良 (333m)
    (54, 'S'): 11.67, (54, 'A12'): 12.03, (54, 'A3'): 12.22, (54, 'girls'): 12.53,  # 向日町
    (55, 'S'): 11.70, (55, 'A12'): 11.92, (55, 'A3'): 12.16, (55, 'girls'): 12.56,  # 和歌山
    (56, 'S'): 11.51, (56, 'A12'): 11.87, (56, 'A3'): 12.10, (56, 'girls'): 12.39,  # 岸和田
    (61, 'S'): 11.64, (61, 'A12'): 11.95, (61, 'A3'): 12.13, (61, 'girls'): 12.55,  # 玉野
    (62, 'S'): 11.66, (62, 'A12'): 11.98, (62, 'A3'): 12.27, (62, 'girls'): 12.57,  # 広島
    (63, 'S'):  9.83, (63, 'A12'): 10.10, (63, 'A3'): 10.34, (63, 'girls'): 10.34,  # 防府 (333m)
    (71, 'S'): 11.71, (71, 'A12'): 12.00, (71, 'A3'): 12.25, (71, 'girls'): 12.57,  # 高松
    (73, 'S'): 11.62, (73, 'A12'): 12.09, (73, 'A3'): 12.35, (73, 'girls'): 12.53,  # 小松島
    (74, 'S'): 14.48, (74, 'A12'): 14.92, (74, 'A3'): 15.22, (74, 'girls'): 15.74,  # 高知 (500m)
    (75, 'S'): 11.69, (75, 'A12'): 12.01, (75, 'A3'): 12.19, (75, 'girls'): 12.59,  # 松山
    (81, 'S'): 11.45, (81, 'A12'): 11.81, (81, 'A3'): 12.04, (81, 'girls'): 12.29,  # 小倉
    (83, 'S'): 11.59, (83, 'A12'): 12.00, (83, 'A3'): 12.27, (83, 'girls'): 12.53,  # 久留米
    (84, 'S'): 11.65, (84, 'A12'): 11.92, (84, 'A3'): 12.13, (84, 'girls'): 12.45,  # 武雄
    (85, 'S'): 11.66, (85, 'A12'): 11.94, (85, 'A3'): 12.15, (85, 'girls'): 12.53,  # 佐世保
    (86, 'S'): 11.74, (86, 'A12'): 12.07, (86, 'A3'): 12.27, (86, 'girls'): 12.60,  # 別府
    (87, 'S'): 11.54, (87, 'A12'): 11.93, (87, 'A3'): 12.12, (87, 'girls'): 12.51,  # 熊本
}


def get_base_time(venue_code, class_group: str, fallback: float = None) -> Optional[float]:
    """
    競輪場コード・クラスグループから基準上がりタイムを取得する。

    Args:
        venue_code: 場コード (int) (例: 11=函館, 83=久留米)
        class_group: 'S', 'A12', 'A3', 'girls' のいずれか
        fallback: テーブルに無い場合のデフォルト値(任意)

    Returns:
        基準タイム(秒)。テーブルに無ければ fallback または None

    例:
        get_base_time(11, 'S')      → 11.68 (函館S級)
        get_base_time(83, 'A12')    → 12.00 (久留米A12班)
        get_base_time(22, 'A3')     → 10.16 (前橋チャレンジ、333mバンク)
    """
    try:
        venue_code = int(venue_code)
    except (TypeError, ValueError):
        return fallback
    key = (venue_code, class_group)
    return BASE_TIME_TABLE.get(key, fallback)


# =====================================================================
# ランク変換
# =====================================================================
def get_rank(diff):
    """評価値(diff)を S/A+/.../C- のランクに変換"""
    if diff is None:
        return "-"
    try:
        d = float(diff)
    except (TypeError, ValueError):
        return "-"
    if d != d:  # NaN
        return "-"
    if d <= -0.85: return "S"
    if d <= -0.70: return "A+"
    if d <= -0.55: return "A"
    if d <= -0.40: return "A-"
    if d <= -0.25: return "B+"
    if d <= -0.10: return "B"
    if d <= 0.20: return "B-"
    if d <= 0.40: return "C+"
    if d <= 0.60: return "C"
    return "C-"


# =====================================================================
# PPS (Player Power Score) - 選手パワースコア 0-100
# =====================================================================
# 階級基礎点 + 個別スコア(0-55) で 0-100 の絶対値を生成する。
# 競輪場・クラスをまたいだ選手間の実力比較が可能。
#
# 階級基礎点 (PPS_BASE_POINTS):
#   - SS: 45.0 (G3以上専門、最上位起点)
#   - S1: 40.0 (S級レギュラー)
#   - S2: 35.0 (S級下位)
#   - A1: 27.5 (A1班、A2より上位)
#   - A2: 25.0
#   - A3: 20.0 (チャレンジ、最下層起点)
#   - L1/L2: 27.5 (ガールズ、独自カテゴリ)
#
# 個別スコア(最大55点)の重み配分 (案D):
#   - 競走得点(50-120を絶対正規化): 55%
#   - 戦法回数(逃+捲+差、30回で満点): 10%
#   - 着順実績(1×3 + 2×1.5 + 3×1 - 外×0.5、60で満点): 20%
#   - 勝率/連対率/3連対率の平均: 15%
#
# 理論値(参考):
#   - SS班トップ ≈ 97
#   - S級トップ ≈ 88
#   - S2平均 ≈ 72
#   - A1強豪若手 ≈ 65
#   - A1中堅 ≈ 54
#   - A2平均 ≈ 43
#   - A3新人 ≈ 31
#   - A3最下層 ≈ 20
#   - ガールズトップ ≈ 65
PPS_BASE_POINTS = {
    'SS': 45.0,
    'S1': 40.0,
    'S2': 35.0,
    'A1': 27.5,
    'A2': 25.0,
    'A3': 20.0,
    'L1': 35.0,   # ガールズ L1(率ベース評価対応で 27.5 → 35.0 に引き上げ)
    'L2': 30.0,   # ガールズ L2(同上 27.5 → 30.0)
}

PPS_INDIVIDUAL_MAX = 55.0
PPS_WEIGHTS = (0.55, 0.10, 0.20, 0.15)  # (score, sentou, chakujun, ratio) 合計1.0

# =====================================================================
# ガールズ専用パラメータ(率ベース)
# =====================================================================
# 問題: 既存ロジックは「累積回数(戦法/着順)」で正規化するため、
#   出走数の少ない絶対王者(例: 佐藤水菜=3レース全勝)が不当に低く評価される。
# 対策: ガールズに限り「率(per race)ベース」で評価する。
#   - 戦法回数 → 戦法選択率 (自力回数 / 出走数、1.0=全レース自力で満点)
#   - 着順実績 → 平均着順スコア (累積スコア / 出走数、3.0=全レース1着で満点)
#   - 競走得点 → ガールズ実態レンジ 50-70 で正規化
#   - 連対率   → そのまま
# 重み: ガールズは出走数のばらつきが大きいので「率」と「競走得点」を重視。
GIRLS_SCORE_RANGE = (50.0, 70.0)   # 男子(50-120) → ガールズ(50-70)
GIRLS_CHAKUJUN_MAX_RATE = 3.0      # 平均着順スコア 3.0=全レース1着 で満点
GIRLS_WEIGHTS = (0.30, 0.10, 0.25, 0.35)  # (得点 / 戦法率 / 着順率 / 連対率)

# =====================================================================
# 男子(S/A級)用パラメータ(率ベース)
# =====================================================================
# 男子も率ベースに変更(出走数の少ない選手 — 五輪選手、けが復帰など — を救済)。
# 競走得点レンジ・重みは従来の男子設計を維持し、戦法/着順の正規化だけ
# 累積数 → 率(per race) に置き換える。
#   - 競走得点: 50-120 で正規化(従来通り)
#   - 戦法選択率: (逃+捲+差) / 出走数、1.0=全レース自力で満点
#   - 平均着順スコア: 累積スコア / 出走数、3.0=全レース1着で満点
#   - 連対率: そのまま
#   - 重み: 従来の男子設計(得点55% / 戦法10% / 着順20% / 連対15%)を維持
MEN_SCORE_RANGE = (50.0, 120.0)
MEN_CHAKUJUN_MAX_RATE = 3.0


def _is_girls_class(kyu_key: str) -> bool:
    """階級キーがガールズ(L級)かを判定。
    kyu_key は既に正規化済み(半角・大文字)を想定。"""
    return kyu_key in ('L', 'L1', 'L2', 'L級', 'ガールズ')


def calculate_pps(score=None, kyu_grade: str = None,
                  nige: int = 0, makuri: int = 0, sashi: int = 0,
                  rank1: int = 0, rank2: int = 0, rank3: int = 0, rank_out: int = 0,
                  win_rate: float = 0.0, ren2_rate: float = 0.0, ren3_rate: float = 0.0):
    """
    PPS (Player Power Score) を計算する。

    Args:
        score: 競走得点 (50-120 程度想定)。必須。
        kyu_grade: 階級 ('SS', 'S1', 'S2', 'A1', 'A2', 'A3', 'L1', 'L2')
        nige/makuri/sashi: 戦法回数(逃/捲/差)
        rank1/2/3/out: 1着/2着/3着/着外回数
        win_rate/ren2_rate/ren3_rate: 勝率/2連対率/3連対率 (%表記、50.0 = 50%)

    Returns:
        PPS スコア (0.0 - 100.0) を float で。計算不能時は None。

    特性:
        - 競走得点が無いと評価不能 → None を返す
        - 階級不明や非対応の場合は A3 扱い(基礎点20)
        - 全選手「率(per race)ベース」で評価:
          ・戦法回数 → 戦法選択率(自力回数 / 出走数)
          ・着順実績 → 平均着順スコア(累積スコア / 出走数)
          ・出走数の少ない選手(五輪選手、けが復帰、絶対王者)を不当に評価減しない
        - ガールズ(L1/L2)は競走得点レンジ・重み・基礎点もガールズ専用に
    """
    # 競走得点は必須
    if score is None:
        return None
    try:
        score_f = float(score)
        if score_f != score_f:  # NaN
            return None
    except (TypeError, ValueError):
        return None

    # 階級正規化(全角→半角・大文字)
    kyu_key = (kyu_grade or '').strip().upper() if kyu_grade else ''
    kyu_key = kyu_key.translate(str.maketrans("ＳＡＬ", "SAL"))
    # 'L'/'L級'/'ガールズ' を 'L1' に寄せる
    if kyu_key in ('L', 'L級', 'ガールズ'):
        kyu_key = 'L1'

    # 着順回数の正規化(共通)
    try:
        r1 = int(rank1 or 0); r2 = int(rank2 or 0); r3 = int(rank3 or 0); ro = int(rank_out or 0)
    except (TypeError, ValueError):
        r1 = r2 = r3 = ro = 0

    # 戦法回数(共通)
    try:
        sentou_sum = int(nige or 0) + int(makuri or 0) + int(sashi or 0)
    except (TypeError, ValueError):
        sentou_sum = 0

    # 連対率(共通)
    try:
        wr = float(win_rate or 0); r2r = float(ren2_rate or 0); r3r = float(ren3_rate or 0)
    except (TypeError, ValueError):
        wr = r2r = r3r = 0.0
    ratio_norm = (wr + r2r + r3r) / 3.0

    # ─────────────────────────────────────────────
    # ガールズ(L1/L2)は専用の「率ベース」評価
    # ─────────────────────────────────────────────
    if _is_girls_class(kyu_key):
        # ① 競走得点を ガールズ実態レンジ(50-70)で正規化
        s_lo, s_hi = GIRLS_SCORE_RANGE
        score_norm = max(0.0, min(100.0, (score_f - s_lo) / (s_hi - s_lo) * 100.0))

        # 出走数 = 着順回数合計
        total_starts = r1 + r2 + r3 + ro

        if total_starts > 0:
            # ② 戦法選択率(逃+捲+差 / 出走数、1.0=全レース自力で満点)
            sentou_rate = sentou_sum / total_starts
            sentou_norm = min(100.0, sentou_rate * 100.0)

            # ③ 平均着順スコア(累積スコア / 出走数、3.0=全レース1着で満点)
            chakujun_raw = r1 * 3.0 + r2 * 1.5 + r3 * 1.0 - ro * 0.5
            chakujun_rate = chakujun_raw / total_starts
            chakujun_norm = max(0.0, min(100.0,
                                        chakujun_rate / GIRLS_CHAKUJUN_MAX_RATE * 100.0))
        else:
            # 出走数0(新人など)は実績ベース部分を0とする
            sentou_norm = 0.0
            chakujun_norm = 0.0

        # 個別スコア合成(ガールズ専用重み)
        sw, ssw, cw, rw = GIRLS_WEIGHTS
        individual_raw = (
            score_norm    * sw +
            sentou_norm   * ssw +
            chakujun_norm * cw +
            ratio_norm    * rw
        )
        individual = individual_raw / 100.0 * PPS_INDIVIDUAL_MAX

        base = PPS_BASE_POINTS.get(kyu_key, 35.0)
        pps = base + individual
        pps = max(0.0, min(100.0, pps))
        return round(pps, 1)

    # ─────────────────────────────────────────────
    # 男子(S/A級)も率ベース評価に変更(累積数ベースから移行)
    # 戦法/着順を「率(per race)」で評価することで、出走数の少ない
    # 選手(五輪自転車選手、けが復帰など)も正当に評価される。
    # 競走得点レンジ・重み・階級基礎点は従来の男子設計を維持。
    # ─────────────────────────────────────────────
    # ① 競走得点を絶対正規化 (50-120 → 0-100)
    s_lo, s_hi = MEN_SCORE_RANGE
    score_norm = max(0.0, min(100.0, (score_f - s_lo) / (s_hi - s_lo) * 100.0))

    # 出走数 = 着順回数合計
    total_starts = r1 + r2 + r3 + ro

    if total_starts > 0:
        # ② 戦法選択率(逃+捲+差 / 出走数、1.0=全レース自力で満点)
        sentou_rate = sentou_sum / total_starts
        sentou_norm = min(100.0, sentou_rate * 100.0)

        # ③ 平均着順スコア(累積スコア / 出走数、3.0=全レース1着で満点)
        chakujun_raw = r1 * 3.0 + r2 * 1.5 + r3 * 1.0 - ro * 0.5
        chakujun_rate = chakujun_raw / total_starts
        chakujun_norm = max(0.0, min(100.0,
                                    chakujun_rate / MEN_CHAKUJUN_MAX_RATE * 100.0))
    else:
        # 出走数0(新人など)は実績ベース部分を0とする
        sentou_norm = 0.0
        chakujun_norm = 0.0

    # 個別スコア合成 (0-100スケールで計算してから55点満点にスケール)
    sw, ssw, cw, rw = PPS_WEIGHTS
    individual_raw = (
        score_norm    * sw +
        sentou_norm   * ssw +
        chakujun_norm * cw +
        ratio_norm    * rw
    )
    individual = individual_raw / 100.0 * PPS_INDIVIDUAL_MAX

    base = PPS_BASE_POINTS.get(kyu_key, 20.0)

    pps = base + individual
    pps = max(0.0, min(100.0, pps))
    return round(pps, 1)


# =====================================================================
# LP (Line Power) - ライン戦力指標 0-100
# =====================================================================
# ライン構成と各選手の PPS から、ライン全体の戦力を 0-100 で表す。
# PPSと同じスケールで、ライン同士の比較・単騎との比較に使える。
#
# 計算式: LP = 加重平均PPS + 人数ボーナス + FLR補正 + 結束ボーナス
#
# 加重配分(先頭→後ろの順):
#   - 単騎: [1.0]
#   - 2車:  [0.55, 0.45]            (先頭 +番手)
#   - 3車:  [0.40, 0.35, 0.25]      (先頭 +番手 +3番手) ← 理想形
#   - 4車:  [0.40, 0.30, 0.20, 0.10]
#   - 5車+: [0.40, 0.30, 0.20, 0.08, 0.02, ...] (5以上は末尾に0)
#
# 人数ボーナス:
#   - 単騎(1):  -3.0 (風除けなし、不利)
#   - 2車:       0.0 (基準)
#   - 3車:      +1.5 (理想形)
#   - 4車+:     +2.0 (鉄板ライン、5車以上は同じ)
#
# FLR補正 (新規):
#   PPSとFLRの加重平均の差分を 0.3倍 して補正値とする。
#   - 平均PPS=80だがFLR平均=A(85)なら +1.5pt (調子上向き)
#   - 平均PPS=80だがFLR平均=B(62)なら -5.4pt (調子悪化中)
#   FLR=「-」(未評価) は中央値50扱い → FLR情報なしの場合は補正≒0
#
# 結束ボーナス (新規):
#   ライン構成員の県をもとに、get_line_bond() の判定結果を使う。
#   - same_pref   (同県):    +3.0 (地元組み、信頼関係最大)
#   - same_region (同地区):  +1.5 (信頼関係あり、競輪の標準ライン)
#   - near_region (近接地区): +0.5 (多少の連携)
#   - mixed       (混成):    -1.5 (即席ライン、連携薄い)
#   - solo        (単騎):     0.0 (LP_LEN_BONUS で別途 -3.0)
LP_WEIGHTS_BY_LEN = {
    1: [1.0],
    2: [0.55, 0.45],
    3: [0.40, 0.35, 0.25],
    4: [0.40, 0.30, 0.20, 0.10],
    5: [0.40, 0.30, 0.20, 0.08, 0.02],
}
LP_LEN_BONUS = {1: -3.0, 2: 0.0, 3: 1.5, 4: 2.0, 5: 2.0, 6: 2.0, 7: 2.0}

# FLR補正の係数 (0.3 = 直近の質を30%反映)
LP_FLR_ADJUST_COEFF = 0.3

# ライン結束ボーナス (get_line_bond の戻り値 → 加算値)
LP_BOND_BONUS = {
    'same_pref':    3.0,
    'same_region':  1.5,
    'near_region':  0.5,
    'mixed':       -1.5,
    'solo':         0.0,
}


def calculate_lp(pps_list, flr_list=None, line_prefs=None):
    """
    ライン内の選手PPSリストから LP(Line Power) を計算する。

    Args:
        pps_list: ライン先頭→末尾順の PPS リスト (例: [85.0, 80.0, 70.0])
                  各要素は float または None 可。None は除外して計算する。
                  全要素 None なら None を返す。
        flr_list: ライン先頭→末尾順の FLR ランクリスト (例: ['A', 'B+', 'A-'])
                  None または省略時は FLR補正をスキップ(=0)。
                  pps_list と同じ長さを想定。短い場合は不足分を '-'扱い。
        line_prefs: ライン構成員の都道府県リスト (例: ['福井', '大阪'])
                    None または省略時は結束ボーナスをスキップ(=0)。

    Returns:
        LP スコア (0.0 - 100.0)、計算不能時は None
    """
    if not pps_list:
        return None
    # None 除外して有効PPSと対応FLRを揃える
    valid_pps = []
    valid_flr = []
    flr_list = flr_list or []
    for i, p in enumerate(pps_list):
        if p is not None:
            valid_pps.append(float(p))
            # 対応するFLRランクを取得 (なければ '-' 扱い)
            flr_rank = flr_list[i] if i < len(flr_list) else '-'
            valid_flr.append(flr_rank or '-')
    if not valid_pps:
        return None

    n = len(valid_pps)
    # 加重配分(5車超は5車用を流用、末尾0埋め)
    if n in LP_WEIGHTS_BY_LEN:
        weights = LP_WEIGHTS_BY_LEN[n]
    else:
        # 6車以上: 上位5車に5車用配分、残りは0
        weights = LP_WEIGHTS_BY_LEN[5] + [0.0] * (n - 5)

    weighted_avg_pps = sum(p * w for p, w in zip(valid_pps, weights))
    bonus = LP_LEN_BONUS.get(n, 2.0)

    # FLR補正
    flr_adjust = 0.0
    if valid_flr and any(f and f != '-' for f in valid_flr):
        # FLRランクを数値化、'-'は50(中央値)扱い
        flr_scores = [FLR_SCORE_MAP.get(f, 50) for f in valid_flr]
        weighted_avg_flr = sum(s * w for s, w in zip(flr_scores, weights))
        flr_adjust = (weighted_avg_flr - weighted_avg_pps) * LP_FLR_ADJUST_COEFF

    # 結束ボーナス
    bond_bonus = 0.0
    if line_prefs:
        bond_type = get_line_bond(line_prefs)
        bond_bonus = LP_BOND_BONUS.get(bond_type, 0.0)

    lp = weighted_avg_pps + bonus + flr_adjust + bond_bonus
    lp = max(0.0, min(100.0, lp))
    return round(lp, 1)


# =====================================================================
# FCP (Front Control Probability / 主導権確率) - 先行確率を 0-100% で表す
# =====================================================================
# レース内の「ライン先頭 + 単騎」の合計が 100% になる確率分布として算出。
# 番手・3番手の選手は対象外(FCP=None)。
#
# 計算式:
#   FCP素点 = H/Bパターン点 + 逃げ実績点 + 捲り評価 + 脚質ボーナス
#          + コメントボーナス + ライン結束ボーナス
#   FCP%(選手i) = FCP素点(i) / Σ(全先頭/単騎のFCP素点) × 100
#
# パターン分類:
#   - 早駆け先行型(H多/B少, 踏み負け注意): H/total >= 0.65 → 上限 25点
#   - かまし先行型(H少/B多, 決まり手は捲り): B/total >= 0.55 → 上限 30点
#   - ガチ先行型(H≒B かつ実績十分): |H-B|<=4 かつ total>=6 → 上限 40点
#   - 中間型: その他 → 上限 20点
#   - 前に立たない(H=B=0): 0点

# 都道府県 → 地区マッピング
FCP_PREF_TO_REGION = {}
for _region, _prefs in {
    "北日本": ["青森", "岩手", "宮城", "秋田", "山形", "福島", "北海道"],
    "関東":   ["茨城", "栃木", "群馬", "埼玉", "東京", "新潟", "長野", "山梨"],
    "南関東": ["千葉", "神奈川", "静岡"],
    "中部":   ["富山", "石川", "岐阜", "愛知", "三重"],
    "近畿":   ["福井", "滋賀", "京都", "大阪", "兵庫", "奈良", "和歌山"],
    "中国":   ["鳥取", "島根", "岡山", "広島", "山口"],
    "四国":   ["徳島", "香川", "愛媛", "高知"],
    "九州":   ["福岡", "佐賀", "長崎", "熊本", "大分", "宮崎", "鹿児島", "沖縄"],
}.items():
    for _p in _prefs:
        FCP_PREF_TO_REGION[_p] = _region

# 近接地区グループ
FCP_NEAR_REGIONS = [
    {"北日本", "関東", "南関東"},
    {"中部", "近畿"},
    {"中国", "四国", "九州"},
]

# コメントキーワード → ボーナス点(優先順位順、上ほど優先)
FCP_COMMENT_BONUS = [
    ("先行",     12),
    ("自力自在",  3),
    ("自力",      8),
    ("自在",     -3),
    ("自分",      0),
    ("何でも",   -5),
]

# 最低保証点: ライン先頭・単騎として出走する以上、過去に主導権取り実績ゼロでも
# 「限りなく低いが可能性はある」ため、raw値の下限を設定。
# 2.0 は通常分布で 1〜2% 程度の表示になり、「ほぼゼロだが可能性あり」を直感的に伝える値。
FCP_MIN_RAW = 2.0

# 競輪場コード → 開催地の都道府県名(地元判定用)
# 倉田さんの設計思想: 地元選手を背負って走る場合、先行意識が高まる傾向にある
VENUE_TO_PREF = {
    '11': '北海道', '12': '青森',   '13': '福島',
    '21': '新潟',   '22': '群馬',   '23': '茨城',   '24': '栃木',
    '25': '埼玉',   '26': '埼玉',   '27': '東京',   '28': '東京',
    '31': '千葉',   '32': '千葉',   '34': '神奈川', '35': '神奈川',
    '36': '神奈川', '37': '静岡',   '38': '静岡',
    '42': '愛知',   '43': '岐阜',   '44': '岐阜',   '45': '愛知',
    '46': '富山',   '47': '三重',   '48': '三重',
    '51': '福井',   '53': '奈良',   '54': '京都',   '55': '和歌山', '56': '大阪',
    '61': '岡山',   '62': '広島',   '63': '山口',
    '71': '香川',   '73': '徳島',   '74': '高知',   '75': '愛媛',
    '81': '福岡',   '83': '福岡',   '84': '佐賀',   '85': '長崎',
    '86': '大分',   '87': '熊本',
}

# 地元・同県番手・先輩番手のボーナス値
# 倉田さんの設計思想:
#   地元選手を背負ってる場合に逃げる可能性が上がる → 自分が地元(+5)
#   同県の先輩が番手にいる場合、先行意識が出る → 同県+先輩(+5)
#   同県だが同期/年下の番手なら ある程度の意識 → 同県(+3)
FCP_HOME_VENUE_BONUS = 5       # 自分が地元開催の場合(自分の県=開催地県)
FCP_SAME_PREF_MARK_BONUS = 3   # 番手が同県(年齢関係なし)の場合
FCP_SENIOR_MARK_BONUS = 5      # 番手が同県かつ年上の先輩の場合(同県ボーナスは置換)


def get_line_bond(prefs):
    """ライン構成(都道府県のリスト)から結束タイプを判定する。

    Args:
        prefs: ライン構成員の都道府県リスト(先頭→末尾)
               例: ["和歌山", "和歌山"] → "same_pref"

    Returns:
        結束タイプ文字列のみを返す(加点は呼び出し側で決まる:
        FCP素点では calculate_fcp_raw の ⑥、LPでは LP_BOND_BONUS を参照)。
        'same_pref'    : 同一県
        'same_region'  : 同地区
        'near_region'  : 近接地区
        'mixed'        : 即席混成
        'solo'         : 単騎
    """
    if not prefs:
        return "mixed"
    if len(prefs) == 1:
        return "solo"
    regions = [FCP_PREF_TO_REGION.get(p) for p in prefs]
    # 全員同県
    if len(set(prefs)) == 1:
        return "same_pref"
    # 全員同地区
    if len(set(regions)) == 1 and None not in regions:
        return "same_region"
    # 全員が近接地区グループに収まる
    for group in FCP_NEAR_REGIONS:
        if all(r in group for r in regions if r is not None):
            return "near_region"
    return "mixed"


def parse_fcp_comment(comment_text):
    """コメント文から FCP 用キーワードを抽出する。

    出走表のコメント欄(例: "自力で。" "自力勝負。" "先行で。" "自在に。"など)から
    主導権意欲を表すキーワードを判定する。

    番手宣言("○○君。" "北津留さんへ。"等)は None を返し、FCP 対象外として扱う。

    Args:
        comment_text: 出走表のコメント文字列

    Returns:
        '先行' / '自力' / '自力自在' / '自在' / '自分' / '何でも' / None
    """
    if not comment_text:
        return None
    text = str(comment_text)
    # キーワード優先順で先頭マッチを採用
    for kw, _ in FCP_COMMENT_BONUS:
        if kw in text:
            return kw
    return None


def calculate_fcp_raw(h, b, nige, makuri, kyaku, comment_kw, line_bond,
                      is_home_venue=False, is_senior_mark=False,
                      is_same_pref_mark=False):
    """FCP素点(0-110前後)を計算する。

    Args:
        h: H回数(残り1周時点で先頭通過回数)
        b: B回数(残り半周時点で先頭通過回数)
        nige: 逃げ決まり手回数
        makuri: 捲り決まり手回数
        kyaku: 脚質 ('逃'/'両'/'追')
        comment_kw: parse_fcp_comment の戻り値 ('先行'/'自力'/'自力自在'/'自在'/'自分'/'何でも'/None)
        line_bond: get_line_bond の戻り値 ('same_pref'/'same_region'/'near_region'/'mixed'/'solo')
        is_home_venue: 自分が地元開催か (自分の県=開催地県)
        is_senior_mark: 番手が同県かつ年上の先輩か (True なら +5)
        is_same_pref_mark: 番手が同県(同期/年下含む)か (True なら +3、is_senior_mark とは排他)

    Returns:
        (raw_score: float, pattern_type: str) のタプル
        pattern_type は '早駆け先行型'/'かまし先行型'/'ガチ先行型'/'中間型'/'前に立たない'
    """
    h = h or 0
    b = b or 0
    nige = nige or 0
    makuri = makuri or 0
    score = 0.0
    total = h + b
    # ① H/Bパターン
    if total == 0:
        pattern, ptype = 0.0, "前に立たない"
    else:
        h_ratio = h / total
        b_ratio = b / total
        if h_ratio >= 0.65:
            # 早駆け先行型: 早めに前に出るが踏み負けやすい注意型
            pattern = min(25.0, total * 1.8)
            ptype = "早駆け先行型"
        elif b_ratio >= 0.55:
            # かまし先行型: 残り1周過ぎから飲み込む、決まり手は捲り多い
            pattern = min(30.0, total * 2.0)
            ptype = "かまし先行型"
        elif abs(h - b) <= 4 and total >= 6:
            # ガチ先行型: 残り1周も半周も先頭、本物の先行屋
            pattern = min(40.0, total * 2.5)
            ptype = "ガチ先行型"
        else:
            pattern = min(20.0, total * 1.3)
            ptype = "中間型"
    score += pattern

    # ② 逃げ実績(0-25)
    score += min(25.0, nige * 3.0)

    # ③ 捲り評価
    if ptype == "かまし先行型":
        # かまし先行型は捲りが決まり手になるので加点
        score += min(10.0, makuri * 1.0)
    else:
        # 他のパターンでは捲り多いほど主導権意欲が薄いとみなす
        score += max(-5.0, -makuri * 0.3)

    # ④ 脚質ボーナス
    score += {'逃': 10, '両': 0, '追': -10}.get(kyaku, 0)

    # ⑤ コメントボーナス
    if comment_kw:
        for kw, bonus in FCP_COMMENT_BONUS:
            if kw == comment_kw:
                score += bonus
                break

    # ⑥ ライン結束
    score += {'same_pref': 10, 'same_region': 6, 'near_region': 3,
              'mixed': -5, 'solo': -3}.get(line_bond, 0)

    # ⑦ 地元開催ボーナス(自分の県=開催地)
    # 倉田さんの観察: 地元選手は先行意識が高まる傾向
    if is_home_venue:
        score += FCP_HOME_VENUE_BONUS

    # ⑧ 同県番手・先輩番手ボーナス
    # 倉田さんの観察: 同県の先輩が番手にいると先行意識が出る
    # 先輩(年上)の場合は強めの加点、同期/年下の同県番手なら控えめ加点
    # (is_senior_mark と is_same_pref_mark は排他的に呼び出し側で決める想定だが、
    #  両方Trueでも senior を優先するロジックにする)
    if is_senior_mark:
        score += FCP_SENIOR_MARK_BONUS
    elif is_same_pref_mark:
        score += FCP_SAME_PREF_MARK_BONUS

    score = max(0.0, score)
    return score, ptype


def calculate_fcp_distribution(leaders_data, venue_pref=None):
    """ライン先頭・単騎選手のFCP分布を計算する。

    Args:
        leaders_data: [{...}, ...] 各要素は以下のキーを持つ辞書:
            - car: 車番
            - h, b: H/B回数
            - nige, makuri: 決まり手回数
            - kyaku: '逃'/'両'/'追'
            - comment_kw: コメントキーワード(parse_fcp_commentの戻り値)
            - line_prefs: ライン構成員の都道府県リスト(先頭→末尾)
            - self_pref: ライン先頭(=自分)の都道府県 (新規、省略時は line_prefs[0])
            - self_age:  ライン先頭(=自分)の年齢 (新規、省略時はNone)
            - mark_pref: 番手選手の都道府県 (新規、省略時は line_prefs[1]、単騎ならNone)
            - mark_age:  番手選手の年齢 (新規、省略時はNone)
        venue_pref: 開催会場の都道府県 (例: '栃木')、None なら地元判定スキップ
                    VENUE_TO_PREF[venue_code] で取得した値を渡す想定

    Returns:
        [{'car': int, 'fcp_pct': float, 'raw': float, 'pattern': str,
          'bond': str, 'rank': int, 'color': str}, ...]
        fcp_pct: 0-100、合計100%
        rank: 1〜N(FCP%降順)
        color: 'red'/'orange'/'yellow'/'green' (順位ベース色分け)

    最低保証:
        ライン先頭または単騎として出走する以上、過去に主導権取り実績ゼロでも
        「限りなく低いが可能性はある」ため、raw値に下限 FCP_MIN_RAW を設定。
        通常選手は1〜2%、強い先行屋は数十%という分布になる。
    """
    if not leaders_data:
        return []

    raws = []
    for ld in leaders_data:
        line_prefs = ld.get('line_prefs', [])
        bond = get_line_bond(line_prefs)

        # 自分の県 / 年齢
        self_pref = ld.get('self_pref') or (line_prefs[0] if line_prefs else None)
        self_age = ld.get('self_age')
        # 番手の県 / 年齢
        mark_pref = ld.get('mark_pref') or (line_prefs[1] if len(line_prefs) >= 2 else None)
        mark_age = ld.get('mark_age')

        # 地元判定: 自分の県が開催地と一致
        is_home = bool(venue_pref and self_pref and venue_pref == self_pref)

        # 同県番手・先輩番手の判定
        is_senior = False
        is_same_pref = False
        if mark_pref and self_pref and mark_pref == self_pref:
            # 番手が同県
            if self_age is not None and mark_age is not None and mark_age > self_age:
                is_senior = True  # 同県の先輩
            else:
                is_same_pref = True  # 同県(同期/年下/年齢不明)

        raw, ptype = calculate_fcp_raw(
            ld.get('h', 0), ld.get('b', 0),
            ld.get('nige', 0), ld.get('makuri', 0),
            ld.get('kyaku', ''), ld.get('comment_kw'),
            bond,
            is_home_venue=is_home,
            is_senior_mark=is_senior,
            is_same_pref_mark=is_same_pref,
        )
        # 最低保証: ライン先頭・単騎は走る以上ゼロではない
        if raw < FCP_MIN_RAW:
            raw = FCP_MIN_RAW
        raws.append({
            'car':     ld.get('car'),
            'raw':     raw,
            'pattern': ptype,
            'bond':    bond,
            # デバッグ用: どのボーナスが効いたか
            '_is_home': is_home,
            '_is_senior_mark': is_senior,
            '_is_same_pref_mark': is_same_pref,
        })

    # 確率分布化
    total = sum(r['raw'] for r in raws)
    if total <= 0:
        # 全員0点(誰も主導権取らないレース) → 均等割り
        n = len(raws)
        for r in raws:
            r['fcp_pct'] = round(100.0 / n, 1)
    else:
        for r in raws:
            r['fcp_pct'] = round(r['raw'] / total * 100, 1)

    # 順位付け(FCP%降順、同点は車番昇順で安定ソート)
    sorted_r = sorted(enumerate(raws), key=lambda x: (-x[1]['fcp_pct'], x[1].get('car', 0)))
    color_by_rank = ['red', 'orange', 'yellow', 'green']
    for rank_idx, (_, r) in enumerate(sorted_r, start=1):
        r['rank'] = rank_idx
        r['color'] = color_by_rank[min(rank_idx - 1, 3)]
    return raws


# =====================================================================
# S率 (Start Rate / スタート取り率) 計算
# =====================================================================
# 各選手がそのレースで先頭誘導員直後の「前受け」を取る確率を 0-100% で表す。
# レース内の合計は 100% に正規化される(誰か一人は必ずSを取る)。
#
# 設計思想:
#   ラインはチームなので「取りに行ける選手が取りに行く」(倉田氏方針)。
#   → ライン位置(先頭/番手/3番手)による差別なし
#   → 脚質(自力/非自力)による差別なし
#   → 純粋に「実績(S回数)」と「枠順(物理的有利)」の競争
#
# 個別S取りスコア:
#   ① S実績ボーナス: min(S回数 × 3, 30)
#     - S=10で頭打ち(30点)、S=5で15点、S=2で6点
#     - 過去のS取り意欲・能力を反映
#   ② 枠順ボーナス:
#     - 1番車: 15  2番車: 10  3番車: 5
#     - 4-6番車: 3  7-9番車: 0
#     - 内枠ほどスタートを取りやすい物理的有利
#   ③ 枠負けライン補正:
#     - ライン全員が外枠(5番車以上)なら +5
#     - 「枠負け」ラインは前受け強行傾向(レポート参照)
#   ④ 基礎フロア: 全員 +3
#     - S=0の選手も最低限の可能性を残す
#
# 算出: 個別スコアをレース内で合計100%に正規化
S_RATE_MULT = 3.0          # S実績ボーナスの倍率
S_RATE_CAP = 30.0          # S実績ボーナスの上限
S_RATE_BASE_FLOOR = 3.0    # 全選手に与える基礎フロア
S_RATE_OUTER_BONUS = 5.0   # 全員外枠ライン補正


def calculate_s_rate_distribution(players, lines):
    """
    レース内全選手のS率を計算する。

    Args:
        players: 選手データのリスト。各要素は dict で以下を含む:
            - car (int): 車番
            - s_count (int): 過去のS回数(必須)
        lines: ライン構成のリスト。各要素はライン構成員の車番リスト
            例: [[7, 1, 6], [2, 3, 5], [4, 8], [9]]
                = 7-1-6, 2-3-5, 4-8 の3連ラインと9番単騎

    Returns:
        {car_no: s_rate(%)} の辞書。レース内合計は約100%。
        計算不能時は空辞書 {}。
    """
    if not players:
        return {}

    # 車番 → ライン先頭 のマップを作成
    car_to_head = {}
    head_outer_only = {}
    for line in lines or []:
        if not line:
            continue
        head = line[0]
        for car in line:
            car_to_head[car] = head
        # ライン全員が車番5以上(外枠)かを判定
        head_outer_only[head] = all(c >= 5 for c in line)

    scores = {}
    for p in players:
        car = p.get('car')
        if car is None:
            continue
        s_cnt = p.get('s_count', 0) or 0
        try:
            s_cnt = int(s_cnt)
        except (TypeError, ValueError):
            s_cnt = 0

        # ① S実績ボーナス
        s_bonus = min(s_cnt * S_RATE_MULT, S_RATE_CAP)

        # ② 枠順ボーナス
        if car == 1:   waku_bonus = 15.0
        elif car == 2: waku_bonus = 10.0
        elif car == 3: waku_bonus = 5.0
        elif car <= 6: waku_bonus = 3.0
        else:          waku_bonus = 0.0

        # ③ 枠負けライン補正(ライン全員外枠なら+5)
        line_head = car_to_head.get(car, car)
        outer_bonus = S_RATE_OUTER_BONUS if head_outer_only.get(line_head, False) else 0.0

        # ④ 基礎フロア
        base_floor = S_RATE_BASE_FLOOR

        score = s_bonus + waku_bonus + outer_bonus + base_floor
        scores[car] = max(0.0, score)

    # レース内合計100%に正規化
    total = sum(scores.values())
    if total > 0:
        return {car: round(s / total * 100.0, 1) for car, s in scores.items()}
    else:
        # 全員0なら均等分配(防御コード)
        n = len(players)
        if n > 0:
            return {p['car']: round(100.0 / n, 1) for p in players if 'car' in p}
        return {}


# =====================================================================
# 予測勝率(WinRate) / 3連対率(Place3Rate) 計算
#   設計v4: ハイブリッドスコア + Softmax正規化
#   - 勝率は合計100%、3連対率は合計300%
#   - PPS/FLR/FCP/LP + ライン位置補正 + バンク×脚質補正
#   - 過去4ヶ月の勝率/3連対率はメンバー違いで剥離あるため重みは控えめ
# =====================================================================

# FLR ランク → 数値スコア (0-100)
FLR_SCORE_MAP = {
    'S':  100, 'A+':  92, 'A':  85, 'A-':  78,
    'B+':  70, 'B':   62, 'B-':  55,
    'C+':  45, 'C':   35, 'C-':  25,
    '落車': 50,  # 中央値(未評価選手と同等)。コンディション補正は RISK_PENALTY_FALL で別途行う。
    '-':    50,  # 未評価選手は中央値
}

# FCP連動係数(ライン番手別)
#   勝率用: 番手も先頭と同等に主導権の恩恵を受ける(差し1着想定)
#   3連対率用: 番手・3番手も恩恵あり(展開乗れて3着内)
FCP_COEFF_WIN   = {1: 1.0, 2: 1.0, 3: 0.5, 4: 0.2}
FCP_COEFF_PLACE = {1: 0.7, 2: 0.7, 3: 0.6, 4: 0.4}

# ライン位置ボーナス(競輪セオリー)
#   勝率用: 番手の差し1着が最強(+8)、先頭は逃げ切り(+5)
#   3連対率用: 番手・3番手は3着以内堅実(+9/+8)
LINE_BONUS_WIN   = {1: 5, 2: 8, 3: 2, 4: 0}
LINE_BONUS_PLACE = {1: 3, 2: 9, 3: 8, 4: 3}

# ライン区分(L1/L2/OTHER)による追加ボーナス
# L1 = FCP1位の主導権ライン
# L2 = FCP2位の番手主張ライン
# OTHER = FCP3位以下、後方ライン
# 値は (WIN, PLACE) のタプル。LINE_BONUS_* に追加加算する
#
# 倉田さんの設計思想:
#   「逃げたラインの番手には少しボーナス、先頭も3連対率は少し上がる」
#   = L1の番手・先頭に控えめなプラスを与える(過剰補正しない)
LINE_TAG_EXTRA = {
    'L1':    {1: (+1, +2), 2: (+2, +3), 3: (0, +1), 4: (0, 0)},  # 主導権ライン
    'L2':    {1: ( 0,  0), 2: ( 0,  0), 3: (0,  0), 4: (0, 0)},  # 番手主張ライン: 中立
    'OTHER': {1: ( 0,  0), 2: ( 0,  0), 3: (0,  0), 4: (0,-1)},  # その他: 中立(4番手は微減)
}

# バンク連動係数
# 333/335m(短走路): 主導権ライン(L1)の優位が大きい (先行有利)
# 500m(長走路): 差し・捲りが届くので後方ライン(OTHER)も諦めない
# 400m: 中立(基準)
BANK_LINE_MULTIPLIER = {
    333: {'L1': 1.15, 'L2': 1.00, 'OTHER': 1.00},
    335: {'L1': 1.15, 'L2': 1.00, 'OTHER': 1.00},
    400: {'L1': 1.00, 'L2': 1.00, 'OTHER': 1.00},
    500: {'L1': 1.00, 'L2': 1.00, 'OTHER': 1.10},
}


def _get_line_position_bonus(line_tag: str, line_pos: int, bank_m: int, mode: str = 'win') -> float:
    """ライン区分・位置・バンクから合算ボーナス値を取得する。

    Args:
        line_tag: 'L1'/'L2'/'OTHER'/'SOLO'/その他
        line_pos: ライン内位置 (1=先頭, 2=番手, 3=3番手, 4=4番手)
        bank_m: バンク周長 (333/335/400/500)
        mode: 'win' または 'place'

    Returns:
        ボーナス値(SOLOの場合はNone、呼び元で別処理する)

    動作:
        1. LINE_BONUS_* で基本値を取得
        2. LINE_TAG_EXTRA で L1ラインに追加ボーナス
        3. BANK_LINE_MULTIPLIER でバンク連動係数を乗算
    """
    if line_tag == 'SOLO':
        return None
    # 基本ボーナス
    base_table = LINE_BONUS_WIN if mode == 'win' else LINE_BONUS_PLACE
    base_val = base_table.get(line_pos, 0)
    # 追加ボーナス(ライン区分依存)
    norm_tag = line_tag if line_tag in ('L1', 'L2') else 'OTHER'
    extra = LINE_TAG_EXTRA.get(norm_tag, {}).get(line_pos, (0, 0))
    extra_val = extra[0] if mode == 'win' else extra[1]
    total = base_val + extra_val
    # バンク連動係数
    mult = BANK_LINE_MULTIPLIER.get(bank_m, BANK_LINE_MULTIPLIER[400]).get(norm_tag, 1.0)
    return total * mult


SOLO_BONUS_WIN   = -2   # 単騎ベース(ライン援護なしの不利を控えめに反映)
SOLO_BONUS_PLACE = -3   # 単騎ベース(3連対用、控えめペナルティ)

# 単騎×脚質補正
# (SOLO_BONUS_WIN / SOLO_BONUS_PLACE に追加加算される)
# 競輪セオリー:
#   - 逃のみ単騎は位置取り苦手で大きく不利
#   - 捲のみは後方捲り主体で位置取り無関係 (通常評価)
#   - 捲差は位置取り上手で単騎でも有利 → 大きく加点
#   - 差/差マは展開依存 (中立〜やや控えめ)
#   - 両/逃捲は自力ある単騎として +α
SOLO_KYAKU_ADJUST_WIN = {
    '逃':   -5,  # 逃のみ単騎 = 位置取り苦手で勝てない
    '捲':   +1,  # 捲のみ = 通常評価寄り (後方捲りで位置不問)
    '逃捲': -2,  # 自力型単騎 = 多少有利
    '捲差': +5,  # 自在型単騎 = 位置取り上手、軸候補に浮上できる
    '差':   -1,  # 差のみ = 展開依存
    '差マ': -1,  # マーク主体 = 単騎では番手取れず不利
    '両':    0,  # 自在系 = 中立
}
SOLO_KYAKU_ADJUST_PLACE = {
    '逃':   -3,  # 逃のみ単騎 = 3着内も厳しい
    '捲':   +2,  # 捲のみ = 通常評価
    '逃捲': +2,  # 自力型単騎 = まずまず
    '捲差': +9,  # 自在型単騎 = 位置取り有利で3着内軸寄り
    '差':   +1,  # 差のみ = 直線次第
    '差マ':  0,  # マーク主体 = 中立
    '両':   +3,  # 自在系 = 位置取り有利
}


def _normalize_kyaku_detailed(kyaku: str) -> str:
    """詳細脚質を取り出す: 逃捲/捲差/差マ/逃のみ/捲のみ/差のみ/両 のいずれか"""
    s = (kyaku or '').strip()
    if s.startswith('逃捲'): return '逃捲'
    if s.startswith('捲差'): return '捲差'
    if s.startswith('差マ'): return '差マ'
    if s.startswith('逃'):   return '逃'
    if s.startswith('捲'):   return '捲'
    if s.startswith('差') or s.startswith('マ'): return '差'
    if s.startswith('両') or s.startswith('自在'): return '両'
    return '差'  # デフォルト


# バンク×脚質補正
BANK_KYAKU_BONUS = {
    (333, '逃'): 3,  (335, '逃'): 3,  (400, '逃'): 0,  (500, '逃'): -2,
    (333, '両'): 1,  (335, '両'): 1,  (400, '両'): 0,  (500, '両'): 0,
    (333, '追'): -1, (335, '追'): -1, (400, '追'): 0,  (500, '追'): 2,
}

# Softmax温度(差の付き方を調整)
T_WIN   = 8    # 勝率: 本命46%・人気薄2%程度のメリハリ
T_PLACE = 10   # 3連対率: やや平準化(3人が高くなる)

# 落車選手のリスクペナルティ
# 落車自体は事故であり、地力や脚質・ライン位置の価値は変わらない。
# ただし直近のコンディション懸念は反映する必要があるため、控えめな減点を加える。
# (FLR_SCORE_MAP['落車']=50 で「FLR評価=未評価選手相当」+ ここで軽い減点 という二段構え)
RISK_PENALTY_FALL = 3


def _normalize_kyaku(kyaku_profile: str) -> str:
    """脚質プロファイル("逃捲","差マ"等) を 3カテゴリ('逃'/'両'/'追') に正規化"""
    s = (kyaku_profile or '').strip()
    if s.startswith('逃'):
        return '逃'
    if s.startswith('追') or s.startswith('差') or s.startswith('マ'):
        return '追'
    if s.startswith('両') or s.startswith('自在') or s.startswith('捲'):
        return '両'
    return '追'  # デフォルト


def _calc_win_raw(player: dict, bank_m: int) -> float:
    """勝率用の生スコアを計算する。

    Args:
        player: 以下のキーを持つ dict:
            - pps (float): Player Power Score 0-100
            - flr (str): FLR ランク ('S','A+',...,'落車')
            - fcp_line_head (float): 所属ラインの先頭FCP%
            - line_pos (int): ライン内位置 1=先頭, 2=番手, 3=3番手, 4=4番手
            - line_tag (str): 'L1'/'L2'/'OTHER'/'SOLO' (現状は使わない、互換用)
            - kyaku (str): 脚質プロファイル
            - win_rate (float): 過去勝率%
            - ren2_rate (float): 過去2連対率%
            - ren3_rate (float): 過去3連対率%
        bank_m: バンク周長 (333/335/400/500)

    Returns:
        生スコア(後続でSoftmax正規化される)
    """
    pps = player.get('pps') or 0
    flr_score = FLR_SCORE_MAP.get(player.get('flr', '-'), 50)
    line_pos = player.get('line_pos', 1)
    fcp_contrib = (player.get('fcp_line_head') or 0) * FCP_COEFF_WIN.get(line_pos, 0.1)
    win_hist = min(100, (player.get('win_rate') or 0) * 4)
    recent = ((player.get('ren2_rate') or 0) + (player.get('ren3_rate') or 0)) / 2
    # ライン位置ボーナス
    if player.get('line_tag') == 'SOLO':
        # 単騎: ベース + 脚質補正(逃のみ単騎は不利、捲差は位置取り上手で有利、等)
        kyaku_det = _normalize_kyaku_detailed(player.get('kyaku', ''))
        lpos_bonus = SOLO_BONUS_WIN + SOLO_KYAKU_ADJUST_WIN.get(kyaku_det, 0)
    else:
        # ライン所属: 位置×ライン区分(L1/L2/OTHER)×バンクの合算ボーナス
        lpos_bonus = _get_line_position_bonus(
            player.get('line_tag'), line_pos, bank_m, mode='win') or 0
    # バンク×脚質
    bank_bonus = BANK_KYAKU_BONUS.get((bank_m, _normalize_kyaku(player.get('kyaku', ''))), 0)
    # リスク
    risk = RISK_PENALTY_FALL if player.get('flr') == '落車' else 0
    # FCP の重みは 0.25 → 0.10 に大幅減
    # (FCP は能力値ではなく主導権予測なので、能力値として加算するのは控えめにする。
    #  主な反映先は line_tag(L1/L2/OTHER) 経由のラインボーナスとした)
    raw = (0.40 * pps + 0.25 * flr_score + 0.10 * fcp_contrib
           + 0.05 * win_hist + 0.05 * recent
           + lpos_bonus + bank_bonus - risk)
    return raw


def _calc_place_raw(player: dict, bank_m: int) -> float:
    """3連対率用の生スコアを計算する。

    勝率と異なり:
    - PPS重み低め(地力一辺倒ではない)
    - LP(ライン戦力)を重視 → 強いラインに乗れば3着内が見える
    - FLR重視(安定感)
    - ライン番手・3番手のボーナス大きめ
    - 過去3連対率の重みやや高め(展開関係なく安定して連対する選手の指標)
    """
    pps = player.get('pps') or 0
    flr_score = FLR_SCORE_MAP.get(player.get('flr', '-'), 50)
    line_pos = player.get('line_pos', 1)
    fcp_contrib = (player.get('fcp_line_head') or 0) * FCP_COEFF_PLACE.get(line_pos, 0.1)
    # LP連動: 単騎も _core_calculate_lp([pps]) で算出済みのLPをそのまま使用
    # (単騎は1人ラインなので LP_LEN_BONUS の補正が小さいだけ、PPSに近い値が出る)
    lp_contrib = player.get('lp') or 50
    ren3_hist = player.get('ren3_rate') or 0
    # ライン位置ボーナス(3連対用は番手・3番手が大きい)
    if player.get('line_tag') == 'SOLO':
        # 単騎: ベース + 脚質補正(捲差は位置取り有利で大きく加点)
        kyaku_det = _normalize_kyaku_detailed(player.get('kyaku', ''))
        lpos_bonus = SOLO_BONUS_PLACE + SOLO_KYAKU_ADJUST_PLACE.get(kyaku_det, 0)
    else:
        # ライン所属: 位置×ライン区分(L1/L2/OTHER)×バンクの合算ボーナス
        lpos_bonus = _get_line_position_bonus(
            player.get('line_tag'), line_pos, bank_m, mode='place') or 0
    bank_bonus = BANK_KYAKU_BONUS.get((bank_m, _normalize_kyaku(player.get('kyaku', ''))), 0)
    risk = RISK_PENALTY_FALL if player.get('flr') == '落車' else 0
    # FCP の重みは 0.05 のまま(元から低い、主な反映は line_tag 経由)
    raw = (0.25 * pps + 0.30 * lp_contrib + 0.30 * flr_score
           + 0.05 * fcp_contrib + 0.10 * ren3_hist
           + lpos_bonus + bank_bonus - risk)
    return raw


def _softmax_normalize(items_with_raw, target_sum: float, temperature: float,
                       key: str = '_pred_value'):
    """Softmax で raw値を分布 (合計=target_sum) に正規化する。

    Args:
        items_with_raw: [(item, raw_value), ...] (item は dict、raw は float)
        target_sum: 合計したい値 (勝率=100、3連対率=300)
        temperature: 大きいほど平準化、小さいほど差を強調
        key: item dict に書き込むキー名(衝突回避用)
    """
    import math
    valid = [(it, r) for it, r in items_with_raw if r is not None]
    if not valid:
        return
    raws = [r for _, r in valid]
    mean_r = sum(raws) / len(raws)
    exps = [math.exp((r - mean_r) / temperature) for r in raws]
    total_exp = sum(exps)
    for (it, _), e in zip(valid, exps):
        it[key] = e / total_exp * target_sum


def calculate_win_place_predictions(players: list, bank_m: int) -> dict:
    """1レース分の予測勝率(合計100%) と予測3連対率(合計300%) を計算する。

    Args:
        players: 各選手 dict のリスト。各 dict は以下のキーを持つ:
            - car (int): 車番
            - pps (float): Player Power Score 0-100
            - lp (float): Line Power 0-100 (単騎の場合は1人ラインとして算出された値)
            - flr (str): FLR ランク ('S','A+',...,'落車'/'-')
            - fcp_line_head (float): 所属ラインの先頭FCP%
            - line_pos (int): ライン内位置 1=先頭, 2=番手, 3=3番手...
            - line_tag (str): 'L1'/'L2'/'OTHER'/'SOLO'
            - kyaku (str): 脚質プロファイル
            - win_rate, ren2_rate, ren3_rate (float): 過去実績%
            - scratched (bool): 欠車フラグ(True なら計算対象外)
        bank_m: バンク周長 (333/335/400/500)

    Returns:
        dict { car_no: {'win_pred': float, 'place_pred': float} }
        欠車選手はキーに含まれない。
        win_pred: 0-100、全選手の合計=100
        place_pred: 0-100、全選手の合計=300、個別の上限 100%
    """
    if not players:
        return {}
    # 欠車を除外して計算対象を抽出
    valid_players = [p for p in players if not p.get('scratched')]
    if not valid_players:
        return {}

    # === 勝率の計算(合計100%) ===
    win_raws = [(p, _calc_win_raw(p, bank_m)) for p in valid_players]
    _softmax_normalize(win_raws, target_sum=100.0, temperature=T_WIN, key='_win_pred')

    # === 3連対率の計算(合計300%) ===
    place_raws = [(p, _calc_place_raw(p, bank_m)) for p in valid_players]
    _softmax_normalize(place_raws, target_sum=300.0, temperature=T_PLACE, key='_place_pred')

    # 結果集約
    result = {}
    win_dict = {p['car']: p.pop('_win_pred', 0) for p, _ in win_raws}
    place_dict = {p['car']: p.pop('_place_pred', 0) for p, _ in place_raws}

    # 3連対率の上限クリップ:
    #   絶対上限 100%(数学的に3着以内確率はこれを超えない)
    # クリップして発生した超過分は、まだ天井に達していない選手にPlace3Rate比で再分配する。
    # (再正規化で全員スケールアップさせると天井超過の選手が再発する問題を回避)
    cap = 100.0

    # 何度かのイテレーションで超過を吸収(通常1〜2回で収束)
    for _ in range(5):
        overflow = 0.0
        capped_set = set()
        for car, pv in place_dict.items():
            if pv > cap:
                overflow += pv - cap
                place_dict[car] = cap
                capped_set.add(car)
        if overflow <= 1e-9:
            break
        # 非クリップ勢に超過分を比例再分配
        non_capped_total = sum(v for c, v in place_dict.items() if c not in capped_set)
        if non_capped_total <= 0:
            # 全員クリップに達した場合(理論上ほぼ起こらない)→ ループ脱出
            break
        for c, v in list(place_dict.items()):
            if c not in capped_set:
                place_dict[c] = v + overflow * v / non_capped_total

    for p in valid_players:
        car = p['car']
        result[car] = {
            'win_pred':   round(win_dict.get(car, 0), 1),
            'place_pred': round(place_dict.get(car, 0), 1),
        }
    return result



# =====================================================================
# クラスグループ分類
# =====================================================================
def classify_player_class(player_class: str) -> str:
    """
    階級文字列(S1, S2, SS, A1, A2, A3, L級, ガールズ等)から
    daily_avg計算用のグループキーを返す。

    対応表記:
        - 半角/全角どちらも: S1/Ｓ1, A2/Ａ2 など
        - SS班: 'SS', 'Ｓ級SS', 'SS班', 'S級SS'
        - S級: 'S1', 'S2', 'Ｓ1', 'Ｓ2', 'S級S1' など
        - A級: 'A1', 'A2', 'Ａ1', 'Ａ2', 'A級1班' など
        - チャレンジ: 'A3', 'Ａ3', 'A級チャレンジ', 'チャレンジ' など
        - ガールズ: 'L級', 'Ｌ級', 'ガールズ', 'L1', 'L2'

    Returns:
        'S'      : SS班/Ｓ1/Ｓ2 (S級全体)
        'A12'    : Ａ1/Ａ2 (A級1班・2班)
        'A3'     : Ａ3 (A級チャレンジ)
        'girls'  : Ｌ級(ガールズ)
        'unknown': 判別不能
    """
    if not player_class:
        return 'unknown'

    # 全角英数字を半角に正規化してから判定 (Ｓ1 → S1)
    s = str(player_class)
    s_norm = s.translate(str.maketrans(
        "ＳＡＬ０１２３４５６７８９",
        "SAL0123456789",
    ))

    # ガールズ判定 (最優先 — "ガールズ" 文字列含む or L級)
    if "ガールズ" in s_norm or re.search(r'L\s*級', s_norm) or re.search(r'\bL[12]?\b', s_norm):
        return 'girls'

    # SS班判定 (S級の中でも特殊 — まとめてSとしてカウント)
    if 'SS' in s_norm:
        return 'S'

    # S級 (S1 / S2 / S級 を含む)
    if re.search(r'\bS[12]\b', s_norm) or re.search(r'S\s*級', s_norm):
        return 'S'

    # A級チャレンジ (A3 / A級チャレンジ / A級3班 / チャレンジ)
    if (re.search(r'\bA\s*3\b', s_norm) or
        'チャレンジ' in s_norm or
        re.search(r'A\s*級\s*3\s*班', s_norm)):
        return 'A3'

    # A級1班・2班 (A1 / A2 / A級1班 / A級2班)
    if (re.search(r'\bA[12]\b', s_norm) or
        re.search(r'A\s*級\s*[12]\s*班', s_norm) or
        re.search(r'A\s*級', s_norm)):
        return 'A12'

    return 'unknown'


def group_label(group_key: str) -> str:
    """グループ表示名(レポート用)"""
    return {
        'S': 'Ｓ級',
        'A12': 'Ａ1・Ａ2',
        'A3': 'Ａ3',
        'girls': 'ガールズ',
        'unknown': '不明',
    }.get(group_key, group_key)


# =====================================================================
# EMAブレンディング
# =====================================================================
def blend_score(prev_score, current_diff, weight=HISTORY_WEIGHT):
    """
    過去評価と新規評価をブレンド(EMA的な指数平滑化)。
    prev_score が None なら current_diff をそのまま返す。

    new_flr = prev_flr * weight + current_diff * (1 - weight)

    weight=0.7 が現状デフォルト:
      - 過去FLR 70% : 直近1走 30%
      - 過去の積み重ねを尊重しつつ、直近の好不調も程々に反映
      - たまたまの1走で評価が大きく動かない安定設計
    """
    if prev_score is None:
        return float(current_diff)
    return float(prev_score) * weight + float(current_diff) * (1.0 - weight)


# =====================================================================
# 絶対評価とハイブリッド合成
# =====================================================================
def hybrid_diff(adjusted_time, daily_avg, baseline,
                absolute_weight=DEFAULT_ABSOLUTE_WEIGHT):
    """
    絶対評価と相対評価をハイブリッド合成した最終 diff を返す。

    Args:
        adjusted_time: 補正後の上りタイム(位置・バンク補正済、ペース補正前)
        daily_avg: その日その場の同クラスグループ平均(相対基準)
        baseline: その場の歴史的平均(絶対基準)。Noneなら相対のみ。
        absolute_weight: 絶対の重み(0.0=完全相対 / 1.0=完全絶対)

    Returns:
        diff (秒): 評価の元値。負ほど強い、正ほど弱い。
    """
    relative_diff = adjusted_time - daily_avg
    if baseline is None or absolute_weight <= 0.0:
        # ベースラインなし or 絶対評価を使わない設定 → 相対のみ
        return relative_diff
    if absolute_weight >= 1.0:
        # 完全絶対
        return adjusted_time - baseline

    absolute_diff = adjusted_time - baseline
    return absolute_diff * absolute_weight + relative_diff * (1.0 - absolute_weight)


# =====================================================================
# 競走得点 → 初期Score変換 (Phase 2 で使用予定)
# =====================================================================
def initial_score_from_kyousou_score(kyousou_score):
    """
    netkeibaの競走得点(直近4ヶ月成績指標)から、自前評価Scoreの初期値を推定。

    変換の考え方:
        - 競走得点は概ね A-=85, A=90, S2=100, S1=110, SS=115前後の幅で分布
        - 自前評価Score: 0=平均、負ほど強い、-0.85以下=S相当
        - これを線形マッピングで近似

    Returns:
        Score (float) | None
    """
    if kyousou_score is None:
        return None
    try:
        k = float(kyousou_score)
    except (TypeError, ValueError):
        return None
    if k <= 0:
        return None

    # 経験則ベースの線形マッピング:
    # 100点 → diff=0.0(普通), 110点 → diff=-0.7, 90点 → diff=+0.5
    score = (100.0 - k) * 0.07
    # 範囲制限
    return max(-1.5, min(1.5, score))


# =====================================================================
# KSP (Kyakushitsu Profile) — 脚質プロファイル
# =====================================================================
def get_kyaku_profile(player_data: dict) -> str:
    """
    選手の脚質プロファイルを文字列で返す。

    ルール:
    1. 「逃」の実数の集計は脚質列に応じて変える:
       - 脚=逃: H回数 を 逃に加算 (逃げ屋の自然な姿)
       - 脚=両/捲: H回数 を 捲に加算 (自在型・捲り屋がHを取るのは捲りの一環)
       - 脚=差/マ/追: H回数を加算しない (後位系はそもそも逃げない、
         Hを取っていてもそれは捲りor押し上げの結果なので脚質判定上は無視)
    2. 主脚質 = 最多本数の脚質
    3. 第2位 = 主脚質の **隣** で本数の多い方
       - 隣接ルール: 逃-捲-差-マ の順で隣同士のみ組み合わせる
       - OK: 逃捲、捲差、差マ
       - NG: 逃差、逃マ、捲マ
    4. 表示は「逃→捲→差→マ」の固定順で並べる

    fallback:
    - 全項目0(直近4ヶ月実績なし)の場合は脚質列(脚)から推定:
      - 逃 → 逃捲、両 → 捲差、追 → 差マ
      - 捲/差/マ単独はそのまま単独表示

    例:
    - 嘉永泰斗(逃0/捲8/差0/マ0/H3/脚=逃)
      → 脚=逃なのでHを逃に振る、逃3 < 捲8 → 主=捲, 隣=逃 → 「逃捲」
    - 久島尚樹(逃1/捲2/差5/マ2/H1/脚=両)
      → 脚=両なのでHを捲に振る、捲(2+1=3)、差5(最多)、マ2
      → 主=差, 隣=捲(3)>マ(2) → 「捲差」
    - 梶原亜湖(逃0/捲0/差0/マ1/H1/脚=追)
      → 脚=追なのでHを加算しない、マ1のみ
      → 主=マ単独 → 「マ」

    Args:
        player_data: 以下のキーを含む辞書
            - 逃回数, 捲回数, 差回数, マ回数 (int)
            - H回数 (int)
            - 脚質 (str, "逃"/"捲"/"差"/"追"/"両"/"マ" など)

    Returns:
        脚質プロファイル文字列 (例: "逃捲", "差マ", "捲", "-")
    """
    if not player_data:
        return "-"

    def _i(k):
        v = player_data.get(k)
        try:
            return int(v) if v is not None else 0
        except (TypeError, ValueError):
            return 0

    nige   = _i('逃回数')
    makuri = _i('捲回数')
    sashi  = _i('差回数')
    mark   = _i('マ回数')
    h_cnt  = _i('H回数')
    kyaku_type = str(player_data.get('脚質', '')).strip()

    # Step 1: 各本数を集計
    # 脚質列に応じて H回数の扱いを変える:
    #   - 逃: H → 逃に加算 (逃げ屋がHを取るのは逃げの自然な姿)
    #   - 両/捲: H → 捲に加算 (自在型・捲り屋がHを取るのは捲りの一環)
    #   - 差/マ/追: H加算しない (後位系はそもそも逃げない)
    #     ※差し屋がHを取ってもそれは捲りor押し上げの結果で、
    #       脚質判定上は本来の差し脚質として扱うべき
    if kyaku_type == "逃":
        nige_eff = nige + h_cnt
        makuri_eff = makuri
    elif kyaku_type in ("両", "捲"):
        nige_eff = nige
        makuri_eff = makuri + h_cnt
    else:
        # 差/マ/追/不明: Hを加算しない (脚質列が後位系を示しているので)
        nige_eff = nige
        makuri_eff = makuri

    counts = {
        "逃": nige_eff,
        "捲": makuri_eff,
        "差": sashi,
        "マ": mark,
    }

    # 全部0なら脚質列からのfallback判定
    # 「逃」→「逃捲」, 「両」→「捲差」, 「追」→「差マ」
    # 「捲」「差」「マ」単独はそのまま単独表示
    if all(v == 0 for v in counts.values()):
        fallback_map = {
            "逃": "逃捲",
            "両": "捲差",
            "追": "差マ",
            "捲": "捲",
            "差": "差",
            "マ": "マ",
        }
        return fallback_map.get(kyaku_type, "-")

    order = ["逃", "捲", "差", "マ"]

    # Step 2: 主脚質を決定 (最多本数。同数なら固定順で先のものを優先)
    max_cnt = max(counts.values())
    main = next(k for k in order if counts[k] == max_cnt)

    # Step 3: 隣接候補から第2位を選ぶ (本数の多い方、同数なら固定順で先)
    main_idx = order.index(main)
    neighbor_indices = []
    if main_idx > 0:
        neighbor_indices.append(main_idx - 1)
    if main_idx < len(order) - 1:
        neighbor_indices.append(main_idx + 1)

    # 隣接の中で本数>0 のものを取得
    valid_neighbors = [(order[i], counts[order[i]], i) for i in neighbor_indices
                       if counts[order[i]] > 0]

    if not valid_neighbors:
        # 隣に本数なし → 主脚質1つだけ
        return main

    # 最多の隣を選ぶ。同数なら固定順で先(index小さい方)を優先
    valid_neighbors.sort(key=lambda x: (-x[1], x[2]))
    second = valid_neighbors[0][0]

    # Step 4: 「逃→捲→差→マ」の固定順で2つを並べる
    pair = sorted([main, second], key=lambda k: order.index(k))
    return pair[0] + pair[1]


# =====================================================================
# 着差解析 — 「力尽きた逃げ選手」検出のための累積着差計算
# =====================================================================

# 着差文字列 → 車身換算 (整数の「N車身」表記は別途正規表現で処理)
CHAKUSA_MAP = {
    "1/4車輪": 0.1,
    "1/2車輪": 0.2,
    "1車輪":   0.35,
    "1/4車身": 0.25,
    "1/2車身": 0.5,
    "3/4車身": 0.75,
    "1車身":   1.0,
    "大差":   12.0,
}


def parse_chakusa(text) -> float:
    """
    着差文字列を「車身」単位の数値に変換する。

    Args:
        text: 着差文字列 (例: "1車輪", "1/2車身", "8車身", "大差", "")

    Returns:
        車身数 (float)。空欄や不明は 0.0 を返す。

    例:
        parse_chakusa("1車輪")    → 0.35
        parse_chakusa("1/2車身")  → 0.5
        parse_chakusa("8車身")    → 8.0
        parse_chakusa("大差")     → 12.0
        parse_chakusa("")         → 0.0
    """
    if text is None:
        return 0.0
    text = str(text).strip()
    if not text or text in ("-", "−"):
        return 0.0
    # 完全一致パターン
    if text in CHAKUSA_MAP:
        return CHAKUSA_MAP[text]
    # 「N車身」形式 (N は整数または小数)
    m = re.match(r"^(\d+(?:\.\d+)?)車身$", text)
    if m:
        return float(m.group(1))
    # 不明
    return 0.0


def compute_cumulative_chakusa(result_rows) -> dict:
    """
    レース結果の各着順における「1着からの累積着差」を計算する。

    Args:
        result_rows: 各要素が下記キーを持つ辞書のリスト(着順順にソート済みであること)
            - 'rank' (int): 着順
            - 'car_no' (int): 車番
            - 'chakusa' (str): 着差文字列

    Returns:
        {car_no: cumulative_chakusa(車身)} の辞書
        1着の累積着差は 0.0、以降は前着までの累積に当該着差を加算したもの

    例:
        入力: [{rank:1, car_no:5, chakusa:""},
              {rank:2, car_no:3, chakusa:"1車輪"},
              {rank:3, car_no:6, chakusa:"1車身"}]
        出力: {5: 0.0, 3: 0.35, 6: 1.35}
    """
    result = {}
    cumulative = 0.0
    for row in result_rows:
        car_no = row.get('car_no')
        if car_no is None:
            continue
        diff = parse_chakusa(row.get('chakusa', ''))
        cumulative += diff
        result[car_no] = round(cumulative, 2)
    return result