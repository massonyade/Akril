# Akril 初期設定ガイド

はじめて動かすまでの手順です。上から順にやれば動きます。
**所要時間はだいたい 15 分**（任意の機能を入れなければ 5 分ほど）。

- [1. Bot を作る](#1-bot-を作る)
- [2. インストールする](#2-インストールする)
- [3. config.json を書く](#3-configjson-を書く)
- [4. サーバーに招待する](#4-サーバーに招待する)
- [5. 起動する](#5-起動する)
- [6. サーバー側の設定](#6-サーバー側の設定)
- [7. 認証を設置する（任意）](#7-認証を設置する任意)
- [8. スラッシュコマンドを登録する（任意）](#8-スラッシュコマンドを登録する任意)
- [9. 任意の機能を足す](#9-任意の機能を足す)
- [困ったとき](#困ったとき)

---

## 1. Bot を作る

[Discord Developer Portal](https://discord.com/developers/applications) を開きます。

1. **New Application** → 名前を入れて作成
2. 左メニューの **Bot** を開く
3. **Reset Token** を押してトークンをコピー
   （このトークンは**パスワードと同じ**です。誰にも見せないでください）

### 特権インテントを3つ全部オンにする

同じ **Bot** のページを下にスクロールし、以下を**すべて有効**にします。

| インテント | 何に使うか |
|---|---|
| **PRESENCE INTENT** | 参加状況トラッカー・VC統計 |
| **SERVER MEMBERS INTENT** | 入退室の検知・荒らし対策・認証 |
| **MESSAGE CONTENT INTENT** | `!` コマンドとメッセージフィルタ全般 |

> ⚠️ **3つとも必須です。**どれか1つでも切れていると起動時にエラーで止まるか、
> 検知系の機能がまるごと動きません。

---

## 2. インストールする

Python 3.10 以上が必要です（3.11 以上を推奨）。

```bash
git clone <このリポジトリのURL>
cd Akril
pip install -r requirements.txt
```

必須のパッケージは4つだけです（`discord.py` / `aiohttp` / `Pillow` / `numpy`）。
`Pillow` と `numpy` はボタン式認証の画像生成に使います。

---

## 3. config.json を書く

`config.json` をテキストエディタで開きます。

```json
{
  "token": "",
  "vt_api_key": "",
  "prefix": "!",
  "owner_ids": [],
  "dm_report_cooldown_sec": 120,
  "dm_report_mode": "all"
}
```

| 項目 | 書くもの |
|---|---|
| `token` | **1 でコピーしたトークン** |
| `owner_ids` | **あなたの Discord ユーザーID**（下記） |
| `prefix` | コマンドの記号。`!` のままで構いません |
| `vt_api_key` | 空でOK（[9章](#ウイルス検査)を参照） |
| `dm_report_cooldown_sec` | DM通報の間隔（秒） |
| `dm_report_mode` | `all` = 参加中の全サーバーへ通報 / `first` = 最初の1つだけ |

### 自分のユーザーIDの調べ方

Discord の **設定 → 詳細設定 → 開発者モード** をオンにしてから、
自分のアイコンを右クリック →「**ユーザーIDをコピー**」。

書くとこうなります。

```json
  "owner_ids": [123456789012345678],
```

> **`owner_ids` は「Bot の持ち主」です。**サーバーの管理者とは別物で、
> 管理者にも触らせたくない設定（管理者の監視・引き継ぎ・コマンド同期）を守ります。
> **空のままだと、それらの機能は誰も使えません。**

### トークンを config に書きたくない場合

環境変数が優先されます。

```bash
# Windows (PowerShell)
$env:DISCORD_TOKEN="あなたのトークン"

# macOS / Linux
export DISCORD_TOKEN="あなたのトークン"
```

---

## 4. サーバーに招待する

Developer Portal の **OAuth2 → URL Generator** で作ります。

**SCOPES** … `bot` と `applications.commands` の**2つ**にチェック

**BOT PERMISSIONS** … 下の17個

```
チャンネルを見る        メッセージを送信        埋め込みリンク
ファイルを添付          メッセージ履歴を読む     リアクションの追加
メッセージの管理        ロールの管理            チャンネルの管理
ウェブフックの管理      メンバーをキック        メンバーをBAN
メンバーをタイムアウト   監査ログを表示          スレッドでメッセージを送信
VCに接続               VCで発言
```

面倒なら、下の URL の `<APPLICATION_ID>` を自分のアプリIDに差し替えて開いても同じです。

```
https://discord.com/api/oauth2/authorize?client_id=<APPLICATION_ID>&permissions=1375198112982&scope=bot%20applications.commands
```

> 💡 **Akril のロールは、できるだけ上に置いてください。**
> ロール付与やタイムアウトは「自分より下のロールの相手」にしか効きません。
> 荒らし対策を機能させるには、一般メンバーのロールより**必ず上**に置く必要があります。

---

## 5. 起動する

```bash
python bot.py
```

こう出れば成功です。

```
[Log] 拡張機能の読み込み成功: update.xxxxx
...
Logged in as Akril#0000 (ID: ...)
Guilds: 1 | Prefix: !
------
```

`[Error] update.xxxxx の読み込みに失敗しました` が出ても**止まりません**。
任意のパッケージが入っていないだけなので、その機能が使えないだけです。

サーバーで `!help` と打って返事が来れば、ここまでは完了です。

---

## 6. サーバー側の設定

ここからは**サーバーの中で**コマンドを打ちます（管理者権限が必要）。

### まず診断する

```
!setup
```

何が設定済みで何が足りないかを一覧で出します。**迷ったらこれを見てください。**

```
!setup perms
```

Akril に足りていない Discord 権限を教えてくれます。

### おまかせで設定する（推奨）

```
!setup auto
```

ログ用チャンネルを作り、安全な推奨設定だけをまとめて適用します。
**いきなり厳しい設定にはなりません**（検知と通知が中心）。

### 手動で設定する場合

**ログチャンネルを決める**

```
!setchannel gatekeeper #入退室ログ
!setchannel report     #通報
!setchannel url_log    #リンクログ
!setchannel tracer     #追跡ログ
```

| 名前 | 流れてくるもの |
|---|---|
| `gatekeeper` | 入退室・BAN・キック・レイド検知 |
| `report` | メンバーからの DM 通報 |
| `url_log` | URL フィルタの記録 |
| `tracer` | メッセージの編集・削除の追跡 |

**機能をオンにする**（もう一度打つとオフ）

```
!toggle gatekeeper
!toggle antispam
!toggle antiraid
!toggle url_filter
!toggle warn_filter
```

指定できるのは
`vt_scan` `gatekeeper` `tracer` `url_filter` `antispam` `antiraid`
`autorole` `reaction_role` `auth_chat` `warn_filter` の10種類です。

**セキュリティログを分ける**

```
!sec log #セキュリティログ
!sec status
```

**参加時に自動でロールを付ける**

```
!setautorole @メンバー
!toggle autorole
```

現在の設定は `!settings` でいつでも確認できます。

---

## 7. 認証を設置する（任意）

参加者にボタンを押させてからロールを渡す仕組みです。

```
!setauthrole @認証済み
!auth panel
!toggle auth_chat
```

`!auth panel` を実行したチャンネルに認証パネルが出ます。

### 障壁の強さを選ぶ

```
!auth mode <button|emoji|captcha|passphrase>
```

| 方式 | 内容 | 向いている場面 |
|---|---|---|
| `button` | 押すだけ | 内輪のサーバー |
| `emoji` | 画像の指示どおり絵文字ボタンを選ぶ | **おすすめ。摩擦がほぼ無い** |
| `captcha` | 歪んだ文字を DM で返信する | 荒らしが多いサーバー |
| `passphrase` | ルールに書いた合言葉を入力する | ルールを読ませたいとき |

```
!auth speed on        反応が速すぎる相手を弾く（自動化対策）
!auth attempts 3      何回間違えたら管理者の承認待ちにするか
!auth test            自分で体験してみる
```

> 認証ロールを配るだけでは意味がありません。
> **@everyone からチャンネルの閲覧権限を外し、認証ロールにだけ許可してください。**

---

## 8. スラッシュコマンドを登録する（任意）

`/` からも使えるようにします。**`owner_ids` に入っている人だけ**が実行できます。

```
!slash sync
```

Discord 側への反映には**最大1時間**かかります。

サーバーの外（DM など）でも一部のコマンドを使いたい場合は、
Developer Portal の **Installation → User Install** を有効にしてから、

```
!userapp sync
!userapp add @ユーザー
```

`!userapp` は登録した人だけが使える仕組みです（既定では持ち主のみ）。

---

## 9. 任意の機能を足す

どれも**入れなくて構いません**。入れた機能だけが有効になります。

### 読み上げ・音楽

```bash
pip install PyNaCl
```

加えて **FFmpeg** を PATH に通してください。
読み上げには [VOICEVOX](https://voicevox.hiroshiba.jp/) を起動しておきます
（`http://127.0.0.1:50021` を見にいきます）。

```
!vc            VCに参加／退出（管理者）
!vcc           自分の声を変える（全員）
!tts           話速などの設定（管理者）
```

> ⚠️ VOICEVOX の音声を使うときは**クレジット表記が必要**です。
> キャラクターごとに規約が違うので、公開運用の前に必ず確認してください。

### 画像の高画質化

```bash
pip install opencv-contrib-python
```

モデルと waifu2x のバイナリは**初回起動時に自動で落とします**。

### NSFW 画像フィルター

```bash
pip install nudenet torch transformers
```

判定モデルを**初回起動時に自動で落とします**（約 350MB・少し時間がかかります）。

### 株価ゲームのチャート

```bash
pip install matplotlib
```

### ウイルス検査

[VirusTotal](https://www.virustotal.com/gui/join-us) で無料登録し、API キーを
`config.json` の `vt_api_key` に書いてから

```
!toggle vt_scan
```

> ⚠️ VirusTotal の無料 API は**商用利用が禁止**されています。
> 「利用者に無料で提供されるサービス」でのみ使えます。

---

## 困ったとき

**起動しない / すぐ落ちる**

- トークンが間違っていないか（`Improper token` と出ます）
- **特権インテント3つ**が Developer Portal でオンになっているか
- Python が 3.10 以上か（`python --version`）

**コマンドに反応しない**

- Akril に「メッセージ履歴を読む」「メッセージを送信」権限があるか
- **MESSAGE CONTENT INTENT** がオンか
- プレフィックスが合っているか（`config.json` の `prefix`）

**ロール付与やタイムアウトが失敗する**

- **Akril のロールが相手より上にあるか**（これが原因のほとんどです）
- `!setup perms` で不足している権限を確認

**持ち主専用コマンドが「存在しない」と言われる**

- `config.json` の `owner_ids` に自分の ID が入っているか
- 書き換えたあと**Bot を再起動**したか

**`/` コマンドが出てこない**

- `!slash sync` を実行したか
- 反映に最大1時間かかります。`Ctrl+R` で Discord を再読み込みすると早いことがあります

**設定を消してやり直したい**

`config.json` 以外の `.json` ファイルは実行中に作られるデータです。
消せばその機能は初期状態に戻ります（**残高や警告の記録も消えます**）。

---

## データとバックアップ

設定・残高・警告記録はすべて**このフォルダ内の JSON ファイル**に保存されます。
外部のデータベースは使いません。

バックアップは**フォルダごとコピーするだけ**です。
`.gitignore` で除外してあるので、フォークして公開してもデータは混ざりません。
