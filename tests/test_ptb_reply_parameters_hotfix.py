"""Execute the pinned PTB 21.4 send path, not a permissive reply_text mock."""
import asyncio
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from telegram import Bot, Chat, Message, ReplyParameters
from capitalguard.interfaces.telegram import historical_forwarding_handler as h


def _message():
    bot = Bot('123456:TEST')
    message = Message(11, datetime.now(timezone.utc), Chat(5, 'private'), text='BTCUSDT LONG entry 60000 stop 59500 tp 60500 61000')
    message.set_bot(bot)
    return message


def test_old_do_quote_plus_separate_allow_kwarg_reproduces_production_valueerror():
    with pytest.raises(ValueError, match='mutually exclusive'):
        asyncio.run(_message().reply_text('test', do_quote=True, allow_sending_without_reply=True))


@pytest.mark.parametrize('kind', ['non_signal', 'provider_failure', 'reading'])
def test_actual_sdk_send_builds_reply_parameters_without_conflicting_legacy_kwarg(kind):
    message = _message()
    sent = []

    async def post(self, endpoint, data, **kwargs):
        sent.append(data)
        return {'message_id': 12, 'date': 1796054400, 'chat': {'id': 5, 'type': 'private'}, 'text': 'test'}

    async def run():
        if kind == 'reading':
            from tests.test_historical_parser_service import parser
            parsed = parser().evidence(message.text)
            assert [str(t['price']) for t in parsed.data['targets']] == ['60500', '61000']
            await message.reply_text(h.unverified_reading_text(parsed.data), reply_parameters=ReplyParameters(message_id=message.message_id, allow_sending_without_reply=True))
        else:
            await h._reject_unstaged(message, h.NON_SIGNAL if kind == 'non_signal' else h.PROVIDER_FAILURE)

    with patch.object(Bot, '_post', post):
        asyncio.run(run())
    assert len(sent) == 1
    params = sent[0]['reply_parameters']
    assert params.message_id == 11 and params.allow_sending_without_reply is True
    assert 'allow_sending_without_reply' not in sent[0]


def test_eight_rapid_noise_messages_through_real_sdk_get_three_hints_and_one_throttle_notice():
    from types import SimpleNamespace
    from telegram import Update
    from capitalguard.interfaces.telegram import unrecognized_text as ut
    sent = []
    bot = Bot('123456:TEST')

    async def post(self, endpoint, data, **kwargs):
        sent.append(data)
        return {'message_id': 900 + len(sent), 'date': 1796054400, 'chat': {'id': 5, 'type': 'private'}, 'text': 'test'}

    async def run():
        for i in range(8):
            uid = 700 + i
            u = Update.de_json({'update_id': uid, 'message': {'message_id': uid, 'date': 1796054400, 'chat': {'id': 5, 'type': 'private'}, 'from': {'id': 55555, 'is_bot': False, 'first_name': 'test'}, 'text': f'test {i}'}}, bot)
            context = SimpleNamespace(chat_data={ut.SNAPSHOT_KEY: (uid, False)})
            await ut.reply_if_unhandled(u, context)

    ut._HINTS.pop(55555, None)
    try:
        with patch.object(Bot, '_post', post):
            asyncio.run(run())
        assert len(sent) == 4
        assert [d['reply_parameters'].message_id for d in sent] == [700, 701, 702, 703]
        assert all(d['reply_parameters'].allow_sending_without_reply is True for d in sent)
        assert all('allow_sending_without_reply' not in d for d in sent)
    finally:
        ut._HINTS.pop(55555, None)


def test_static_arabic_help_uses_no_database_and_quotes_its_command():
    from types import SimpleNamespace
    from capitalguard.interfaces.telegram.commands import help_cmd
    sent = []

    async def post(self, endpoint, data, **kwargs):
        sent.append(data)
        return {'message_id': 12, 'date': 1796054400, 'chat': {'id': 5, 'type': 'private'}, 'text': 'test'}

    with patch.object(Bot, '_post', post):
        asyncio.run(help_cmd(SimpleNamespace(message=_message()), SimpleNamespace()))
    assert len(sent) == 1
    assert sent[0]['reply_parameters'].message_id == 11
    assert '60000' in sent[0]['text'] and 'إرسال توصية' in sent[0]['text']
