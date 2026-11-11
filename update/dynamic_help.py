"""
Akril — 動的ヘルプシステム
全CogとコマンドをBot起動時に自動スキャンし、
実行者の権限レベルに応じたコマンドのみを表示する。
新機能が追加されると自動的にヘルプに反映される。

権限レベル:
  owner  (Bot制作者) → 全コマンドを表示
  admin  (管理者)   → 管理者用 + メンバー用を表示
  member (メンバー) → メンバー用のみ表示

検出方法:
  1. コマンドのチェック関数を inspect で解析
     → @has_permissions(administrator=True) → admin
     → @is_owner() → owner
  2. OWNER_COMMANDS / MEMBER_COMMANDS で上書き可能
     （本文内で権限チェックするコマンドに使用）
  3. どちらにも該当しない → member
"""
from __future__ import annotations

import inspect
from typing import Any

import discord
from discord.ext import commands

from utils import load_config

# ── 権限上書きセット ──────────────────────────────────────────────
# デコレータではなく本文内で _is_owner() チェックをするコマンド
OWNER_COMMANDS: set[str] = {
    "owner", "owner servers", "owner leave",
    "clone restore", "clone sync", "clone flatten", "clone delete",
    "limit on", "limit off",
    "wn clear",
    "akrilmove export", "akrilmove import",
    "akrilmove list", "akrilmove info", "akrilmove delete",
}

# メンバー全員が使えるコマンド（管理者チェックを外しているもの）
MEMBER_COMMANDS: set[str] = {
    "kuzi", "uicon", "emoji", "sticker",
    "emojilist", "stickerlist", "vcc", "akrilinfo",
}

# ── Cog表示名マッピング ────────────────────────────────────────────
COG_NAMES: dict[str | None, str] = {
    None:                   "⚙️ 基本設定",
    "AkrilInfo":            "ℹ️ Akril情報",
    "AkrilMigrate":         "🔄 機能引き継ぎ",
    "AntiRaidStrict":       "🛡️ 荒らし対策",
    "AuthButton":           "🔐 ボタン認証",
    "AutoBan":              "🔨 自動BAN",
    "BumpNotifier":         "📣 Bump通知",
    "Dashboard":            "📊 ダッシュボード",
    "DynamicHelp":          "📋 ヘルプ",
    "EarthquakeMonitor":    "🌊 地震・津波速報",
    "EmojiConverter":       "😀 絵文字変換",
    "ErrorReporter":        "🐛 エラーレポート",
    "ImageArchive":         "🖼️ 画像アーカイブ",
    "Kuzi":                 "🎋 おみくじ",
    "MemberLimit":          "🚫 人数制限",
    "NSFWFilter":           "🔞 NSFWフィルター",
    "OwnerControl":         "👑 制作者コントロール",
    "ParticipationTracker": "📈 参加状況",
    "PresenceRotation":     "🎮 ステータス",
    "ReactionRoleExt":      "🎭 ロールパネル",
    "SecurityAdmin":        "🛡️ セキュリティ管理",
    "SecuritySuite":        "👁️ セキュリティ監視",
    "ServerClone":          "📋 サーバー複製",
    "ServerInfo":           "🏠 サーバー情報",
    "UserIcon":             "🖼️ ユーザーアイコン",
    "VoiceVoxTTS":          "🔊 読み上げTTS",
    "WarnSystem":           "⚠️ 警告・制裁",
    "WelcomeSystem":        "👋 ウェルカム",

    # ── ミニゲーム・経済 ──
    "Economy":              "💰 共通通貨",
    "BlackJack":            "🃏 ブラックジャック",
    "StockMarket":          "📈 仮想株式市場",
    "Farm":                 "🌱 畑",
    "Lottery":              "🎟️ 宝くじ",
    "RoleShop":             "🏪 ロールショップ",
    "Achievement":          "🏆 実績",
    "EconomyLink":          "🎁 活動報酬・特典",

    # ── ユーティリティ ──
    "MusicPlayer":          "🎵 ミュージック",
    "Upscale":              "✨ 画像高画質化",
    "ServerIcon":           "🏞️ サーバーアイコン",
    "VCInfo":               "🔊 VC統計",
    "MessageManagement":    "🧹 メッセージ管理",
    "GmailNotifier":        "📧 Gmail通知",

    # ── v4 で追加 ──
    "ServerSetup":          "🧭 初期設定",
    "CommandGuard":         "🚧 コマンドガード",
    "JoinGuard":            "🚪 参加時ガード",
    "AdminWatch":           "🛡️ 管理者監視",
    "PermSnapshot":         "📸 権限スナップショット",
    "AuditTimeline":        "📜 監査タイムライン",
    "AIChatCog":            "💬 AIチャット",
    "AIAction":             "🤖 自然言語コマンド",

    # ── モデレーション ──
    "Moderation":           "🔨 BAN・キック・タイムアウト",
    "TicketSystem":         "🎫 チケット（整理券）",

    # ── 2026-09-12 追加 ──
    "RateGuard":            "⏱️ レート制限",

    # ── 2026-09-23 追加 ──
    "UserApp":              "🌐 ユーザーインストール",

    # ── 2026-09-27 追加 ──
    "SlashBridge":          "➡️ スラッシュ対応",

    # ── 2026-09-10 追加 ──
    "AkrilWarningMemberLog": "📒 処分ログ",
    "NotifyMe":             "🔔 個人あてのお知らせ",
    "Profile":              "👤 プロフィール",
    "Shiritori":            "🔤 しりとり",

    # ── 引っ越し ──
    "FullMigrate":          "📦 丸ごと引っ越し",

    # ── 内部・検証用 ──
    "SlashTest":            "🧪 スラッシュ検証",
}

# ── コマンド説明レジストリ ────────────────────────────────────────
CMD_DESCRIPTIONS: dict[str, str] = {
    # 基本設定 (bot.py)
    "help":           "ヘルプを表示",
    "settings":       "現在の設定を一覧表示",
    "toggle":         "モジュールON/OFF切替 (vt_scan/gatekeeper/tracer/url_filter/"
                      "antispam/antiraid/autorole/reaction_role/auth_chat/warn_filter)",
    "setchannel":     "ログchを設定 (gatekeeper/tracer/report/url_log)",
    "setautorole":    "入室時自動付与ロールを設定",
    "setauthrole":    "認証ロールを設定",
    "roll":           "リアクションロールパネルを作成（最大9ロール）",
    "purge_user":     "指定ユーザーのメッセージを削除",
    # セキュリティ管理
    "sec":            "セキュリティ管理ヘルプ",
    "sec status":     "全セキュリティ設定を一覧表示",
    "sec toggle":     "セキュリティ機能ON/OFF",
    "sec log":        "セキュリティログchを設定",
    "sec honeypot":   "ハニーポットchを設定",
    "sec trust":      "全監視除外ロールを追加",
    "sec urlbypass":  "URLフィルター除外ロールをトグル",
    "sec lockdown":   "全chの送信を禁止",
    "sec unlock":     "ロックダウンを解除",
    # 警告・制裁
    "wn":             "ユーザーに警告を発行",
    "wn list":        "警告履歴を表示",
    "wn remove":      "警告カウントを減らす",
    "wn reset":       "警告カウントをリセット（履歴保持）",
    "wn clear":       "警告を完全リセット（制作者のみ）",
    "wn status":      "警告設定と統計を表示",
    "wn config":      "警告設定を変更",
    # NSFWフィルター
    "nsfw":           "NSFWフィルターのヘルプ・設定表示",
    "nsfw on":        "NSFWフィルターを有効化",
    "nsfw off":       "NSFWフィルターを無効化",
    "nsfw threshold": "検出閾値を変更 (0.1〜1.0)",
    "nsfw label":     "ラベル別閾値を変更",
    "nsfw labels":    "ラベル別閾値一覧を表示",
    "nsfw exempt":    "除外チャンネルを追加/解除",
    "nsfw log":       "ログchを設定",
    "nsfw testmode":  "テストモード切替（管理者も検査対象）",
    "nsfw status":    "現在の設定を表示",
    # Bump通知
    "bump":           "Bump通知ヘルプ・設定表示",
    "bump on":        "Bump通知を有効化",
    "bump off":       "Bump通知を無効化",
    "bump channel":   "通知先chを設定",
    "bump mention":   "メンション対象を設定",
    "bump status":    "設定と残り時間を表示",
    "bump test":      "テスト通知を送信",
    # おみくじ
    "kuzi":           "おみくじを引く（全員）",
    "kuzi limit":     "1日の回数制限を変更",
    "kuzi reset":     "回数をリセット",
    "kuzi status":    "設定・確率一覧を表示",
    # 人数制限
    "limit":          "人数制限ヘルプ・設定表示",
    "limit set":      "上限人数を設定",
    "limit remove":   "上限を解除",
    "limit message":  "キック時DMメッセージを変更",
    "limit status":   "設定・充填率を表示",
    "limit on":       "有効化（制作者のみ）",
    "limit off":      "無効化（制作者のみ）",
    # ダッシュボード
    "dashboard":      "ダッシュボードヘルプ",
    "dashboard setup":"ダッシュボードを設置",
    "dashboard stop": "自動更新を停止",
    "dashboard update":"今すぐ手動更新",
    "dashboard clean": "置き去りになった古いダッシュボードを削除（使用中の3通は残す）",
    "dashboard status":"設定状況を確認",
    # ロールパネル拡張
    "rolladd":        "既存パネルにロールを追加",
    "rollremove":     "パネルからロールを削除",
    "rolllist":       "パネルの登録状況を確認",
    # ボタン認証
    "auth":           "ボタン認証の状態と設定を表示",
    "auth panel":     "認証パネルを設置（設置ごとにボタンの識別子が新しくなる）",
    "auth role":      "認証ロールを設定",
    "auth mode":      "障壁の方式を切替（button=押すだけ / emoji=画像を見て選ぶ / captcha=DMで文字入力 / passphrase=合言葉）",
    "auth speed":     "反応時間チェックの切替（回答が速すぎる相手を弾く）例: !auth speed on 1.5",
    "auth wait":      "参加から認証までの最低待機秒数を設定（0で無効）",
    "auth attempts":  "何回目の誤答で管理者の承認待ちに送るかを設定",
    "auth risk":      "参加時リスクとの連動を切替（高リスクは承認待ちに送る）例: !auth risk on 61",
    "auth phrase":    "合言葉を設定（passphrase 方式用・コマンドは自動削除される）",
    "auth question":  "合言葉を尋ねる質問文を設定（45文字まで）",
    "auth title":     "パネルタイトルをカスタマイズ",
    "auth desc":      "パネル説明文をカスタマイズ（空にすると方式に応じて自動生成）",
    "auth log":       "誰がいつ認証したか・どこで失敗したかの履歴",
    "auth pending":   "管理者の承認を待っている人の一覧",
    "auth revoke":    "指定ユーザーの認証を取り消して再認証させる",
    "auth test":      "設定した障壁を自分で試す（ロールは付与されない）",
    # 自動BAN
    "autoban":        "自動BANヘルプ",
    "autoban add":    "BANリストに追加",
    "autoban remove": "BANリストから削除",
    "autoban list":   "登録一覧を表示",
    # 情報
    "akrilinfo":      "バージョン・稼働時間・安全度スコアを表示",
    "serverinfo":     "サーバー詳細情報を表示",
    "check":          "メンバーの発言状況をリスト化",
    "uicon":          "ユーザーのアイコンを表示（全員）",
    "eqset":          "地震速報の送信chを設定",
    # 絵文字変換
    "emoji":          "絵文字を画像化（全員）",
    "sticker":        "スタンプを画像化（全員）",
    "emojilist":      "サーバーの絵文字一覧を表示",
    "stickerlist":    "サーバーのスタンプ一覧を表示",
    # 制作者コントロール
    "owner":          "制作者コントロールヘルプ（制作者のみ）",
    "owner servers":  "参加サーバー一覧を表示",
    "owner leave":    "指定サーバーから退出",
    # サーバー複製
    "clone":          "サーバー構造のバックアップ（構造のみ・設定は !akrilmove・両方は !migrate）",
    "clone backup":   "サーバー構造だけをバックアップ（ch/ロール/絵文字/サーバー設定。Akrilの設定は含まない）",
    "clone restore":  "サーバー構造だけを復元（制作者のみ・Akrilの設定は別途 !akrilmove import）",
    "clone sync":     "メンバーのロールを同期（制作者のみ）",
    "clone flatten":  "サーバーをnullのみにする（制作者のみ）",
    "clone list":     "バックアップ一覧を表示",
    "clone info":     "バックアップ詳細を表示",
    "clone delete":   "バックアップを削除（制作者のみ）",
    # 機能引き継ぎ
    "akrilmove":          "Akrilの設定だけの引き継ぎ（構造は !clone・両方まとめては !migrate）",
    "akrilmove export":   "Akrilの設定だけを書き出す（チャンネル・ロールは作られない。両方運ぶなら !migrate export）",
    "akrilmove import":   "Akrilの設定だけを引き継ぐ（同名のch/ロールが無いと未マッチになる。先に !clone restore か !migrate を使う）",
    "akrilmove list":     "エクスポート一覧を表示",
    "akrilmove info":     "エクスポート詳細を確認",
    "akrilmove delete":   "エクスポートを削除",
    # 読み上げ
    "vc":             "VC参加/退出（自動読み上げ開始）",
    "vcc":            "自分の読み上げ声を変更（全員使用可）",
    "tts":            "TTS設定ヘルプ",
    "tts speed":      "話速を変更 (0.5〜2.0)",
    "tts maxlen":     "最大文字数を変更",
    "tts skip":       "現在の音声をスキップ",
    "tts default":    "サーバー全体の既定話者を変更（声を設定していない人に適用）",
    "tts reset":      "ユーザーの個別設定をリセット",
    "tts status":     "TTS設定を表示",
    # ウェルカム
    "welcome":            "ウェルカムメッセージヘルプ",
    "welcome on":         "有効化",
    "welcome off":        "無効化",
    "welcome channel":    "送信chを設定",
    "welcome mode":       "選択モードを変更 (random/sequential)",
    "welcome test":       "テスト送信",
    "welcome list":       "メッセージ一覧を表示（10件/ページ）",
    "welcome preview":    "指定番号のメッセージをプレビュー",
    "welcome add":        "メッセージを追加",
    "welcome remove":     "メッセージを削除",
    "welcome avatar":     "アバター表示切替",
    "welcome age":        "アカウント年齢表示切替",
    "welcome listall":    "全メッセージを一括表示（制作者のみ）",
    # エラーレポート
    "errlog":         "エラーログヘルプ",
    "errlog set":     "送信先chを設定",
    "errlog mute":    "指定エラーの通知を抑制/解除",
    "errlog list":    "全エラー一覧を表示",
    "errlog test":    "テスト通知を送信",

    # ── 共通通貨 ──
    "eco":            "所持コインと累計損益を確認",
    "eco balance":    "所持コインを確認",
    "eco give":       "指定ユーザーにコインを付与",
    "eco take":       "指定ユーザーからコインを没収",
    "eco reset":      "経済データを初期化（対象未指定で全員）",

    # ── ブラックジャック ──
    "bj balance":     "残高と対戦成績を確認",
    "bj bonus":       "デイリーボーナスを受け取る",
    "bj stats":       "勝敗・連勝・累計損益を表示",
    "bj top":         "所持コインのランキング",
    "bj give":        "指定ユーザーにコインを付与",
    "bj reset":       "対戦データを初期化（対象未指定で全員）",

    # ── 仮想株式市場 ──
    "stock":          "株式市場のヘルプと概要",
    "stock list":     "上場している銘柄の一覧",
    "stock info":     "ローソク足チャートと詳細情報",
    "stock buy":      "株を購入（all で全額投資）",
    "stock sell":     "株を売却（all で全株売却）",
    "stock portfolio":"保有株と損益を確認",
    "stock create":   "新しい銘柄を上場",
    "stock delete":   "銘柄を上場廃止（保有株は失われます）",
    "stock setprice": "株価を手動で設定",
    "stock event on": "自動イベントを有効化",
    "stock event off":"自動イベントを無効化",

    # ── 畑 ──
    "farm set":       "畑の設定を変更",
    "farm reset":     "畑データを初期化（対象未指定で全員）",

    # ── 宝くじ ──
    "lottery remove": "チケットを削除",

    # ── ロールショップ ──
    "shop info":              "アイテムの詳細を表示",
    "shop buy":               "ロールを購入",
    "shop sell":              "購入したロールを売却",
    "shop set":               "ショップの設定を変更",
    "shop set sellback":      "売却機能の有効・無効",
    "shop set sellback rate": "売却時の払い戻し率を設定",

    # ── 実績 ──
    "ach":            "自分の実績解除状況を表示",
    "ach list":       "全実績の一覧",
    "ach add":        "実績を追加",
    "ach remove":     "実績を削除",
    "ach grant":      "実績を手動で付与",
    "ach revoke":     "付与した実績を取り消す",
    "ach channel":    "解除通知の送信先chを設定",
    "ach reset":      "実績データを初期化（対象未指定で全員）",

    # ── ミュージック ──
    "music":          "ミュージックプレイヤーのヘルプ",
    "music list":     "再生できる曲の一覧",
    "music join":     "VCに参加",
    "music leave":    "VCから退出",
    "music play":     "指定した曲を再生",
    "music add":      "再生キューに追加",
    "music queue":    "再生キューを表示",
    "music np":       "再生中の曲を表示",
    "music skip":     "次の曲へスキップ",
    "music stop":     "再生を停止してキューを空に",
    "music pause":    "一時停止",
    "music resume":   "再生を再開",
    "music volume":   "音量を変更",
    "music shuffle":  "キューをシャッフル",
    "music loop":     "ループ再生の切替",

    # ── 警告・制裁の詳細設定 ──
    "wn config timeout":  "何回目の警告でタイムアウトするか",
    "wn config ban":      "何回目の警告でBANするか",
    "wn config duration": "タイムアウトの長さを設定",
    "wn config repeat":   "繰り返し違反の扱いを設定",
    "wn config log":      "警告ログの送信先chを設定",

    # ── Gmail通知 ──
    "gmail channel":  "通知先chを設定",
    "gmail mute":     "指定キーワードの通知を抑制/解除",
    "gmail list":     "現在の設定を確認",

    # ── チケット（整理券） ──
    "ticket":            "チケットを受け取る（1人1枚・専用の相談スペースが作られます）",
    "ticket status":     "自分のチケットの状態を確認",
    "ticket on":         "チケット機能を有効化",
    "ticket off":        "チケット機能を無効化",
    "ticket panel":      "チケット受け取りパネルを設置",
    "ticket forum":      "スレッドを作るフォーラムchを設定",
    "ticket role":       "対応担当のロールを設定",
    "ticket max":        "1人が持てるチケットの枚数を設定",
    "ticket list":       "発行中のチケット一覧",
    "ticket status_all": "全員のチケット状態を一覧",
    "ticket expire":     "指定ユーザーのチケットを失効（また取り直せる）",
    "ticket revoke":     "指定ユーザーの受け取り権限を廃棄（以後発行不可）",
    "ticket restore":    "廃棄した受け取り権限を復活",

    # ── 処分ログ (AkrilWarningMemberLog) ──
    "awl":            "Akril が下した処分の台帳（概要とヘルプ）",
    "awl user":       "指定ユーザーの処分履歴と累積回数",
    "awl list":       "サーバー全体の処分ログを新しい順に表示",
    "awl stats":      "処分の種類別・期間別の集計",
    "awl top":        "処分スコアの高いユーザー順",
    "awl search":     "理由・詳細を全文検索",
    "awl clear":      "指定ユーザーの記録と累積回数を削除",

    # ── 個人あてのお知らせ ──
    "notify":         "自分あてのお知らせ設定（既定は無効）",
    "notify on":      "お知らせを受け取る（DMに届きます）",
    "notify off":     "お知らせを止める",
    "notify farm":    "畑の収穫のお知らせを切替",
    "notify perk":    "特典の失効のお知らせを切替",
    "notify daily":   "デイリー取り忘れのお知らせを切替",
    "notify hour":    "デイリーのお知らせ時刻を設定（0〜23・日本時間）",
    "notify dm":      "お知らせの送り先をDMにする",
    "notify here":    "お知らせの送り先をこのチャンネルにする",
    "notify test":    "お知らせのテスト送信",

    # ── プロフィール ──
    "me":             "コイン・活動・ミニゲーム・VC・実績を1枚にまとめて表示",
    "rank":           "コイン・VC・発言数などの順位をまとめて表示",

    # ── しりとり ──
    "sr":             "しりとりの状態とヘルプ",
    "sr start":       "このチャンネルでしりとりを開始",
    "sr end":         "しりとりを終了",
    "sr rank":        "しりとりの通算成績ランキング",
    "sr rule":        "しりとりのルールと報酬の条件",
    "sr reward":      "しりとり1語あたりの報酬コインを設定",
    "sr cap":         "しりとり報酬の1日あたり回数上限を設定",
    "sr on":          "しりとりを有効化",
    "sr off":         "しりとりを無効化",

    # ── 参加時ガード（追加分） ──
    "join timeout":   "高リスク判定時のタイムアウト日数を設定（0で無効）",

    # ── ユーザーインストール（制作者専用） ──
    "userapp":          "ユーザーインストール（登録制）の状態と、どこでも使えるスラッシュコマンドの一覧",
    "userapp add":      "スラッシュコマンドを使えるユーザーを登録（制作者のみ・IDでも指定可）",
    "userapp remove":   "登録を外す（制作者自身は外せない）",
    "userapp list":     "登録ユーザーの一覧",
    "userapp requests": "登録されずに断られた人の一覧（そのまま登録できる）",
    "userapp clearreq": "登録待ちの記録を消去",
    "userapp scope":    "登録制の適用範囲（everywhere=どこでも必須 / outside=Akrilが居る鯖の中だけ不要）",
    "userapp sync":     "スラッシュコマンドを Discord へ登録（反映に最大1時間）",
    "userapp stats":    "スラッシュコマンドの利用状況",
    "userapp on":       "スラッシュコマンドへの応答を再開",
    "userapp off":      "スラッシュコマンドへの応答を一時停止（登録は残す）",

    # ── スラッシュ対応（制作者専用） ──
    "slash":         "どのコマンドを / でも使えるようにしたかの集計",
    "slash list":    "グループごとの判定結果と見送った理由",
    "slash enable":  "見送ったグループを強制的に / 対応へ加える",
    "slash disable": "グループを / 対応から外す",
    "slash sync":    "/ コマンドを Discord へ登録（これを実行するまで反映されない）",
    "slash on":      "橋渡しを有効にして次の起動で変換する",
    "slash off":     "橋渡しを無効にしてプレフィックス専用に戻す",


    # ── 内部・検証用 ──
    "ratestat":       "レート制限の状態を表示（制作者専用）",
}

# ── 権限レベル定数 ────────────────────────────────────────────────
LVL_OWNER  = "owner"
LVL_ADMIN  = "admin"
LVL_MEMBER = "member"

LVL_LABEL = {
    LVL_OWNER:  "👑 Bot制作者用",
    LVL_ADMIN:  "🛡️ 管理者用",
    LVL_MEMBER: "👥 メンバー用",
}
LVL_COLOR = {
    LVL_OWNER:  discord.Color.red(),
    LVL_ADMIN:  discord.Color.gold(),
    LVL_MEMBER: discord.Color.blurple(),
}
LVL_VISIBLE = {
    LVL_OWNER:  {LVL_OWNER, LVL_ADMIN, LVL_MEMBER},
    LVL_ADMIN:  {LVL_ADMIN, LVL_MEMBER},
    LVL_MEMBER: {LVL_MEMBER},
}


# ══════════════════════════════════════════════════════════════════
# 権限レベル自動検出
# ══════════════════════════════════════════════════════════════════
def _inspect_checks(checks: list) -> str | None:
    """コマンドのチェック関数を解析して権限レベルを返す"""
    for chk in checks:
        qname = getattr(chk, "__qualname__", "") or ""
        # @commands.is_owner()
        if "is_owner" in qname:
            return LVL_OWNER
        # @commands.has_permissions(...) / @commands.has_guild_permissions(...)
        if "has_permissions" in qname or "has_guild_permissions" in qname:
            try:
                cv = inspect.getclosurevars(chk)
                perms: dict = cv.nonlocals.get("permissions", {})
                if perms.get("administrator"):
                    return LVL_ADMIN
                if perms:
                    return LVL_ADMIN  # 何らかの権限要求 → 管理者扱い
            except Exception:
                pass
            return LVL_ADMIN
        # @commands.has_any_role / manage_ 系
        if "manage_" in qname.lower() or "has_any_role" in qname.lower():
            return LVL_ADMIN
    return None


def _detect_level(cmd: commands.Command, parent_checks: list | None = None) -> str:
    """コマンドの権限レベルを判定（上書き → チェック解析 → 親継承 → デフォルト）"""
    qname = cmd.qualified_name

    # 明示的上書き
    if qname in OWNER_COMMANDS:
        return LVL_OWNER
    if qname in MEMBER_COMMANDS:
        return LVL_MEMBER

    # 自身のチェック関数を解析
    level = _inspect_checks(cmd.checks)
    if level:
        return level

    # 親グループのチェック関数を継承
    if parent_checks:
        level = _inspect_checks(parent_checks)
        if level:
            return level

    return LVL_MEMBER


# ══════════════════════════════════════════════════════════════════
# コマンドスキャン
# ══════════════════════════════════════════════════════════════════
def _cmd_signature(cmd: commands.Command) -> str:
    sig = f"!{cmd.qualified_name}"
    if cmd.signature:
        sig += f" {cmd.signature}"
    return sig.strip()


def _cmd_description(cmd: commands.Command) -> str:
    return (
        CMD_DESCRIPTIONS.get(cmd.qualified_name)
        or cmd.brief
        or (cmd.help or "").split("\n")[0]
        or "—"
    )


def is_secret(cmd: commands.Command) -> bool:
    """`extras={"secret": True}` が付いたコマンドは存在ごと伏せる。

    !help にも AIチャットにもスラッシュ一覧にも出さない。
    「制作者以外にはコマンドが存在しないのと同じ」を1か所で担保する印。
    """
    try:
        return bool(getattr(cmd, "extras", None) and cmd.extras.get("secret"))
    except Exception:  # noqa: BLE001
        return False


def _add_cmd(
    cmd: commands.Command,
    cat: str,
    result: dict[str, list[dict[str, Any]]],
    seen: set[str],
    parent_checks: list | None = None,
) -> None:
    if is_secret(cmd):
        return
    if cmd.qualified_name in seen:
        return
    seen.add(cmd.qualified_name)
    result.setdefault(cat, []).append({
        "name":  cmd.qualified_name,
        "sig":   _cmd_signature(cmd),
        "desc":  _cmd_description(cmd),
        "level": _detect_level(cmd, parent_checks),
    })


def scan_all_commands(bot: commands.Bot) -> dict[str, list[dict[str, Any]]]:
    """
    全コマンドをスキャンし {カテゴリ名: [コマンド情報, ...]} を返す。
    新しいCogが追加されると自動的にスキャン対象になる。
    """
    result:  dict[str, list[dict]] = {}
    seen:    set[str] = set()

    # Cog コマンド
    for cog_cls, cog in bot.cogs.items():
        cat = COG_NAMES.get(cog_cls, f"🔧 {cog_cls}")
        for cmd in cog.get_commands():
            if is_secret(cmd):
                continue
            _add_cmd(cmd, cat, result, seen)
            if isinstance(cmd, commands.Group):
                for sub in cmd.commands:
                    if is_secret(sub):
                        continue
                    _add_cmd(sub, cat, result, seen, cmd.checks)
                    if isinstance(sub, commands.Group):
                        for subsub in sub.commands:
                            _add_cmd(subsub, cat, result, seen, cmd.checks)

    # Cog に属さないコマンド（bot.py 直定義）
    cat = COG_NAMES.get(None, "⚙️ 基本設定")
    for cmd in bot.commands:
        if cmd.cog is None:
            _add_cmd(cmd, cat, result, seen)
            if isinstance(cmd, commands.Group):
                for sub in cmd.commands:
                    _add_cmd(sub, cat, result, seen, cmd.checks)

    return result


def filter_commands(
    categories: dict[str, list[dict]],
    user_level: str,
) -> dict[str, list[dict]]:
    """ユーザーの権限レベルに応じてコマンドを絞り込む"""
    visible = LVL_VISIBLE[user_level]
    out = {}
    for cat, cmds in categories.items():
        filtered = [c for c in cmds if c["level"] in visible]
        if filtered:
            out[cat] = filtered
    return out


# ══════════════════════════════════════════════════════════════════
# ページネーション View
# ══════════════════════════════════════════════════════════════════
class HelpView(discord.ui.View):
    def __init__(self, pages: list[discord.Embed], author_id: int) -> None:
        super().__init__(timeout=120)
        self.pages     = pages
        self.page      = 0
        self.author_id = author_id
        self._refresh_buttons()

    def _refresh_buttons(self) -> None:
        self.btn_prev.disabled = self.page == 0
        self.btn_next.disabled = self.page >= len(self.pages) - 1
        self.btn_info.label    = f"{self.page + 1} / {len(self.pages)}"

    async def interaction_check(self, i: discord.Interaction) -> bool:
        if i.user.id != self.author_id:
            await i.response.send_message("このヘルプはあなた用ではありません。", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def btn_prev(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        self.page -= 1
        self._refresh_buttons()
        await i.response.edit_message(embed=self.pages[self.page], view=self)

    @discord.ui.button(label="? / ?", style=discord.ButtonStyle.secondary, disabled=True)
    async def btn_info(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        await i.response.defer()

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def btn_next(self, i: discord.Interaction, _: discord.ui.Button) -> None:
        self.page += 1
        self._refresh_buttons()
        await i.response.edit_message(embed=self.pages[self.page], view=self)

    async def on_timeout(self) -> None:
        for c in self.children:
            c.disabled = True


# ══════════════════════════════════════════════════════════════════
# ページ生成
# ══════════════════════════════════════════════════════════════════
CMDS_PER_PAGE = 12   # 1ページに表示するコマンド最大数

LVL_BADGE = {
    LVL_OWNER:  "👑",
    LVL_ADMIN:  "🛡️",
    LVL_MEMBER: "👥",
}

def build_pages(
    filtered: dict[str, list[dict]],
    user_level: str,
    total_categories: int,
    total_cmds: int,
) -> list[discord.Embed]:
    label = LVL_LABEL[user_level]
    color = LVL_COLOR[user_level]

    # ── 表紙ページ ──
    cover_lines = [
        f"**実行者の権限:** {label}",
        f"**表示コマンド数:** {sum(len(v) for v in filtered.values())} / {total_cmds}",
        f"**カテゴリ数:** {len(filtered)} / {total_categories}",
        "",
        "◀▶ ボタンでページを切り替えてください。",
        "",
        "**バッジ凡例:**",
        f"{LVL_BADGE[LVL_OWNER]} Bot制作者のみ",
        f"{LVL_BADGE[LVL_ADMIN]} 管理者以上",
        f"{LVL_BADGE[LVL_MEMBER]} 全員使用可",
        "",
        "**カテゴリ一覧:**",
    ]
    for cat, cmds in filtered.items():
        cover_lines.append(f"• {cat} — {len(cmds)}コマンド")

    cover = discord.Embed(
        title="📋 Akril コマンドヘルプ",
        description="\n".join(cover_lines),
        color=color,
    )
    cover.set_footer(text="Akril 動的ヘルプシステム — 新機能は自動反映されます")
    pages = [cover]

    # ── カテゴリ別ページ ──
    all_items: list[tuple[str, list[dict]]] = list(filtered.items())

    i = 0
    while i < len(all_items):
        cat, cmds = all_items[i]
        embed = discord.Embed(title=f"📋 {cat}", color=color)

        # コマンドをレベル順でソート
        level_order = [LVL_OWNER, LVL_ADMIN, LVL_MEMBER]
        cmds_sorted = sorted(cmds, key=lambda c: (level_order.index(c["level"]), c["name"]))

        # CMDS_PER_PAGE 件ずつに分割（同カテゴリが長い場合）
        for chunk_start in range(0, len(cmds_sorted), CMDS_PER_PAGE):
            chunk = cmds_sorted[chunk_start:chunk_start + CMDS_PER_PAGE]
            if chunk_start > 0:
                # 同カテゴリの続き → 新ページ
                embed = discord.Embed(title=f"📋 {cat}（続き）", color=color)

            lines = []
            for cmd in chunk:
                badge = LVL_BADGE[cmd["level"]]
                lines.append(f"{badge} `{cmd['sig']}`\n　↳ {cmd['desc']}")

            embed.description = "\n".join(lines)
            pages.append(embed)

        i += 1

    # ページ番号をフッターに設定
    for idx, page in enumerate(pages):
        page.set_footer(
            text=f"ページ {idx + 1} / {len(pages)}  |  Akril 動的ヘルプ"
        )

    return pages


# ══════════════════════════════════════════════════════════════════
# Cog
# ══════════════════════════════════════════════════════════════════
class DynamicHelp(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot       = bot
        self._cfg      = load_config()
        self._owner_ids: set[int] = set(self._cfg.get("owner_ids", []))

    def _user_level(self, ctx: commands.Context) -> str:
        if ctx.author.id in self._owner_ids:
            return LVL_OWNER
        if isinstance(ctx.author, discord.Member) and ctx.author.guild_permissions.administrator:
            return LVL_ADMIN
        return LVL_MEMBER

    @commands.command(name="help", aliases=["h"])
    async def help_cmd(self, ctx: commands.Context, target: str | None = None) -> None:
        """
        権限レベル別のコマンドヘルプを表示。
        [target]: owner / admin / member（省略で自動判定）
        """
        # ── 表示レベルの決定 ──
        requester_level = self._user_level(ctx)

        if target:
            t = target.lower()
            level_map = {"owner": LVL_OWNER, "admin": LVL_ADMIN, "member": LVL_MEMBER,
                         "制作者": LVL_OWNER, "管理者": LVL_ADMIN, "メンバー": LVL_MEMBER}
            show_level = level_map.get(t)
            if not show_level:
                await ctx.send(embed=discord.Embed(
                    title="❌ 引数エラー",
                    description="`!help [owner|admin|member]` の形式で指定してください。",
                    color=discord.Color.red(),
                ))
                return
            # 自分より上のレベルは表示できない
            order = [LVL_MEMBER, LVL_ADMIN, LVL_OWNER]
            if order.index(show_level) > order.index(requester_level):
                await ctx.send(embed=discord.Embed(
                    title="🔒 権限不足",
                    description="自分の権限レベルより上のヘルプは表示できません。",
                    color=discord.Color.red(),
                ))
                return
        else:
            show_level = requester_level

        # ── コマンドスキャン ──
        all_cats  = scan_all_commands(self.bot)
        total_cmd = sum(len(v) for v in all_cats.values())
        filtered  = filter_commands(all_cats, show_level)

        if not filtered:
            await ctx.send(embed=discord.Embed(
                title="📋 コマンドなし",
                description="あなたが使用できるコマンドはありません。",
                color=discord.Color.dark_gray(),
            ))
            return

        # ── ページ生成 → 送信 ──
        pages = build_pages(filtered, show_level, len(all_cats), total_cmd)
        view  = HelpView(pages, ctx.author.id)
        await ctx.send(embed=pages[0], view=view)

    @help_cmd.error
    async def help_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.BadArgument):
            await ctx.send(embed=discord.Embed(
                title="❌ 引数エラー",
                description="`!help [owner|admin|member]`",
                color=discord.Color.red(),
            ))


async def setup(bot: commands.Bot) -> None:
    # bot.py の既存 !help を取り除いてから追加
    bot.remove_command("help")
    await bot.add_cog(DynamicHelp(bot))
    print("[DynamicHelp] 動的ヘルプシステムを読み込みました")