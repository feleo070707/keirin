import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import pandas as pd
import numpy as np
import os
import re
import json
import threading
from datetime import datetime, timedelta

# --- ネット取得モジュール ---
try:
    from winticket_scraper import (
        fetch_day, fetch_day_parallel,
        fetch_entry, fetch_entry_day_parallel,
        ResultCache, VENUE_CODE, build_race_id,
        fetch_kaisai_venues, fetch_kaisai_day_label,
        format_narabi, flatten_line,
    )
    NET_FETCH_AVAILABLE = True
except ImportError:
    NET_FETCH_AVAILABLE = False
    print("[INFO] winticket_scraper.py が見つかりません。ネット取得機能は無効です。")

# --- レースカード画像化モジュール ---
try:
    from keirin_card import text_to_images, text_to_pdf
    CARD_IMAGE_AVAILABLE = True
except ImportError:
    CARD_IMAGE_AVAILABLE = False
    print("[INFO] keirin_card.py が見つかりません。カード画像出力は無効です。")

# --- 評価ロジック・DBモジュール ---
from keirin_analyzer_core import (
    CORRECTION_MAP, PACE_CORRECTION, HISTORY_WEIGHT, CIRCLE_NUM_MAP,
    DEFAULT_ABSOLUTE_WEIGHT, VENUE_TO_PREF,
    get_rank as _core_get_rank,
    classify_player_class as _core_classify_player,
    group_label as _core_group_label,
    blend_score,
    get_kyaku_profile as _core_get_kyaku_profile,
    compute_cumulative_chakusa as _core_compute_cumulative_chakusa,
    get_base_time as _core_get_base_time,
    calculate_pps as _core_calculate_pps,
    calculate_lp as _core_calculate_lp,
    calculate_fcp_distribution as _core_calculate_fcp_distribution,
    calculate_s_rate_distribution as _core_calculate_s_rate_distribution,
    parse_fcp_comment as _core_parse_fcp_comment,
    calculate_win_place_predictions as _core_calculate_win_place,
)
from keirin_db import RacerDB

# tkcalendar (DateEntry) - 任意の日付選択UI
try:
    from tkcalendar import DateEntry
    TKCALENDAR_AVAILABLE = True
except ImportError:
    TKCALENDAR_AVAILABLE = False
    print("[INFO] tkcalendar が見つかりません。pip install tkcalendar で有効化できます。")

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
except ImportError:
    TkinterDnD = None


class KeirinAnalyzerFinalLogic:
    def __init__(self, root):
        self.root = root
        self.root.title("競輪・脚力解析 (ネット取得対応版)")
        self.root.geometry("1300x950")

        self.df_results = None
        self.file_paths = set()
        self.scraped_data = None        # 追加:ネット取得データ
        self.place_name = "開催地"
        self.db_file = "racer_db.csv"
        self.db = RacerDB(self.db_file)  # 選手IDベースのDB

        # 解析済み開催の管理(プルダウンに「済」表示するため)
        self.processed_file = "processed_kaisai.json"
        self.processed_kaisai = self._load_processed()
        self._pending_kaisai_key = None  # 取得中の開催キー

        # =============================================
        # ネット取得セクション(新規)
        # =============================================
        if NET_FETCH_AVAILABLE:
            net_frame = ttk.LabelFrame(root, text="0. ネット取得 (WINTICKET)", padding=10)
            net_frame.pack(fill="x", padx=10, pady=5)

            today = datetime.now()
            self.venue_var = tk.StringVar(value="")
            self.venue_data = {}  # {表示文字列: {'name','code','day_label'}}

            ttk.Label(net_frame, text="日付:").pack(side="left")

            if TKCALENDAR_AVAILABLE:
                # カレンダー方式: 任意の日付を選択可能(未来日も可)
                self.date_entry = DateEntry(
                    net_frame, width=12, locale='ja_JP',
                    date_pattern='yyyy/MM/dd',
                    showweeknumbers=False,
                    maxdate=today.date() + timedelta(days=7),  # 1週間先まで
                    mindate=today.date() - timedelta(days=365),  # 1年前まで
                )
                self.date_entry.set_date(today.date())
                self.date_entry.pack(side="left", padx=2)
                self.date_entry.bind("<<DateEntrySelected>>", self._on_date_change)
                # 互換用ダミー(他コードが date_var を参照している場合のため)
                self.date_var = tk.StringVar()
                self.date_display_to_value = None
            else:
                # フォールバック: 過去22日プルダウン(従来形式)
                self.date_options = []
                self.date_display_to_value = {}
                wdays = ['月','火','水','木','金','土','日']
                for i in range(0, 22):
                    d = today - timedelta(days=i)
                    disp = f"{d.strftime('%Y-%m-%d')} ({wdays[d.weekday()]})"
                    self.date_options.append(disp)
                    self.date_display_to_value[disp] = d.strftime('%Y%m%d')
                self.date_var = tk.StringVar(value=self.date_options[0])
                self.date_combo = ttk.Combobox(
                    net_frame, textvariable=self.date_var,
                    values=self.date_options, width=18, state="readonly"
                )
                self.date_combo.pack(side="left", padx=2)
                self.date_combo.bind("<<ComboboxSelected>>", self._on_date_change)

            ttk.Label(net_frame, text="場:").pack(side="left", padx=(10, 0))
            self.venue_combo = ttk.Combobox(
                net_frame, textvariable=self.venue_var,
                values=[], width=14, state="readonly"
            )
            self.venue_combo.pack(side="left", padx=2)

            # 開催場の再取得ボタン(WINTICKETで出走表が後から公開された場合などに)
            self.refresh_venues_btn = ttk.Button(
                net_frame, text="🔄 更新",
                command=self.refresh_venues, width=6
            )
            self.refresh_venues_btn.pack(side="left", padx=2)

            self.fetch_btn = ttk.Button(net_frame, text="★ 結果取得 & 解析 ★",
                                         command=self.fetch_from_net)
            self.fetch_btn.pack(side="left", padx=10)

            # 出走表取得(初日朝など、結果が出る前にFLR(脚力評価)を確認したいとき)
            self.entries_btn = ttk.Button(net_frame, text="📋 出走表取得",
                                           command=self.fetch_entries)
            self.entries_btn.pack(side="left", padx=2)

            # 過去データ一括取り込み(指定日→今日まで一気に解析)
            self.backfill_btn = ttk.Button(net_frame, text="📅 さかのぼり取得",
                                            command=self.start_backfill)
            self.backfill_btn.pack(side="left", padx=2)

            self.progress = ttk.Progressbar(net_frame, length=180, mode='determinate')
            self.progress.pack(side="left", padx=5)

            self.status_label = ttk.Label(net_frame, text="日付を選択してください", foreground="gray")
            self.status_label.pack(side="left", padx=5)

            # 起動時に最新日付の場一覧を取得
            self.root.after(100, lambda: self._on_date_change(None))

        # =============================================
        # ファイル読み込みセクション(既存)
        # =============================================
        input_frame = ttk.LabelFrame(root, text="1. CSVファイルから読み込み", padding=10)
        input_frame.pack(fill="x", padx=10, pady=5)

        list_frame = ttk.Frame(input_frame)
        list_frame.pack(fill="x", expand=True)

        self.lb_files = tk.Listbox(list_frame, height=4, selectmode=tk.EXTENDED, bg="#f0f0f0")
        self.lb_files.pack(side="left", fill="x", expand=True)
        sb_files = ttk.Scrollbar(list_frame, orient="vertical", command=self.lb_files.yview)
        sb_files.pack(side="right", fill="y")
        self.lb_files.config(yscrollcommand=sb_files.set)

        if TkinterDnD:
            self.lb_files.drop_target_register(DND_FILES)
            self.lb_files.dnd_bind('<<Drop>>', self.drop_files)
        else:
            self.lb_files.insert(tk.END, "※ tkinterdnd2 が未インストールのためDnD機能は無効です")

        btn_frame = ttk.Frame(input_frame)
        btn_frame.pack(fill="x", pady=5)
        ttk.Button(btn_frame, text="ファイル選択", command=self.load_csv_dialog).pack(side="left")
        ttk.Button(btn_frame, text="リストクリア", command=self.clear_files).pack(side="right")

        # バンク
        setting_frame = ttk.Frame(root)
        setting_frame.pack(fill="x", padx=10)
        bank_frame = ttk.LabelFrame(setting_frame, text="2. バンク周長", padding=5)
        bank_frame.pack(side="left", fill="y", padx=5)
        self.bank_var = tk.StringVar(value="400")
        ttk.Radiobutton(bank_frame, text="333m", variable=self.bank_var, value="333").pack(side="left", padx=5)
        ttk.Radiobutton(bank_frame, text="400m", variable=self.bank_var, value="400").pack(side="left", padx=5)
        ttk.Radiobutton(bank_frame, text="500m", variable=self.bank_var, value="500").pack(side="left", padx=5)

        # ライン
        line_frame = ttk.LabelFrame(root, text="3. ライン並び入力 (ネット取得時は自動入力)", padding=10)
        line_frame.pack(fill="x", padx=10, pady=5)
        self.txt_line_info = tk.Text(line_frame, height=4, width=100, font=("Meiryo", 10))
        self.txt_line_info.pack(fill="x", pady=5)

        btn_box = ttk.Frame(line_frame)
        btn_box.pack(fill="x")
        ttk.Button(btn_box, text="入力例", command=self.set_sample_template).pack(side="left")
        ttk.Button(btn_box, text="★ CSVモード:解析実行 ★",
                   command=self.run_analysis).pack(side="right", padx=20, ipadx=20)

        # 結果表示
        result_frame = ttk.LabelFrame(root, text="4. 解析結果 (前回評価との比較)", padding=10)
        result_frame.pack(fill="both", expand=True, padx=10, pady=5)

        cols = ("Race", "Car", "Name", "FCP", "PPS", "Rank", "PrevRank", "RawTime", "LinePos", "PaceAdj", "CorTime", "Diff")
        self.tree = ttk.Treeview(result_frame, columns=cols, show="headings", height=15)

        self.tree.heading("Race", text="R"); self.tree.column("Race", width=30, anchor="center")
        self.tree.heading("Car", text="車番"); self.tree.column("Car", width=30, anchor="center")
        self.tree.heading("Name", text="選手名"); self.tree.column("Name", width=100)
        self.tree.heading("FCP", text="FCP"); self.tree.column("FCP", width=55, anchor="center")
        self.tree.heading("PPS", text="PPS"); self.tree.column("PPS", width=45, anchor="center")
        self.tree.heading("Rank", text="新FLR"); self.tree.column("Rank", width=50, anchor="center")
        self.tree.heading("PrevRank", text="前FLR"); self.tree.column("PrevRank", width=50, anchor="center")
        self.tree.heading("RawTime", text="上がり"); self.tree.column("RawTime", width=50, anchor="center")
        self.tree.heading("LinePos", text="位置"); self.tree.column("LinePos", width=80, anchor="center")
        self.tree.heading("PaceAdj", text="補正"); self.tree.column("PaceAdj", width=50, anchor="center")
        self.tree.heading("CorTime", text="最終値"); self.tree.column("CorTime", width=50, anchor="center")
        self.tree.heading("Diff", text="指数"); self.tree.column("Diff", width=50, anchor="center")

        scrollbar = ttk.Scrollbar(result_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscroll=scrollbar.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        self.tree.tag_configure('rank_S', background='#ff3333', foreground='white')
        self.tree.tag_configure('rank_A', background='#ffcccc')
        self.tree.tag_configure('rank_C', background='#eeeeee')
        self.tree.tag_configure('rank_DNQ', background='#333333', foreground='white')

        bottom_frame = ttk.Frame(root)
        bottom_frame.pack(fill="x", padx=10, pady=5)
        ttk.Button(bottom_frame, text="結果をCSV保存", command=self.save_csv).pack(side="left")
        ttk.Button(bottom_frame, text="DBリセット", command=self.reset_db).pack(side="left", padx=10)
        ttk.Button(bottom_frame, text="🗂 キャッシュ管理",
                   command=self.open_cache_manager).pack(side="left", padx=2)
        btn_copy = tk.Button(bottom_frame, text="📋 テキスト形式で一括コピー (見出し付)",
                             bg="#ddddff", font=("Meiryo", 10, "bold"),
                             command=self.copy_to_clipboard)
        btn_copy.pack(side="right", ipadx=10)

    # ============================================================
    # ネット取得 (新規)
    # ============================================================
    def _get_selected_date(self) -> str:
        """
        選択中の日付を YYYYMMDD 形式の文字列で返す。
        DateEntry / Combobox どちらの形式でも動く。
        失敗時は空文字。
        """
        if TKCALENDAR_AVAILABLE and hasattr(self, 'date_entry'):
            try:
                d = self.date_entry.get_date()
                return d.strftime('%Y%m%d')
            except Exception:
                return ''
        # フォールバック: Combobox
        disp = self.date_var.get()
        return self.date_display_to_value.get(disp, '') if self.date_display_to_value else ''

    def _on_date_change(self, event=None):
        """日付選択時:その日の開催場を取得して場プルダウンを更新"""
        date = self._get_selected_date()
        if not date:
            return
        self.status_label.config(text="開催場確認中...", foreground="orange")
        self.venue_combo['values'] = []
        self.venue_var.set("")
        threading.Thread(target=self._fetch_venues_worker, args=(date,), daemon=True).start()

    def refresh_venues(self):
        """🔄 更新ボタン: 開催場リストを WINTICKET から再取得する。

        アプリを開きっぱなしの場合、WINTICKETで後から公開された会場(発走時刻未確定の
        会場が確定するなど)が反映されない。このボタンを押すと:
          1. winticket_scraper の discovery キャッシュを破棄
          2. 現在選択中の日付で再度開催場を取得
          3. 場プルダウンを更新
        """
        date = self._get_selected_date()
        if not date:
            self.status_label.config(text="日付が選択されていません", foreground="red")
            return
        # discovery のメモリキャッシュをクリア(同一セッション内の再取得を強制するため)
        try:
            from winticket_scraper import _resolver
            if hasattr(_resolver, '_discovery_cache'):
                _resolver._discovery_cache.clear()
        except Exception as e:
            print(f"[WARN] キャッシュクリア失敗: {e}")
        self.status_label.config(text="開催場リストを更新中...", foreground="orange")
        # 場プルダウンは選択を保持して更新するため、リストだけ取り直す
        threading.Thread(
            target=self._refresh_venues_worker,
            args=(date,),
            daemon=True
        ).start()

    def _refresh_venues_worker(self, date):
        """🔄 更新ボタン用ワーカー: 現在の選択を保ったまま再取得する"""
        venues = fetch_kaisai_venues(date)
        # 選択保持で更新
        self.root.after(
            0,
            lambda: self._set_venue_options(venues, date, preserve_selection=True)
        )
        # 完了メッセージ
        self.root.after(
            500,
            lambda: self.status_label.config(
                text=f"{date} の開催場リストを更新しました ({len(venues)}会場)",
                foreground="green"
            )
        )

    def _fetch_venues_worker(self, date):
        venues = fetch_kaisai_venues(date)
        self.root.after(0, lambda: self._set_venue_options(venues, date))

    def _set_venue_options(self, venues, date, preserve_selection=False):
        if not venues:
            self.venue_combo['values'] = []
            self.venue_var.set("")
            self.status_label.config(text=f"{date} は開催無し", foreground="gray")
            return

        # 既存選択(処理済みマーク更新時に復元するため)
        prev_label = self.venue_var.get() if preserve_selection else None
        prev_venue_name = None
        if prev_label and prev_label in self.venue_data:
            prev_venue_name = self.venue_data[prev_label].get('name')

        # 表示形式: "大宮(初日)" / 解析済みなら "大宮(初日) [済]"
        options = []
        self.venue_data = {}
        for v in venues:
            base = f"{v['name']}({v['day_label']})" if v['day_label'] else v['name']
            key = self._make_kaisai_key(date, v['name'])
            label = f"{base} [済]" if key in self.processed_kaisai else base
            options.append(label)
            self.venue_data[label] = v

        self.venue_combo['values'] = options

        # 選択を可能なら復元
        restored = False
        if prev_venue_name:
            for opt in options:
                if self.venue_data[opt]['name'] == prev_venue_name:
                    self.venue_var.set(opt)
                    restored = True
                    break
        if not restored:
            self.venue_var.set(options[0])

        self.status_label.config(text=f"{len(venues)}場開催中", foreground="green")

    def _get_selected_venue_info(self):
        """場プルダウンの選択値から {name,code,day_label} を取得"""
        label = self.venue_var.get()
        return self.venue_data.get(label, None)

    def fetch_from_net(self):
        """ボタン押下→バックグラウンドで取得→自動解析"""
        date = self._get_selected_date()
        venue_info = self._get_selected_venue_info()

        if not date or not venue_info:
            messagebox.showerror("入力エラー", "日付・場を選択してください")
            return

        # 解析完了時に「済」記録するためのキーを保存
        self._pending_kaisai_key = self._make_kaisai_key(date, venue_info['name'])

        self.fetch_btn.config(state="disabled")
        self.entries_btn.config(state="disabled")
        self.backfill_btn.config(state="disabled")
        self.progress['value'] = 0
        self.status_label.config(text="取得中...", foreground="orange")

        threading.Thread(target=self._fetch_worker,
                         args=(date, venue_info['name']), daemon=True).start()

    # ====================================================================
    # 過去データバックフィル — 指定日から今日まで一括取得・解析
    # ====================================================================
    def start_backfill(self):
        """バックフィル開始: 開始日・終了日選択ダイアログを表示"""
        dlg = tk.Toplevel(self.root)
        dlg.title("過去データ取り込み")
        dlg.geometry("440x290")
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.resizable(False, False)

        msg = ("開始日 〜 終了日 を選んでください。\n"
               "指定期間内の全開催を古い順に順次解析します。\n"
               "(既に「済」の開催はスキップ)\n"
               "※ 当日まだ全レース終了していない開催は、評価漏れが発生する\n"
               "    可能性があるため、終了日は前日までを推奨します。")
        ttk.Label(dlg, text=msg, justify="left").pack(pady=10, padx=10)

        today = datetime.now()
        yesterday = today - timedelta(days=1)

        # 開始日・終了日入力
        start_getter = None
        end_getter = None

        if TKCALENDAR_AVAILABLE:
            # カレンダー方式
            frm1 = ttk.Frame(dlg)
            frm1.pack(pady=3)
            ttk.Label(frm1, text="開始日:", width=8).pack(side="left", padx=5)
            de_start = DateEntry(
                frm1, width=12, locale='ja_JP',
                date_pattern='yyyy/MM/dd', showweeknumbers=False,
                maxdate=today.date(),
                mindate=today.date() - timedelta(days=365),
            )
            de_start.set_date((today - timedelta(days=7)).date())
            de_start.pack(side="left", padx=5)

            frm2 = ttk.Frame(dlg)
            frm2.pack(pady=3)
            ttk.Label(frm2, text="終了日:", width=8).pack(side="left", padx=5)
            de_end = DateEntry(
                frm2, width=12, locale='ja_JP',
                date_pattern='yyyy/MM/dd', showweeknumbers=False,
                maxdate=today.date(),
                mindate=today.date() - timedelta(days=365),
            )
            de_end.set_date(yesterday.date())  # デフォルトは前日
            de_end.pack(side="left", padx=5)

            def start_getter():
                try: return de_start.get_date().strftime('%Y%m%d')
                except Exception: return None

            def end_getter():
                try: return de_end.get_date().strftime('%Y%m%d')
                except Exception: return None
        else:
            # フォールバック: プルダウン (過去90日)
            options = []
            value_map = {}
            wdays = ['月', '火', '水', '木', '金', '土', '日']
            for i in range(0, 90):
                d = today - timedelta(days=i)
                disp = f"{d.strftime('%Y-%m-%d')} ({wdays[d.weekday()]})"
                options.append(disp)
                value_map[disp] = d.strftime('%Y%m%d')

            frm1 = ttk.Frame(dlg)
            frm1.pack(pady=3)
            ttk.Label(frm1, text="開始日:", width=8).pack(side="left", padx=5)
            var_start = tk.StringVar(value=options[7])  # 1週間前
            combo_start = ttk.Combobox(frm1, textvariable=var_start, values=options,
                                         width=22, state='readonly')
            combo_start.pack(side="left", padx=5)

            frm2 = ttk.Frame(dlg)
            frm2.pack(pady=3)
            ttk.Label(frm2, text="終了日:", width=8).pack(side="left", padx=5)
            var_end = tk.StringVar(value=options[1])  # 前日
            combo_end = ttk.Combobox(frm2, textvariable=var_end, values=options,
                                       width=22, state='readonly')
            combo_end.pack(side="left", padx=5)

            def start_getter(): return value_map.get(var_start.get())
            def end_getter(): return value_map.get(var_end.get())

        # 注意書き
        warn = "※ 取得時間: 1日あたり数十秒~数分。処理中は他の操作はできません。"
        ttk.Label(dlg, text=warn, foreground="gray", justify="left").pack(pady=8, padx=10)

        btn_frame = ttk.Frame(dlg)
        btn_frame.pack(pady=10)

        def on_ok():
            sd = start_getter()
            ed = end_getter()
            if not sd or not ed:
                messagebox.showerror("入力エラー", "日付を選択してください", parent=dlg)
                return
            if sd > ed:
                messagebox.showerror("入力エラー",
                                     "開始日は終了日以前を指定してください",
                                     parent=dlg)
                return
            dlg.destroy()
            self._launch_backfill(sd, ed)

        ttk.Button(btn_frame, text="開始", command=on_ok).pack(side="left", padx=5)
        ttk.Button(btn_frame, text="キャンセル", command=dlg.destroy).pack(side="left", padx=5)

    def _launch_backfill(self, start_date, end_date):
        """バックフィル処理を起動"""
        # 操作ブロック
        self.fetch_btn.config(state="disabled")
        self.entries_btn.config(state="disabled")
        self.backfill_btn.config(state="disabled")

        # 進捗ウィンドウ
        self.bf_window = tk.Toplevel(self.root)
        self.bf_window.title("バックフィル処理中")
        self.bf_window.geometry("700x500")
        self.bf_window.protocol("WM_DELETE_WINDOW", lambda: None)  # 閉じるボタン無効

        # 上部: 全体進捗
        top = ttk.Frame(self.bf_window)
        top.pack(fill="x", padx=10, pady=5)
        self.bf_status = ttk.Label(top, text="準備中…", font=("MS Gothic", 11, "bold"))
        self.bf_status.pack(side="left")

        # 進捗バー
        self.bf_progress = ttk.Progressbar(self.bf_window, length=680, mode='determinate')
        self.bf_progress.pack(padx=10, pady=2)

        # ログ表示
        log_frame = ttk.Frame(self.bf_window)
        log_frame.pack(fill="both", expand=True, padx=10, pady=5)
        self.bf_log = tk.Text(log_frame, font=("Consolas", 9), wrap="none",
                               state="disabled")
        scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.bf_log.yview)
        self.bf_log.configure(yscrollcommand=scroll.set)
        self.bf_log.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        # ボタン
        btn = ttk.Frame(self.bf_window)
        btn.pack(fill="x", padx=10, pady=5)
        self._bf_cancel = False
        self.bf_cancel_btn = ttk.Button(btn, text="キャンセル",
                                          command=self._request_backfill_cancel)
        self.bf_cancel_btn.pack(side="right")

        self.bf_close_btn = ttk.Button(btn, text="閉じる",
                                         command=self._close_backfill_window,
                                         state="disabled")
        self.bf_close_btn.pack(side="right", padx=5)

        # スレッド開始
        threading.Thread(target=self._backfill_worker,
                         args=(start_date, end_date), daemon=True).start()

    def _request_backfill_cancel(self):
        """キャンセル要求"""
        self._bf_cancel = True
        self._bf_log_append("[キャンセル要求] 現在の開催が終わり次第停止します...")
        self.bf_cancel_btn.config(state="disabled")

    def _close_backfill_window(self):
        """進捗ウィンドウを閉じる"""
        try:
            self.bf_window.destroy()
        except Exception:
            pass

    def _bf_log_append(self, msg):
        """進捗ログに追記(スレッドセーフ)"""
        def _do():
            try:
                self.bf_log.config(state="normal")
                self.bf_log.insert("end", msg + "\n")
                self.bf_log.see("end")
                self.bf_log.config(state="disabled")
            except Exception:
                pass
        self.root.after(0, _do)

    def _bf_set_status(self, text, fg="black"):
        def _do():
            try:
                self.bf_status.config(text=text, foreground=fg)
            except Exception:
                pass
        self.root.after(0, _do)

    def _bf_set_progress(self, value, maximum=None):
        def _do():
            try:
                if maximum is not None:
                    self.bf_progress.config(maximum=maximum)
                self.bf_progress.config(value=value)
            except Exception:
                pass
        self.root.after(0, _do)

    def _backfill_worker(self, start_date, end_date):
        """別スレッドで一括処理 (古い順)"""
        try:
            # 日付リスト生成 (古い順、end_date まで)
            sd = datetime.strptime(start_date, '%Y%m%d')
            ed = datetime.strptime(end_date, '%Y%m%d')
            date_list = []
            d = sd
            while d.date() <= ed.date():
                date_list.append(d.strftime('%Y%m%d'))
                d += timedelta(days=1)

            total = len(date_list)
            self._bf_log_append(f"=== {date_list[0]} ~ {date_list[-1]} の {total}日間 を処理 ===")
            self._bf_set_progress(0, total)

            cache = ResultCache("keirin_results.db")
            done_count = 0
            skip_count = 0

            for day_idx, date in enumerate(date_list):
                if self._bf_cancel:
                    self._bf_log_append("[キャンセル] 処理を中止しました")
                    break

                self._bf_set_status(f"{day_idx+1}/{total} 日目 ({date})", "blue")
                self._bf_log_append(f"\n--- {date} ---")

                # 開催場一覧
                try:
                    venues = fetch_kaisai_venues(date)
                except Exception as e:
                    self._bf_log_append(f"  開催場取得失敗: {e}")
                    self._bf_set_progress(day_idx + 1)
                    continue

                if not venues:
                    self._bf_log_append("  (開催無し)")
                    self._bf_set_progress(day_idx + 1)
                    continue

                self._bf_log_append(f"  開催場: {', '.join(v['name'] for v in venues)}")

                for v in venues:
                    if self._bf_cancel:
                        break
                    vname = v['name']
                    key = self._make_kaisai_key(date, vname)

                    if key in self.processed_kaisai:
                        self._bf_log_append(f"  [skip] {vname} (済)")
                        skip_count += 1
                        continue

                    # データ取得 (並列)
                    self._bf_log_append(f"  [取得] {vname}")
                    try:
                        def _prog(c, t, vname=vname):
                            self._bf_set_status(
                                f"{day_idx+1}/{total} 日目 - {vname} ({c}/{t}R)", "blue")
                        day_data = fetch_day_parallel(
                            date, vname, cache=cache,
                            max_workers=2, sleep=0.5,
                            progress_cb=_prog)
                    except Exception as e:
                        self._bf_log_append(f"    取得エラー: {e}")
                        continue

                    if not day_data:
                        self._bf_log_append(f"    (データなし)")
                        continue

                    # GUIスレッドで解析 — 解析対象日(date)を明示的に渡す
                    # これによりGUIで選択中の日付ではなく、backfill中のレース日付が使われる
                    self._bf_log_append(f"    解析中... ({len(day_data)}R)")
                    self._run_analysis_sync(day_data, vname, analysis_date=date)

                    # 処理済みマーク
                    self.processed_kaisai.add(key)
                    self._save_processed()
                    self.root.after(0, self._refresh_venue_pulldown_marks)
                    done_count += 1
                    self._bf_log_append(f"    解析完了 ({len(day_data)}R)")

                self._bf_set_progress(day_idx + 1)

            # 完了
            if self._bf_cancel:
                self._bf_set_status(
                    f"中止 (完了 {done_count}場 / スキップ {skip_count}場)", "orange")
            else:
                self._bf_set_status(
                    f"全処理完了 (完了 {done_count}場 / スキップ {skip_count}場)", "green")
            self._bf_log_append(f"\n=== 終了 (完了 {done_count}場 / スキップ {skip_count}場) ===")
        except Exception as e:
            import traceback
            traceback.print_exc()
            self._bf_log_append(f"[FATAL] {e}")
            self._bf_set_status(f"エラー: {e}", "red")
        finally:
            # GUIスレッドで後片付け
            def _cleanup():
                self.fetch_btn.config(state="normal")
                self.entries_btn.config(state="normal")
                self.backfill_btn.config(state="normal")
                try:
                    self.bf_cancel_btn.config(state="disabled")
                    self.bf_close_btn.config(state="normal")
                except Exception:
                    pass
            self.root.after(0, _cleanup)

    def _run_analysis_sync(self, day_data, venue, analysis_date=None):
        """別スレッドからGUIスレッドに解析を依頼し、完了を待つ

        Args:
            day_data: 1日分のスクレイピング結果
            venue: 場名
            analysis_date: 解析対象日付 (YYYYMMDD)。バックフィルで重要。
        """
        done = threading.Event()

        def _do():
            try:
                self.scraped_data = day_data
                self.place_name = venue
                first = next(iter(day_data.values()))
                bank = first['race_info'].get('bank_m')
                if bank in [333, 400, 500]:
                    self.bank_var.set(str(bank))
                line_text = self._format_lines_to_text(day_data)
                self.txt_line_info.delete("1.0", tk.END)
                self.txt_line_info.insert("1.0", line_text)
                # 解析対象日付を明示的に渡すことで、GUI選択中の日付ではなく
                # バックフィル中のレース日付を使用できる
                self.run_analysis(silent=True, analysis_date=analysis_date)
            except Exception as e:
                print(f"[WARN] sync解析エラー: {e}")
            finally:
                done.set()

        self.root.after(0, _do)
        done.wait(timeout=120)  # 2分タイムアウト

    def fetch_entries(self):
        """出走表取得ボタン押下"""
        date = self._get_selected_date()
        venue_info = self._get_selected_venue_info()

        if not date or not venue_info:
            messagebox.showerror("入力エラー", "日付・場を選択してください")
            return

        self.fetch_btn.config(state="disabled")
        self.entries_btn.config(state="disabled")
        self.backfill_btn.config(state="disabled")
        self.progress['value'] = 0
        self.progress['maximum'] = 12
        self.status_label.config(text=f"{venue_info['name']} 出走表取得中...",
                                 foreground="blue")

        threading.Thread(target=self._entries_worker,
                         args=(date, venue_info['name']), daemon=True).start()

    def _entries_worker(self, date, venue):
        """別スレッドで出走表を並列取得"""
        try:
            def _prog(completed, total):
                self.root.after(0,
                    lambda c=completed: self.progress.config(value=c))

            results = fetch_entry_day_parallel(
                date, venue, races=range(1, 13),
                sleep=0.5, max_workers=2,
                progress_cb=_prog)

            self.root.after(0, lambda: self._show_entries(date, venue, results))
        except Exception as e:
            err_msg = str(e)
            self.root.after(0,
                lambda m=err_msg: messagebox.showerror("エラー", f"取得失敗: {m}"))
            self.root.after(0,
                lambda: self.status_label.config(text="取得失敗", foreground="red"))
        finally:
            self.root.after(0, lambda: self.fetch_btn.config(state="normal"))
            self.root.after(0, lambda: self.entries_btn.config(state="normal"))
            self.root.after(0, lambda: self.backfill_btn.config(state="normal"))

    def _show_entries(self, date, venue, results):
        """取得結果を別ウィンドウに表示"""
        if not results:
            messagebox.showinfo("結果", "出走表が取得できませんでした\n"
                                       "(レース未公開 or サーバーエラー)")
            self.status_label.config(text="出走表なし", foreground="orange")
            return

        self.status_label.config(text=f"{len(results)}R 出走表取得完了",
                                 foreground="green")

        # ── 脚質プロファイル(KSP)を全選手についてその場で計算 ──
        # 出走表ページの動的データ(決まり手別・H回数)から毎回算出する
        # → DBには保存せず、表示用にplayers辞書のみに格納
        for r, d in results.items():
            df_raw = d.get('result')
            if df_raw is None or df_raw.empty:
                continue
            for _, row in df_raw.iterrows():
                player_id = str(row.get('選手ID', '')).strip()
                if not player_id:
                    continue
                # 脚質プロファイル算出 (隣接ルール+両考慮)
                kyaku_input = {
                    'H回数':  row.get('H回数'),
                    '逃回数': row.get('逃回数'),
                    '捲回数': row.get('捲回数'),
                    '差回数': row.get('差回数'),
                    'マ回数': row.get('マ回数'),
                    '脚質':   row.get('脚質', ''),  # "両"判定用
                }
                kyaku = _core_get_kyaku_profile(kyaku_input)
                # players リストにのみ反映 (DBには保存しない、毎回再計算する)
                for p in d.get('players', []):
                    if str(p.get('player_id', '')) == player_id:
                        p['kyaku_profile'] = kyaku
                        break

        win = tk.Toplevel(self.root)
        win.title(f"出走表 — {date} {venue}")
        win.geometry("700x900")

        # スクロール可能なテキスト領域
        frame = ttk.Frame(win)
        frame.pack(fill="both", expand=True, padx=10, pady=10)

        text = tk.Text(frame, font=("MS Gothic", 11), wrap="none")
        yscroll = ttk.Scrollbar(frame, orient="vertical", command=text.yview)
        xscroll = ttk.Scrollbar(frame, orient="horizontal", command=text.xview)
        text.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)

        text.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)

        # 強調用タグ設定
        text.tag_configure("header", font=("MS Gothic", 12, "bold"),
                          foreground="navy")
        text.tag_configure("narabi", font=("MS Gothic", 11, "bold"),
                          foreground="darkred")
        text.tag_configure("rank_S", foreground="red", font=("MS Gothic", 11, "bold"))
        text.tag_configure("rank_A", foreground="darkorange",
                          font=("MS Gothic", 11, "bold"))
        text.tag_configure("rank_B", foreground="darkgreen")
        text.tag_configure("rank_C", foreground="gray")
        text.tag_configure("rank_none", foreground="lightgray")
        text.tag_configure("rank_fall", foreground="darkred")

        # コンテンツ生成
        content_lines = []  # コピー用にプレーンテキスト保存

        for r in sorted(results.keys()):
            d = results[r]
            info = d.get('race_info', {})
            race_class = info.get('class', '?')
            distance = info.get('distance_m')
            bank = info.get('bank_m')
            race_name = info.get('race_name', '')
            grade = info.get('grade', '')
            start_time = info.get('start_time', '')
            close_time = info.get('close_time', '')

            # ヘッダー行1: 「函館 1R 五稜郭杯争奪戦 G3 S級選抜」
            #   表示用はスペース区切り、コピー用はタブ区切り(Excel貼り付け用)
            line1_parts = [f"{venue} {r}R"]
            if race_name:
                line1_parts.append(race_name)
            if grade:
                line1_parts.append(grade)
            line1_parts.append(race_class)
            header_line1_disp = "  ".join(line1_parts)
            header_line1_copy = "\t".join(line1_parts)
            content_lines.append(header_line1_copy)
            text.insert("end", header_line1_disp + "\n", "header")

            # ヘッダー行2: 「(2025m / 400mバンク) 発走 15:25 締切 15:20」
            line2_parts_disp = []
            line2_parts_copy = []
            if distance and bank:
                tag = f"({distance}m / {bank}mバンク)"
                line2_parts_disp.append(tag)
                line2_parts_copy.append(tag)
            if start_time:
                line2_parts_disp.append(f"発走 {start_time}")
                line2_parts_copy.append(f"発走 {start_time}")
            if close_time:
                line2_parts_disp.append(f"締切 {close_time}")
                line2_parts_copy.append(f"締切 {close_time}")
            if line2_parts_disp:
                header_line2_disp = "  ".join(line2_parts_disp)
                header_line2_copy = "\t".join(line2_parts_copy)
                content_lines.append(header_line2_copy)
                text.insert("end", header_line2_disp + "\n", "header")

            # 並び (例: 14/52/37/6 or 競り対応 2(43)(67)/51)
            # 表示用はスペース区切り、コピー用はタブ区切り(Excel貼り付け用)
            lines = d.get('lines', [])
            # 欠車選手をライン並びから削除
            scratched_cars = {int(p['car_no']) for p in d.get('players', [])
                              if p.get('scratched', False)}
            if lines and scratched_cars:
                lines = self._exclude_cars_from_lines(lines, scratched_cars)
            if lines:
                narabi_str = format_narabi(lines)
            else:
                narabi_str = "(取得不可)"
            narabi_text_disp = f"ライン並び {narabi_str}"
            narabi_text_copy = f"ライン並び\t{narabi_str}"
            content_lines.append(narabi_text_copy)
            text.insert("end", narabi_text_disp + "\n", "narabi")

            content_lines.append("")
            text.insert("end", "\n")

            # 選手リスト + 脚質 + S率 + FCP + 勝率 + 3連対率 + PPS + FLR(脚力評価)
            # 表示順: 車番 / 選手名 / 脚質 / S率 / FCP / 勝率 / 3連対率 / PPS / FLR
            header_row_disp = "車番  選手名             脚質    S率     FCP     勝率   3連対率   PPS    FLR"
            header_row_copy = "車番\t選手名\t脚質\tS率\tFCP\t勝率\t3連対率\tPPS\tFLR"
            content_lines.append(header_row_copy)
            text.insert("end", header_row_disp + "\n")

            # ── FCP 計算: レース内全選手から(欠車選手は除外) ──
            fcp_by_car = self._compute_fcp_by_car_for_race(d)
            # ── 勝率/3連対率 計算: 同じく欠車除外 ──
            winplace_by_car = self._compute_winplace_by_car_for_race(d)
            # ── S率 計算: レース内全選手から ──
            s_rate_by_car = self._compute_s_rate_by_car_for_race(d)

            for p in sorted(d.get('players', []), key=lambda x: x['car_no']):
                car = p['car_no']
                name = p['name']
                pid = p.get('player_id', '')
                is_scratched = bool(p.get('scratched', False))

                # 欠車選手は車番"欠"表示、他カラムは全て "-"
                if is_scratched:
                    car_disp = "欠"  # WINTICKET 表記に合わせる
                    rank = '-'
                    kyaku = '-'
                    pps_str = '-'
                    s_rate_str = '-'
                    fcp_str = '-'
                    win_str = '-'
                    place_str = '-'
                    name_padded  = name.ljust(8, '　')[:8]
                    kyaku_padded = kyaku.ljust(2, '　')[:2]
                    s_rate_padded = s_rate_str.rjust(5, ' ')
                    fcp_padded   = fcp_str.rjust(6, ' ')
                    win_padded   = win_str.rjust(5, ' ')
                    place_padded = place_str.rjust(6, ' ')
                    pps_padded   = pps_str.rjust(5, ' ')
                    # コピー用 タブ区切り
                    content_lines.append(f"{car_disp}\t{name}\t{kyaku}\t{s_rate_str}\t{fcp_str}\t{win_str}\t{place_str}\t{pps_str}\t{rank}")
                    # 表示用 (rank_fall タグで赤系着色を流用、車番もグレーアウト感を出す)
                    text.insert("end", f" {car_disp}    {name_padded}    {kyaku_padded}   {s_rate_padded}  {fcp_padded}  {win_padded}  {place_padded}   {pps_padded}    ")
                    text.insert("end", f"{rank}\n", "rank_fall")
                    continue

                # DBから前評価を引く: ID優先、フォールバックで名前
                # 前走で落車していて、まだ次走で評価更新されていない場合は「落車」表示
                if self.db.has_recent_fall(player_id=pid, name=name):
                    rank = '落車'
                else:
                    score = self.db.get_score(player_id=pid, name=name)
                    if score is not None:
                        rank = self.get_rank(score)
                    else:
                        rank = '-'

                # 脚質
                kyaku = p.get('kyaku_profile', '-') or '-'

                # PPS算出
                pps_val = _core_calculate_pps(
                    score=p.get('score'),
                    kyu_grade=p.get('class'),
                    nige=p.get('nige_count'), makuri=p.get('makuri_count'),
                    sashi=p.get('sashi_count'),
                    rank1=p.get('rank1'), rank2=p.get('rank2'),
                    rank3=p.get('rank3'), rank_out=p.get('rank_out'),
                    win_rate=p.get('win_rate'),
                    ren2_rate=p.get('ren2_rate'), ren3_rate=p.get('ren3_rate'),
                )
                pps_str = str(pps_val) if pps_val is not None else "-"
                # S率 値(全選手対象、レース内合計100%)
                s_rate_val = s_rate_by_car.get(car)
                s_rate_str = f"{s_rate_val:.1f}%" if s_rate_val is not None else "-"
                # FCP 値(ライン先頭・単騎のみ、それ以外は "-")
                fcp_str = fcp_by_car.get(car, "-")
                # 勝率・3連対率
                wp = winplace_by_car.get(car, {})
                win_str   = wp.get('win_pred', '-')
                place_str = wp.get('place_pred', '-')

                # 名前は等幅フォントでも全角混在で揃わないので、文字数調整で揃える
                name_padded  = name.ljust(8, '　')[:8]
                # 脚質は最大2文字、半角スペース埋め
                kyaku_padded = kyaku.ljust(2, '　')[:2]
                # S率 は5文字幅(例: "23.3%", "  -")
                s_rate_padded = s_rate_str.rjust(5, ' ')
                # FCP は6文字幅(例: " 40.0%", "    -")
                fcp_padded   = fcp_str.rjust(6, ' ')
                # 勝率は5文字(例 "20.5%", "  -")
                win_padded   = win_str.rjust(5, ' ')
                # 3連対率は6文字(例 " 45.2%", "    -")
                place_padded = place_str.rjust(6, ' ')
                # PPS は5文字幅
                pps_padded   = pps_str.rjust(5, ' ')

                # ランクごとにタグを切り替え
                if rank == '落車':
                    rank_tag = "rank_fall"
                elif rank.startswith('S'):
                    rank_tag = "rank_S"
                elif rank.startswith('A'):
                    rank_tag = "rank_A"
                elif rank.startswith('B'):
                    rank_tag = "rank_B"
                elif rank.startswith('C'):
                    rank_tag = "rank_C"
                else:
                    rank_tag = "rank_none"

                # コピー用はタブ区切り
                content_lines.append(f"{car}\t{name}\t{kyaku}\t{s_rate_str}\t{fcp_str}\t{win_str}\t{place_str}\t{pps_str}\t{rank}")

                # 表示用: 車番 / 選手名 / 脚質 / S率 / FCP / 勝率 / 3連対率 / PPS / FLR(色付き)
                text.insert("end", f" {car}    {name_padded}    {kyaku_padded}   {s_rate_padded}  {fcp_padded}  {win_padded}  {place_padded}   {pps_padded}    ")
                text.insert("end", f"{rank}\n", rank_tag)

            content_lines.append("")
            content_lines.append("")
            text.insert("end", "\n\n")

        text.config(state="disabled")  # readonly

        # ボタン領域
        btn_frame = ttk.Frame(win)
        btn_frame.pack(fill="x", padx=10, pady=5)

        def copy_all():
            win.clipboard_clear()
            win.clipboard_append("\n".join(content_lines))
            messagebox.showinfo("コピー", "クリップボードにコピーしました",
                              parent=win)

        # 画像化用テキスト生成 (新2行ヘッダー形式 - 大会名/グレード/発走/締切を含む)
        def _build_card_text():
            """keirin_card.parse_races() が解釈できるテキストを生成。
            形式:
              [場名] [R番]\t[大会名]\t[グレード]\t[クラス]
              ([距離]m / [バンク]mバンク)\t発走 HH:MM\t締切 HH:MM
              ライン並び\t[並び文字列]
              車番\t選手名\tFLR(脚力評価)
              ...
            """
            lines = []
            for r in sorted(results.keys()):
                d = results[r]
                info = d.get('race_info', {})
                race_class = info.get('class', '?')
                distance = info.get('distance_m') or 0
                bank = info.get('bank_m') or 0
                race_name = info.get('race_name', '')
                grade = info.get('grade', '')
                start_time = info.get('start_time', '')
                close_time = info.get('close_time', '')

                # 1行目: [場名 R番]\t[大会名]\t[グレード]\t[クラス]
                line1 = [f"{venue} {r}R"]
                if race_name:
                    line1.append(race_name)
                if grade:
                    line1.append(grade)
                line1.append(race_class)
                lines.append("\t".join(line1))

                # 2行目: (距離m / バンクmバンク)\t発走 HH:MM\t締切 HH:MM
                line2 = []
                if distance and bank:
                    line2.append(f"({distance}m / {bank}mバンク)")
                if start_time:
                    line2.append(f"発走 {start_time}")
                if close_time:
                    line2.append(f"締切 {close_time}")
                if line2:
                    lines.append("\t".join(line2))

                # ライン並び(欠車選手を除外)
                narabi_list = d.get('lines', [])
                scratched_cars = {int(p['car_no']) for p in d.get('players', [])
                                  if p.get('scratched', False)}
                if narabi_list and scratched_cars:
                    narabi_list = self._exclude_cars_from_lines(narabi_list, scratched_cars)
                narabi_str = format_narabi(narabi_list) if narabi_list else "(取得不可)"
                lines.append(f"ライン並び\t{narabi_str}")

                # 選手リスト (県/階級/年齢/期 → 脚質 → S率 → FCP → 勝率 → 3連対率 → PPS → FLR の順)
                # ヘッダーには県は別途出さない(各データ行の最終列で渡す = LP の結束ボーナス計算用)
                # 県/階級/年齢/期 は選手名の右(脚質の左)に表示する新規列
                # 各データ行の11列目に県を入れて、LP の結束ボーナス計算に使う
                lines.append("車番\t選手名\t情報\t脚質\tS率\tFCP\t勝率\t3連対率\tPPS\tFLR")
                # FCP 計算: レース内全選手から
                fcp_by_car = self._compute_fcp_by_car_for_race(d)
                # 勝率/3連対率 計算
                winplace_by_car = self._compute_winplace_by_car_for_race(d)
                # S率 計算
                s_rate_by_car = self._compute_s_rate_by_car_for_race(d)
                for p in sorted(d.get('players', []), key=lambda x: x['car_no']):
                    car = p['car_no']
                    name = p['name']
                    # 欠車選手は車番"欠"表示、他カラムは全て "-"
                    if p.get('scratched', False):
                        lines.append(f"欠\t{name}\t-\t-\t-\t-\t-\t-\t-\t-")
                        continue
                    pid = p.get('player_id', '')
                    if self.db.has_recent_fall(player_id=pid, name=name):
                        rank = '落車'
                    else:
                        score = self.db.get_score(player_id=pid, name=name)
                        rank = self.get_rank(score) if score is not None else '-'
                    # 県・階級・年齢・期 を1セルにまとめる(上下2段表示用、'|' 区切り)
                    pref_info = str(p.get('prefecture', p.get('pref', ''))).strip()
                    class_info = str(p.get('class', '')).strip()
                    age_info = p.get('age')
                    age_str = f"{age_info}歳" if age_info is not None else ""
                    period_info = p.get('period')
                    period_str = f"{period_info}期" if period_info is not None else ""
                    # 上段「県 階級」 / 下段「年齢 期」 を '|' で連結
                    upper = f"{pref_info} {class_info}".strip()
                    lower = f"{age_str} {period_str}".strip()
                    info_combined = f"{upper}|{lower}"
                    # 脚質
                    kyaku = p.get('kyaku_profile', '-') or '-'
                    # S率
                    s_rate_val = s_rate_by_car.get(car)
                    s_rate_str = f"{s_rate_val:.1f}%" if s_rate_val is not None else "-"
                    # FCP
                    fcp_str = fcp_by_car.get(car, "-")
                    # 勝率 / 3連対率
                    wp = winplace_by_car.get(car, {})
                    win_str   = wp.get('win_pred', '-')
                    place_str = wp.get('place_pred', '-')
                    # PPS
                    pps_val = _core_calculate_pps(
                        score=p.get('score'),
                        kyu_grade=p.get('class'),
                        nige=p.get('nige_count'), makuri=p.get('makuri_count'),
                        sashi=p.get('sashi_count'),
                        rank1=p.get('rank1'), rank2=p.get('rank2'),
                        rank3=p.get('rank3'), rank_out=p.get('rank_out'),
                        win_rate=p.get('win_rate'),
                        ren2_rate=p.get('ren2_rate'), ren3_rate=p.get('ren3_rate'),
                    )
                    pps_str = str(pps_val) if pps_val is not None else "-"
                    # 県は LP の結束ボーナス計算用に11列目で渡す(PNG/PDF描画には使わない)
                    lines.append(f"{car}\t{name}\t{info_combined}\t{kyaku}\t{s_rate_str}\t{fcp_str}\t{win_str}\t{place_str}\t{pps_str}\t{rank}\t{pref_info}")
                lines.append("")  # レース間空行
            return "\n".join(lines)

        def export_png():
            from pathlib import Path
            # out フォルダ自動生成 (アプリ実行ディレクトリ直下)
            out_dir = Path.cwd() / "out"
            try:
                out_dir.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                messagebox.showerror("エラー",
                    f"outフォルダ作成失敗:\n{e}", parent=win)
                return
            try:
                card_text = _build_card_text()
                paths = text_to_images(card_text, out_dir)
                # OSのファイラーで開く (Windows/macOS/Linux対応)
                try:
                    import platform, subprocess, os
                    if platform.system() == "Windows":
                        os.startfile(str(out_dir))  # type: ignore[attr-defined]
                    elif platform.system() == "Darwin":
                        subprocess.Popen(["open", str(out_dir)])
                    else:
                        subprocess.Popen(["xdg-open", str(out_dir)])
                except Exception:
                    pass  # ファイラー起動失敗は非致命
                messagebox.showinfo("完了",
                    f"PNG {len(paths)}枚を保存しました\n→ {out_dir}",
                    parent=win)
            except Exception as e:
                import traceback
                traceback.print_exc()
                messagebox.showerror("エラー", f"PNG出力失敗: {e}", parent=win)

        def export_pdf():
            from pathlib import Path
            # out フォルダ自動生成
            out_dir = Path.cwd() / "out"
            try:
                out_dir.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                messagebox.showerror("エラー",
                    f"outフォルダ作成失敗:\n{e}", parent=win)
                return

            # ファイル名は自動命名 (例: 函館_01-12R.pdf) — out直下に直接出力
            race_nos = sorted(results.keys())
            if len(race_nos) == 1:
                fname = f"{venue}_{race_nos[0]:02d}R.pdf"
            else:
                fname = f"{venue}_{race_nos[0]:02d}-{race_nos[-1]:02d}R.pdf"
            save_path = out_dir / fname

            try:
                card_text = _build_card_text()
                out_pdf = text_to_pdf(card_text, save_path)
                # ファイラーで開く
                try:
                    import platform, subprocess, os
                    if platform.system() == "Windows":
                        os.startfile(str(out_dir))  # type: ignore[attr-defined]
                    elif platform.system() == "Darwin":
                        subprocess.Popen(["open", str(out_dir)])
                    else:
                        subprocess.Popen(["xdg-open", str(out_dir)])
                except Exception:
                    pass
                messagebox.showinfo("完了",
                    f"PDF {len(race_nos)}ページを保存しました\n→ {out_pdf}",
                    parent=win)
            except Exception as e:
                import traceback
                traceback.print_exc()
                messagebox.showerror("エラー", f"PDF出力失敗: {e}", parent=win)

        ttk.Button(btn_frame, text="📋 テキスト全コピー",
                  command=copy_all).pack(side="left", padx=2)

        # カード画像出力ボタン (keirin_card.py がある場合のみ有効)
        if CARD_IMAGE_AVAILABLE:
            ttk.Button(btn_frame, text="🖼 PNG出力",
                      command=export_png).pack(side="left", padx=2)
            ttk.Button(btn_frame, text="📄 PDF出力",
                      command=export_pdf).pack(side="left", padx=2)

        ttk.Button(btn_frame, text="閉じる",
                  command=win.destroy).pack(side="right", padx=2)

        # 統計情報
        total_players = sum(len(d.get('players', [])) for d in results.values())
        evaluated_count = sum(
            1 for d in results.values()
            for p in d.get('players', [])
            if self.db.has(player_id=p.get('player_id', ''), name=p['name'])
        )
        info_label = ttk.Label(
            btn_frame,
            text=f"  {len(results)}R / 計{total_players}名  "
                 f"(DB登録済 {evaluated_count}名)",
            foreground="gray"
        )
        info_label.pack(side="left", padx=10)

    def _fetch_worker(self, date, venue):
        """別スレッドで取得実行(並列)"""
        try:
            cache = ResultCache("keirin_results.db")

            def _prog(completed, total):
                pct = completed * 100 / max(total, 1)
                self.root.after(0,
                    lambda v=pct, c=completed, t=total:
                    self._update_progress(v, f"{c}/{t}R 取得済"))

            day_data = fetch_day_parallel(
                date, venue, races=range(1, 13),
                cache=cache, max_workers=2, sleep=0.5,
                progress_cb=_prog)

            self.root.after(0, lambda: self._fetch_complete(day_data, venue))

        except Exception as e:
            import traceback
            traceback.print_exc()
            self.root.after(0, lambda: self._fetch_error(str(e)))

    def _update_progress(self, value, text):
        self.progress['value'] = value
        self.status_label.config(text=text, foreground="orange")

    def _fetch_complete(self, day_data, venue):
        """取得完了→GUI状態を更新→自動解析"""
        if not day_data:
            self._fetch_error("レースデータが取得できませんでした")
            return

        self.scraped_data = day_data
        self.place_name = venue

        # バンク自動セット
        first = next(iter(day_data.values()))
        bank = first['race_info'].get('bank_m')
        if bank in [333, 400, 500]:
            self.bank_var.set(str(bank))

        # 並び自動入力
        line_text = self._format_lines_to_text(day_data)
        self.txt_line_info.delete("1.0", tk.END)
        self.txt_line_info.insert("1.0", line_text)

        self.status_label.config(text="取得完了 解析中...", foreground="blue")
        self.fetch_btn.config(state="normal")
        self.entries_btn.config(state="normal")
        self.backfill_btn.config(state="normal")

        # 自動で解析実行
        self.run_analysis()

        # 解析が走ったらこの開催を「済」として記録
        if self._pending_kaisai_key:
            self.processed_kaisai.add(self._pending_kaisai_key)
            self._save_processed()
            self._pending_kaisai_key = None
            self._refresh_venue_pulldown_marks()

    def _fetch_error(self, msg):
        self.fetch_btn.config(state="normal")
        self.entries_btn.config(state="normal")
        self.backfill_btn.config(state="normal")
        self.status_label.config(text="エラー", foreground="red")
        self._pending_kaisai_key = None  # 取得失敗時は記録しない
        messagebox.showerror("取得エラー", msg)

    def _format_lines_to_text(self, day_data):
        """
        {r: {lines: [[1,4],[5,2]]}} → '1R: 14/52\n2R: ...'
        競りレースは '2(43)(67)/51' のような表記になる。
        """
        lines = []
        for r in sorted(day_data.keys()):
            formation = day_data[r].get('lines', [])
            if formation:
                lines.append(f"{r}R: {format_narabi(formation)}")
            else:
                lines.append(f"{r}R: ")
        return '\n'.join(lines)

    # ============================================================
    # データ取り込み:CSVモード(既存ロジックを切り出したもの)
    # ============================================================
    def _build_data_from_files(self):
        """既存のCSVファイル読み込みロジック(変更なし)"""
        all_races_data = []

        first_file = list(self.file_paths)[0]
        fname = os.path.basename(first_file)
        match_place = re.search(r'([^\d\-]+)競輪場', fname)
        if match_place:
            self.place_name = match_place.group(1)
        else:
            match_kanji = re.search(r'([^\d\-a-zA-Z\.]{2,4})', fname)
            self.place_name = match_kanji.group(1) if match_kanji else "開催地"

        for fpath in self.file_paths:
            filename = os.path.basename(fpath)
            match = re.search(r'(\d+)R', filename)
            detected_race_num = int(match.group(1)) if match else 1

            try: df_temp = pd.read_csv(fpath, encoding='utf-8')
            except: df_temp = pd.read_csv(fpath, encoding='cp932')

            header_idx = -1
            for i, row in df_temp.head(10).iterrows():
                row_str = str(row.values)
                if "車番" in row_str and "選手名" in row_str:
                    header_idx = i; break
            if header_idx != -1:
                try: df_temp = pd.read_csv(fpath, header=header_idx+1, encoding='utf-8')
                except: df_temp = pd.read_csv(fpath, header=header_idx+1, encoding='cp932')

            for _, row in df_temp.iterrows():
                try:
                    car_val = str(row.get('車番', row.iloc[1] if len(row) > 1 else '')).translate(CIRCLE_NUM_MAP)
                    if not car_val.isdigit(): continue
                    car_num = int(car_val)

                    raw_name = str(row.get('選手名', row.iloc[2] if len(row) > 2 else ''))
                    name = raw_name.replace(" ", "").replace("　", "")

                    time_val = row.get('上り', row.get('上がり', row.iloc[8] if len(row) > 8 else np.nan))
                    try: time_val = float(time_val)
                    except: time_val = np.nan
                    hb_val = str(row.get('H/B', row.iloc[10] if len(row) > 10 else ''))
                    kimarite_val = str(row.get('決まり手', row.iloc[9] if len(row) > 9 else ''))
                    status_val = str(row.get('個人状況', row.iloc[11] if len(row) > 11 else ''))
                    rank_val = str(row.get('着', row.iloc[0] if len(row) > 0 else ''))
                    diff_val = str(row.get('着差', row.iloc[7] if len(row) > 7 else ''))

                    all_races_data.append({
                        'Race': detected_race_num, 'Car': car_num, 'Name': name,
                        'PlayerID': '',
                        'PlayerClass': str(row.get('級班', row.get('クラス', row.get('階級', '')))),  # ★ CSVに階級カラムがあれば
                        'RawTime': time_val, 'HB': hb_val, 'Kimarite': kimarite_val,
                        'Status': status_val, 'RankStr': rank_val, 'DiffStr': diff_val
                    })
                except: continue

        return all_races_data

    # ============================================================
    # データ取り込み:ネット取得モード(新規)
    # ============================================================
    def _build_data_from_scraped(self):
        """ネット取得データを既存ロジック互換のリストに変換"""
        all_races_data = []
        for race_no, data in sorted(self.scraped_data.items()):
            # レース全体のライン情報(FCP算出用)
            race_lines_raw = data.get('lines', [])
            # 欠車選手をライン並びから除外
            scratched_cars = {int(p['car_no']) for p in data.get('players', [])
                              if p.get('scratched', False)}
            if race_lines_raw and scratched_cars:
                race_lines_raw = self._exclude_cars_from_lines(race_lines_raw, scratched_cars)
            # ライン情報を正規化(list[list[int]] → "1-3/2-4/6/7" 形式の文字列)
            race_lines_normalized = self._normalize_lines(race_lines_raw)
            line_formation_str = "/".join(
                "-".join(str(c) for c in line) for line in race_lines_normalized
            ) if race_lines_normalized else ""
            for _, row in data['result'].iterrows():
                try:
                    car_val = str(row.get('車番', '')).translate(CIRCLE_NUM_MAP)
                    if not car_val.isdigit(): continue
                    car_num = int(car_val)

                    name = str(row.get('選手名', '')).replace(" ", "").replace("　", "")
                    player_id = str(row.get('選手ID', '')).strip()

                    time_val = row.get('上り', np.nan)
                    try: time_val = float(time_val)
                    except: time_val = np.nan

                    # ── PPS 算出用データ(出走表に存在、結果のみだとNone) ──
                    def _to_int_or_none(v):
                        try:
                            if v is None or (isinstance(v, float) and v != v):
                                return None
                            return int(v)
                        except (TypeError, ValueError):
                            return None

                    def _to_float_or_none(v):
                        try:
                            if v is None or (isinstance(v, float) and v != v):
                                return None
                            return float(v)
                        except (TypeError, ValueError):
                            return None

                    all_races_data.append({
                        'Race': race_no, 'Car': car_num, 'Name': name,
                        'PlayerID': player_id,           # 同姓同名対策(将来活用)
                        'PlayerClass': str(row.get('階級', '')),  # ★ 階級グループ分類用
                        'RawTime': time_val,
                        'HB': str(row.get('H/B', '')),
                        'Kimarite': str(row.get('決まり手', '')),
                        'Status': str(row.get('個人状況', '')),
                        'RankStr': str(row.get('着', '')),
                        'DiffStr': str(row.get('着差', '')),
                        # ===== PPS 算出用データ =====
                        'Score':      _to_float_or_none(row.get('競走得点')),
                        'NigeCount':  _to_int_or_none(row.get('逃回数')),
                        'MakuriCount':_to_int_or_none(row.get('捲回数')),
                        'SashiCount': _to_int_or_none(row.get('差回数')),
                        'Rank1':      _to_int_or_none(row.get('1着回数')),
                        'Rank2':      _to_int_or_none(row.get('2着回数')),
                        'Rank3':      _to_int_or_none(row.get('3着回数')),
                        'RankOut':    _to_int_or_none(row.get('着外回数')),
                        'WinRate':    _to_float_or_none(row.get('勝率')),
                        'Ren2Rate':   _to_float_or_none(row.get('2連対率')),
                        'Ren3Rate':   _to_float_or_none(row.get('3連対率')),
                        # ===== FCP(主導権確率) 算出用データ =====
                        'HCount':     _to_int_or_none(row.get('H回数')),
                        'BCount':     _to_int_or_none(row.get('B回数')),
                        'Kyaku':      str(row.get('脚質', '')),
                        'Pref':       str(row.get('県', '')),
                        'Comment':    str(row.get('コメント', '')),
                        'LineFormation': line_formation_str,  # レース内で同値
                    })
                except Exception as e:
                    print(f"[WARN] 行変換失敗: {e}")
                    continue
        return all_races_data

    # ============================================================
    # DB / ファイル / テンプレート
    # ============================================================
    def reset_db(self):
        if messagebox.askyesno("確認", "蓄積された選手評価データを全て消去しますか?\n"
                                       "(処理済み開催の記録、レース結果キャッシュ、開催情報キャッシュもリセットされます)"):
            self.db.reset()
            self.processed_kaisai = set()
            if os.path.exists(self.processed_file):
                os.remove(self.processed_file)
            # SQLiteキャッシュ(レース結果)と開催情報キャッシュも削除
            for cache_file in ("keirin_results.db", "winticket_kaisai_cache.json"):
                if os.path.exists(cache_file):
                    try:
                        os.remove(cache_file)
                    except Exception as e:
                        print(f"[WARN] {cache_file} 削除失敗: {e}")
            messagebox.showinfo("完了", "初期化しました。")
            # プルダウン表示も更新
            self._refresh_venue_pulldown_marks()

    # ============================================================
    # キャッシュ管理 (部分削除UI)
    # ============================================================
    def open_cache_manager(self):
        """日付+場単位でキャッシュを部分削除するダイアログ"""
        if not NET_FETCH_AVAILABLE:
            messagebox.showinfo("情報",
                "ネット取得機能が無効です。\nwinticket_scraper.py を配置してください。")
            return

        # SQLiteキャッシュが無い場合
        cache_path = "keirin_results.db"
        if not os.path.exists(cache_path):
            messagebox.showinfo("情報", "削除可能なキャッシュがありません。")
            return

        # ResultCacheから一覧取得
        try:
            cache = ResultCache(cache_path)
            entries = cache.summary_by_date_venue()
            cache.close()
        except Exception as e:
            messagebox.showerror("エラー", f"キャッシュ読み込み失敗:\n{e}")
            return

        if not entries:
            messagebox.showinfo("情報", "キャッシュは空です。")
            return

        win = tk.Toplevel(self.root)
        win.title("キャッシュ管理")
        win.geometry("720x520")
        win.transient(self.root)

        # 説明ラベル
        ttk.Label(win,
            text="日付+場単位でキャッシュを削除できます。\n"
                 "削除した開催は次回取得時に WINTICKET から再取得されます。",
            anchor="w", padding=10).pack(fill="x")

        # Treeview (表形式リスト)
        cols = ("date", "venue", "races", "updated")
        tree = ttk.Treeview(win, columns=cols, show="headings", selectmode="extended")
        tree.heading("date", text="日付")
        tree.heading("venue", text="場")
        tree.heading("races", text="R数")
        tree.heading("updated", text="最終更新")
        tree.column("date", width=110, anchor="center")
        tree.column("venue", width=120, anchor="w")
        tree.column("races", width=60, anchor="center")
        tree.column("updated", width=180, anchor="w")

        # データ流し込み
        for e in entries:
            # 日付を見やすく整形 (20260514 → 2026/05/14)
            d = e["date"]
            disp_date = f"{d[:4]}/{d[4:6]}/{d[6:8]}" if len(d) == 8 else d
            # 更新日時を見やすく整形
            upd = (e["latest_update"] or "").replace("T", " ")[:16]
            tree.insert("", "end",
                values=(disp_date, e["venue_name"], e["race_count"], upd),
                tags=(f"{e['date']}|{e['venue_code']}",))  # 内部キー

        # スクロールバー
        scroll = ttk.Scrollbar(win, orient="vertical", command=tree.yview)
        tree.configure(yscroll=scroll.set)
        tree.pack(side="left", fill="both", expand=True, padx=(10, 0), pady=5)
        scroll.pack(side="left", fill="y", pady=5)

        # ボタン領域 (右側)
        btn_frame = ttk.Frame(win)
        btn_frame.pack(side="right", fill="y", padx=10, pady=5)

        info_label = ttk.Label(btn_frame,
            text=f"合計: {len(entries)} 開催",
            font=("", 10, "bold"))
        info_label.pack(anchor="w", pady=(0, 10))

        def delete_selected():
            selection = tree.selection()
            if not selection:
                messagebox.showwarning("警告", "削除する開催を選択してください。",
                                      parent=win)
                return

            # 選択された全エントリの情報を集める
            targets = []  # [(date, venue_code, venue_name, race_count), ...]
            for item_id in selection:
                tag = tree.item(item_id, "tags")[0]
                date, vcode = tag.split("|")
                vals = tree.item(item_id, "values")
                targets.append((date, vcode, vals[1], vals[2]))

            # 確認ダイアログ
            target_list = "\n".join(
                f"  ・ {d[:4]}/{d[4:6]}/{d[6:8]} {vn} ({rc}R)"
                for d, vc, vn, rc in targets
            )
            if not messagebox.askyesno("削除確認",
                f"以下のキャッシュを削除します:\n\n{target_list}\n\n"
                "(racer_db.csv の蓄積評価は残ります)\n"
                "よろしいですか?",
                parent=win):
                return

            # 削除実行
            try:
                cache2 = ResultCache(cache_path)
                total_deleted = 0
                for date, vcode, _, _ in targets:
                    n = cache2.delete_by_date_venue(date, vcode)
                    total_deleted += n
                cache2.close()
            except Exception as e:
                messagebox.showerror("エラー",
                    f"削除失敗:\n{e}", parent=win)
                return

            # processed_kaisai (解析済みマーク) からも該当開催を削除
            removed_keys = []
            for date, vcode, venue_name, _ in targets:
                # processed_file のキー形式: "YYYYMMDD_場名"
                key = f"{date}_{venue_name}"
                if key in self.processed_kaisai:
                    self.processed_kaisai.discard(key)
                    removed_keys.append(key)
            if removed_keys:
                self._save_processed()

            # Treeviewから該当行を削除
            for item_id in selection:
                tree.delete(item_id)

            # 件数表示更新
            info_label.config(text=f"合計: {len(tree.get_children())} 開催")

            messagebox.showinfo("完了",
                f"{total_deleted} レース分のキャッシュを削除しました。\n"
                f"({len(targets)} 開催)",
                parent=win)
            # プルダウンの済マーク更新
            self._refresh_venue_pulldown_marks()

        def select_all_today():
            """今日の日付を全選択するヘルパ"""
            today = datetime.now().strftime("%Y%m%d")
            tree.selection_remove(*tree.selection())  # 一旦解除
            for item_id in tree.get_children():
                tag = tree.item(item_id, "tags")[0]
                date, _ = tag.split("|")
                if date == today:
                    tree.selection_add(item_id)

        ttk.Button(btn_frame, text="🗑 選択削除",
                  command=delete_selected,
                  width=15).pack(pady=2)
        ttk.Button(btn_frame, text="今日の開催を選択",
                  command=select_all_today,
                  width=15).pack(pady=2)
        ttk.Button(btn_frame, text="全選択",
                  command=lambda: tree.selection_set(tree.get_children()),
                  width=15).pack(pady=2)
        ttk.Button(btn_frame, text="選択解除",
                  command=lambda: tree.selection_remove(*tree.selection()),
                  width=15).pack(pady=2)
        ttk.Separator(btn_frame, orient="horizontal").pack(fill="x", pady=10)
        ttk.Button(btn_frame, text="閉じる",
                  command=win.destroy,
                  width=15).pack(pady=2)

        # ダブルクリックで即削除(快適性向上)
        tree.bind("<Double-1>", lambda e: delete_selected())

    def get_rank(self, diff):
        """評価値→ランク変換 (coreモジュールのラッパー、後方互換用)"""
        return _core_get_rank(diff)

    def _classify_player(self, player_class):
        """階級→グループ分類 (coreモジュールのラッパー)"""
        return _core_classify_player(player_class)

    def _group_label(self, group_key):
        """グループ表示名 (coreモジュールのラッパー)"""
        return _core_group_label(group_key)

    # ============================================================
    # 解析済み開催の管理 (プルダウンに「済」表示)
    # ============================================================
    def _make_kaisai_key(self, date, venue):
        """開催の一意キー: 20260427_大宮"""
        return f"{date}_{venue}"

    def _load_processed(self):
        """処理済み開催のセットを読み込み"""
        try:
            if os.path.exists(self.processed_file):
                with open(self.processed_file, 'r', encoding='utf-8') as f:
                    return set(json.load(f))
        except Exception as e:
            print(f"[WARN] 処理済み開催の読み込み失敗: {e}")
        return set()

    def _save_processed(self):
        """処理済み開催をファイル保存"""
        try:
            with open(self.processed_file, 'w', encoding='utf-8') as f:
                json.dump(sorted(self.processed_kaisai), f, ensure_ascii=False, indent=1)
        except Exception as e:
            print(f"[WARN] 処理済み開催の保存失敗: {e}")

    def _refresh_venue_pulldown_marks(self):
        """現在のプルダウン表示に「済」マークを反映(日付変更なし版)"""
        # 既存の venue_data を再構築して再表示
        if not hasattr(self, 'venue_combo') or not self.venue_data:
            return
        date = self._get_selected_date()
        # 元の選択を保持
        current_label = self.venue_var.get()
        # 旧 label から元 venue 情報を取り出して再構築
        old_venues = list(self.venue_data.values())
        # 重複排除(同じ場が複数回入ってる場合)
        seen = set()
        venues = []
        for v in old_venues:
            if v['code'] not in seen:
                seen.add(v['code'])
                venues.append(v)
        # 再生成(_set_venue_options を呼ぶと現在選択が初期化されるので、内部で復元)
        self._set_venue_options(venues, date, preserve_selection=True)

    def drop_files(self, event):
        file_list = self.root.tk.splitlist(event.data)
        for f in file_list:
            if f.lower().endswith('.csv') and f not in self.file_paths:
                self.file_paths.add(f)
                self.lb_files.insert(tk.END, os.path.basename(f))
        self.lb_files.see(tk.END)

    def load_csv_dialog(self):
        files = filedialog.askopenfilenames(filetypes=[("CSV Files", "*.csv")])
        for f in files:
            if f not in self.file_paths:
                self.file_paths.add(f)
                self.lb_files.insert(tk.END, os.path.basename(f))

    def clear_files(self):
        self.file_paths.clear()
        self.lb_files.delete(0, tk.END)

    def set_sample_template(self):
        sample = ""
        for i in range(1, 13): sample += f"{i}R: \n"
        self.txt_line_info.delete("1.0", tk.END)
        self.txt_line_info.insert("1.0", sample)

    # ============================================================
    # ロジック(既存)
    # ============================================================
    def parse_line_input(self):
        """
        並び情報のテキスト入力をパース。
        対応表記:
          通常: '14/52/37/6'
          競り: '2(43)(67)/51' ← 4と3が同じ番手位置で競り、6と7が同じ位置で競り
        """
        text = self.txt_line_info.get("1.0", tk.END).strip()
        lines = text.split('\n')
        race_map = {}
        group_map = {}
        current_race = 0
        for line in lines:
            line = line.strip()
            if not line: continue
            match = re.match(r'(\d+)[RｒＲ][:：]?(.*)', line)
            if match:
                r_num = int(match.group(1))
                content = match.group(2)
            else:
                current_race += 1
                r_num = current_race
                content = line
            race_map[r_num] = {}
            group_map[r_num] = []
            groups = content.split('/')
            for group in groups:
                group_clean = group.translate(CIRCLE_NUM_MAP)
                positions = self._parse_line_group(group_clean)
                if not positions:
                    continue

                flat_cars = []
                for pos in positions:
                    flat_cars.extend(pos)
                group_map[r_num].append(flat_cars)

                if len(flat_cars) == 1:
                    race_map[r_num][flat_cars[0]] = 'tanki'
                else:
                    for i, pos_cars in enumerate(positions):
                        if i == 0:
                            key = 'leader_candidate'
                        elif i == 1:
                            key = 'ban_te'
                        elif i == 2:
                            key = 'third'
                        else:
                            key = 'fourth_plus'
                        for car in pos_cars:
                            race_map[r_num][car] = key
        return race_map, group_map

    def _parse_line_group(self, group_str: str) -> list:
        """
        1グループのテキストを「位置配列」にパース。

        '14'        → [[1], [4]]
        '2(43)(67)' → [[2], [4, 3], [6, 7]]
        '6'         → [[6]]
        """
        positions = []
        i = 0
        while i < len(group_str):
            c = group_str[i]
            if c == '(':
                end = group_str.find(')', i)
                if end == -1:
                    break
                inner = group_str[i+1:end]
                cars = [int(d) for d in inner if d.isdigit()]
                if cars:
                    positions.append(cars)
                i = end + 1
            elif c.isdigit():
                positions.append([int(c)])
                i += 1
            else:
                i += 1
        return positions

    def run_analysis(self, silent=False, analysis_date=None):
        """
        Args:
            silent: True なら messagebox 表示を抑制(バックフィル時に使用)
            analysis_date: 解析対象日付 (YYYYMMDD形式)。
                          指定しない場合はGUIで選択中の日付を使う。
                          バックフィル時は明示的に指定して、解析中レースの正しい日付を使う。
        """
        # === データソースの判定 ===
        if self.scraped_data:
            all_races_data = self._build_data_from_scraped()
            data_source = "ネット取得"
        elif self.file_paths:
            all_races_data = self._build_data_from_files()
            data_source = "CSVファイル"
        else:
            if not silent:
                messagebox.showinfo("情報", "データを読み込んでください(ネット取得 or CSV)")
            return

        try:
            df = pd.DataFrame(all_races_data)
            if df.empty:
                if not silent:
                    messagebox.showwarning("警告", "解析対象データが空です")
                return

            # ★ クラスグループ分類(A12 / S / A3 / girls)
            if 'PlayerClass' not in df.columns:
                df['PlayerClass'] = ''
            df['ClassGroup'] = df['PlayerClass'].apply(self._classify_player)

            valid = df[df['RawTime'].notna() & (df['RawTime'] > 0)]
            overall_avg = valid['RawTime'].mean() if not valid.empty else 15.0

            # ★ グループ別の日次平均
            group_avgs = valid.groupby('ClassGroup')['RawTime'].mean().to_dict()

            line_map, group_map = self.parse_line_input()
            bank_correction = CORRECTION_MAP[f'bank_{self.bank_var.get()}']

            # ── 会場コード取得(絶対基準タイム用) ──
            # 場名 (例: "函館") → 会場コード (例: 11) に変換
            # VENUE_CODE は str→str(2桁文字列) なので int に変換
            venue_code = None
            if self.place_name:
                vc_str = VENUE_CODE.get(self.place_name)
                if vc_str:
                    try:
                        venue_code = int(vc_str)
                    except (TypeError, ValueError):
                        venue_code = None

            race_stats = {}
            for r_num, grp in df.groupby('Race'):
                r_times = grp['RawTime'].dropna()
                r_times = r_times[r_times > 0]
                race_avg = r_times.mean() if not r_times.empty else overall_avg

                race_group = grp['ClassGroup'].mode().iloc[0] if not grp['ClassGroup'].empty else 'unknown'
                race_daily_avg = group_avgs.get(race_group, overall_avg)

                b_rows = grp[grp['HB'].astype(str).str.contains('B', na=False)]
                b_time = race_daily_avg
                b_car = None
                b_kimarite = ""

                if not b_rows.empty:
                    b_time = b_rows.iloc[0]['RawTime']
                    b_car = b_rows.iloc[0]['Car']
                    b_kimarite = str(b_rows.iloc[0]['Kimarite'])
                    if pd.isna(b_time) or b_time == 0: b_time = race_daily_avg

                non_b_times = grp[~grp['HB'].astype(str).str.contains('B', na=False)]['RawTime'].dropna().tolist()

                # ── 捲り×B取得者の検出と累積着差計算 ──
                # 「捲りでB取った選手」がいるレースでは、別ライン先頭で
                # 大きく離された(累積着差≥6車身)選手を「逃げて力尽きた」と判定する
                makuri_b_winner_car = None
                makuri_b_winner_line = set()
                if not b_rows.empty and '捲' in b_kimarite:
                    makuri_b_winner_car = b_car
                    # 同ライン車番セットを構築 (line_map / group_map から)
                    if r_num in group_map:
                        for grp_cars in group_map[r_num]:
                            if b_car in grp_cars:
                                makuri_b_winner_line = set(grp_cars)
                                break

                # 累積着差を計算 (着順順にソートして 1着から累積)
                cumulative_chakusa = {}
                if 'RankStr' in grp.columns and 'DiffStr' in grp.columns:
                    # 着順が数値の選手のみで累積
                    grp_ranked = grp.copy()
                    grp_ranked['_rank_num'] = pd.to_numeric(
                        grp_ranked['RankStr'], errors='coerce')
                    grp_ranked = grp_ranked.dropna(subset=['_rank_num'])
                    grp_ranked = grp_ranked.sort_values('_rank_num')
                    rows_for_core = [
                        {'car_no': int(r['Car']),
                         'chakusa': str(r.get('DiffStr', ''))}
                        for _, r in grp_ranked.iterrows()
                    ]
                    cumulative_chakusa = _core_compute_cumulative_chakusa(rows_for_core)

                race_stats[r_num] = {
                    'race_avg': race_avg, 'b_time': b_time, 'b_car': b_car,
                    'b_kimarite': b_kimarite, 'non_b_times': [t for t in non_b_times if t > 0],
                    'class_group': race_group, 'daily_avg': race_daily_avg,
                    # 捲り×B 検出用
                    'makuri_b_winner_car': makuri_b_winner_car,
                    'makuri_b_winner_line': makuri_b_winner_line,
                    'cumulative_chakusa': cumulative_chakusa,
                }

            results = []
            df = df.sort_values(by=['Race', 'Car'])
            BUFFER = 0.1

            # ── 解析対象日付の確定 ──
            # 優先順位: 引数の analysis_date > GUIで選択中の日付 > 今日
            # バックフィル時は analysis_date を明示渡しすることで、
            # 解析中のレース日付を正しく使用できる。
            today_date = datetime.now().strftime('%Y-%m-%d')
            date_yyyymmdd = analysis_date or self._get_selected_date()
            if date_yyyymmdd and len(date_yyyymmdd) == 8:
                # YYYYMMDD → YYYY-MM-DD に変換
                today_date = (f"{date_yyyymmdd[:4]}-"
                              f"{date_yyyymmdd[4:6]}-"
                              f"{date_yyyymmdd[6:8]}")

            # ── 過去解析モード判定 ──
            # 解析対象日が「現在の日付」より過去の場合、
            # 前評価はスナップショットから取得(DB最新値は使わない)
            now_date = datetime.now().strftime('%Y-%m-%d')
            is_past_mode = today_date < now_date

            for _, row in df.iterrows():
                r_num = row['Race']
                c_num = row['Car']
                name = row['Name']
                raw_time = row['RawTime']
                player_id = str(row.get('PlayerID', '') or '').strip()
                player_class = str(row.get('PlayerClass', '') or '').strip()

                # ── 前評価取得 ──
                # 通常: DB の現在の Score を使う
                # 過去解析: 解析対象日より前の最新スナップショットから取得
                #   無ければ「初」評価扱い
                if is_past_mode:
                    prev_score = self.db.get_score_at(
                        player_id=player_id, name=name, target_date=today_date)
                else:
                    prev_score = self.db.get_score(player_id=player_id, name=name)
                prev_rank_str = self.get_rank(prev_score) if prev_score is not None else "初"

                status_txt = (str(row['Status']) + str(row['RankStr'])).replace("nan", "")
                diff_txt = str(row['DiffStr']).replace("nan", "")

                # 落車 -> Score保持、FallCountのみ+1、次走で「落車」表示
                # WINTICKETの着順表示: 落(落車)/棄(棄権)
                if '落' in status_txt or '棄' in status_txt:
                    results.append(self.make_dnq_row(row, "落車", prev_rank_str))
                    if player_id:
                        self.db.record_fall(player_id=player_id, name=name, date=today_date)
                    continue
                # 失格・妨害失格
                elif '失' in status_txt or '妨' in status_txt:
                    label = "妨害失格" if '妨' in status_txt else "失格"
                    results.append(self.make_dnq_row(row, label, prev_rank_str))
                    continue
                elif '欠' in status_txt:
                    results.append(self.make_dnq_row(row, "欠場", prev_rank_str))
                    continue
                # 事故(故): 上がりタイムが取れないので前評価を完全維持
                #   - Score変更なし / FallCount更新なし / 「落車」警告も出さない
                #   - 解析結果には「事故」と表示するだけ
                elif '故' in status_txt:
                    results.append(self.make_dnq_row(row, "事故", prev_rank_str))
                    continue

                # 大差処理: 位置と前評価に応じて緩和ペナルティを適用
                #   従来は誰でも C- に統一していたが、以下の理由で位置別に差をつける:
                #   - 番手選手: 番手を相手に取られた/千切れた可能性 → 中程度ペナルティ
                #   - 3番手・4番手以降: ライン崩壊巻き添えの可能性 → 軽めペナルティ
                #   - ライン先頭: 先行争い負け/長く踏んで失速の可能性 → 軽〜中程度ペナルティ
                #   - 単騎・他: 完全に脚力差なので大きめペナルティ
                if "大差" in diff_txt and (pd.isna(raw_time) or raw_time == 0):
                    # race_stats からコンテキスト取得 (捲り×B情報、累積着差)
                    r_stat = race_stats.get(r_num, {})
                    race_ctx = {
                        'makuri_b_winner_car':  r_stat.get('makuri_b_winner_car'),
                        'makuri_b_winner_line': r_stat.get('makuri_b_winner_line', set()),
                        'cumulative_chakusa':   r_stat.get('cumulative_chakusa', {}),
                    }
                    pos_key, pos_disp, _ = self.get_position_info(row, line_map, race_ctx)

                    # 位置別の大差ペナルティ強度 (前評価に加算する悪化幅 [秒換算])
                    #   小さいほど評価維持寄り、大きいほど C- 寄り
                    #
                    # ライン先頭(nige_leader, makuri_b_leader)は 0.5 に緩和:
                    # 大差負けの先頭選手は「死に駆け」(ラインのために自分を犠牲にして
                    # 引っ張り、燃え尽きるまで逃げた)の可能性が高い。これは脚力の問題
                    # ではなくラインの戦術的判断なので、1走で 2〜3段階下がるのは過剰。
                    # 倉田さんの設計思想: 1走で 1段階ダウン程度に留めて様子を見る。
                    OZAH_PENALTY_BY_POS = {
                        'nige_leader':     0.5,   # ★緩和: 死に駆けの可能性 → 1段階ダウンに留める
                        'makuri_b_leader': 0.5,   # ★緩和: 長く踏んだ捲りも死に駆け扱い
                        'makuri_leader':   0.9,   # 捲り先頭(B無し): 仕掛け失敗の可能性 → 中程度
                        'ban_te':          0.7,   # 番手: 取られた・千切れた可能性 → 軽〜中
                        'third':           0.6,   # 3番手: 巻き添え可能性大 → 軽
                        'fourth_plus':     0.5,   # 4番手以降: 巻き添えで諦め → 軽
                        'tanki':           1.5,   # 単騎: 言い訳効かない → 重
                        'others':          1.3,   # 不明位置: 重
                    }
                    base_penalty = OZAH_PENALTY_BY_POS.get(pos_key, 1.0)

                    # 前評価が良いほど緩和を強くする (Aの選手が一気にC-にならない設計)
                    # prev_score の値域は概ね -1.0(S級) 〜 +0.5(C級) なので、
                    # 前評価が良い(=値が小さい) ほど bad_diff の上限を抑える。
                    # 具体的には「前評価 + base_penalty」と「+1.5」のうち小さい方を採用。
                    if prev_score is not None:
                        bad_diff = min(prev_score + base_penalty, 1.5)
                    else:
                        # 評価履歴が無い選手は従来通り厳しめ
                        bad_diff = 1.3

                    new_diff = blend_score(prev_score, bad_diff)
                    rank = self.get_rank(new_diff)

                    if player_id:
                        self.db.update(player_id=player_id, name=name,
                                       score=new_diff, player_class=player_class,
                                       update_date=today_date)

                    # PPS は出走表データから算出(タイム不能・大差でも PPS は出る)
                    pps_val = _core_calculate_pps(
                        score=row.get('Score'),
                        kyu_grade=player_class,
                        nige=row.get('NigeCount'), makuri=row.get('MakuriCount'),
                        sashi=row.get('SashiCount'),
                        rank1=row.get('Rank1'), rank2=row.get('Rank2'),
                        rank3=row.get('Rank3'), rank_out=row.get('RankOut'),
                        win_rate=row.get('WinRate'),
                        ren2_rate=row.get('Ren2Rate'), ren3_rate=row.get('Ren3Rate'),
                    )
                    pps_disp = str(pps_val) if pps_val is not None else "-"

                    results.append({
                        'Race': r_num, 'Car': c_num, 'Name': name,
                        'PPS': pps_disp,
                        'RawTime': '大差', 'LinePos': pos_disp,
                        'PaceAdj': '-', 'CorTime': '-',
                        'Diff': round(new_diff, 2), 'Rank': rank,
                        'PrevRank': prev_rank_str
                    })
                    continue

                if pd.isna(raw_time) or raw_time == 0: continue

                r_stat = race_stats.get(r_num, {})
                # race_context: 捲り×B検出と累積着差をget_position_infoに渡す
                race_ctx = {
                    'makuri_b_winner_car':  r_stat.get('makuri_b_winner_car'),
                    'makuri_b_winner_line': r_stat.get('makuri_b_winner_line', set()),
                    'cumulative_chakusa':   r_stat.get('cumulative_chakusa', {}),
                }
                pos_key, pos_disp, is_makuri_tanki = self.get_position_info(row, line_map, race_ctx)

                pace_adj = 0.0
                b_time = r_stat.get('b_time', overall_avg)
                race_avg = r_stat.get('race_avg', overall_avg)
                b_car = r_stat.get('b_car', -1)
                b_kimarite = r_stat.get('b_kimarite', "")
                group_daily_avg = r_stat.get('daily_avg', overall_avg)

                if b_time > (group_daily_avg + BUFFER) and race_avg > group_daily_avg:
                    if not (is_makuri_tanki and raw_time < group_daily_avg):
                        pace_adj += PACE_CORRECTION['slow_pace_bonus']
                elif b_time < (group_daily_avg - BUFFER):
                    non_b_times = r_stat.get('non_b_times', [])
                    if not (non_b_times and all(t > group_daily_avg for t in non_b_times)):
                        pace_adj += PACE_CORRECTION['fast_pace_penalty']

                if b_time > (group_daily_avg - 0.3) and b_car != -1:
                    is_b_makuri = "捲" in b_kimarite
                    if not is_b_makuri:
                        in_b_line_follower = False
                        if r_num in group_map:
                            for grp in group_map[r_num]:
                                if b_car in grp and c_num in grp and c_num != b_car:
                                    in_b_line_follower = True; break
                        if in_b_line_follower:
                            pace_adj += PACE_CORRECTION['escape_line_bonus']

                if "事故" in status_txt:
                    pace_adj += PACE_CORRECTION['contact_bonus']

                pos_correction = CORRECTION_MAP.get(pos_key, -0.2)
                current_final_time = raw_time + pos_correction + bank_correction + pace_adj

                # ── 相対評価(従来): その日の同クラス平均との差 ──
                # 当日のメンバーレベル・バンクコンディション(風雨)を吸収
                relative_diff = current_final_time - group_daily_avg

                # ── 絶対評価(新規): 場×クラスの基準タイムとの差 ──
                # 競輪場特性(バンク長・形状)を絶対基準で評価
                base_time = _core_get_base_time(venue_code, race_group, fallback=None)
                if base_time is not None:
                    absolute_diff = current_final_time - base_time
                    # ハイブリッド合成: 相対×0.6 + 絶対×0.4
                    W = DEFAULT_ABSOLUTE_WEIGHT  # 0.4
                    current_diff = relative_diff * (1.0 - W) + absolute_diff * W
                else:
                    # 基準タイムがない場(将来の新場・テーブル外)は相対のみ
                    current_diff = relative_diff

                new_diff = blend_score(prev_score, current_diff)

                rank = self.get_rank(new_diff)
                if player_id:
                    self.db.update(player_id=player_id, name=name,
                                   score=new_diff, player_class=player_class,
                                   update_date=today_date)

                # 補正列: 位置補正 + バンク補正 + ペース補正の合算値を表示
                # これにより、その選手にかかった補正の全体感が把握できる
                total_correction = pos_correction + bank_correction + pace_adj

                # ── PPS (Player Power Score, 選手パワースコア 0-100) ──
                # 出走表データ(競走得点・戦法回数・着順実績・勝率/連対率)から算出
                pps_val = _core_calculate_pps(
                    score=row.get('Score'),
                    kyu_grade=player_class,
                    nige=row.get('NigeCount'), makuri=row.get('MakuriCount'),
                    sashi=row.get('SashiCount'),
                    rank1=row.get('Rank1'), rank2=row.get('Rank2'),
                    rank3=row.get('Rank3'), rank_out=row.get('RankOut'),
                    win_rate=row.get('WinRate'),
                    ren2_rate=row.get('Ren2Rate'), ren3_rate=row.get('Ren3Rate'),
                )
                pps_disp = str(pps_val) if pps_val is not None else "-"

                results.append({
                    'Race': r_num, 'Car': c_num, 'Name': name,
                    'PPS': pps_disp,
                    'RawTime': raw_time, 'LinePos': pos_disp,
                    'PaceAdj': round(total_correction, 2) if total_correction != 0 else "",
                    'CorTime': round(current_final_time, 2),
                    'Diff': round(new_diff, 2),
                    'Rank': rank,
                    'PrevRank': prev_rank_str
                })

            self.db.save()

            # ── スナップショット自動保存 ──
            # 解析対象日付のDB状態を score_snapshots/{date}.csv に保存
            # 過去日付の遡及解析でも、その日のDB状態が後で参照できる
            # (※過去解析モードではDB更新が日付逆行ガードでスキップされるが、
            #   その場合でも「現時点のDB状態」のスナップショットを保存することで、
            #   次回さらに過去日付を解析する際の前評価として使える)
            try:
                snap_path = self.db.save_snapshot(today_date)
                if snap_path:
                    print(f"[INFO] スナップショット保存: {snap_path}")
            except Exception as e:
                print(f"[WARN] スナップショット保存エラー: {e}")

            self.df_results = pd.DataFrame(results)
            # ── FCP(主導権確率) を計算して付与 ──
            self._add_fcp_to_df_results(df)
            self.update_treeview()

            if NET_FETCH_AVAILABLE and hasattr(self, 'status_label'):
                self.status_label.config(text="解析完了", foreground="green")

            self.scraped_data = None

            group_summary_lines = []
            for g in sorted(group_avgs.keys()):
                count = int((df['ClassGroup'] == g).sum())
                group_summary_lines.append(f"  {self._group_label(g)}: {group_avgs[g]:.2f}秒 ({count}名)")
            group_summary = '\n'.join(group_summary_lines) if group_summary_lines else '(データなし)'

            if not silent:
                messagebox.showinfo("解析完了",
                    f"解析完了 ({data_source})\n\n"
                    f"グループ別平均:\n{group_summary}\n\n"
                    f"場所: {self.place_name}")

        except Exception as e:
            import traceback
            traceback.print_exc()
            if not silent:
                messagebox.showerror("エラー", f"{e}")
            else:
                print(f"[WARN] silent解析エラー: {e}")

    def make_dnq_row(self, row, status, prev_rank):
        # 落車・失格・欠場・事故などタイム計測不能でも、PPS は出走表データから算出可能
        pps_val = _core_calculate_pps(
            score=row.get('Score'),
            kyu_grade=str(row.get('PlayerClass', '')),
            nige=row.get('NigeCount'), makuri=row.get('MakuriCount'),
            sashi=row.get('SashiCount'),
            rank1=row.get('Rank1'), rank2=row.get('Rank2'),
            rank3=row.get('Rank3'), rank_out=row.get('RankOut'),
            win_rate=row.get('WinRate'),
            ren2_rate=row.get('Ren2Rate'), ren3_rate=row.get('Ren3Rate'),
        )
        pps_disp = str(pps_val) if pps_val is not None else "-"
        return {
            'Race': row['Race'], 'Car': row['Car'], 'Name': row['Name'],
            'PPS': pps_disp,
            'RawTime': '-', 'LinePos': '-', 'PaceAdj': '-', 'CorTime': '-', 'Diff': '-',
            'Rank': status, 'PrevRank': prev_rank
        }

    def get_position_info(self, row, line_map, race_context=None):
        """
        選手のライン位置と戦法を判定し、補正カテゴリを返す。

        Args:
            row: 結果データ行 (Race, Car, HB, Kimarite, 着差 等を持つ)
            line_map: ライン情報マップ
            race_context: レース単位のコンテキスト辞書(任意)
                - 'makuri_b_winner_car' (int or None): 捲り×B取得した先頭車
                - 'makuri_b_winner_line' (set): 上記選手のライン車番セット
                - 'cumulative_chakusa' (dict): {car_no: 累積着差(車身)}

        Returns:
            (pos_key, display_label, is_makuri_tanki)
        """
        r_num = row['Race']; c_num = row['Car']

        # ── レースコンテキスト取得 ──
        ctx = race_context or {}
        makuri_b_winner_car = ctx.get('makuri_b_winner_car')
        makuri_b_winner_line = ctx.get('makuri_b_winner_line', set())
        cumulative_chakusa = ctx.get('cumulative_chakusa', {})

        # ── ラインマップから位置を取得 ──
        if r_num in line_map and c_num in line_map[r_num]:
            pos_type = line_map[r_num][c_num]
            if pos_type == 'leader_candidate':
                # ライン先頭の戦法判定
                if 'B' in row['HB']:
                    # B取得済み
                    if '捲' in row['Kimarite']:
                        # 捲り×B = 後方から長く踏んで先頭 (逃げと捲りの中間)
                        return 'makuri_b_leader', '捲り(B先)', True
                    else:
                        # 純粋逃げ (B取って逃げ切り/逃げ残り)
                        return 'nige_leader', '逃げ(先)', False
                else:
                    # B無しで先頭 = 通常の捲り
                    # ただし、別ラインで「捲り×B取得者」がいて、自分が
                    # その捲り発動以前に逃げて千切れた可能性を着差で判定
                    if (makuri_b_winner_car is not None
                            and c_num not in makuri_b_winner_line
                            and cumulative_chakusa.get(c_num, 0) >= 6.0):
                        # 累積着差6車身以上 = 力尽きた逃げ
                        return 'nige_leader', '逃げ(力尽)', False
                    return 'makuri_leader', '捲り(先)', True
            elif pos_type == 'ban_te': return 'ban_te', '番手', False
            elif pos_type == 'third': return 'third', '3番手', False
            elif pos_type == 'fourth_plus':
                # 4番手以降でも、別ライン捲り×B時に大きく離されている=力尽き
                if (makuri_b_winner_car is not None
                        and c_num not in makuri_b_winner_line
                        and cumulative_chakusa.get(c_num, 0) >= 6.0):
                    return 'nige_leader', '逃げ(力尽)', False
                return 'fourth_plus', '4番手~', False
            elif pos_type == 'tanki': return 'tanki', '単騎', True

        # ── ライン情報なし(フォールバック)──
        is_bk = 'B' in row['HB']
        if is_bk:
            if '捲' in row['Kimarite']: return 'makuri_b_leader', '捲り(B)', True
            else: return 'nige_leader', '逃げ(B)', False
        elif '差' in row['Kimarite']: return 'ban_te', '差し', False
        elif 'マーク' in row['Kimarite']: return 'third', 'マーク', False
        else: return 'others', '捲り(他)', True

    def _normalize_lines(self, lines_list):
        """ライン情報を「車番のリストのリスト」に正規化する。

        受け付ける入力フォーマット:
          - list[list[int]]                例: [[1], [3], [2, 5], [4], [6], [7]]
          - list[list[int|list[int]]]      例: [[3, [4, 5], [7, 2]], [1], [6]]  (競り含む)
          - list[str]                      例: ["75", "124", "36"]
          - str                            例: "75/124/36" or "7-5/1-2-4/3-6"

        Returns:
            list[list[int]] 例: [[7,5], [1,2,4], [3,6]]
            ネスト(競り)は1次元化して同一ラインの構成員として扱う。
        """
        if not lines_list:
            return []
        # 文字列フォーマット
        if isinstance(lines_list, str):
            return self._parse_line_formation(lines_list)
        # list[str] (各要素が文字列の場合)
        if all(isinstance(x, str) for x in lines_list):
            return self._parse_line_formation("/".join(lines_list))
        # list[list] (構造化されている)
        result = []
        for line in lines_list:
            cars = []
            if isinstance(line, (list, tuple)):
                for it in line:
                    if isinstance(it, (list, tuple)):
                        # 競り: 1次元化
                        for x in it:
                            try:
                                cars.append(int(x))
                            except (TypeError, ValueError):
                                continue
                    else:
                        try:
                            cars.append(int(it))
                        except (TypeError, ValueError):
                            continue
            elif isinstance(line, str):
                # 単独文字列 "124" などをパース
                for ch in line:
                    if ch.isdigit():
                        cars.append(int(ch))
            else:
                # int 単独(ライン全体が1選手)
                try:
                    cars.append(int(line))
                except (TypeError, ValueError):
                    continue
            if cars:
                result.append(cars)
        return result

    def _exclude_cars_from_lines(self, lines_list, exclude_cars):
        """ライン構造から指定車番(欠車選手など)を除外する。

        Args:
            lines_list: format_narabi に渡せる形式のライン構造
                       例: [[1, [2, 3]], [4], [5]]
            exclude_cars: 除外する車番のセット 例: {5}

        Returns:
            除外後のライン構造(空ラインは削除される)
            例: [[1, [2, 3]], [4]]
        """
        if not lines_list or not exclude_cars:
            return lines_list
        result = []
        for line in lines_list:
            if not isinstance(line, (list, tuple)):
                # 単独 int (まれ)
                if line not in exclude_cars:
                    result.append([line])
                continue
            filtered = []
            for item in line:
                if isinstance(item, (list, tuple)):
                    # 競り: ネストリスト
                    sub = [x for x in item if x not in exclude_cars]
                    if len(sub) >= 2:
                        filtered.append(sub)
                    elif len(sub) == 1:
                        # 競り1人になったら平坦化
                        filtered.append(sub[0])
                else:
                    if item not in exclude_cars:
                        filtered.append(item)
            if filtered:
                result.append(filtered)
        return result

    def _get_venue_pref(self) -> str:
        """現在の開催会場の都道府県を取得する(地元判定用)。

        Returns:
            都道府県名 (例: '栃木'、'神奈川')。取得できない場合は空文字列。
        """
        if not self.place_name:
            return ""
        vc_str = VENUE_CODE.get(self.place_name)
        if not vc_str:
            return ""
        return VENUE_TO_PREF.get(vc_str, "")

    def _compute_fcp_by_car_for_race(self, race_data):
        """1レース分の scraped_data['raceN'] エントリから車番→FCP%辞書を作る。

        Args:
            race_data: self.scraped_data[race_no] の中身。次のキーを持つ想定:
                - 'lines'  : list[list] 例 [[1], [3], [2, 5], [4], [6], [7]]
                             各要素はライン1つ。ライン内要素は車番(int)または競り(list)。
                - 'players': list[dict] (各 player は car_no/pref/comment/kyaku_profile/
                            h_count/b_count/nige_count/makuri_count/scratched を含む)

        Returns:
            dict {car_no: "40.0%"} ライン先頭・単騎のみ。それ以外の車番はキーに含まれない。

        欠車選手の扱い:
            - 欠車選手はラインから除外して計算(ラインが空になった場合はそのライン自体スキップ)
            - 欠車選手自身には FCP を出さない(キーに含めない)
            - ライン先頭が欠車なら、ライン2番手が新しい先頭として評価される
        """
        if not race_data:
            return {}
        lines_list = race_data.get('lines', []) or []
        players = race_data.get('players', []) or []
        if not lines_list or not players:
            return {}
        # 車番→player dict 化(欠車選手も一旦入れるが、判定用)
        car_to_p = {}
        scratched_cars = set()
        for p in players:
            try:
                cno = int(p['car_no'])
            except (KeyError, TypeError, ValueError):
                continue
            car_to_p[cno] = p
            if p.get('scratched', False):
                scratched_cars.add(cno)
        # ライン構成を整数リストのリストに正規化 → 欠車選手を除外
        parsed_lines_raw = self._normalize_lines(lines_list)
        parsed_lines = []
        for line_cars in parsed_lines_raw:
            filtered = [c for c in line_cars if c not in scratched_cars]
            if filtered:
                parsed_lines.append(filtered)

        leaders_data = []
        for line_cars in parsed_lines:
            if not line_cars:
                continue
            head_car = line_cars[0]
            if head_car not in car_to_p:
                continue
            head_p = car_to_p[head_car]
            # ライン構成員の県リスト(欠車除外済み)
            line_prefs = []
            for c in line_cars:
                if c in car_to_p:
                    pref = str(car_to_p[c].get('prefecture',
                              car_to_p[c].get('pref', ''))).strip()
                    if pref:
                        line_prefs.append(pref)
            comment_kw = _core_parse_fcp_comment(head_p.get('comment', ''))
            # 脚質: kyaku_profile は "逃捲" など複合形式の場合があるので、先頭1文字で判定
            kyaku_prof = str(head_p.get('kyaku_profile', '') or head_p.get('kyaku', ''))
            if kyaku_prof.startswith('逃'):
                kyaku = '逃'
            elif kyaku_prof.startswith('追'):
                kyaku = '追'
            elif kyaku_prof.startswith('両') or kyaku_prof.startswith('自在'):
                kyaku = '両'
            else:
                kyaku = ''
            # 地元/同県/先輩判定用の追加情報
            self_pref = str(head_p.get('prefecture', head_p.get('pref', ''))).strip()
            self_age = head_p.get('age')
            mark_pref = None
            mark_age = None
            if len(line_cars) >= 2:
                mark_car = line_cars[1]
                if mark_car in car_to_p:
                    mark_p = car_to_p[mark_car]
                    mark_pref = str(mark_p.get('prefecture', mark_p.get('pref', ''))).strip() or None
                    mark_age = mark_p.get('age')
            leaders_data.append({
                'car':        head_car,
                'h':          head_p.get('h_count') or 0,
                'b':          head_p.get('b_count') or 0,
                'nige':       head_p.get('nige_count') or 0,
                'makuri':     head_p.get('makuri_count') or 0,
                'kyaku':      kyaku,
                'comment_kw': comment_kw,
                'line_prefs': line_prefs,
                'self_pref':  self_pref,
                'self_age':   self_age,
                'mark_pref':  mark_pref,
                'mark_age':   mark_age,
            })
        if not leaders_data:
            return {}
        fcp_results = _core_calculate_fcp_distribution(
            leaders_data, venue_pref=self._get_venue_pref()
        )
        return {sr['car']: f"{sr['fcp_pct']:.1f}%" for sr in fcp_results}

    def _compute_s_rate_by_car_for_race(self, race_data):
        """1レース分の scraped_data['raceN'] エントリから車番→S率%辞書を作る。

        S率はスタート(誘導員直後を取る)取り率を 0-100% で表現。
        レース内合計は約100%(誰か一人は必ずSを取る)。

        計算要素:
          - S実績(過去のS回数)
          - 枠順(内枠ほど有利)
          - ライン構成(全外枠ライン補正)
          - 基礎フロア(全選手3点、S=0選手も最低限の可能性)

        欠車選手は除外。ライン構成は欠車を除いた状態で評価。

        Returns:
            dict { car_no: float } レース内全選手のS率%(欠車は除く)
        """
        if not race_data:
            return {}
        lines_list = race_data.get('lines', []) or []
        players = race_data.get('players', []) or []
        if not players:
            return {}

        # 欠車選手を除外
        active_players = []
        scratched_cars = set()
        for p in players:
            try:
                cno = int(p.get('car_no'))
            except (TypeError, ValueError):
                continue
            if p.get('scratched', False):
                scratched_cars.add(cno)
                continue
            active_players.append({
                'car': cno,
                's_count': p.get('s_count', 0) or 0,
            })

        if not active_players:
            return {}

        # ライン構成を正規化、欠車を除外
        parsed_lines_raw = self._normalize_lines(lines_list)
        parsed_lines = []
        for line_cars in parsed_lines_raw:
            filtered = [c for c in line_cars if c not in scratched_cars]
            if filtered:
                parsed_lines.append(filtered)

        return _core_calculate_s_rate_distribution(active_players, parsed_lines)

    def _compute_winplace_by_car_for_race(self, race_data):
        """1レース分の scraped_data['raceN'] エントリから
        車番→{'win_pred', 'place_pred'} 辞書を作る。

        計算には FCP/PPS/LP/FLR + バンク長 + ライン位置情報を使用。
        欠車選手は計算対象から除外され、キーに含まれない。

        Returns:
            dict { car_no: {'win_pred': "20.5%", 'place_pred': "45.2%"} }
            勝率は合計100%、3連対率は合計300%(分布化)
        """
        if not race_data:
            return {}
        lines_list = race_data.get('lines', []) or []
        players = race_data.get('players', []) or []
        if not lines_list or not players:
            return {}

        # === 前準備: 車番→player、欠車セット、ライン構造正規化 ===
        car_to_p = {}
        scratched_cars = set()
        for p in players:
            try:
                cno = int(p['car_no'])
            except (KeyError, TypeError, ValueError):
                continue
            car_to_p[cno] = p
            if p.get('scratched', False):
                scratched_cars.add(cno)
        parsed_lines_raw = self._normalize_lines(lines_list)
        parsed_lines = []
        for line_cars in parsed_lines_raw:
            filtered = [c for c in line_cars if c not in scratched_cars]
            if filtered:
                parsed_lines.append(filtered)

        # === FCP分布を計算(ライン先頭ベース) ===
        # まず各ラインの先頭FCPを得る
        leaders_data = []
        for line_cars in parsed_lines:
            if not line_cars:
                continue
            head_car = line_cars[0]
            if head_car not in car_to_p:
                continue
            head_p = car_to_p[head_car]
            line_prefs = []
            for c in line_cars:
                if c in car_to_p:
                    pref = str(car_to_p[c].get('prefecture',
                              car_to_p[c].get('pref', ''))).strip()
                    if pref:
                        line_prefs.append(pref)
            comment_kw = _core_parse_fcp_comment(head_p.get('comment', ''))
            kyaku_prof = str(head_p.get('kyaku_profile', '') or head_p.get('kyaku', ''))
            if kyaku_prof.startswith('逃'):   kyaku = '逃'
            elif kyaku_prof.startswith('追'): kyaku = '追'
            elif kyaku_prof.startswith('両') or kyaku_prof.startswith('自在'): kyaku = '両'
            else: kyaku = ''
            # 地元/同県/先輩判定用の追加情報
            self_pref = str(head_p.get('prefecture', head_p.get('pref', ''))).strip()
            self_age = head_p.get('age')
            mark_pref = None
            mark_age = None
            if len(line_cars) >= 2:
                mark_car = line_cars[1]
                if mark_car in car_to_p:
                    mark_p = car_to_p[mark_car]
                    mark_pref = str(mark_p.get('prefecture', mark_p.get('pref', ''))).strip() or None
                    mark_age = mark_p.get('age')
            leaders_data.append({
                'car': head_car, 'h': head_p.get('h_count') or 0,
                'b': head_p.get('b_count') or 0,
                'nige': head_p.get('nige_count') or 0,
                'makuri': head_p.get('makuri_count') or 0,
                'kyaku': kyaku, 'comment_kw': comment_kw, 'line_prefs': line_prefs,
                'self_pref': self_pref, 'self_age': self_age,
                'mark_pref': mark_pref, 'mark_age': mark_age,
            })
        fcp_results = _core_calculate_fcp_distribution(
            leaders_data, venue_pref=self._get_venue_pref()
        ) if leaders_data else []
        # 車番→FCP%(先頭のみ) と 車番→FCP順位(L1/L2タグ判定用)
        fcp_pct_by_head = {sr['car']: sr['fcp_pct'] for sr in fcp_results}
        # FCP%降順で並べた先頭車番リスト → 上位2人を L1/L2 タグ付与
        sorted_heads = sorted(fcp_pct_by_head.items(), key=lambda x: -x[1])
        head_to_tag = {}
        for idx, (car, _) in enumerate(sorted_heads):
            if idx == 0:   head_to_tag[car] = 'L1'
            elif idx == 1: head_to_tag[car] = 'L2'
            else:          head_to_tag[car] = 'OTHER'

        # === 車番→所属ライン情報を作る ===
        # 各車番について: ライン先頭の車番、ライン内位置(1=先頭,2=番手,...)、ラインタグ
        car_to_lineinfo = {}
        for line_cars in parsed_lines:
            if not line_cars:
                continue
            head_car = line_cars[0]
            line_tag = head_to_tag.get(head_car, 'OTHER')
            head_fcp = fcp_pct_by_head.get(head_car, 0)
            for pos, c in enumerate(line_cars, start=1):
                # 単騎判定: ライン1人なら 'SOLO'
                tag = 'SOLO' if len(line_cars) == 1 else line_tag
                car_to_lineinfo[c] = {
                    'line_head_car': head_car,
                    'line_pos': pos,
                    'line_tag': tag,
                    'fcp_line_head': head_fcp,
                }

        # === LP(ライン戦力) を計算 ===
        # 各ラインの構成員 PPS + FLR + 県を使って _core_calculate_lp で算出
        # 単騎(1人ライン)も同じ関数で計算する (LP_LEN_BONUS の単独補正が効く)
        lp_by_line = {}  # ライン先頭車番 → LP値
        for line_cars in parsed_lines:
            if not line_cars:
                continue
            head_car = line_cars[0]
            pps_list = []
            flr_list = []
            line_prefs = []
            for c in line_cars:
                if c in car_to_p:
                    pp = car_to_p[c]
                    pps_val = _core_calculate_pps(
                        score=pp.get('score'),
                        kyu_grade=pp.get('class'),
                        nige=pp.get('nige_count'),
                        makuri=pp.get('makuri_count'),
                        sashi=pp.get('sashi_count'),
                        rank1=pp.get('rank1'),
                        rank2=pp.get('rank2'),
                        rank3=pp.get('rank3'),
                        rank_out=pp.get('rank_out'),
                        win_rate=pp.get('win_rate'),
                        ren2_rate=pp.get('ren2_rate'),
                        ren3_rate=pp.get('ren3_rate'),
                    )
                    if pps_val is not None:
                        pps_list.append(pps_val)
                        # FLR を DB から取得 (LP計算用)
                        pid = pp.get('player_id', '')
                        name = pp.get('name', '')
                        if self.db.has_recent_fall(player_id=pid, name=name):
                            flr_rank = '落車'
                        else:
                            score = self.db.get_score(player_id=pid, name=name)
                            flr_rank = self.get_rank(score) if score is not None else '-'
                        flr_list.append(flr_rank)
                        # 県を取得 (ライン結束用)
                        pref = str(pp.get('prefecture', pp.get('pref', ''))).strip()
                        if pref:
                            line_prefs.append(pref)
            lp_by_line[head_car] = (
                _core_calculate_lp(pps_list, flr_list=flr_list, line_prefs=line_prefs)
                if pps_list else 50
            )

        # === バンク長を取得 ===
        # バンク長は race_info['bank_m'] に格納されている(トップレベルの
        # 'bank_length' は存在しないので、誤って常に400へフォールバックしていた)
        bank_m = race_data.get('race_info', {}).get('bank_m', 400)
        try:
            bank_m = int(bank_m)
        except (TypeError, ValueError):
            bank_m = 400

        # === 予測関数に渡す各選手データを構築 ===
        prediction_input = []
        for p in players:
            if p.get('scratched'):
                continue
            try:
                car = int(p['car_no'])
            except (KeyError, TypeError, ValueError):
                continue
            line_info = car_to_lineinfo.get(car, {
                'line_head_car': car, 'line_pos': 1, 'line_tag': 'SOLO', 'fcp_line_head': 0
            })
            # PPS算出
            pps_val = _core_calculate_pps(
                score=p.get('score'), kyu_grade=p.get('class'),
                nige=p.get('nige_count'), makuri=p.get('makuri_count'),
                sashi=p.get('sashi_count'),
                rank1=p.get('rank1'), rank2=p.get('rank2'),
                rank3=p.get('rank3'), rank_out=p.get('rank_out'),
                win_rate=p.get('win_rate'),
                ren2_rate=p.get('ren2_rate'), ren3_rate=p.get('ren3_rate'),
            )
            # FLR(脚力評価)を DB から取得
            pid = p.get('player_id', '')
            name = p.get('name', '')
            if self.db.has_recent_fall(player_id=pid, name=name):
                flr = '落車'
            else:
                score = self.db.get_score(player_id=pid, name=name)
                flr = self.get_rank(score) if score is not None else '-'
            # LP取得
            lp_val = lp_by_line.get(line_info['line_head_car'], 50)

            prediction_input.append({
                'car':           car,
                'pps':           pps_val or 0,
                'lp':            lp_val,
                'flr':           flr,
                'fcp_line_head': line_info['fcp_line_head'],
                'line_pos':      line_info['line_pos'],
                'line_tag':      line_info['line_tag'],
                'kyaku':         p.get('kyaku_profile') or p.get('kyaku') or '',
                'win_rate':      p.get('win_rate'),
                'ren2_rate':     p.get('ren2_rate'),
                'ren3_rate':     p.get('ren3_rate'),
            })

        # === 予測関数呼び出し ===
        preds = _core_calculate_win_place(prediction_input, bank_m)

        # 文字列フォーマットして返す
        result = {}
        for car, pred in preds.items():
            result[car] = {
                'win_pred':   f"{pred['win_pred']:.1f}%",
                'place_pred': f"{pred['place_pred']:.1f}%",
            }
        return result

    def _add_fcp_to_df_results(self, df):
        """df_results に 'FCP' 列を追加する。

        各レースごとに:
          1. LineFormation 文字列(例 "75/124/36" or "7-5/1-2-4/3-6")を解析
          2. 各ラインの先頭車番と単騎を抽出
          3. それらの選手のH/B/逃/捲/脚質/コメント/県を集めて
             calculate_fcp_distribution() を呼び出し
          4. 結果(fcp_pct)を df_results の該当行に "40.0%" 形式で書き込む
          5. 番手・3番手はそのまま "-" (デフォルト)

        Args:
            df: 元の解析対象 DataFrame (Race, Car, HCount, BCount, NigeCount,
                MakuriCount, Kyaku, Pref, Comment, LineFormation を含む)
        """
        if self.df_results is None or self.df_results.empty:
            return
        # FCP 列を初期化(デフォルト '-')
        self.df_results['FCP'] = '-'

        if df is None or df.empty:
            return

        # レースごとに処理
        for race_no, grp in df.groupby('Race'):
            # ライン構成文字列を取得(レース内で同値なので先頭行から)
            line_str = ""
            if 'LineFormation' in grp.columns:
                v = grp.iloc[0].get('LineFormation', '')
                line_str = str(v) if v else ""
            if not line_str:
                continue

            # 車番 → 選手データ(dict)のマップを作成
            car_to_row = {}
            for _, r in grp.iterrows():
                try:
                    car = int(r.get('Car'))
                except (TypeError, ValueError):
                    continue
                car_to_row[car] = r

            # ライン構成をパース
            lines = self._parse_line_formation(line_str)
            if not lines:
                continue

            # 各ライン先頭・単騎の FCP 計算用データを作成
            leaders_data = []
            for line_cars in lines:
                if not line_cars:
                    continue
                head_car = line_cars[0]
                if head_car not in car_to_row:
                    continue
                head_row = car_to_row[head_car]
                # ライン構成員の県リスト
                line_prefs = []
                for c in line_cars:
                    if c in car_to_row:
                        p = str(car_to_row[c].get('Pref', '')).strip()
                        if p:
                            line_prefs.append(p)
                # コメントキーワード抽出
                comment_kw = _core_parse_fcp_comment(head_row.get('Comment', ''))
                # 地元/同県判定用 (年齢は DataFrame に無いので mark_age は None)
                self_pref = str(head_row.get('Pref', '')).strip()
                mark_pref = None
                if len(line_cars) >= 2 and line_cars[1] in car_to_row:
                    mark_pref = str(car_to_row[line_cars[1]].get('Pref', '')).strip() or None
                leaders_data.append({
                    'car':        head_car,
                    'h':          head_row.get('HCount') or 0,
                    'b':          head_row.get('BCount') or 0,
                    'nige':       head_row.get('NigeCount') or 0,
                    'makuri':     head_row.get('MakuriCount') or 0,
                    'kyaku':      str(head_row.get('Kyaku', '')),
                    'comment_kw': comment_kw,
                    'line_prefs': line_prefs,
                    'self_pref':  self_pref,
                    'self_age':   None,  # 過去結果には年齢データなし
                    'mark_pref':  mark_pref,
                    'mark_age':   None,
                })

            if not leaders_data:
                continue

            # FCP 確率分布を計算
            fcp_results = _core_calculate_fcp_distribution(
                leaders_data, venue_pref=self._get_venue_pref()
            )

            # df_results に書き戻し
            for sr in fcp_results:
                car = sr['car']
                pct = sr['fcp_pct']
                mask = (self.df_results['Race'] == race_no) & (self.df_results['Car'] == car)
                self.df_results.loc[mask, 'FCP'] = f"{pct:.1f}%"

    def _parse_line_formation(self, line_str):
        """ライン構成文字列をパースして車番のリストのリストを返す。

        受け付けるフォーマット例:
          "7-5/1-2-4/3-6"   ハイフン区切り
          "75/124/36"       連結
          "1(23)/4-5/6"     競り(括弧内は同じライン扱い)
          "7-5/1-2-4/3-6 6番単騎"
        """
        if not line_str:
            return []
        import re
        result = []
        # スラッシュで分割
        parts = re.split(r'[\s/／]+', str(line_str).strip())
        for part in parts:
            if not part:
                continue
            # 括弧と区切り文字を除いて数字のみ抽出
            cars = []
            buf = ""
            i = 0
            while i < len(part):
                ch = part[i]
                if ch.isdigit():
                    buf += ch
                    # 2桁車番は競輪では存在しない(1-9)ので1桁ごとに区切る
                    cars.append(int(buf))
                    buf = ""
                # ハイフン、括弧、その他はスキップ
                i += 1
            if cars:
                result.append(cars)
        return result

    def update_treeview(self):
        self.tree.delete(*self.tree.get_children())
        if self.df_results is None: return
        for _, row in self.df_results.iterrows():
            vals = (row['Race'], row['Car'], row['Name'],
                    row.get('FCP', '-'),
                    row.get('PPS', '-'),
                    row['Rank'], row['PrevRank'],
                    row['RawTime'], row['LinePos'], row['PaceAdj'], row['CorTime'], row['Diff'])
            tag = ''
            rank = row['Rank']
            if rank == 'S': tag = 'rank_S'
            elif rank in ['A+', 'A', 'A-']: tag = 'rank_A'
            elif rank in ['落車', '失格', '欠場', '妨害失格', '事故']: tag = 'rank_DNQ'
            self.tree.insert("", "end", values=vals, tags=(tag,))

    def copy_to_clipboard(self):
        """
        評価結果をクリップボードにコピー(タブ区切り、Excel等への貼り付け対応)
        各列: 車番/選手名/FCP/PPS/上がり/位置/補正/最終値/指数/FLR
        """
        if self.df_results is None or self.df_results.empty:
            return
        text_lines = []
        for r_num, grp in self.df_results.groupby('Race'):
            # レースヘッダー
            text_lines.append(f"{self.place_name} {r_num}R")
            # 列ヘッダー(タブ区切り)
            text_lines.append("車番\t選手名\tFCP\tPPS\t上がり\t位置\t補正\t最終値\t指数\tFLR")
            for _, row in grp.iterrows():
                car = row.get('Car', '')
                name = row.get('Name', '')
                si = row.get('FCP', '-')
                pps = row.get('PPS', '-')
                raw_time = row.get('RawTime', '')
                line_pos = row.get('LinePos', '')
                pace_adj = row.get('PaceAdj', '')
                cor_time = row.get('CorTime', '')
                diff = row.get('Diff', '')
                rank = row.get('Rank', '')

                # NaN/None を空文字に
                def _safe(v):
                    if v is None:
                        return ''
                    try:
                        if pd.isna(v):
                            return ''
                    except (TypeError, ValueError):
                        pass
                    return str(v)

                text_lines.append(
                    f"{_safe(car)}\t{_safe(name)}\t{_safe(si)}\t{_safe(pps)}\t{_safe(raw_time)}\t"
                    f"{_safe(line_pos)}\t{_safe(pace_adj)}\t{_safe(cor_time)}\t"
                    f"{_safe(diff)}\t{_safe(rank)}"
                )
            text_lines.append("")  # レース間の空行

        final_text = "\n".join(text_lines)
        self.root.clipboard_clear()
        self.root.clipboard_append(final_text)
        self.root.update()
        messagebox.showinfo("完了", "テキスト形式でコピーしました")

    def save_csv(self):
        if self.df_results is None: return
        path = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")])
        if path:
            self.df_results.to_csv(path, index=False, encoding='cp932')
            messagebox.showinfo("保存", "保存しました")


if __name__ == "__main__":
    if TkinterDnD: root = TkinterDnD.Tk()
    else: root = tk.Tk()
    app = KeirinAnalyzerFinalLogic(root)
    root.mainloop()