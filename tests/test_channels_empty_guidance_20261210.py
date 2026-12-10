"""The empty /channels reply tells the analyst how to link a channel (Arabic, names /link_channel)."""
from capitalguard.interfaces.telegram import commands


def test_empty_channels_text_guides_to_link_channel():
    text = commands.CHANNELS_EMPTY_TEXT
    assert "/link_channel" in text
    assert "No channels linked" not in text
    assert "لا توجد قنوات" in text


def test_channels_cmd_uses_the_guidance_text():
    import inspect
    assert "CHANNELS_EMPTY_TEXT" in inspect.getsource(commands.channels_cmd)
