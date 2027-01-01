"""Guild-scoped Minecraft slash commands. User responses are private."""

import asyncio
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import discord
from discord import app_commands

from mc_access import (
    PAGE_SIZE,
    Access,
    Application,
    GameAPI,
    Inbox,
    RequestError,
    Unavailable,
)

log = logging.getLogger(__name__)
NO_MENTIONS = discord.AllowedMentions.none()
REVIEW_KEYS = ("MC_REVIEW_CHANNEL_ID", "MC_REVIEW_ROLE_ID", "MC_REVIEWER_ID")
API_KEYS = ("MC_API_URL", "MC_API_CA", "MC_API_CERT", "MC_API_KEY")
Edition = Literal["java", "bedrock"]
Device = Literal["java", "windows", "mobile", "switch"]
RequestID = app_commands.Range[str, 1, 36]
STATE_LABELS = {
    "queued": "受付済み",
    "submitting": "登録中",
    "pending": "本人確認待ち",
    "verified": "審査待ち",
    "approved": "承認済み",
    "denied": "却下",
    "revoked": "許可取消済み",
}
SERVER_LABELS = {"online": "稼働中", "offline": "停止中", "maintenance": "メンテナンス中"}


@dataclass(frozen=True)
class Settings:
    guild: int
    review_channel: int
    review_role: int
    reviewer: int
    home: str = ""
    away: str = ""


def _host(name: str) -> str:
    value = os.getenv(name, "").strip().lower()
    if value and (
        len(value) > 253 or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", value)
    ):
        raise ValueError("Expected a DNS hostname")
    return value


def build_group(config: dict[str, int], base_dir: Path):
    """Existing installations opt in with IDs in the shared, private YAML file."""
    if not any(k in config for k in REVIEW_KEYS):
        return None
    try:
        values = [config[k] for k in REVIEW_KEYS]
        if any(type(n) is not int or n <= 0 for n in values) or config["SERVER_ID"] == values[1]:
            raise ValueError("Invalid review configuration")
        settings = Settings(config["SERVER_ID"], *values, _host("MC_HOME_HOST"), _host("MC_TAILSCALE_HOST"))
        params = [os.getenv(k, "").strip() for k in API_KEYS]
        if any(params) and not all(params):
            raise ValueError("Incomplete Minecraft API configuration")
        api = GameAPI(*params) if all(params) else None
        inbox = Inbox(base_dir / "mc_data" / "applications.sqlite3")
        inbox.initialize()
    except (KeyError, ValueError, OSError, sqlite3.Error) as err:
        # Do not log credentials, private paths, payloads or interaction arguments.
        log.error("Minecraft commands disabled (%s). Check settings and storage.", type(err).__name__)
        return None
    return Minecraft(settings, Access(inbox, api))


def _row(item: Application, reviewer=False) -> str:
    who = f" · <@{item.discord_id}>" if reviewer else ""
    edition = "Java版" if item.edition == "java" else "統合版"
    return f"**{STATE_LABELS[item.state]}** · {edition} · `{item.player}`{who}\n申請ID `{item.request_id}`"


def _guide(settings: Settings, device: Device | None = None) -> str:
    if device is None:
        return (
            "1. `/mc apply` で参加を申請\n"
            "2. `/mc help` で端末を選び、申請したアカウントで接続\n"
            "3. ゲームに表示されたコードを `/mc verify` に入力\n"
            "4. `/mc status` で承認を確認して再接続"
        )
    java = device == "java"
    port = 25565 if java else 19132
    lines = ["**Java版**" if java else "**統合版**"]
    if device == "switch":
        lines.append("同じ宅内Wi-FiのスマホでMCCompanionを起動し、Switchの「遊ぶ」からLANゲームを選びます。")
    elif java:
        lines.append("「マルチプレイ」→「サーバーを追加」")
    else:
        lines.append("「遊ぶ」→「サーバー」→「サーバーを追加」でアドレスとポートを入力します。")
    if settings.home:
        lines.append(f"宅内Wi-Fi · `{settings.home}` · ポート {port}")
    if settings.away and device != "switch":
        lines.append(f"宅外（Tailscale接続後）· `{settings.away}` · ポート {port}")
    if len(lines) == 2:
        lines.append("この端末の接続先は未設定です。")
    lines.append("参加にはネットワークの利用許可とゲームの承認が必要です。")
    return "\n".join(lines)


async def _reply(interaction: discord.Interaction, text: str):
    send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
    await send(text, ephemeral=True, allowed_mentions=NO_MENTIONS)


class Minecraft(
    app_commands.Group, name="mc", description="Minecraftの参加申請とサーバー情報", guild_only=True
):
    def __init__(self, settings: Settings, access: Access):
        super().__init__()
        self.settings = settings
        self.access = access

    async def interaction_check(self, interaction: discord.Interaction):
        if (
            interaction.guild_id != self.settings.guild
            or not isinstance(interaction.user, discord.Member)
            or interaction.user.bot
        ):
            return False
        await interaction.response.defer(ephemeral=True, thinking=True)
        return True

    def _reviewer(self, interaction):
        s = self.settings
        return (
            interaction.guild_id == s.guild
            and interaction.channel_id == s.review_channel
            and interaction.user.id == s.reviewer
            and any(role.id == s.review_role for role in interaction.user.roles)
        )

    async def on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        original = getattr(error, "original", error)
        if isinstance(error, app_commands.CommandOnCooldown):
            message = "1分待ってから再試行してください。"
        elif isinstance(error, app_commands.CheckFailure):
            message = "対象のDiscordサーバー内で実行してください。"
        elif isinstance(original, RequestError):
            message = str(original)
        elif isinstance(original, Unavailable):
            message = "サーバーの応答がありません。`/mc status` で確認してから再試行してください。"
        else:
            log.error("Minecraft command failed (%s).", type(original).__name__)
            message = "結果を確認できません。`/mc status` で状況を確認してください。"
        await _reply(interaction, message)

    async def _notify(self, guild: discord.Guild, item: Application) -> bool:
        # Never fall back to a public channel or include account details in the notification.
        channel = guild.get_channel(self.settings.review_channel)
        if (
            not isinstance(channel, discord.TextChannel)
            or channel.permissions_for(guild.default_role).view_channel
        ):
            return False
        try:
            await channel.send(
                f"Minecraft参加申請 · {STATE_LABELS[item.state]} · `{item.request_id}`\n審査は `/mc requests` から。",
                allowed_mentions=NO_MENTIONS,
            )
            return True
        except discord.HTTPException:
            return False

    async def _receipt(self, interaction, item, notify):
        instructions = {
            "queued": "本人確認の開始後、同じ名前で `/mc apply` を再実行してください。",
            "submitting": "登録結果が未確認です。後で同じ名前で `/mc apply` を再実行してください。",
            "pending": "ゲームに接続し、表示されたコードを `/mc verify` に入力してください。コードは他人に教えないでください。",
            "verified": "本人確認が完了しました。承認をお待ちください。",
            "approved": "接続方法は `/mc help` で確認できます。",
        }
        message = _row(item) + "\n" + instructions[item.state]
        if notify and not await self._notify(interaction.guild, item):
            message += "\n審査担当者への通知に失敗しました。申請は保存されています。"
        await _reply(interaction, message)

    @app_commands.command(name="apply", description="参加を申請")
    @app_commands.describe(
        edition="Java版または統合版", player="Java版の名前またはXboxゲーマータグ（空白を含む）"
    )
    async def apply(
        self, interaction: discord.Interaction, edition: Edition, player: app_commands.Range[str, 1, 32]
    ):
        item, notify = await self.access.apply(
            str(interaction.guild_id), str(interaction.user.id), edition, player, interaction.channel_id
        )
        await self._receipt(interaction, item, notify)

    @app_commands.command(name="verify", description="コードで本人確認")
    @app_commands.describe(
        code="ゲーム内の確認コード", request_id="申請ID（両方の版で本人確認待ちの場合）"
    )
    @app_commands.checks.cooldown(5, 60, key=lambda i: (i.guild_id, i.user.id))
    async def verify(
        self,
        interaction: discord.Interaction,
        code: app_commands.Range[str, 1, 24],
        request_id: RequestID | None = None,
    ):
        item = await self.access.verify(
            str(interaction.guild_id), str(interaction.user.id), code, interaction.channel_id, request_id
        )
        await self._receipt(interaction, item, True)

    @app_commands.command(name="help", description="参加手順と接続方法を確認")
    @app_commands.describe(device="接続方法を知りたい端末")
    async def help_command(self, interaction: discord.Interaction, device: Device | None = None):
        await _reply(interaction, _guide(self.settings, device))

    async def _server(self):
        if self.access.api is None:
            raise Unavailable
        return await self.access.api.status(str(self.settings.guild))

    @app_commands.command(name="status", description="稼働状況と自分の申請を確認")
    async def status(self, interaction: discord.Interaction):
        mine = await asyncio.to_thread(
            self.access.store.mine, str(interaction.guild_id), str(interaction.user.id)
        )
        availability = "不明"
        try:
            value = (await self._server()).get("state")
            if isinstance(value, str):
                availability = SERVER_LABELS.get(value, "不明")
        except (Unavailable, RequestError):
            pass
        rows = [_row(item) for item in mine] or ["申請はありません。`/mc apply` で申請できます。"]
        if any(item.state in ("queued", "submitting") for item in mine):
            rows.append("再登録は同じ名前で `/mc apply` を実行してください。")
        await _reply(interaction, f"**サーバー** · {availability}\n**自分の申請**\n" + "\n".join(rows))

    @app_commands.command(name="online", description="現在の参加人数を確認")
    async def online(self, interaction: discord.Interaction):
        state = await self._server()
        current, limit = state.get("online"), state.get("max_players")
        if not (
            state.get("state") == "online"
            and type(current) is type(limit) is int
            and 0 <= current <= limit <= 100000
        ):
            raise RequestError("参加人数を取得できません。")
        await _reply(interaction, f"参加中 · {current}/{limit}人")

    @app_commands.command(name="updates", description="資材ワールドとサーバーの更新予定を確認")
    async def updates(self, interaction: discord.Interaction):
        state = await self._server()
        lines = []
        for key, label in (("resource_reset_at", "資材ワールドのリセット"), ("update_at", "サーバー更新")):
            ts = state.get(key)
            value = f"<t:{ts}:F>" if type(ts) is int and 0 < ts < 2**36 else "未定"
            lines.append(f"{label} · {value}")
        await _reply(interaction, "\n".join(lines))

    @app_commands.command(name="requests", description="申請一覧を表示")
    @app_commands.describe(view="未承認または承認済み", page="ページ番号")
    async def requests(
        self,
        interaction: discord.Interaction,
        view: Literal["open", "approved"] = "open",
        page: app_commands.Range[int, 1, 100000] = 1,
    ):
        if not self._reviewer(interaction):
            raise RequestError("審査チャンネルで担当者のみ実行できます。")
        items = await asyncio.to_thread(
            self.access.store.review_page, str(interaction.guild_id), view == "approved", page
        )
        title = "承認済み" if view == "approved" else "未承認"
        lines = [f"**{title}** · {page}ページ"]
        lines.extend(_row(item, reviewer=True) for item in items[:PAGE_SIZE])
        if not items:
            lines.append("このページに申請はありません。")
        if len(items) > PAGE_SIZE:
            lines.append(f"次のページ · `/mc requests view:{view} page:{page + 1}`")
        await _reply(interaction, "\n".join(lines))

    async def _review(self, interaction, request_id, action):
        if not self._reviewer(interaction):
            raise RequestError("審査チャンネルで担当者のみ実行できます。")
        item = await self.access.review(
            str(interaction.guild_id), str(interaction.user.id), interaction.channel_id, request_id, action
        )
        await _reply(interaction, _row(item, reviewer=True))

    @app_commands.command(name="approve", description="参加を承認")
    @app_commands.describe(request_id="本人確認済みの申請ID")
    async def approve(self, interaction: discord.Interaction, request_id: RequestID):
        await self._review(interaction, request_id, "approve")

    @app_commands.command(name="deny", description="申請を却下")
    @app_commands.describe(request_id="未承認の申請ID")
    async def deny(self, interaction: discord.Interaction, request_id: RequestID):
        await self._review(interaction, request_id, "deny")

    @app_commands.command(name="revoke", description="参加許可を取り消す")
    @app_commands.describe(request_id="承認済みの申請ID")
    async def revoke(self, interaction: discord.Interaction, request_id: RequestID):
        await self._review(interaction, request_id, "revoke")
