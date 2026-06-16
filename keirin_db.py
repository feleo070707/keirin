"""
keirin_db.py - 競輪選手評価DBの管理

- 選手IDを主キーとして評価値(Score)を保持
- 落車履歴・級班履歴も追跡
- CSVファイル (racer_db.csv) で永続化
"""

import os
import pickle
import pandas as pd
from datetime import datetime
from typing import Optional


# DBの全カラム定義(後方互換性のため、欠けていても動くようにする)
DB_COLUMNS = [
    'PlayerID', 'Name', 'Score', 'N',
    'LastClass', 'LastUpdate',
    'FallCount', 'LastFallDate'
]


class RacerDB:
    """選手評価DBの管理クラス。

    主キーは PlayerID(netkeiba選手ID、5桁数字文字列)。
    Name は表示用・名前ベースのCSVモード照合用。

    使い方:
        db = RacerDB("racer_db.csv")
        score = db.get_score(player_id="14955")
        db.update(player_id="14955", name="市橋司優人",
                  score=-0.123, player_class="Ｓ1")
        db.record_fall(player_id="14955", date="2026-04-27")
        db.save()
    """

    def __init__(self, db_file: str = "racer_db.csv"):
        self.db_file = db_file
        # スナップショット保存先: DB ファイルと同じディレクトリの score_snapshots.pkl
        # 単一ファイルに {date: {player_id: record}} 形式で全日付を保持
        db_dir = os.path.dirname(os.path.abspath(db_file)) or "."
        self.snapshot_file = os.path.join(db_dir, "score_snapshots.pkl")
        self._snapshots = {}  # {date(YYYY-MM-DD): {player_id: record_dict}}
        # 内部表現: {player_id: {Name, Score, N, LastClass, ...}}
        self._records = {}
        # 名前→IDの逆引き(CSVモードで名前から評価を引く際に使用)
        self._name_to_id = {}
        self._load()
        self._load_snapshots()

    # ====================================================================
    # 読み込み・保存
    # ====================================================================
    def _load(self):
        """CSVから読み込み。ファイルなし or 空なら新規DBを作る。"""
        if not os.path.exists(self.db_file):
            return
        try:
            df = pd.read_csv(self.db_file, encoding='utf-8',
                             dtype={'PlayerID': str})
            for _, row in df.iterrows():
                pid = str(row.get('PlayerID', '')).strip()
                if not pid or pid == 'nan':
                    continue
                rec = {col: row.get(col) for col in DB_COLUMNS if col in df.columns}
                # 数値カラムの型を保証
                rec['Score'] = self._safe_float(rec.get('Score'))
                rec['N'] = self._safe_int(rec.get('N'), default=1)
                rec['FallCount'] = self._safe_int(rec.get('FallCount'), default=0)
                rec['Name'] = self._safe_str(rec.get('Name', ''))
                rec['LastClass'] = self._safe_str(rec.get('LastClass', ''))
                rec['LastUpdate'] = self._safe_str(rec.get('LastUpdate', ''))
                rec['LastFallDate'] = self._safe_str(rec.get('LastFallDate', ''))
                self._records[pid] = rec
                if rec['Name']:
                    self._name_to_id[rec['Name']] = pid
        except Exception as e:
            print(f"[WARN] DB読み込み失敗: {e}")

    def save(self):
        """全レコードをCSVに保存"""
        try:
            rows = []
            for pid, rec in self._records.items():
                row = {'PlayerID': pid}
                for col in DB_COLUMNS[1:]:
                    val = rec.get(col, '')
                    # nan / None を空文字に
                    if val is None:
                        val = ''
                    else:
                        try:
                            if pd.isna(val):
                                val = ''
                        except (TypeError, ValueError):
                            pass
                        if isinstance(val, str) and val.strip().lower() == 'nan':
                            val = ''
                    row[col] = val
                rows.append(row)
            df = pd.DataFrame(rows, columns=DB_COLUMNS)
            df.to_csv(self.db_file, index=False, encoding='utf-8')
        except Exception as e:
            print(f"[ERROR] DB保存失敗: {e}")
            raise

    # ====================================================================
    # スナップショット (日付別評価履歴) - pickle形式で単一ファイルに保持
    # ====================================================================
    def _load_snapshots(self):
        """pickleファイルから既存スナップショットを読み込む"""
        if not os.path.exists(self.snapshot_file):
            self._snapshots = {}
            return
        try:
            with open(self.snapshot_file, 'rb') as f:
                self._snapshots = pickle.load(f)
            if not isinstance(self._snapshots, dict):
                self._snapshots = {}
        except Exception as e:
            print(f"[WARN] スナップショット読み込み失敗: {e}")
            self._snapshots = {}

    def _save_snapshots(self):
        """pickleファイルに全スナップショットを書き出す"""
        try:
            with open(self.snapshot_file, 'wb') as f:
                pickle.dump(self._snapshots, f, protocol=pickle.HIGHEST_PROTOCOL)
        except Exception as e:
            print(f"[WARN] スナップショット書き出し失敗: {e}")

    def save_snapshot(self, date: str) -> Optional[str]:
        """
        指定日付の現在のDB状態をスナップショットとして保存する。

        Args:
            date: スナップショット日付 (YYYY-MM-DD)

        Returns:
            保存先パス。失敗時 None。

        保存形式: pickle (score_snapshots.pkl の中の {date: {pid: record}})
        """
        if not date:
            return None
        try:
            # 現時点のDB状態を {pid: record_copy} で保存
            snap = {}
            for pid, rec in self._records.items():
                # 全カラムをコピー (参照ではなく値で持つ)
                snap[pid] = dict(rec)
            self._snapshots[date] = snap
            self._save_snapshots()
            return self.snapshot_file
        except Exception as e:
            print(f"[WARN] スナップショット保存失敗 ({date}): {e}")
            return None

    def get_score_at(self, player_id: Optional[str] = None,
                     name: Optional[str] = None,
                     target_date: str = None) -> Optional[float]:
        """
        指定日付**より前**の最新スナップショットから Score を取得する。
        過去日付の解析で「前評価」を取り出すための関数。

        Args:
            player_id: 選手ID
            name: 選手名(player_idで見つからない場合のフォールバック)
            target_date: 評価対象日 (YYYY-MM-DD)。
                         この日付**より厳密に古い**スナップショットを探す。

        Returns:
            Score (float) または None
        """
        if not target_date or not self._snapshots:
            return None

        # target_date より厳密に古い日付のみを抽出 (新しい順)
        valid_dates = [d for d in self._snapshots.keys() if d < target_date]
        if not valid_dates:
            return None
        valid_dates.sort(reverse=True)

        pid_str = str(player_id) if player_id else None

        for snap_date in valid_dates:
            snap = self._snapshots.get(snap_date, {})
            # ID 検索
            if pid_str and pid_str in snap:
                score = self._safe_float(snap[pid_str].get('Score'))
                if score is not None:
                    return score
            # 名前フォールバック (ID 検索失敗した場合のみ全件スキャン)
            if name:
                for rec in snap.values():
                    if rec.get('Name') == name:
                        score = self._safe_float(rec.get('Score'))
                        if score is not None:
                            return score
        return None

    def get_record_at(self, player_id: Optional[str] = None,
                      name: Optional[str] = None,
                      target_date: str = None) -> Optional[dict]:
        """
        指定日付より前の最新スナップショットから全レコードを取得する。
        落車情報(LastFallDate, FallCount)も含む。
        """
        if not target_date or not self._snapshots:
            return None
        valid_dates = [d for d in self._snapshots.keys() if d < target_date]
        if not valid_dates:
            return None
        valid_dates.sort(reverse=True)
        pid_str = str(player_id) if player_id else None

        for snap_date in valid_dates:
            snap = self._snapshots.get(snap_date, {})
            if pid_str and pid_str in snap:
                return dict(snap[pid_str])
            if name:
                for rec in snap.values():
                    if rec.get('Name') == name:
                        return dict(rec)
        return None


    # ====================================================================
    # 参照
    # ====================================================================
    def get_score(self, player_id: Optional[str] = None,
                  name: Optional[str] = None) -> Optional[float]:
        """
        Score を取得。優先: player_id > name(名前ベース)。
        見つからない場合は None。
        """
        if player_id:
            rec = self._records.get(str(player_id))
            if rec is not None:
                return rec.get('Score')
        if name:
            pid = self._name_to_id.get(name)
            if pid:
                return self._records.get(pid, {}).get('Score')
        return None

    def get_record(self, player_id: Optional[str] = None,
                   name: Optional[str] = None) -> Optional[dict]:
        """全レコードを取得(ない場合 None)"""
        if player_id:
            rec = self._records.get(str(player_id))
            if rec is not None:
                return dict(rec)
        if name:
            pid = self._name_to_id.get(name)
            if pid:
                return dict(self._records.get(pid, {}))
        return None

    def has(self, player_id: Optional[str] = None,
            name: Optional[str] = None) -> bool:
        return self.get_score(player_id=player_id, name=name) is not None

    def has_recent_fall(self, player_id: Optional[str] = None,
                        name: Optional[str] = None) -> bool:
        """
        前走で落車した選手か(まだ落車後の通常走で評価が更新されていない状態)を判定。
        判定ロジック:
            LastFallDate > LastUpdate なら 落車明け1走目
            (落車後にまだ通常走で update() されていない)
        日付は YYYY-MM-DD 形式の文字列比較で動く。
        """
        rec = self.get_record(player_id=player_id, name=name)
        if not rec:
            return False
        last_fall = self._safe_str(rec.get('LastFallDate'))
        if not last_fall:
            return False  # 落車履歴なし
        last_update = self._safe_str(rec.get('LastUpdate'))
        if not last_update:
            return True  # 落車のみで通常走の記録がない
        return last_fall > last_update

    def __contains__(self, player_id):
        """`'14955' in db` でアクセス可能に"""
        return str(player_id) in self._records

    def __len__(self):
        return len(self._records)

    def all_records(self) -> dict:
        """全レコードのコピーを返す(編集UI用)"""
        return {pid: dict(rec) for pid, rec in self._records.items()}

    # ====================================================================
    # 更新
    # ====================================================================
    def update(self, player_id: str, name: str = None, score: float = None,
               player_class: str = None, increment_n: bool = True,
               update_date: str = None):
        """
        レコードを更新する。新規ならINSERT、既存ならUPDATE。

        Args:
            player_id: 必須(主キー)
            name: 名前(更新時は上書き)
            score: 新Score(指定時のみ更新)
            player_class: 階級(指定時のみ更新)
            increment_n: True なら N を +1
            update_date: 更新日(YYYY-MM-DD)。未指定なら今日

        Note:
            日付逆行ガード:
            update_date が既存の LastUpdate より古い場合は、
            Score / LastClass / LastUpdate を上書きしない。
            これにより「5/17 → 5/15 → 5/16」のように
            過去日付の評価を後から作成しても、最新評価が保持される。
            (N と name の更新は行う)
        """
        pid = str(player_id)
        if not pid:
            return

        rec = self._records.get(pid, {})

        # ── 日付逆行ガード ──
        # 既存 LastUpdate と今回 update_date を比較し、今回が古ければ score/class を上書きしない
        new_date = update_date or datetime.now().strftime('%Y-%m-%d')
        old_date = self._safe_str(rec.get('LastUpdate', ''))
        is_backdated = bool(old_date) and bool(new_date) and new_date < old_date

        # 既存値の保護(指定された項目のみ更新)
        if name:
            old_name = rec.get('Name', '')
            if old_name and old_name != name and old_name in self._name_to_id:
                # 古い名前→ID対応を削除
                del self._name_to_id[old_name]
            rec['Name'] = name
            self._name_to_id[name] = pid

        # Score / LastClass / LastUpdate は「日付逆行でない場合のみ」上書き
        if not is_backdated:
            if score is not None:
                rec['Score'] = round(float(score), 4)
            if player_class is not None:
                rec['LastClass'] = player_class
            rec['LastUpdate'] = new_date

        # N は出走回数なので、日付に関係なく加算する(過去解析でも回数は積み上げる)
        if increment_n:
            rec['N'] = self._safe_int(rec.get('N'), default=0) + 1
        else:
            rec['N'] = self._safe_int(rec.get('N'), default=1)

        # 既存値をデフォルト維持
        rec.setdefault('FallCount', 0)
        rec.setdefault('LastFallDate', '')

        self._records[pid] = rec

    def record_fall(self, player_id: str, name: str = None,
                    date: str = None):
        """
        落車を記録する。Score は変更せず、FallCount のみ +1。
        DBに未登録の選手の場合は新規作成(初期Score=0、N=0のまま)。
        """
        pid = str(player_id)
        if not pid:
            return

        rec = self._records.get(pid, {})
        rec['FallCount'] = self._safe_int(rec.get('FallCount'), default=0) + 1

        # LastFallDate は最新の落車日付のみ保持(日付逆行ガード)
        new_date = date or datetime.now().strftime('%Y-%m-%d')
        old_date = self._safe_str(rec.get('LastFallDate', ''))
        if not old_date or new_date >= old_date:
            rec['LastFallDate'] = new_date

        if name and not rec.get('Name'):
            rec['Name'] = name
            self._name_to_id[name] = pid
        # 未登録の場合は Score をプレースホルダで残す
        rec.setdefault('Score', None)
        rec.setdefault('N', 0)
        rec.setdefault('LastClass', '')
        rec.setdefault('LastUpdate', '')

        self._records[pid] = rec

    def delete(self, player_id: str):
        """選手を削除(DB編集UIから手動削除する用)"""
        pid = str(player_id)
        rec = self._records.pop(pid, None)
        if rec and rec.get('Name') in self._name_to_id:
            del self._name_to_id[rec['Name']]

    def reset(self):
        """全クリア"""
        self._records = {}
        self._name_to_id = {}
        if os.path.exists(self.db_file):
            try:
                os.remove(self.db_file)
            except Exception:
                pass

    # ====================================================================
    # ユーティリティ
    # ====================================================================
    @staticmethod
    def _safe_str(v) -> str:
        """文字列に変換。None / NaN / 'nan'文字列はすべて '' に正規化"""
        if v is None:
            return ''
        try:
            if pd.isna(v):
                return ''
        except (TypeError, ValueError):
            pass
        s = str(v).strip()
        if s.lower() == 'nan':
            return ''
        return s

    @staticmethod
    def _safe_float(v, default=None):
        try:
            if v is None or (isinstance(v, str) and v.strip() == '') or pd.isna(v):
                return default
            return float(v)
        except (ValueError, TypeError):
            return default

    @staticmethod
    def _safe_int(v, default=0):
        try:
            if v is None or (isinstance(v, str) and v.strip() == '') or pd.isna(v):
                return default
            return int(float(v))
        except (ValueError, TypeError):
            return default