from datetime import datetime, timezone
from unittest.mock import Mock

from telegram import Chat, Message, Update
from telegram.ext import ConversationHandler

from capitalguard.interfaces.telegram.commands import get_main_menu_keyboard
from capitalguard.interfaces.telegram.conversation_handlers import newrec_entrypoint, register_conversation_handlers
from capitalguard.interfaces.telegram.keyboards import VISUAL_CREATOR_ENTRY_TEXT, main_creation_keyboard, settings


def test_analyst_reply_button_routes_to_existing_private_creation_conversation(monkeypatch):
    monkeypatch.setattr(settings, 'TELEGRAM_WEBHOOK_URL', 'https://example.invalid/deep/bot/webhook')
    monkeypatch.setattr(settings, 'TELEGRAM_WEB_APP_URL', 'https://example.invalid')
    menu = get_main_menu_keyboard(is_analyst=True)
    assert menu.keyboard[0][0].text == VISUAL_CREATOR_ENTRY_TEXT
    assert menu.keyboard[0][0].web_app is None
    private_button = get_main_menu_keyboard(is_analyst=True, private=True).keyboard[0][0]
    assert private_button.text == VISUAL_CREATOR_ENTRY_TEXT and private_button.web_app is None
    trader_labels = {button.text for row in get_main_menu_keyboard().keyboard for button in row}
    assert VISUAL_CREATOR_ENTRY_TEXT not in trader_labels

    app = Mock()
    register_conversation_handlers(app)
    conversation = next(call.args[0] for call in app.add_handler.call_args_list
                        if isinstance(call.args[0], ConversationHandler)
                        and call.args[0].name == 'recommendation_creation')
    entry = next(handler for handler in conversation.entry_points if hasattr(handler, 'filters')
                 and getattr(handler, 'commands', None) is None and handler.callback is newrec_entrypoint)
    for chat_type, expected in [('private', True), ('group', False)]:
        message = Message(10, datetime.now(timezone.utc), Chat(111, chat_type), text=VISUAL_CREATOR_ENTRY_TEXT)
        assert bool(entry.check_update(Update(7, message=message))) is expected

    assert any(getattr(handler, "commands", ()) == {"newrec"} for handler in conversation.entry_points)
    signed = main_creation_keyboard(private=True).inline_keyboard[0][0]
    assert signed.web_app.url == 'https://example.invalid/analyst/workspace'
    assert not any(button.web_app for row in main_creation_keyboard().inline_keyboard for button in row)
    assert [row[0].callback_data for row in main_creation_keyboard().inline_keyboard] == [
        'method_interactive', 'method_quick', 'method_editor', 'method_text',
    ]


def test_existing_web_app_buttons_use_the_public_web_origin_without_changing_chat_scope(monkeypatch):
    from capitalguard.interfaces.telegram.commands import get_portfolio_inline_keyboard
    from capitalguard.interfaces.telegram.text_signal_handler import _preview_form_url

    web = 'https://capitalguard-web-production.up.railway.app'
    monkeypatch.setattr(settings, 'TELEGRAM_WEB_APP_URL', web + '/')
    monkeypatch.setattr(settings, 'TELEGRAM_WEBHOOK_URL', 'https://old-core.example/webhook/telegram')
    assert main_creation_keyboard(private=True).inline_keyboard[0][0].web_app.url == web + '/analyst/workspace'
    assert not any(button.web_app for row in main_creation_keyboard().inline_keyboard for button in row)
    assert get_portfolio_inline_keyboard().inline_keyboard[0][0].web_app.url == web + '/portfolio'
    assert _preview_form_url({'form_actor': 111, 'pid': 'test-draft'}) == web + '/preview/values?draft=test-draft'
    assert _preview_form_url({'pid': 'test-draft'}) is None
    monkeypatch.setattr(settings, 'TELEGRAM_WEB_APP_URL', 'https://old-core.example/webhook/telegram')
    assert not any(button.web_app for row in main_creation_keyboard(private=True).inline_keyboard for button in row)
    assert get_portfolio_inline_keyboard() is None
    assert _preview_form_url({'form_actor': 111, 'pid': 'test-draft'}) is None


def test_unconfigured_web_origin_never_turns_the_core_webhook_into_a_composer(monkeypatch):
    monkeypatch.setattr(settings, "TELEGRAM_WEB_APP_URL", None)
    monkeypatch.setattr(settings, "TELEGRAM_WEBHOOK_URL", "https://old-core.example/webhook/telegram")
    assert not any(button.web_app for row in main_creation_keyboard(private=True).inline_keyboard for button in row)


def test_private_launcher_keeps_all_approved_methods_discoverable_without_defaulting_to_quick(monkeypatch):
    monkeypatch.setattr(settings, 'TELEGRAM_WEB_APP_URL', 'https://example.invalid')
    rows = main_creation_keyboard(private=True).inline_keyboard
    assert rows[0][0].web_app.url == 'https://example.invalid/analyst/workspace'
    assert [row[0].callback_data for row in rows[1:]] == [
        'method_text', 'method_interactive', 'method_editor', 'method_quick',
    ]
    assert 'اختياري' in rows[-1][0].text
