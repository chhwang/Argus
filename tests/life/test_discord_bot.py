"""Discord bridge guards, normalization, rendering, and REST delivery."""
from __future__ import annotations

import builtins
from types import SimpleNamespace

import pytest

from argus_skill.life import discord_bot
from argus_skill.life.chat.render import DISCORD_LIMIT, html_to_discord_md
from argus_skill.life.chat.router import CommandRouter, help_text


@pytest.fixture
def life_dir(tmp_path):
    path = tmp_path / "projects" / "s-discord01"
    path.mkdir(parents=True)
    return path


class _RecordingRouter:
    instances: list["_RecordingRouter"] = []

    def __init__(self, *, life_dir, transport):
        self.life_dir = life_dir
        self.transport = transport
        self.dispatched: list[str] = []
        self.instances.append(self)

    def dispatch(self, text: str) -> None:
        self.dispatched.append(text)


@pytest.fixture
def router(monkeypatch):
    _RecordingRouter.instances = []
    monkeypatch.setattr(discord_bot, "CommandRouter", _RecordingRouter)
    monkeypatch.setattr(discord_bot.DiscordTransport, "begin_progress", lambda *a, **k: "")
    monkeypatch.setattr(discord_bot.DiscordTransport, "end_progress", lambda *a, **k: None)
    return _RecordingRouter


def _poller(life_dir, **kwargs):
    poller = discord_bot.DiscordPoller(
        life_dir=life_dir,
        token="bot-token",
        guild_id="guild-1",
        channel_id="parent-1",
        allowed_users="user-1",
        **kwargs,
    )
    poller._spawn = lambda work, name: work()
    return poller


def _event(**overrides):
    event = {
        "message_id": "message-1",
        "guild_id": "guild-1",
        "channel_id": "parent-1",
        "parent_id": "",
        "sender_id": "user-1",
        "author_bot": False,
        "webhook_id": "",
        "text": "/status",
    }
    event.update(overrides)
    return event


def _dispatched() -> list[str]:
    return [text for instance in _RecordingRouter.instances for text in instance.dispatched]


# -- inbound security boundaries -------------------------------------------


def test_thread_name_is_normalized_to_one_bounded_string() -> None:
    name = discord_bot.DiscordPoller._thread_name("  first\n\tsecond   line  ", "fallback")
    assert name == "first second line"
    assert isinstance(name, str)
    assert len(discord_bot.DiscordPoller._thread_name("x" * 200, "fallback")) == 90


def test_thread_creation_reconciles_an_existing_message_thread(life_dir, monkeypatch) -> None:
    calls: list[tuple[str, str]] = []

    def request(method, path, **kwargs):
        calls.append((method, path))
        if method == "POST":
            return None
        if method == "GET":
            return {"id": "message-1", "parent_id": "parent-1", "type": 11}
        return {}

    monkeypatch.setattr(discord_bot, "_request", request)
    poller = _poller(life_dir)
    assert poller._create_thread("message-1", "Recovered thread") == "message-1"
    assert ("PATCH", "/channels/message-1") in calls


def test_parent_channel_has_no_default_session(life_dir, router, monkeypatch) -> None:
    replies: list[str] = []
    monkeypatch.setattr(
        discord_bot.DiscordTransport, "send", lambda _self, text: replies.append(text)
    )
    _poller(life_dir).handle_event(_event(text="/backlog"))
    assert _dispatched() == []
    assert any("parent channel creates sessions" in reply for reply in replies)


@pytest.mark.parametrize(
    ("incoming", "expected"),
    [("!status", "/status"), ("!s", "/status"), ("!?", "/help"), ("!add task", "/add task")],
)
def test_discord_bang_commands_map_to_shared_surface(
    life_dir, router, incoming: str, expected: str
) -> None:
    poller = _poller(life_dir)
    poller._bindings.bind("thread-command", life_dir.name)
    poller.handle_event(_event(
        message_id=incoming, channel_id="thread-command", parent_id="parent-1", text=incoming
    ))
    assert _dispatched() == [expected]


def test_unknown_bang_text_remains_free_text() -> None:
    assert discord_bot._normalize_command_text("!not-a-command") == "!not-a-command"


def test_thread_under_configured_parent_is_accepted(life_dir, router) -> None:
    poller = _poller(life_dir)
    poller._bindings.bind("thread-1", life_dir.name)
    poller.handle_event(
        _event(channel_id="thread-1", parent_id="parent-1")
    )
    assert _dispatched() == ["/status"]
    assert _RecordingRouter.instances[-1].transport.chat_id == "thread-1"


@pytest.mark.parametrize(
    "overrides",
    [
        {"guild_id": "other"},
        {"channel_id": "other", "parent_id": ""},
        {"sender_id": "intruder"},
        {"author_bot": True},
        {"webhook_id": "webhook-1"},
        {"text": "   "},
        {"message_id": ""},
    ],
)
def test_untrusted_or_empty_messages_are_ignored(life_dir, router, overrides) -> None:
    _poller(life_dir).handle_event(_event(**overrides))
    assert _dispatched() == []


def test_parent_message_creates_session_thread_and_queues_once(life_dir, router, monkeypatch) -> None:
    edits: list[tuple[str, str]] = []
    monkeypatch.setattr(discord_bot.DiscordPoller, "_create_thread", lambda *_a: "new-thread")
    monkeypatch.setattr(
        "argus_skill.webapi.daemon_lifecycle.create_daemon",
        lambda **_kwargs: {"sid": "s-new123"},
    )
    monkeypatch.setattr(
        discord_bot.DiscordTransport,
        "post",
        lambda _self, text: ["status-message"],
    )
    monkeypatch.setattr(
        discord_bot.DiscordTransport,
        "edit",
        lambda _self, message_id, text: edits.append((message_id, text)) or True,
    )
    monkeypatch.setattr(
        "argus_skill.webapi.mission_items.enqueue_task_command",
        lambda sid, text, **_kwargs: {"item": {"id": "task-1"}},
    )
    monitors: list[tuple] = []
    monkeypatch.setattr(
        discord_bot.DiscordPoller,
        "_start_monitor",
        lambda _self, *args: monitors.append(args),
    )
    poller = _poller(life_dir)
    poller.handle_event(_event(message_id="parent-create", text="Build a clean feature"))

    assert poller._bindings.session_for("new-thread") == "s-new123"
    assert poller._requests._read()["parent-create"]["item_id"] == "task-1"
    assert len(monitors) == 1
    assert any("Queued" in text for _message_id, text in edits)


def test_bindings_enforce_one_thread_per_session(life_dir) -> None:
    bindings = discord_bot.DiscordBindings(life_dir.parent.parent)
    bindings.bind("thread-1", "s-one")
    with pytest.raises(ValueError, match="already bound to thread"):
        bindings.bind("thread-2", "s-one")
    with pytest.raises(ValueError, match="already bound to session"):
        bindings.bind("thread-1", "s-two")


def test_thread_can_bind_and_route_to_an_existing_session(life_dir, router, monkeypatch) -> None:
    target = life_dir.parent / "s-target123"
    target.mkdir()
    replies: list[str] = []
    monkeypatch.setattr(
        discord_bot.DiscordTransport, "send", lambda _self, text: replies.append(text)
    )
    poller = _poller(life_dir)
    poller.handle_event(_event(
        message_id="bind-1", channel_id="thread-1", parent_id="parent-1",
        text="!bind s-target",
    ))
    poller.handle_event(_event(
        message_id="route-1", channel_id="thread-1", parent_id="parent-1",
        text="/status",
    ))

    assert poller._bindings.session_for("thread-1") == "s-target123"
    assert _RecordingRouter.instances[-1].life_dir == target
    assert _dispatched() == ["/status"]
    assert any("Thread bound" in reply for reply in replies)


def test_binding_survives_poller_restart(life_dir, router, monkeypatch) -> None:
    target = life_dir.parent / "s-persist123"
    target.mkdir()
    monkeypatch.setattr(discord_bot.DiscordTransport, "send", lambda *_a: None)
    first = _poller(life_dir)
    first.handle_event(_event(
        message_id="bind-persist", channel_id="thread-2", parent_id="parent-1",
        text="!bind s-persist",
    ))
    second = _poller(life_dir)
    assert second._bindings.session_for("thread-2") == "s-persist123"


def test_bind_in_parent_creates_a_bound_thread(life_dir, router, monkeypatch) -> None:
    (life_dir.parent / "s-target123").mkdir()
    replies: list[str] = []
    monkeypatch.setattr(discord_bot.DiscordPoller, "_create_thread", lambda *_a: "new-thread")
    monkeypatch.setattr(
        discord_bot.DiscordTransport, "send", lambda _self, text: replies.append(text)
    )
    poller = _poller(life_dir)
    poller.handle_event(_event(text="!bind s-target"))
    assert poller._bindings.session_for("new-thread") == "s-target123"
    assert any("Thread bound" in reply for reply in replies)


def test_where_and_unbind_manage_thread_binding(life_dir, router, monkeypatch) -> None:
    target = life_dir.parent / "s-target123"
    target.mkdir()
    replies: list[str] = []
    monkeypatch.setattr(
        discord_bot.DiscordTransport, "send", lambda _self, text: replies.append(text)
    )
    poller = _poller(life_dir)
    poller._bindings.bind("thread-3", target.name)
    poller.handle_event(_event(
        message_id="where-1", channel_id="thread-3", parent_id="parent-1", text="!where"
    ))
    poller.handle_event(_event(
        message_id="unbind-1", channel_id="thread-3", parent_id="parent-1", text="!unbind"
    ))
    assert any("s-target123" in reply for reply in replies)
    assert poller._bindings.session_for("thread-3") == ""


def test_duplicate_gateway_delivery_is_processed_once(life_dir, router) -> None:
    poller = _poller(life_dir)
    poller._bindings.bind("thread-dedup", life_dir.name)
    event = _event(message_id="duplicate", channel_id="thread-dedup", parent_id="parent-1")
    poller.handle_event(event)
    poller.handle_event(event)
    assert _dispatched() == ["/status"]


def test_dedup_survives_restart(life_dir, router) -> None:
    first = _poller(life_dir)
    first._bindings.bind("thread-persist", life_dir.name)
    event = _event(message_id="persisted", channel_id="thread-persist", parent_id="parent-1")
    first.handle_event(event)
    _poller(life_dir).handle_event(event)
    assert _dispatched() == ["/status"]


# -- discord.py object normalization ---------------------------------------


def test_normalize_flattens_message_and_thread_parent() -> None:
    message = SimpleNamespace(
        id=101,
        guild=SimpleNamespace(id=202),
        channel=SimpleNamespace(id=303, parent_id=404, parent=None),
        author=SimpleNamespace(id=505, bot=False),
        webhook_id=None,
        content="/status",
    )
    assert discord_bot.DiscordPoller._normalize(message) == {
        "message_id": "101",
        "guild_id": "202",
        "channel_id": "303",
        "parent_id": "404",
        "sender_id": "505",
        "author_bot": False,
        "webhook_id": "",
        "text": "/status",
    }


# -- outbound rendering and mention safety ---------------------------------


def test_discord_defaults_to_english_locale(monkeypatch) -> None:
    monkeypatch.delenv("ARGUS_SKILL_CHAT_LOCALE", raising=False)
    assert discord_bot.DiscordTransport(token="token", channel_id="42").locale == "en"

    monkeypatch.setenv("ARGUS_SKILL_CHAT_LOCALE", "zh-CN")
    assert discord_bot.DiscordTransport(token="token", channel_id="42").locale == "zh"


def test_english_help_and_usage_contain_no_cjk(life_dir) -> None:
    class Capture(discord_bot.DiscordTransport):
        def __init__(self):
            super().__init__(token="token", channel_id="42")
            self.locale = "en"
            self.messages: list[str] = []

        def send(self, text: str) -> None:
            self.messages.append(text)

    transport = Capture()
    router = CommandRouter(life_dir=life_dir, transport=transport)
    for text in ("/help", "/add", "/nudge", "/ask", "/journal nope", "/unknown"):
        router.dispatch(text)
    rendered = "\n".join(transport.messages)
    assert "Argus commands" in rendered
    assert "Usage: /add" in rendered
    assert not any("\u4e00" <= char <= "\u9fff" for char in rendered)
    assert not any("\u4e00" <= char <= "\u9fff" for char in help_text("Discord", locale="en"))


def test_html_is_rendered_as_discord_markdown() -> None:
    rendered = html_to_discord_md("<b>Status</b> <code>ready</code><br><pre>x &lt; y</pre>")
    assert "**Status**" in rendered
    assert "`ready`" in rendered
    assert "```" in rendered
    assert "x < y" in rendered


def test_send_suppresses_mentions(monkeypatch) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(
        discord_bot,
        "_request",
        lambda method, path, **kwargs: calls.append(
            {"method": method, "path": path, **kwargs}
        ) or {},
    )
    discord_bot.DiscordTransport(token="token", channel_id="42").send(
        "<b>@everyone</b> hello <@123>"
    )
    assert len(calls) == 1
    assert calls[0]["path"] == "/channels/42/messages"
    assert calls[0]["payload"]["allowed_mentions"] == {"parse": []}
    assert "**@everyone**" in calls[0]["payload"]["content"]


def test_long_replies_are_split_without_truncation(monkeypatch) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(
        discord_bot,
        "_request",
        lambda method, path, **kwargs: calls.append(kwargs["payload"]) or {},
    )
    original = "\n".join(f"line-{index}: " + "x" * 120 for index in range(100))
    discord_bot.DiscordTransport(token="token", channel_id="42").send(original)
    assert len(calls) > 1
    assert all(len(call["content"]) <= DISCORD_LIMIT for call in calls)
    assert "line-0:" in calls[0]["content"]
    assert "line-99:" in calls[-1]["content"]


def test_progress_reactions_use_message_channel(monkeypatch) -> None:
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        discord_bot,
        "_request",
        lambda method, path, **kwargs: calls.append((method, path)) or {},
    )
    transport = discord_bot.DiscordTransport(token="token", channel_id="42")
    handle = transport.begin_progress("99")
    transport.end_progress("99", handle, failed=True)
    assert [method for method, _path in calls] == ["PUT", "DELETE", "PUT"]
    assert all("/channels/42/messages/99/reactions/" in path for _method, path in calls)


# -- configuration and optional dependency ---------------------------------


def test_bridge_is_off_unless_explicitly_enabled(monkeypatch) -> None:
    monkeypatch.delenv("ARGUS_SKILL_ENABLE_DISCORD", raising=False)
    assert discord_bot.discord_enabled() is False
    monkeypatch.setenv("ARGUS_SKILL_ENABLE_DISCORD", "true")
    assert discord_bot.discord_enabled() is True


def test_poller_fails_closed_without_every_boundary(life_dir, monkeypatch) -> None:
    monkeypatch.setenv("ARGUS_SKILL_ENABLE_DISCORD", "1")
    assert discord_bot.DiscordPoller(
        life_dir=life_dir,
        token="token",
        guild_id="guild",
        channel_id="channel",
        allowed_users="",
    ).enabled is False
    assert discord_bot.DiscordPoller(
        life_dir=life_dir,
        token="token",
        guild_id="guild",
        channel_id="channel",
        allowed_users="user",
    ).enabled is True


def test_missing_sdk_leaves_daemon_running(life_dir, monkeypatch, caplog) -> None:
    real_import = builtins.__import__

    def _no_discord(name, *args, **kwargs):
        if name == "discord":
            raise ImportError("discord.py absent")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_discord)
    _poller(life_dir)._run()
    assert "discord.py is not installed" in caplog.text
