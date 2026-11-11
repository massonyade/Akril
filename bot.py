import asyncio
import os
import time
from collections import defaultdict
from datetime import timedelta

import aiohttp
import discord
from discord.ext import commands

from utils import (
    SlidingWindowCounter,
    bot_can_manage_role,
    count_mentions,
    create_embed,
    dangerous_attachment,
    extract_urls,
    get_guild_security_settings,
    has_scam_pattern,
    has_token_leak,
    is_trusted_member,
    is_url_allowed,
    normalize_host,
    load_config,
    load_json,
    save_json,
    send_security_alert,
)

# --- 設定・データ ---
config = load_config()
data_store = load_json("data.json", {})
whitelist = load_json("whitelist.json", ["discord.com", "youtube.com"])
warn_patterns = load_json("warn.json", [])

NUMBER_EMOJIS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣"]

spam_cache = defaultdict(list)
join_cache = defaultdict(list)
dm_report_counter = SlidingWindowCounter()

# --- Bot ---
intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.presences = True
intents.reactions = True

bot = commands.Bot(command_prefix=config["prefix"], intents=intents, help_command=None)


def _display(member) -> str:
    """スマホ版で mention が文字化けする問題を回避。
    「表示名 (<@ID>)」形式で返す。退出済みメンバーは name を使用。"""
    name = (getattr(member, "display_name", None)
            or getattr(member, "name", None)
            or str(getattr(member, "id", "?")))
    return f"**{name}** ({member.mention})"


def get_guild_data(guild_id):
    guild_id = str(guild_id)
    if guild_id not in data_store:
        data_store[guild_id] = {
            "channels": {
                "gatekeeper": None,
                "tracer": None,
                "report": None,
                "url_log": None,
            },
            "toggles": {
                "vt_scan": False,
                "gatekeeper": False,
                "tracer": False,
                "url_filter": False,
                "antispam": False,
                "antiraid": False,
                "autorole": False,
                "reaction_role": False,
                "auth_chat": False,
                "warn_filter": False,
            },
            "roles": {"autorole_id": None, "auth_role_id": None},
            "reaction_panels": {},
            "security": {},
        }
    else:
        data_store[guild_id].setdefault("channels", {})
        for ch in ("gatekeeper", "tracer", "report", "url_log"):
            data_store[guild_id]["channels"].setdefault(ch, None)
        data_store[guild_id].setdefault("toggles", {})
        for toggle in (
            "vt_scan", "gatekeeper", "tracer", "url_filter", "antispam",
            "antiraid", "autorole", "reaction_role", "auth_chat", "warn_filter",
        ):
            data_store[guild_id]["toggles"].setdefault(toggle, False)
        data_store[guild_id].setdefault("roles", {"autorole_id": None, "auth_role_id": None})
        data_store[guild_id]["roles"].setdefault("auth_role_id", None)
        data_store[guild_id].setdefault("reaction_panels", {})
        data_store[guild_id].setdefault("security", {})
    return data_store[guild_id]


class RestoreMessageView(discord.ui.View):
    def __init__(self, original_message, author):
        super().__init__(timeout=None)
        self.original_message = original_message
        self.author = author

    @discord.ui.button(label="メッセージを復元", style=discord.ButtonStyle.green, custom_id="btn_restore")
    async def restore_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild:
            settings = get_guild_security_settings(
                interaction.guild.id, data_store=data_store, config=config
            )
            if settings.get("restore_requires_manage_messages", True):
                perms = interaction.user.guild_permissions
                if not perms.manage_messages and not perms.administrator:
                    await interaction.response.send_message(
                        embed=create_embed(
                            "権限不足",
                            "メッセージの復元には **メッセージの管理** 権限が必要です。",
                            discord.Color.red(),
                        ),
                        ephemeral=True,
                    )
                    return

        content = self.original_message.content or "（本文なし）"
        embed = create_embed(
            "復元されたメッセージ",
            content[:4000],
            discord.Color.green(),
        )
        embed.set_author(
            name=self.author.display_name,
            icon_url=self.author.display_avatar.url if self.author.display_avatar else None,
        )
        embed.set_footer(text=f"復元実行者: {interaction.user.display_name}")

        await self.original_message.channel.send(embed=embed)
        button.disabled = True
        await interaction.response.edit_message(view=self)
        await interaction.followup.send(
            embed=create_embed("復元完了", "メッセージを正常に復元しました。", discord.Color.blue()),
            ephemeral=True,
        )


async def inspect_security_message(message: discord.Message) -> bool:
    """追加セキュリティ検査。ブロックした場合 True"""
    if not message.guild:
        return False

    settings = get_guild_security_settings(
        message.guild.id, data_store=data_store, config=config
    )

    # ── 信頼と免除の切り分け（2026-09-12 変更）────────────────────
    # 旧実装はここで `if is_trusted_member(...): return False` として
    # **管理者と免除ロールを全検査から素通りさせていた。**
    # 管理者アカウントが1つ乗っ取られるだけで、
    # トークン漏洩も詐欺リンクも危険ファイルも一切止まらなくなる。
    #
    # 一方で管理者に URL 制限や長文制限をかけると運用が回らない。
    # そこで検査を2種類に分けた。
    #   ・緩めてよい判定 … URL許可制・長文・メンション数・everyone・ハニーポット
    #   ・緩めない判定   … トークン漏洩・詐欺/フィッシング・危険な添付ファイル
    # 後者は「本人の意思でやるはずがない＝乗っ取りか事故」なので、
    # 権限に関係なく必ず止める。
    trusted = is_trusted_member(message.author, settings)
    if not trusted:
        # trusted_role_ids は設定に存在するのに読むコードが無く、
        # 設定しても何も起きない死んだ項目だった。ここで初めて意味を持たせる。
        soft_ids = {int(r) for r in settings.get("trusted_role_ids", []) if r}
        if soft_ids and soft_ids & {r.id for r in getattr(message.author, "roles", [])}:
            trusted = True

    content = message.content or ""
    violations = []
    action_delete = False
    action_timeout = False
    action_kick = False
    action_ban = False

    # ── 緩めてよい判定（信頼済みは飛ばす）────────────────────────
    if not trusted:
        if len(content) > int(settings.get("max_message_length", 2000)):
            violations.append("異常に長いメッセージ")
            action_delete = True

        honeypot_id = settings.get("honeypot_channel_id")
        if settings.get("honeypot_enabled") and honeypot_id:
            if message.channel.id == int(honeypot_id):
                violations.append("ハニーポットチャンネルへの投稿")
                action_delete = True
                action_timeout = True

        if settings.get("everyone_ping_block", True):
            if ("@everyone" in content or "@here" in content) and not message.author.guild_permissions.mention_everyone:
                violations.append("@everyone / @here の不正使用")
                action_delete = True
                action_kick = True

        if count_mentions(content) >= int(settings.get("mention_limit", 5)):
            violations.append("メンション大量送信")
            action_delete = True
            action_timeout = True

        if settings.get("advanced_url", True):
            for url in extract_urls(content):
                if not is_url_allowed(url, whitelist):
                    violations.append("許可外URL")
                    action_delete = True
                    break

    # 招待リンクの扱いは update/anti_raid_strict.py に一本化した。
    # ここにも同じ判定があったが、片方は削除のみ・片方は24時間タイムアウトで
    # 挙動が食い違っていたため bot.py 側を廃止している（2026-09-10）。

    # ── 緩めない判定（権限に関係なく必ず走らせる）────────────────
    if settings.get("scam_filter", True) and has_scam_pattern(content):
        violations.append("詐欺・フィッシング疑い")
        action_delete = True
        action_timeout = True

    if settings.get("token_leak_block", True) and has_token_leak(content):
        violations.append("トークン形式の文字列（トークン漏洩）")
        action_delete = True
        action_ban = True

    if settings.get("dangerous_files", True):
        for att in message.attachments:
            if dangerous_attachment(att.filename):
                violations.append(f"危険ファイル: {att.filename}")
                action_delete = True
                break

    # 管理者・免除ロールに対しては、残す処分を1段軽くする。
    # 誤検知で管理者が BAN されると復帰できず、サーバー運営が止まるため。
    # 削除と通知は行うので、見逃しにはならない。
    if trusted and violations:
        action_ban = False
        action_kick = False
        action_timeout = False
        violations.append("（信頼済みのため削除と通知のみ）")

    if not violations or not action_delete:
        return False

    reason_text = ", ".join(violations)

    try:
        await message.delete()
    except (discord.Forbidden, discord.NotFound):
        pass

    # 処分は重い順に1つだけ適用する。
    # BAN したあとにタイムアウトを試みても意味がないため。
    from update._enforce import apply_ban, apply_kick, apply_timeout
    from update.awl import ACT_DELETE, record_action

    if action_ban:
        _ok, taken = await apply_ban(
            bot, message.author,
            reason=reason_text, source="bot.inspect_security_message",
            detail=f"#{message.channel.name} での投稿",
        )
    elif action_kick:
        _ok, taken = await apply_kick(
            bot, message.author,
            reason=reason_text, source="bot.inspect_security_message",
            detail=f"#{message.channel.name} での投稿",
        )
    elif action_timeout:
        _ok, taken = await apply_timeout(
            bot, message.author, timedelta(minutes=15),
            reason=reason_text, source="bot.inspect_security_message",
            detail=f"#{message.channel.name} での投稿",
        )
    else:
        record_action(
            message.guild.id, message.author, ACT_DELETE,
            reason=reason_text, source="bot.inspect_security_message",
            detail=content[:200], channel=message.channel,
        )
        taken = "メッセージを削除しました"

    await send_security_alert(
        message.guild,
        settings,
        "🛡️ セキュリティ — メッセージをブロック",
        f"**ユーザー:** {message.author.mention}\n"
        f"**チャンネル:** {message.channel.mention}\n"
        f"**理由:** {reason_text}\n"
        f"**Akril の対応:** {taken}",
        get_guild_data,
        color=discord.Color.red(),
    )
    try:
        await message.channel.send(
            message.author.mention,
            embed=create_embed(
                "⚠️ セキュリティ",
                "このメッセージはサーバー保護ルールにより削除されました。",
                discord.Color.orange(),
            ),
            delete_after=8,
        )
    except discord.HTTPException:
        pass
    return True


async def handle_dm_report(message: discord.Message) -> None:
    cooldown = float(config.get("dm_report_cooldown_sec", 120))
    settings = get_guild_security_settings(0, data_store=data_store, config=config)
    if settings.get("dm_report_limit", True):
        if dm_report_counter.hit(message.author.id, cooldown, 2):
            await message.channel.send(
                embed=create_embed(
                    "送信制限",
                    f"通報は {int(cooldown)} 秒に1回までです。しばらく待ってから再度お試しください。",
                    discord.Color.orange(),
                )
            )
            return

    reported = 0
    mode = config.get("dm_report_mode", "all")
    for guild in bot.guilds:
        member = guild.get_member(message.author.id)
        if not member:
            continue
        g_data = get_guild_data(guild.id)
        report_ch_id = g_data["channels"].get("report")
        if not report_ch_id:
            continue
        report_ch = guild.get_channel(report_ch_id)
        if not report_ch:
            continue
        embed = create_embed("🚨 メンバーからの通報", message.content[:4000], discord.Color.red())
        embed.set_author(
            name=f"{member.display_name} ({member.id})",
            icon_url=member.display_avatar.url if member.display_avatar else None,
        )
        embed.add_field(name="サーバー", value=guild.name, inline=True)
        await report_ch.send(embed=embed)
        reported += 1
        if mode == "first":
            break

    if reported:
        await message.channel.send(
            embed=create_embed(
                "送信完了",
                "管理者に通報内容を送信しました。（いたずら防止のため、あなたのアカウント情報も併せて管理者に通知されます）",
                discord.Color.green(),
            )
        )
    else:
        await message.channel.send(
            embed=create_embed(
                "送信できませんでした",
                "通報先が設定されているサーバーに参加していないか、Botが導入されていません。",
                discord.Color.orange(),
            )
        )


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (ID: {bot.user.id})")
    print(f"Guilds: {len(bot.guilds)} | Prefix: {config['prefix']}")
    if os.environ.get("DISCORD_TOKEN"):
        print("[Config] トークンは環境変数 DISCORD_TOKEN を使用中")
    print("------")


@bot.event
async def setup_hook():
    if os.path.exists("update"):
        for filename in sorted(os.listdir("update")):
            if filename.endswith(".py") and not filename.startswith("_"):
                cog_name = f"update.{filename[:-3]}"
                try:
                    await bot.load_extension(cog_name)
                    print(f"[Log] 拡張機能の読み込み成功: {cog_name}")
                except Exception as e:
                    print(f"[Error] {cog_name} の読み込みに失敗しました: {e}")


@bot.event
async def on_message(message):
    if message.author.bot:
        return
    if message.is_system():
        return

    if isinstance(message.channel, discord.DMChannel):
        # 認証（captcha モード）の回答を DM で受けている最中は、
        # その DM を通報として管理者へ流してはいけない。先に認証側へ渡す。
        try:
            from update.auth_button import handle_auth_dm
            if await handle_auth_dm(message):
                return
        except Exception as e:  # noqa: BLE001 — 認証側の失敗で通報経路を止めない
            print(f"[Auth] DM 振り分けに失敗: {type(e).__name__}: {e}")
        await handle_dm_report(message)
        return

    if await inspect_security_message(message):
        return

    g_data = get_guild_data(message.guild.id)

    if g_data["toggles"].get("auth_chat") and not message.author.guild_permissions.administrator:
        auth_role_id = g_data["roles"].get("auth_role_id")
        if auth_role_id:
            has_role = any(role.id == auth_role_id for role in message.author.roles)
            if not has_role:
                try:
                    await message.delete()
                except discord.NotFound:
                    pass
                delete_time = int(time.time()) + 25
                desc = (
                    f"申し訳ありませんが、<@&{auth_role_id}> をつけていない場合チャットは許可されていません。\n"
                    f"このメッセージは <t:{delete_time}:R> に自動削除されます。"
                )
                embed = create_embed("⚠️ チャット制限", desc, discord.Color.red())
                embed.set_author(
                    name=message.author.display_name,
                    icon_url=message.author.display_avatar.url if message.author.display_avatar else None,
                )
                await message.channel.send(message.author.mention, embed=embed, delete_after=25.0)
                return

    ctx = await bot.get_context(message)
    if ctx.valid:
        await bot.invoke(ctx)
        return

    if g_data["toggles"].get("warn_filter") and warn_patterns:
        lowered = (message.content or "").lower()
        for pattern in warn_patterns:
            if pattern and str(pattern).lower() in lowered:
                try:
                    await message.delete()
                except (discord.Forbidden, discord.NotFound):
                    pass
                log_ch_id = g_data["channels"].get("url_log") or g_data["channels"].get("gatekeeper")
                if log_ch_id:
                    log_ch = message.guild.get_channel(log_ch_id)
                    if log_ch:
                        embed = create_embed(
                            "🚫 禁止フレーズを検知",
                            f"**送信者:** {message.author.mention}\n**マッチ:** `{pattern[:80]}`\n**内容:** {message.content[:500]}",
                            discord.Color.red(),
                        )
                        await log_ch.send(embed=embed)
                warn_msg = await message.channel.send(
                    embed=create_embed("警告", f"{message.author.mention} 禁止されている内容が含まれていたため削除しました。", discord.Color.red()),
                    delete_after=5,
                )
                await asyncio.sleep(5)
                try:
                    await warn_msg.delete()
                except discord.NotFound:
                    pass
                return

    if g_data["toggles"]["antispam"] and not message.author.guild_permissions.administrator:
        now = time.time()
        user_id = message.author.id
        spam_cache[user_id].append(now)
        spam_cache[user_id] = [t for t in spam_cache[user_id] if now - t <= 5.0]
        if len(spam_cache[user_id]) >= 5:
            try:
                await message.author.timeout(timedelta(minutes=10), reason="アンチスパム: 連続投稿")
                gk_ch_id = g_data["channels"].get("gatekeeper")
                if gk_ch_id:
                    gk_ch = message.guild.get_channel(gk_ch_id)
                    if gk_ch:
                        embed = create_embed(
                            "🛡️ スパム検知 (自動ミュート)",
                            f"{message.author.mention} が短時間に大量のメッセージを送信したため、10分間のタイムアウトを適用しました。\n**発生チャンネル:** {message.channel.mention}",
                            discord.Color.orange(),
                        )
                        await gk_ch.send(embed=embed)
                spam_cache[user_id].clear()
            except discord.Forbidden:
                pass

    if g_data["toggles"]["url_filter"]:
        urls = extract_urls(message.content or "")
        if urls:
            # ① URLバイパスロール確認（バイパスロール所持者はスキップ）
            _url_sec = get_guild_security_settings(message.guild.id, data_store=data_store, config=config)
            _bypass_ids = {int(r) for r in _url_sec.get("url_bypass_role_ids", []) if r}
            _author_role_ids = {r.id for r in message.author.roles}
            if not (_bypass_ids & _author_role_ids):
                # ② Discord GIFピッカーのURLを除外（gifv embedのホストはスキップ）
                gifv_hosts = {
                    normalize_host(e.url)
                    for e in message.embeds
                    if e.type == "gifv" and e.url and normalize_host(e.url)
                }
                blocked = [
                    u for u in urls
                    if not is_url_allowed(u, whitelist)
                    and normalize_host(u) not in gifv_hosts
                ]
                if blocked:
                    await message.delete()
                    log_ch_id = g_data["channels"].get("url_log")
                    if log_ch_id:
                        log_ch = message.guild.get_channel(log_ch_id)
                        if log_ch:
                            embed = create_embed(
                                "🔗 不正なURLをブロックしました",
                                f"**送信者:** {message.author.mention}\n**チャンネル:** {message.channel.mention}\n**内容:** {message.content[:1500]}",
                                discord.Color.orange(),
                            )
                            view = RestoreMessageView(message, message.author)
                            await log_ch.send(embed=embed, view=view)
                    warn_msg = await message.channel.send(
                        embed=create_embed("警告", f"{message.author.mention} 許可されていないURLが含まれていたため削除しました。", discord.Color.red())
                    )
                    await asyncio.sleep(5)
                    try:
                        await warn_msg.delete()
                    except discord.NotFound:
                        pass
                return

    if g_data["toggles"]["vt_scan"] and message.attachments and config.get("vt_api_key"):
        for attachment in message.attachments:
            if attachment.size > 32 * 1024 * 1024:
                continue
            asyncio.create_task(scan_file_with_vt(attachment, message, g_data))


async def scan_file_with_vt(attachment, message, g_data):
    api_key = config["vt_api_key"]
    headers = {"x-apikey": api_key}
    async with aiohttp.ClientSession() as session:
        async with session.get(attachment.url) as resp:
            if resp.status != 200:
                return
            file_data = await resp.read()

        form = aiohttp.FormData()
        form.add_field("file", file_data, filename=attachment.filename)

        async with session.post("https://www.virustotal.com/api/v3/files", headers=headers, data=form) as post_resp:
            if post_resp.status != 200:
                return
            result = await post_resp.json()
            analysis_id = result["data"]["id"]

        for _ in range(10):
            await asyncio.sleep(15)
            async with session.get(
                f"https://www.virustotal.com/api/v3/analyses/{analysis_id}", headers=headers
            ) as get_resp:
                if get_resp.status == 200:
                    analysis_result = await get_resp.json()
                    if analysis_result["data"]["attributes"]["status"] == "completed":
                        malicious = analysis_result["data"]["attributes"]["stats"].get("malicious", 0)
                        if malicious > 0:
                            try:
                                await message.delete()
                            except (discord.Forbidden, discord.NotFound):
                                pass
                            report_ch_id = g_data["channels"].get("report")
                            if report_ch_id:
                                report_ch = message.guild.get_channel(report_ch_id)
                                if report_ch:
                                    embed = create_embed(
                                        "☢️ ウイルスを検知しました",
                                        f"**送信者:** {message.author.mention}\n**ファイル名:** {attachment.filename}\n**検知エンジン数:** {malicious}",
                                        discord.Color.brand_red(),
                                    )
                                    await report_ch.send(embed=embed)
                        break


@bot.event
async def on_member_join(member):
    g_data = get_guild_data(member.guild.id)

    if g_data["toggles"]["autorole"]:
        role_id = g_data["roles"].get("autorole_id")
        if role_id:
            role = member.guild.get_role(role_id)
            if role and bot_can_manage_role(member.guild, role):
                try:
                    await member.add_roles(role, reason="入室時の自動ロール付与")
                except discord.Forbidden:
                    pass

    if g_data["toggles"]["antiraid"]:
        now = time.time()
        guild_id = member.guild.id
        join_cache[guild_id].append(now)
        join_cache[guild_id] = [t for t in join_cache[guild_id] if now - t <= 10.0]
        if len(join_cache[guild_id]) >= 5:
            try:
                await member.timeout(timedelta(hours=1), reason="アンチレイド: 大量参加の疑い")
                if len(join_cache[guild_id]) == 5:
                    gk_ch_id = g_data["channels"].get("gatekeeper")
                    if gk_ch_id:
                        gk_ch = member.guild.get_channel(gk_ch_id)
                        if gk_ch:
                            embed = create_embed(
                                "🚨 レイド攻撃検知 (Join Storm)",
                                "短時間に大量のユーザーが参加しています。新規参加者を自動的に1時間のタイムアウトに設定し、隔離しています。",
                                discord.Color.brand_red(),
                            )
                            await gk_ch.send(embed=embed)
            except discord.Forbidden:
                pass

    if g_data["toggles"]["gatekeeper"]:
        ch_id = g_data["channels"].get("gatekeeper")
        if ch_id:
            channel = member.guild.get_channel(ch_id)
            if channel:
                created_at = member.created_at.strftime("%Y/%m/%d %H:%M:%S")
                account_age = (discord.utils.utcnow() - member.created_at).days
                warning = (
                    "⚠️ **注意: 作成から1週間未満のアカウントです**"
                    if account_age < 7
                    else "✅ アカウント年齢は正常です"
                )
                embed = create_embed(
                    "📥 メンバー入室",
                    f"{_display(member)} がサーバーに参加しました。\n\n**アカウント作成日:** {created_at}\n{warning}",
                    discord.Color.green(),
                )
                embed.set_thumbnail(url=member.display_avatar.url if member.display_avatar else None)
                await channel.send(embed=embed)

    settings = get_guild_security_settings(member.guild.id, data_store=data_store, config=config)
    account_age = (discord.utils.utcnow() - member.created_at).days
    if account_age < int(settings.get("new_account_days_warn", 7)):
        await send_security_alert(
            member.guild,
            settings,
            "📥 新規アカウント参加（セキュリティ）",
            f"{member.mention} — アカウント作成から **{account_age} 日**",
            get_guild_data,
            color=discord.Color.gold(),
        )


@bot.event
async def on_member_remove(member):
    g_data = get_guild_data(member.guild.id)
    if not g_data["toggles"]["gatekeeper"]:
        return
    ch_id = g_data["channels"].get("gatekeeper")
    if not ch_id:
        return
    channel = member.guild.get_channel(ch_id)
    if not channel:
        return

    # 監査ログを確認して BAN / Kick / 自主退出 を判別
    action_type = "leave"
    executor    = None
    reason_str  = None

    try:
        await asyncio.sleep(0.8)  # 監査ログの反映を待つ
        async for entry in member.guild.audit_logs(limit=8):
            if not (entry.target and entry.target.id == member.id):
                continue
            if entry.action == discord.AuditLogAction.ban:
                action_type = "ban"
                executor    = entry.user
                reason_str  = entry.reason
                break
    except discord.Forbidden:
        pass  # 監査ログの閲覧権限がない場合は退出として扱う

    if action_type == "ban":
        embed = discord.Embed(
            title="🔨 メンバーがBANされました",
            color=discord.Color.dark_red(),
        )
        embed.add_field(
            name="対象",
            value=f"{_display(member)}\n`{member.id}`",
            inline=True,
        )
        embed.add_field(
            name="実行者",
            value=_display(executor) if executor else "不明",
            inline=True,
        )
        embed.add_field(
            name="理由",
            value=reason_str or "理由なし",
            inline=False,
        )

    else:
        embed = create_embed(
            "📤 メンバー退出",
            f"{_display(member)}\n`{member.id}` がサーバーから退出しました。",
            discord.Color.dark_gray(),
        )

    await channel.send(embed=embed)


@bot.event
async def on_member_update(before, after):
    g_data = get_guild_data(after.guild.id)
    if g_data["toggles"]["tracer"]:
        ch_id = g_data["channels"].get("tracer")
        if ch_id:
            channel = after.guild.get_channel(ch_id)
            if channel:
                added_roles = [r for r in after.roles if r not in before.roles]
                removed_roles = [r for r in before.roles if r not in after.roles]
                if added_roles or removed_roles:
                    desc = f"**対象ユーザー:** {_display(after)}\n\n"
                    if added_roles:
                        desc += "**付与されたロール:**\n" + "\n".join(f"➕ {r.mention}" for r in added_roles) + "\n\n"
                    if removed_roles:
                        desc += "**剥奪されたロール:**\n" + "\n".join(f"➖ {r.mention}" for r in removed_roles)
                    await channel.send(embed=create_embed("🔄 権限変更を検知", desc, discord.Color.purple()))


@bot.event
async def on_raw_reaction_add(payload):
    if payload.user_id == bot.user.id or not payload.guild_id:
        return
    g_data = get_guild_data(payload.guild_id)
    if not g_data["toggles"]["reaction_role"]:
        return
    msg_id_str = str(payload.message_id)
    if msg_id_str not in g_data["reaction_panels"]:
        return
    panel = g_data["reaction_panels"][msg_id_str]
    emoji_name = payload.emoji.name
    target_role_id = None
    for k, v in panel["emoji_map"].items():
        if k.replace("\ufe0f", "") == emoji_name.replace("\ufe0f", ""):
            target_role_id = v
            break
    if target_role_id:
        guild = bot.get_guild(payload.guild_id)
        role = guild.get_role(target_role_id)
        member = payload.member or guild.get_member(payload.user_id)
        if role and member and bot_can_manage_role(guild, role):
            try:
                await member.add_roles(role, reason="リアクションロール付与")
            except discord.Forbidden:
                pass


@bot.event
async def on_raw_reaction_remove(payload):
    if payload.user_id == bot.user.id or not payload.guild_id:
        return
    g_data = get_guild_data(payload.guild_id)
    if not g_data["toggles"]["reaction_role"]:
        return
    msg_id_str = str(payload.message_id)
    if msg_id_str not in g_data["reaction_panels"]:
        return
    panel = g_data["reaction_panels"][msg_id_str]
    emoji_name = payload.emoji.name
    target_role_id = None
    for k, v in panel["emoji_map"].items():
        if k.replace("\ufe0f", "") == emoji_name.replace("\ufe0f", ""):
            target_role_id = v
            break
    if target_role_id:
        guild = bot.get_guild(payload.guild_id)
        role = guild.get_role(target_role_id)
        member = guild.get_member(payload.user_id)
        if role and member and bot_can_manage_role(guild, role):
            try:
                await member.remove_roles(role, reason="リアクションロール剥奪")
            except discord.Forbidden:
                pass

@bot.command()
@commands.has_permissions(administrator=True)
async def setauthrole(ctx, role: discord.Role):
    g_data = get_guild_data(ctx.guild.id)
    g_data["roles"]["auth_role_id"] = role.id
    save_json("data.json", data_store)
    await ctx.send(
        embed=create_embed(
            "設定完了",
            f"チャットを許可する認証ロールを {role.mention} に設定しました。\n※有効にするには `{config['prefix']}toggle auth_chat` を実行してください。",
            discord.Color.green(),
        )
    )


@bot.command()
@commands.has_permissions(administrator=True)
async def setautorole(ctx, role: discord.Role):
    g_data = get_guild_data(ctx.guild.id)
    g_data["roles"]["autorole_id"] = role.id
    save_json("data.json", data_store)
    await ctx.send(
        embed=create_embed(
            "設定完了",
            f"新規参加者に自動で付与するロールを {role.mention} に設定しました。\n※有効にするには `{config['prefix']}toggle autorole` を実行してください。",
            discord.Color.green(),
        )
    )


@bot.command()
@commands.has_permissions(administrator=True)
async def roll(ctx, *roles: discord.Role):
    if not roles:
        await ctx.send(embed=create_embed("エラー", "付与したいロールをメンションで指定してください。", discord.Color.red()))
        return
    if len(roles) > 9:
        await ctx.send(embed=create_embed("エラー", "一度に指定できるロールは最大9個までです。", discord.Color.red()))
        return
    for role in roles:
        if not bot_can_manage_role(ctx.guild, role):
            await ctx.send(
                embed=create_embed(
                    "エラー",
                    f"{role.mention} は Bot のロールより上にあるか、管理できないロールです。",
                    discord.Color.red(),
                )
            )
            return

    g_data = get_guild_data(ctx.guild.id)
    desc = "以下のリアクションを押すと、対応するロールが付与されます。\nもう一度押すと剥奪されます。\n\n"
    emoji_map = {}
    for i, role in enumerate(roles):
        emoji = NUMBER_EMOJIS[i]
        desc += f"{emoji} ＝ {role.mention}\n"
        emoji_map[emoji] = role.id

    embed = create_embed("🎭 ロール付与パネル", desc, discord.Color.gold())
    msg = await ctx.send(embed=embed)
    for i in range(len(roles)):
        await msg.add_reaction(NUMBER_EMOJIS[i])

    g_data["reaction_panels"][str(msg.id)] = {"channel_id": ctx.channel.id, "emoji_map": emoji_map}
    save_json("data.json", data_store)
    comp_msg = await ctx.send(
        embed=create_embed(
            "パネル作成完了",
            f"リアクションパネルを設置しました。\n※`{config['prefix']}toggle reaction_role` で有効化",
            discord.Color.green(),
        )
    )
    await asyncio.sleep(5)
    await comp_msg.delete()


@bot.command()
@commands.has_permissions(administrator=True)
async def setchannel(ctx, feature: str, channel: discord.TextChannel):
    valid_features = ["gatekeeper", "tracer", "report", "url_log"]
    if feature not in valid_features:
        await ctx.send(
            embed=create_embed("エラー", f"指定可能: `{', '.join(valid_features)}`", discord.Color.red())
        )
        return
    g_data = get_guild_data(ctx.guild.id)
    g_data["channels"][feature] = channel.id
    save_json("data.json", data_store)
    await ctx.send(
        embed=create_embed("設定完了", f"`{feature}` のログチャンネルを {channel.mention} に設定しました。", discord.Color.green())
    )


@bot.command()
@commands.has_permissions(administrator=True)
async def toggle(ctx, feature: str):
    valid_features = [
        "vt_scan", "gatekeeper", "tracer", "url_filter", "antispam",
        "antiraid", "autorole", "reaction_role", "auth_chat", "warn_filter",
    ]
    if feature not in valid_features:
        await ctx.send(
            embed=create_embed("エラー", f"指定可能: `{', '.join(valid_features)}`", discord.Color.red())
        )
        return
    g_data = get_guild_data(ctx.guild.id)
    current_state = g_data["toggles"].get(feature, False)
    g_data["toggles"][feature] = not current_state
    save_json("data.json", data_store)
    state_str = "有効" if not current_state else "無効"
    color = discord.Color.green() if not current_state else discord.Color.dark_gray()
    await ctx.send(embed=create_embed("設定更新", f"`{feature}` モジュールを **{state_str}** にしました。", color))


@bot.command()
@commands.has_permissions(administrator=True)
async def settings(ctx):
    g_data = get_guild_data(ctx.guild.id)
    ch_text = "".join(f"**{k}:** {f'<#{v}>' if v else '未設定'}\n" for k, v in g_data["channels"].items())
    tg_keys = [
        "vt_scan", "gatekeeper", "tracer", "url_filter", "antispam",
        "antiraid", "autorole", "reaction_role", "auth_chat", "warn_filter",
    ]
    tg_text = "".join(
        f"**{k}:** {'🟢 有効' if g_data['toggles'].get(k, False) else '🔴 無効'}\n" for k in tg_keys
    )
    auto_role_id = g_data["roles"].get("autorole_id")
    auth_role_id = g_data["roles"].get("auth_role_id")
    role_text = f"**自動付与ロール:** {f'<@&{auto_role_id}>' if auto_role_id else '未設定'}\n"
    role_text += f"**認証ロール:** {f'<@&{auth_role_id}>' if auth_role_id else '未設定'}"

    sec = get_guild_security_settings(ctx.guild.id, data_store=data_store, config=config)
    # invite_block は anti_raid_strict.py へ一本化したためここでは数えない
    sec_on = sum(1 for k in ("token_leak_block", "scam_filter", "advanced_url") if sec.get(k))
    embed = create_embed(f"⚙️ サーバー設定 ({ctx.guild.name})", "現在のボットの稼働状況です。")
    embed.add_field(name="チャンネル設定", value=ch_text, inline=False)
    embed.add_field(name="モジュール状況", value=tg_text, inline=False)
    embed.add_field(name="ロール設定", value=role_text, inline=False)
    embed.add_field(
        name="セキュリティ拡張",
        value=f"主要3機能中 {sec_on}/3 が有効 — 詳細は `{config['prefix']}sec status`",
        inline=False,
    )
    await ctx.send(embed=embed)


@bot.command()
@commands.has_permissions(administrator=True)
async def help(ctx):
    p = config["prefix"]
    text = (
        f"**基本:** `{p}settings` `{p}toggle <機能>` `{p}setchannel <機能> #ch`\n"
        f"**ロール:** `{p}setautorole` `{p}setauthrole` `{p}roll @roles`\n"
        f"**管理:** `{p}purge_user @user [件数]`\n"
        f"**セキュリティ:** `{p}sec` `{p}sec status` `{p}sec lockdown`"
    )
    await ctx.send(embed=create_embed("📖 Akril コマンド一覧", text, discord.Color.blurple()))


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.MissingPermissions):
        await ctx.send(embed=create_embed("権限エラー", "このコマンドを実行する権限がありません。", discord.Color.red()))
    elif isinstance(error, commands.BadArgument):
        await ctx.send(embed=create_embed("構文エラー", "コマンドの引数が間違っています。", discord.Color.red()))
    elif isinstance(error, commands.CommandNotFound):
        return
    elif isinstance(error, commands.CheckFailure):
        return


if __name__ == "__main__":
    token = (config.get("token") or "").strip()
    if not token:
        print("[Error] config.json の token が空です。DISCORD_TOKEN 環境変数も設定されていません。")
    else:
        bot.run(token)