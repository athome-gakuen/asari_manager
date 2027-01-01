import asyncio
import json
import os
import runpy
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import discord
from discord import app_commands

import mc_access as mc
import mc_commands as bot

IDS = {"SERVER_ID": 1, "MC_REVIEW_CHANNEL_ID": 2, "MC_REVIEW_ROLE_ID": 3, "MC_REVIEWER_ID": 4}


class FakeService:
    def __init__(self):
        self.fail = False
        self.overrides = {}
        self.actions = []

    async def transition(self, item, action, actor, channel, code):
        self.actions.append((item.request_id, action))
        if self.fail:
            raise mc.Unavailable
        if action == "verify" and code != "VALID-123":
            raise mc.RequestError("Invalid code.")
        return {**item.identity(), "state": mc.NEXT[action][1], "synced": True, **self.overrides}

    async def status(self, guild):
        if self.fail:
            raise mc.Unavailable
        return {"state": "online", "online": 1, "max_players": 10, "resource_reset_at": 1800000000}


class AccessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = mc.Inbox(self.root / "private" / "test.sqlite3")
        self.db.initialize()
        self.api = FakeService()
        self.access = mc.Access(self.db, self.api)

    async def apply(self, player="Test Player", edition="bedrock", actor="5"):
        item, _ = await self.access.apply("1", actor, edition, player, 9)
        return item

    async def verified(self):
        await self.apply()
        return await self.access.verify("1", "5", "VALID-123", 9)

    async def review(self, item, action):
        return await self.access.review("1", "4", 2, item.request_id, action)

    async def test_persist_through_restart_and_revoke(self):
        v = await self.verified()
        a = await self.review(v, "approve")
        self.assertEqual(a.state, "approved")
        restarted = mc.Inbox(self.db.path)
        restarted.initialize()
        self.assertEqual(restarted.mine("1", "5"), [a])
        self.assertEqual(restarted.review_page("1", True, 1), [a])
        self.assertEqual(restarted.review_page("1", False, 1), [])
        self.assertEqual((await self.review(a, "revoke")).state, "revoked")
        self.assertNotEqual((await self.apply()).request_id, a.request_id)
        db = sqlite3.connect(self.db.path)
        self.addCleanup(db.close)
        rows = db.execute(
            "SELECT state,actor_id FROM history WHERE request_id=? ORDER BY rowid", (a.request_id,)
        )
        self.assertEqual(
            rows.fetchall(),
            [
                ("queued", "5"),
                ("submitting", "5"),
                ("pending", "5"),
                ("verified", "5"),
                ("approved", "4"),
                ("revoked", "4"),
            ],
        )
        self.assertNotIn("VALID-123", "\n".join(db.iterdump()))

    async def test_queued_then_connected(self):
        self.access.api = None
        q = await self.apply()
        self.assertEqual(q.state, "queued")
        self.assertEqual(q, await self.apply())
        with self.assertRaises(mc.RequestError):
            await self.review(q, "approve")
        self.access.api = self.api
        saved = await self.apply()
        self.assertEqual(saved.request_id, q.request_id)
        self.assertEqual(saved.state, "pending")
        self.assertEqual(len(self.api.actions), 1)

    async def test_deny_queued_and_pending(self):
        for service in (None, self.api):
            self.access.api = service
            q = await self.apply()
            self.assertEqual((await self.review(q, "deny")).state, "denied")
            with self.assertRaises(mc.RequestError):
                await self.review(q, "approve")

    async def test_concurrent_duplicates_and_two_editions(self):
        a, b = await asyncio.gather(self.apply(), self.apply())
        self.assertEqual(a.request_id, b.request_id)
        self.assertEqual(len(self.api.actions), 1)
        with self.assertRaises(mc.RequestError):
            await self.apply("Other Player")
        other = await self.apply("Test_Player", "java")
        self.assertNotEqual(other.request_id, a.request_id)
        with self.assertRaises(mc.RequestError):
            await self.access.verify("1", "5", "VALID-123", 9)
        v = await self.access.verify("1", "5", "VALID-123", 9, other.request_id)
        self.assertEqual(v.edition, "java")
        self.assertEqual(self.db.find("1", a.request_id).state, "pending")

    async def test_no_self_review_cross_guild_or_cross_account(self):
        v = await self.verified()
        for guild, actor in (("1", "5"), ("8", "4")):
            with self.assertRaises(mc.RequestError):
                await self.access.review(guild, actor, 2, v.request_id, "approve")
        with self.assertRaises(mc.RequestError):
            await self.access.verify("1", "6", "VALID-123", 9, v.request_id)
        self.assertEqual(self.db.mine("1", "6"), [])
        self.assertEqual(self.db.review_page("8", False, 1), [])
        self.assertEqual(len(self.api.actions), 2)

    async def test_code_and_state_checks(self):
        a = await self.apply()
        for bad in ("@everyone", "wrong", "", "x" * 25):
            with self.assertRaises(mc.RequestError):
                await self.access.verify("1", "5", bad, 9)
        with self.assertRaises(mc.RequestError):
            await self.review(a, "approve")
        v = await self.access.verify("1", "5", "VALID-123", 9)
        with self.assertRaises(mc.RequestError):
            await self.access.verify("1", "5", "VALID-123", 9, v.request_id)
        results = await asyncio.gather(
            self.review(v, "approve"), self.review(v, "deny"), return_exceptions=True
        )
        self.assertEqual(sum(isinstance(r, mc.RequestError) for r in results), 1)

    async def test_mismatched_receipts_and_failed_sync_never_grant(self):
        v = await self.verified()
        for change in (
            {"guild_id": "8"},
            {"request_id": str(uuid4())},
            {"discord_id": "6"},
            {"state": "verified"},
            {"synced": 1},
            {"synced": False},
            {"edition": "java"},
        ):
            self.api.overrides = change
            with self.assertRaises(mc.Unavailable):
                await self.review(v, "approve")
            self.assertEqual(self.db.find("1", v.request_id), v)
        self.api.overrides = {}
        a = await self.review(v, "approve")
        self.api.fail = True
        with self.assertRaises(mc.Unavailable):
            await self.review(a, "revoke")
        self.assertEqual(self.db.find("1", v.request_id), a)

    async def test_lost_registration_response(self):
        self.api.fail = True
        with self.assertRaises(mc.Unavailable):
            await self.apply()
        (q,) = self.db.mine("1", "5")
        self.assertEqual(q.state, "submitting")
        with self.assertRaises(mc.RequestError):
            await self.review(q, "deny")
        with (
            patch.object(self.api, "transition", side_effect=mc.Rejected("Denied.")),
            self.assertRaises(mc.Rejected),
        ):
            await self.apply()
        self.assertEqual(self.db.find("1", q.request_id), q)
        self.api.fail = False
        self.assertEqual((await self.apply()).request_id, q.request_id)

    async def test_explicit_first_rejection_allows_local_denial(self):
        with (
            patch.object(self.api, "transition", side_effect=mc.Rejected("Denied.")),
            self.assertRaises(mc.Rejected),
        ):
            await self.apply()
        (item,) = self.db.mine("1", "5")
        self.assertEqual(item.state, "queued")
        self.assertEqual((await self.review(item, "deny")).state, "denied")

    def test_names(self):
        self.assertEqual(mc.player_name("bedrock", "  Two Words#1234  "), "Two Words#1234")
        self.assertEqual(mc.player_name("java", "Player_1"), "Player_1")
        for edition, name in (
            ("unknown", "abc"),
            ("java", "a b"),
            ("java", "x" * 17),
            ("bedrock", "@everyone"),
            ("bedrock", "a\nb"),
            ("bedrock", " "),
        ):
            with self.assertRaises(mc.RequestError):
                mc.player_name(edition, name)

    def test_tls_origin_and_fixed_actions(self):
        for url in (
            "http://example.org",
            "https://user@example.org",
            "https://example.org/test",
            "https://example.org?key=abc",
            "https://example.org/#not-an-origin",
        ):
            with self.assertRaises(ValueError):
                mc.GameAPI(url, "", "", "")

    async def test_api_payload_and_tls(self):
        with patch("mc_access.ssl.create_default_context") as tls:
            api = mc.GameAPI("https://example.org:8443", "ca", "cert", "key")
        tls.assert_called_once_with(cafile="ca")
        tls.return_value.load_cert_chain.assert_called_once_with("cert", "key", password="")
        item = await self.apply()
        wire = {**item.identity(), "state": "verified"}
        response = MagicMock(status=200, content_type="application/json")
        response.content.iter_chunked.return_value.__aiter__.return_value = [json.dumps(wire).encode()]
        with patch("mc_access.aiohttp.ClientSession") as factory:
            request = MagicMock()
            factory.return_value.__aenter__.return_value.request = request
            request.return_value.__aenter__.return_value = response
            result = await api.transition(item, "verify", "5", 9, "EXAMPLE")
            self.assertEqual(result, wire)
            self.assertEqual(
                request.call_args.args,
                ("POST", "https://example.org:8443/v1/applications/" + item.request_id + "/verify"),
            )
            self.assertFalse(request.call_args.kwargs["allow_redirects"])
            self.assertEqual(request.call_args.kwargs["json"]["code"], "EXAMPLE")
            self.assertIs(request.call_args.kwargs["ssl"], tls.return_value)
            with self.assertRaises(mc.RequestError):
                await api.transition(item, "unexpected", "5", 9, None)
            request.assert_called_once()
            response.status = 403
            with self.assertRaises(mc.Rejected):
                await api.status("1")
            response.status = 302
            with self.assertRaises(mc.Unavailable):
                await api.status("1")


def interaction(user=5, guild=1, channel=9, role=6):
    i = MagicMock()
    i.guild_id, i.channel_id = guild, channel
    i.user = MagicMock(spec=discord.Member)
    i.user.id, i.user.bot, i.user.roles = user, False, [discord.Object(id=role)]
    i.response.defer = AsyncMock()
    i.response.is_done.return_value = True
    i.followup.send = AsyncMock()
    c = MagicMock(spec=discord.TextChannel)
    c.send = AsyncMock()
    c.permissions_for.return_value.view_channel = False
    i.guild.get_channel.return_value = c
    return i


class CommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.group = bot.build_group(IDS, self.root)

    def test_opt_in(self):
        self.assertIsNone(bot.build_group({"SERVER_ID": 1}, self.root))
        with self.assertLogs("mc_commands", "ERROR"):
            self.assertIsNone(bot.build_group(dict(IDS, MC_REVIEW_ROLE_ID=1), self.root))
            os.environ["MC_API_URL"] = "https://example.org"
            self.assertIsNone(bot.build_group(IDS, self.root))

    def test_actual_command_registration(self):
        client = discord.Client(intents=discord.Intents.default())
        tree = app_commands.CommandTree(client)
        tree.add_command(self.group)
        guild = discord.Object(id=1)
        tree.copy_global_to(guild=guild)
        group = tree.get_command("mc", guild=guild)
        spec = group.to_dict(tree)
        self.assertEqual(
            {o["name"] for o in spec["options"]},
            {
                "apply",
                "verify",
                "status",
                "help",
                "requests",
                "deny",
                "revoke",
                "approve",
                "online",
                "updates",
            },
        )
        descriptions = [spec, *spec["options"]]
        for command in spec["options"]:
            descriptions.extend(command.get("options", []))
        for entry in descriptions:
            with self.subTest(name=entry["name"]):
                self.assertTrue(entry["name"].isascii())
                self.assertRegex(entry["description"], r"[ぁ-んァ-ヶ一-龯]")
                self.assertLessEqual(len(entry["description"]), 32)
        device, = next(c["options"] for c in spec["options"] if c["name"] == "help")
        self.assertEqual(device["name"], "device")
        self.assertFalse(device["required"])
        self.assertEqual([c["value"] for c in device["choices"]], ["java", "windows", "mobile", "switch"])
        self.assertTrue(group.guild_only)

    async def test_main_registers_optional_group_without_changing_other_commands(self):
        # Use an isolated copy, never a developer's token, IDs or running bot.
        script = self.root / "bot" / "main.py"
        script.parent.mkdir()
        shutil.copyfile(Path(bot.__file__).with_name("main.py"), script)
        guild = discord.Object(id=1)

        async def startup(config):
            ids = dict(
                STARTUP_CHANNEL_ID=7,
                DEVELOPER_ROLE_ID=8,
                ATTENDANCE_CHANNEL_ID=9,
                TIMES_CATEGORY_ID=10,
                GOODS_CATEGORY_ID=11,
                **config,
            )
            sample = {"bots": {"asari_manager": ids}}
            (self.root / "discord_ids.yml").write_text(json.dumps(sample), encoding="utf8")
            with (
                patch("discord.Client.run"),
                patch("dotenv.load_dotenv"),
                patch("discord.ext.tasks.Loop.start"),
                patch.object(app_commands.CommandTree, "sync") as sync,
            ):
                client = runpy.run_path(str(script))["client"]
                await client.setup_hook()
                sync.assert_awaited_once_with(guild=guild)
            return client.tree

        base = await startup({"SERVER_ID": 1})
        with self.assertLogs("mc_commands", "ERROR"):
            broken = await startup(dict(IDS, MC_REVIEWER_ID="missing.reviewer"))
        enabled = await startup(IDS)
        names = {c.name for c in base.get_commands(guild=guild)}
        self.assertIn("dice", names)
        self.assertNotIn("mc", names)
        self.assertEqual(names, {c.name for c in broken.get_commands(guild=guild)})
        self.assertEqual(names | {"mc"}, {c.name for c in enabled.get_commands(guild=guild)})
        group = enabled.get_command("mc", guild=guild)
        i = interaction()
        i.command = group.get_command("verify")
        error = app_commands.CommandInvokeError(i.command, ValueError("private debug details"))
        with self.assertLogs("mc_commands", "ERROR") as logs, patch("builtins.print") as printed:
            await group.on_error(i, error)
            await enabled.on_error(i, error)
        printed.assert_not_called()
        i.followup.send.assert_awaited_once()
        self.assertNotIn("private debug details", str(logs.output) + str(i.followup.send.call_args))

    async def test_unknown_submission_with_service_disabled(self):
        self.group.access.api = FakeService()
        self.group.access.api.fail = True
        i = interaction()
        with self.assertRaises(mc.Unavailable):
            await self.group.apply.callback(self.group, i, "java", "TestUser")
        self.group.access.api = None
        await self.group.apply.callback(self.group, i, "java", "TestUser")
        self.assertIn("未確認", i.followup.send.call_args.args[0])

    async def test_member_scope_and_private_replies(self):
        for user in (interaction(guild=2), interaction(guild=None)):
            self.assertFalse(await self.group.interaction_check(user))
        i = interaction()
        self.assertTrue(await self.group.interaction_check(i))
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        await self.group.apply.callback(self.group, i, "bedrock", "Test Player")
        self.assertTrue(i.followup.send.call_args.kwargs["ephemeral"])
        self.assertFalse(i.followup.send.call_args.kwargs["allowed_mentions"].everyone)
        review = i.guild.get_channel.return_value.send
        review.assert_awaited_once()
        self.assertNotIn("Test Player", review.call_args.args[0])
        self.assertIn("受付済み", i.followup.send.call_args.args[0])
        self.assertIn("受付済み", review.call_args.args[0])

    async def test_no_public_notifications(self):
        i = interaction()
        i.guild.get_channel.return_value.permissions_for.return_value.view_channel = True
        await self.group.apply.callback(self.group, i, "bedrock", "Test Player")
        i.guild.get_channel.return_value.send.assert_not_awaited()
        self.assertIn("通知に失敗", i.followup.send.call_args.args[0])
        self.assertEqual(len(self.group.access.store.mine("1", "5")), 1)

    async def test_review_authorization_and_pagination(self):
        for n in range(9):
            self.group.access.store.submit("1", str(100 + n), "java", f"Test_{n}")
        for user, guild, channel, role in ((9, 1, 2, 3), (4, 2, 2, 3), (4, 1, 7, 3), (4, 1, 2, 7)):
            i = interaction(user, guild, channel, role)
            with self.assertRaises(mc.RequestError):
                await self.group.requests.callback(self.group, i)
            with self.assertRaises(mc.RequestError):
                await self.group._review(i, str(uuid4()), "approve")
        i = interaction(4, 1, 2, 3)
        await self.group.requests.callback(self.group, i)
        msg = i.followup.send.call_args.args[0]
        self.assertIn("次のページ", msg)
        self.assertNotIn("Test_8", msg)
        await self.group.requests.callback(self.group, i, "open", 2)
        self.assertIn("Test_8", i.followup.send.call_args.args[0])

    async def test_help_without_device_is_a_private_quick_start(self):
        i = interaction()
        await self.group.help_command.callback(self.group, i)
        text = i.followup.send.call_args.args[0]
        self.assertTrue(i.followup.send.call_args.kwargs["ephemeral"])
        self.assertLessEqual(len(text.splitlines()), 4)
        for command in ("apply", "help", "verify", "status"):
            self.assertIn(f"/mc {command}", text)
        self.assertNotIn("MCCompanion", text)

    async def test_help_private_hosts(self):
        hosts = bot.Settings(1, 2, 3, 4, "home.example.org", "away.example.org")
        self.assertIn("25565", bot._guide(hosts, "java"))
        self.assertIn("19132", bot._guide(hosts, "mobile"))
        self.assertIn("統合版", bot._guide(hosts, "windows"))
        self.assertIn("未設定", bot._guide(self.group.settings, "java"))
        self.assertIn("away.example.org", bot._guide(hosts, "mobile"))
        self.assertIn("MCCompanion", bot._guide(hosts, "switch"))
        self.assertNotIn("away.example.org", bot._guide(hosts, "switch"))

    async def test_status_is_private_even_offline(self):
        self.group.access.store.submit("1", "7", "java", "DifferentPlayer")
        i = interaction(5)
        await self.group.status.callback(self.group, i)
        self.assertNotIn("DifferentPlayer", i.followup.send.call_args.args[0])
        self.assertIn("不明", i.followup.send.call_args.args[0])
        self.group.access.api = FakeService()
        await self.group.online.callback(self.group, i)
        self.assertIn("1/10", i.followup.send.call_args.args[0])
        await self.group.updates.callback(self.group, i)
        self.assertIn("<t:1800000000:F>", i.followup.send.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
