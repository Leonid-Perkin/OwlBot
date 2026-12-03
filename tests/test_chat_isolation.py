import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon import events
from telethon.errors import QueryIdInvalidError
from telethon.tl.custom.participantpermissions import ParticipantPermissions
from telethon.tl.types import ChatParticipantAdmin, ChatParticipantCreator

import handlers
import stats


class ChatIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_stats_transcript_and_reset_only_use_the_requested_chat_and_date(self):
        today = date.today().isoformat()
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        private, group, supergroup = 1234567890, -1234567890, -1001234567890

        with tempfile.TemporaryDirectory() as directory:
            with patch.object(stats, "DB_PATH", Path(directory) / "stats.db"):
                stats.init_stats_db()
                for chat in (private, group, supergroup):
                    await stats.record_message(chat, 10, "Анна", today, f"{chat}: первое")
                    await stats.record_message(chat, 20, "Борис", today, f"{chat}: второе")
                    await stats.record_message(chat, 20, "Борис", today, f"{chat}: третье")
                    await stats.record_message(chat, 10, "Анна", yesterday, f"{chat}: вчера")

                stats.init_stats_db()
                for chat in (private, group, supergroup):
                    with self.subTest(chat=chat):
                        self.assertEqual(await stats.get_day_stats(chat, today, limit=1), (3, 2, [("Борис", 2)]))
                        self.assertEqual(await stats.get_day_messages(chat, today, limit=2), [
                            ("Борис", f"{chat}: второе"),
                            ("Борис", f"{chat}: третье"),
                        ])

                await stats.clear_chat_messages(supergroup, today)
                self.assertEqual(await stats.get_day_messages(supergroup, today), [])
                self.assertEqual((await stats.get_day_stats(supergroup, today))[:2], (3, 2))
                for chat in (private, group):
                    self.assertEqual(len(await stats.get_day_messages(chat, today)), 3)
                for chat in (private, group, supergroup):
                    self.assertEqual(await stats.get_day_messages(chat, yesterday), [("Анна", f"{chat}: вчера")])


class ResetPermissionsTests(unittest.IsolatedAsyncioTestCase):
    def make_event(self, *, chat_id=-42, sender_id=10, group=True,
                   private=False, permissions=None, command="/clear_summary"):
        builder, = events.list(handlers.reset_summary_command)
        today = date.today().isoformat()
        button = handlers._summary_reset_buttons(today)[0][0]
        return SimpleNamespace(
            chat_id=chat_id,
            sender_id=sender_id,
            is_group=group,
            is_private=private,
            get_chat=AsyncMock(),
            pattern_match=builder.pattern(command),
            data=getattr(button, "type", button).data,
            client=SimpleNamespace(
                get_permissions=AsyncMock(return_value=permissions),
                get_me=AsyncMock(return_value=SimpleNamespace(username="OwlBot")),
            ),
            reply=AsyncMock(),
            answer=AsyncMock(),
        )

    async def test_command_and_button_share_access_rules(self):
        admin = ParticipantPermissions(ChatParticipantAdmin(10, 11, None), True)
        owner = ParticipantPermissions(ChatParticipantCreator(10), True)
        cases = [
            ("member", {}, False),
            ("group admin", {"permissions": admin}, True),
            ("group owner", {"permissions": owner}, True),
            ("supergroup admin", {"chat_id": -1001234567890, "permissions": admin}, True),
            ("private", {"chat_id": 10, "group": False, "private": True}, True),
            ("private mismatch", {"chat_id": 11, "group": False, "private": True}, False),
            ("channel", {"group": False, "permissions": admin}, False),
            ("anonymous", {"sender_id": -42, "permissions": admin}, False),
            ("missing sender", {"sender_id": None}, False),
            ("missing chat", {"chat_id": None}, False),
        ]
        today = date.today().isoformat()

        for entry_point in (handlers.reset_summary_command, handlers.handle_callback):
            for name, options, allowed in cases:
                with self.subTest(entry=entry_point.__name__, case=name):
                    event = self.make_event(**options)
                    with patch.object(handlers, "clear_chat_messages", new_callable=AsyncMock) as clear:
                        await entry_point(event)
                        if allowed:
                            clear.assert_awaited_once_with(event.chat_id, today)
                            event.reply.assert_awaited_once()
                        else:
                            clear.assert_not_awaited()

    async def test_button_rechecks_role_and_refuses_legacy_or_old_buttons(self):
        admin = ParticipantPermissions(ChatParticipantAdmin(10, 11, None), True)
        event = self.make_event(permissions=admin)
        event.client.get_permissions.side_effect = [admin, None, TimeoutError()]
        with patch.object(handlers, "clear_chat_messages", new_callable=AsyncMock) as clear:
            for _ in range(3):
                await handlers.handle_callback(event)
            clear.assert_awaited_once()
            self.assertEqual(event.client.get_permissions.await_count, 3)

        yesterday = (date.today() - timedelta(days=1)).isoformat().encode("ascii")
        for data in (handlers.RESET_SUMMARY_CALLBACK, handlers.RESET_SUMMARY_CALLBACK + b":" + yesterday):
            event = self.make_event(permissions=admin)
            event.data = data
            with patch.object(handlers, "clear_chat_messages", new_callable=AsyncMock) as clear:
                await handlers.handle_callback(event)
                clear.assert_not_awaited()
                event.answer.assert_awaited_once()

    async def test_expired_callback_answer_does_not_repeat_reset(self):
        event = self.make_event(chat_id=10, group=False, private=True)
        event.answer.side_effect = QueryIdInvalidError(None)
        with patch.object(handlers, "clear_chat_messages", new_callable=AsyncMock) as clear:
            await handlers.handle_callback(event)
            clear.assert_awaited_once()
            event.reply.assert_awaited_once()

    async def test_reset_command_checks_boundary_and_bot_mention(self):
        builder, = events.list(handlers.reset_summary_command)
        self.assertIsNone(builder.pattern("/clear_summary_extra"))
        self.assertIsNone(builder.pattern("/resetsummary@"))
        for command, expected_calls in (("/clearsummary@AnotherBot", 0), ("/resetsummary@owlbot", 1)):
            event = self.make_event(chat_id=10, group=False, private=True, command=command)
            with patch.object(handlers, "clear_chat_messages", new_callable=AsyncMock) as clear:
                await handlers.reset_summary_command(event)
                self.assertEqual(clear.await_count, expected_calls)

    async def test_read_commands_without_a_chat_do_not_access_storage(self):
        event = self.make_event(chat_id=None)
        with (
            patch.object(handlers, "get_day_stats", new_callable=AsyncMock) as get_stats,
            patch.object(handlers, "get_day_messages", new_callable=AsyncMock) as get_messages,
        ):
            await handlers.stats_command(event)
            await handlers.summary_command(event)
            get_stats.assert_not_awaited()
            get_messages.assert_not_awaited()
