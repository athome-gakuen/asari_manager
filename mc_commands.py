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
    return f"**{item.state}** · {item.edition} · `{item.player}`{who}\n`{item.request_id}`"


def _guide(settings: Settings, device: str) -> str:
    java = device == "java"
    port = 25565 if java else 19132
    lines = ["**Java Edition**" if java else "**Bedrock Edition**"]
    if device == "switch":
        lines.append(
            "For a home test, use MCCompanion on a phone on the same Wi-Fi. Open Play and select the LAN game."
        )
    elif java:
        lines.append("Select Multiplayer → Add Server.")
    else:
        lines.append("Select Play → Servers → Add Server. Enter the address and port separately.")
    if settings.home:
        lines.append(f"Home Wi-Fi · `{settings.home}` · port {port}")
    if settings.away and device != "switch":
        lines.append(f"Away · connect Tailscale first · `{settings.away}` · port {port}")
    if len(lines) == 2:
        lines.append("No address is configured for this device yet.")
    lines.append(
        "Network access and game approval are separate. Use /mc apply, then /mc verify with the in-game code. Check /mc status for approval."
    )
    return "\n".join(lines)


async def _reply(interaction: discord.Interaction, text: str):
    send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
    await send(text, ephemeral=True, allowed_mentions=NO_MENTIONS)


class Minecraft(
    app_commands.Group, name="mc", description="Minecraft access and server information", guild_only=True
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
            message = "Too many verification attempts. Try again in a minute."
        elif isinstance(error, app_commands.CheckFailure):
            message = "Use this command as a member of the configured server."
        elif isinstance(original, RequestError):
            message = str(original)
        elif isinstance(original, Unavailable):
            message = (
                "No confirmation from the game service. Check /mc status and retry the same action later."
            )
        else:
            log.error("Minecraft command failed (%s).", type(original).__name__)
            message = "Could not confirm this action. Check /mc status before retrying."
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
                f"Minecraft request `{item.request_id}` · {item.state}. Use /mc requests to review.",
                allowed_mentions=NO_MENTIONS,
            )
            return True
        except discord.HTTPException:
            return False

    async def _receipt(self, interaction, item, notify):
        instructions = {
            "queued": "Saved. Verification is not enabled yet. Repeat /mc apply with the same account once it is enabled.",
            "submitting": "Registration is unconfirmed. Repeat /mc apply with the same account when the game service is available.",
            "pending": "Join with this account and use /mc verify with your private in-game code. Never share the code.",
            "verified": "Identity verified. Wait for staff approval.",
            "approved": "Access is approved. See /mc help for connection instructions.",
        }
        message = _row(item) + "\n" + instructions[item.state]
        if notify and not await self._notify(interaction.guild, item):
            message += "\nThe review notification failed. Staff can still find the request with /mc requests."
        await _reply(interaction, message)

    @app_commands.command(name="apply", description="Request access for a Minecraft account")
    @app_commands.describe(
        edition="Java or Bedrock", player="Java profile name or Xbox gamertag, including spaces"
    )
    async def apply(
        self, interaction: discord.Interaction, edition: Edition, player: app_commands.Range[str, 1, 32]
    ):
        item, notify = await self.access.apply(
            str(interaction.guild_id), str(interaction.user.id), edition, player, interaction.channel_id
        )
        await self._receipt(interaction, item, notify)

    @app_commands.command(name="verify", description="Confirm your own account with a one-time in-game code")
    @app_commands.describe(
        code="Private code shown in Minecraft", request_id="Required when both editions are pending"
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

    @app_commands.command(name="help", description="Show connection instructions for your device")
    @app_commands.describe(device="Minecraft client or platform")
    async def help_command(self, interaction: discord.Interaction, device: Device):
        await _reply(interaction, _guide(self.settings, device))

    async def _server(self):
        if self.access.api is None:
            raise Unavailable
        return await self.access.api.status(str(self.settings.guild))

    @app_commands.command(name="status", description="Check server availability and your saved requests")
    async def status(self, interaction: discord.Interaction):
        mine = await asyncio.to_thread(
            self.access.store.mine, str(interaction.guild_id), str(interaction.user.id)
        )
        availability = "unknown"
        try:
            value = (await self._server()).get("state")
            if value in ("online", "offline", "maintenance"):
                availability = value
        except (Unavailable, RequestError):
            pass
        rows = [_row(item) for item in mine] or ["No applications yet. Use /mc apply."]
        if any(item.state in ("queued", "submitting") for item in mine):
            rows.append("Repeat /mc apply with the same account to retry registration.")
        await _reply(interaction, f"**Server** · {availability}\n**Your saved requests**\n" + "\n".join(rows))

    @app_commands.command(name="online", description="Show player counts without listing player names")
    async def online(self, interaction: discord.Interaction):
        state = await self._server()
        current, limit = state.get("online"), state.get("max_players")
        if not (
            state.get("state") == "online"
            and type(current) is type(limit) is int
            and 0 <= current <= limit <= 100000
        ):
            raise RequestError("Player counts are unavailable.")
        await _reply(interaction, f"Players online · {current}/{limit}")

    @app_commands.command(name="updates", description="Show the next resource reset and software update")
    async def updates(self, interaction: discord.Interaction):
        state = await self._server()
        lines = []
        for key, label in (("resource_reset_at", "Resource reset"), ("update_at", "Software update")):
            ts = state.get(key)
            value = f"<t:{ts}:F>" if type(ts) is int and 0 < ts < 2**36 else "not scheduled"
            lines.append(f"{label} · {value}")
        await _reply(interaction, "\n".join(lines))

    @app_commands.command(name="requests", description="Review active applications or approved accounts")
    @app_commands.describe(view="Choose the review queue or the approved list", page="Page number")
    async def requests(
        self,
        interaction: discord.Interaction,
        view: Literal["open", "approved"] = "open",
        page: app_commands.Range[int, 1, 100000] = 1,
    ):
        if not self._reviewer(interaction):
            raise RequestError("Only the designated reviewer in the review channel can use this command.")
        items = await asyncio.to_thread(
            self.access.store.review_page, str(interaction.guild_id), view == "approved", page
        )
        lines = [f"**{view.title()}** · page {page}"]
        lines.extend(_row(item, reviewer=True) for item in items[:PAGE_SIZE])
        if not items:
            lines.append("No requests on this page.")
        if len(items) > PAGE_SIZE:
            lines.append(f"Next page · /mc requests view:{view} page:{page + 1}")
        await _reply(interaction, "\n".join(lines))

    async def _review(self, interaction, request_id, action):
        if not self._reviewer(interaction):
            raise RequestError("Only the designated reviewer in the review channel can use this command.")
        item = await self.access.review(
            str(interaction.guild_id), str(interaction.user.id), interaction.channel_id, request_id, action
        )
        await _reply(interaction, _row(item, reviewer=True))

    @app_commands.command(name="approve", description="Approve a verified player and confirm allowlist sync")
    @app_commands.describe(request_id="ID of a verified application")
    async def approve(self, interaction: discord.Interaction, request_id: RequestID):
        await self._review(interaction, request_id, "approve")

    @app_commands.command(name="deny", description="Decline an unapproved application")
    @app_commands.describe(request_id="ID of an open application")
    async def deny(self, interaction: discord.Interaction, request_id: RequestID):
        await self._review(interaction, request_id, "deny")

    @app_commands.command(name="revoke", description="Revoke access and confirm allowlist sync")
    @app_commands.describe(request_id="ID of an approved application")
    async def revoke(self, interaction: discord.Interaction, request_id: RequestID):
        await self._review(interaction, request_id, "revoke")
