"""Discord bot bridge for the shared Argus mobile command surface.

The bridge uses Discord's outbound Gateway connection, so an Argus daemon
behind NAT needs no webhook, public URL, or inbound port.  Inbound messages are
restricted to one guild, one configured channel (including its threads), and an
explicit user allowlist.  Replies use the Bot REST API so pending-question
notifications can still be delivered without sharing the Gateway client.

Install the optional dependency with ``pip install 'argus-skill[discord]'`` and
set ``ARGUS_SKILL_ENABLE_DISCORD=1`` plus the bot token, guild id, parent channel
id, and allowed user ids.  The bot token is never included in URLs or logs.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .chat.dedup import EventDedup, chat_lock, sender_allowed
from .chat.render import DISCORD_LIMIT, chunk_html, html_to_discord_md
from .chat.router import COMMAND_MENU, CommandRouter
from .chat.transport import ChatTransport

log = logging.getLogger(__name__)

__all__ = ["DiscordBindings", "DiscordPoller", "DiscordTransport", "discord_enabled", "main"]

_API_BASE = "https://discord.com/api/v10"
_TRUE_VALUES = {"1", "true", "yes", "on"}
_COMMAND_NAMES = {name for name, _description in COMMAND_MENU}
_COMMAND_ALIASES = {"s": "status", "?": "help"}


def _normalize_command_text(text: str) -> str:
    """Translate Discord-friendly ``!commands`` to the shared slash surface.

    Discord reserves slash-prefixed input for registered application commands.
    Supporting both forms keeps pasted Argus commands working while making
    ordinary text commands usable without a separate command-registration
    deployment step.
    """
    stripped = str(text or "").strip()
    if not stripped.startswith("!"):
        return stripped
    first, separator, rest = stripped[1:].partition(" ")
    name = _COMMAND_ALIASES.get(first.lower(), first.lower())
    if name not in _COMMAND_NAMES:
        return stripped
    suffix = f" {rest.strip()}" if separator and rest.strip() else ""
    return f"/{name}{suffix}"


class DiscordBindings:
    """Durable Discord thread id → Argus session id bindings."""

    def __init__(self, global_root: Path) -> None:
        self.global_root = Path(global_root)
        self.path = self.global_root / "discord-bindings.json"
        self._lock = threading.Lock()

    def _read(self) -> dict[str, str]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {
            str(thread_id): str(session_id)
            for thread_id, session_id in raw.items()
            if str(thread_id) and str(session_id)
        } if isinstance(raw, dict) else {}

    def _write(self, values: dict[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=self.path.parent, prefix=".discord-bindings.", suffix=".tmp"
        )
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(values, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def session_for(self, thread_id: str) -> str:
        with self._lock:
            return self._read().get(str(thread_id), "")

    def thread_for(self, session_id: str) -> str:
        with self._lock:
            wanted = str(session_id)
            return next((thread for thread, session in self._read().items() if session == wanted), "")

    def bind(self, thread_id: str, session_id: str) -> None:
        thread = str(thread_id)
        session = str(session_id)
        with self._lock:
            values = self._read()
            existing_session = values.get(thread, "")
            existing_thread = next(
                (other for other, bound in values.items() if bound == session and other != thread),
                "",
            )
            if existing_session and existing_session != session:
                raise ValueError(f"thread is already bound to session {existing_session}")
            if existing_thread:
                raise ValueError(f"session is already bound to thread {existing_thread}")
            values[thread] = session
            self._write(values)

    def unbind(self, thread_id: str) -> bool:
        with self._lock:
            values = self._read()
            removed = values.pop(str(thread_id), None) is not None
            if removed:
                self._write(values)
            return removed


class DiscordRequestStore:
    """Durable request/status records used to resume delivery after restart."""

    def __init__(self, global_root: Path) -> None:
        self.path = Path(global_root) / "discord-requests.json"
        self._lock = threading.Lock()

    def _read(self) -> dict[str, dict[str, Any]]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {str(key): dict(value) for key, value in raw.items() if isinstance(value, dict)} if isinstance(raw, dict) else {}

    def _write(self, values: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=self.path.parent, prefix=".discord-requests.", suffix=".tmp"
        )
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(values, handle, ensure_ascii=False, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def accept(self, message_id: str, record: dict[str, Any]) -> bool:
        with self._lock:
            values = self._read()
            if message_id in values:
                return False
            values[message_id] = {**record, "state": "accepted"}
            self._write(values)
            return True

    def update(self, message_id: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            values = self._read()
            current = dict(values.get(message_id) or {})
            current.update(fields)
            values[message_id] = current
            self._write(values)
            return current

    def pending(self) -> list[tuple[str, dict[str, Any]]]:
        with self._lock:
            return [
                (key, value)
                for key, value in self._read().items()
                if value.get("state") in {"queued", "running"}
                and value.get("session_id") and value.get("status_message_id")
            ]

    def recoverable(self) -> list[tuple[str, dict[str, Any]]]:
        with self._lock:
            return [
                (key, value)
                for key, value in self._read().items()
                if value.get("state") in {"accepted", "preparing"}
            ]


def discord_enabled() -> bool:
    """Whether the Discord bridge was explicitly enabled."""
    return (os.environ.get("ARGUS_SKILL_ENABLE_DISCORD") or "").strip().lower() in _TRUE_VALUES


def _request(
    method: str,
    path: str,
    *,
    token: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 15,
) -> dict[str, Any] | None:
    """Call one Discord Bot API endpoint without exposing credentials."""
    if not token:
        return None
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        f"{_API_BASE}{path}",
        data=body,
        headers={
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "Argus Discord Bridge",
        },
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
        if not raw:
            return {}
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except urllib.error.HTTPError as exc:
        # Status and endpoint are actionable; response bodies can contain
        # operator-authored content, so do not copy them into daemon logs.
        log.warning("discord api %s %s failed with HTTP %s", method, path, exc.code)
    except Exception as exc:  # noqa: BLE001
        log.debug("discord api %s %s failed: %s", method, path, type(exc).__name__)
    return None


class DiscordTransport(ChatTransport):
    """Outbound half of the Discord bridge."""

    channel = "discord"
    display_name = "Discord"

    def __init__(self, *, token: str, channel_id: str) -> None:
        self.token = token
        self.chat_id = str(channel_id or "").strip()
        raw_locale = (os.environ.get("ARGUS_SKILL_CHAT_LOCALE") or "en").strip().lower()
        self.locale = "zh" if raw_locale.startswith("zh") else "en"

    @staticmethod
    def _payload(content: str) -> dict[str, Any]:
        return {
            "content": content,
            # Never allow model, journal, or operator text to ping a role,
            # @everyone, or a user mention.
            "allowed_mentions": {"parse": []},
        }

    def post(self, text: str) -> list[str]:
        """Post *text* and return every created Discord message id."""
        if not self.token or not self.chat_id:
            log.warning("discord: dropping reply (missing token or channel id)")
            return []
        ids: list[str] = []
        for html_chunk in chunk_html(text, DISCORD_LIMIT):
            content = html_to_discord_md(html_chunk)
            if not content:
                continue
            response = _request(
                "POST",
                f"/channels/{self.chat_id}/messages",
                token=self.token,
                payload=self._payload(content),
            )
            message_id = str((response or {}).get("id") or "")
            if message_id:
                ids.append(message_id)
        return ids

    def edit(self, message_id: str, text: str) -> bool:
        """Replace one status message without creating a noisy progress stream."""
        chunks = chunk_html(text, DISCORD_LIMIT)
        if not message_id or not chunks:
            return False
        content = html_to_discord_md(chunks[0])
        response = _request(
            "PATCH",
            f"/channels/{self.chat_id}/messages/{message_id}",
            token=self.token,
            payload=self._payload(content),
        )
        # Overflow chunks are rare for status; preserve them rather than truncate.
        for chunk in chunks[1:]:
            self.post(chunk)
        return response is not None

    def send(self, text: str) -> None:
        self.post(text)

    def begin_progress(self, message_id: str) -> str:
        if not message_id or not self.chat_id or not self.token:
            return ""
        emoji = "🤔"
        encoded = urllib.parse.quote(emoji, safe="")
        result = _request(
            "PUT",
            f"/channels/{self.chat_id}/messages/{message_id}/reactions/{encoded}/@me",
            token=self.token,
        )
        return emoji if result is not None else ""

    def end_progress(self, message_id: str, handle: str, *, failed: bool = False) -> None:
        if not message_id or not self.chat_id or not self.token:
            return
        if handle:
            encoded = urllib.parse.quote(handle, safe="")
            _request(
                "DELETE",
                f"/channels/{self.chat_id}/messages/{message_id}/reactions/{encoded}/@me",
                token=self.token,
            )
        if failed:
            encoded = urllib.parse.quote("❌", safe="")
            _request(
                "PUT",
                f"/channels/{self.chat_id}/messages/{message_id}/reactions/{encoded}/@me",
                token=self.token,
            )


class DiscordPoller:
    """Discord Gateway listener running in a daemon-owned thread."""

    def __init__(
        self,
        *,
        life_dir: Path,
        token: str | None = None,
        guild_id: str | None = None,
        channel_id: str | None = None,
        allowed_users: str | None = None,
        stop_event: threading.Event | None = None,
        global_root: Path | None = None,
    ) -> None:
        self.life_dir = Path(life_dir)
        env = os.environ.get
        self.token = (token or env("ARGUS_SKILL_DISCORD_BOT_TOKEN") or "").strip()
        self.guild_id = (guild_id or env("ARGUS_SKILL_DISCORD_GUILD_ID") or "").strip()
        self.channel_id = (channel_id or env("ARGUS_SKILL_DISCORD_CHANNEL_ID") or "").strip()
        self.allowed_users = (
            allowed_users
            if allowed_users is not None
            else (env("ARGUS_SKILL_DISCORD_ALLOWED_USERS") or "")
        ).strip()
        self._stop = stop_event or threading.Event()
        self._thread: threading.Thread | None = None
        self._dedup = EventDedup(self.life_dir / "discord.seen.json")
        self.global_root = Path(global_root) if global_root is not None else self.life_dir.parent.parent
        self._bindings = DiscordBindings(self.global_root)
        self._requests = DiscordRequestStore(self.global_root)
        self._monitors_resumed = False

    @property
    def enabled(self) -> bool:
        # Discord can expose a bot to an entire guild.  Unlike the older chat
        # bridges, fail closed unless every boundary is explicit.
        return discord_enabled() and bool(
            self.token and self.guild_id and self.channel_id and self.allowed_users
        )

    def start(self) -> None:
        if not self.enabled:
            log.info(
                "discord bridge disabled (token, guild, channel, and allowed users are required)"
            )
            return
        self._thread = threading.Thread(target=self._run, name="discord-gateway", daemon=True)
        self._thread.start()
        log.info("discord bridge started (outbound Gateway connection)")

    def _channel_allowed(self, channel_id: str, parent_id: str) -> bool:
        return channel_id == self.channel_id or parent_id == self.channel_id

    def _session_candidates(self, prefix: str) -> list[Path]:
        projects = self.global_root / "projects"
        try:
            rows = [path for path in projects.iterdir() if path.is_dir()]
        except OSError:
            return []
        wanted = prefix.strip().lower()
        return sorted(
            [path for path in rows if not wanted or path.name.lower().startswith(wanted)],
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )

    def _session_label(self, life_dir: Path) -> str:
        from ..core.session import read_session_meta

        meta = read_session_meta(self.global_root, life_dir.name)
        return str(getattr(meta, "display_name", "") or getattr(meta, "objective", "") or "").strip()

    @staticmethod
    def _thread_name(text: str, fallback: str) -> str:
        without_controls = "".join(
            " " if ord(char) < 32 or ord(char) == 127 else char for char in str(text or "")
        )
        clean = " ".join(without_controls.split())
        return (clean or fallback)[:90]

    def _create_thread(self, message_id: str, name: str) -> str:
        thread_name = self._thread_name(name, "Argus session")
        response = _request(
            "POST",
            f"/channels/{self.channel_id}/messages/{message_id}/threads",
            token=self.token,
            payload={"name": thread_name, "auto_archive_duration": 1440},
        )
        thread_id = str((response or {}).get("id") or "")
        if thread_id:
            return thread_id
        # A response can fail after Discord committed the external effect, or a
        # restart can replay an accepted parent message. Message threads share
        # the source message id, so reconcile before considering another create.
        existing = _request("GET", f"/channels/{message_id}", token=self.token)
        if str((existing or {}).get("parent_id") or "") != self.channel_id:
            return ""
        _request(
            "PATCH",
            f"/channels/{message_id}",
            token=self.token,
            payload={"name": thread_name},
        )
        return message_id

    def _resolve_session(self, prefix: str) -> tuple[Path | None, str]:
        matches = self._session_candidates(prefix)
        if not matches:
            return None, "No Argus session matches that prefix."
        exact = next((path for path in matches if path.name == prefix), None)
        if exact is not None:
            return exact, ""
        if len(matches) > 1:
            return None, "Session prefix is ambiguous: " + ", ".join(path.name for path in matches[:8])
        return matches[0], ""

    def _latest_result(self, life_dir: Path, item_id: str) -> str:
        path = life_dir / "events.jsonl"
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return ""
        for line in reversed(lines[-1000:]):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("type") == "ui.argus" and str(event.get("item_id") or "") == item_id:
                return str(event.get("text") or event.get("summary") or "").strip()
        return ""

    def _monitor_request(self, message_id: str, session_id: str, item_id: str, thread_id: str, status_message_id: str) -> None:
        from ..life.memory import LifeMemory

        life_dir = self.global_root / "projects" / session_id
        transport = DiscordTransport(token=self.token, channel_id=thread_id)
        last = ""
        while not self._stop.wait(5):
            try:
                item = next((row for row in LifeMemory.open(life_dir).backlog.all() if row.id == item_id), None)
                if item is None:
                    continue
                role = ""
                round_text = ""
                try:
                    view = json.loads((life_dir / "mission-view.json").read_text(encoding="utf-8"))
                    role = str(view.get("active_role") or "")
                    round_row = view.get("round") or {}
                    if round_row.get("current"):
                        round_text = f" · round {round_row.get('current')}/{round_row.get('max') or '?'}"
                except (OSError, ValueError, TypeError):
                    pass
                status = str(item.status or "pending")
                if status in {"done", "failed", "skipped", "error"}:
                    result = self._latest_result(life_dir, item_id)
                    icon = "✅" if status == "done" else "❌" if status in {"failed", "error"} else "⏭️"
                    body = f"{icon} <b>{status.title()}</b> · session <code>{session_id}</code>\n"
                    body += result[:1600] if result else str(getattr(item, "outcome", "") or item.title)
                    transport.edit(status_message_id, body)
                    self._requests.update(message_id, state="complete", terminal_status=status)
                    return
                label = role.title() if role else status.title()
                body = (
                    f"⏳ <b>{label}</b>{round_text}\n"
                    f"Session: <code>{session_id}</code> · Task: <code>{item_id}</code>\n"
                    f"{str(item.title)[:300]}"
                )
                if body != last:
                    transport.edit(status_message_id, body)
                    last = body
                    self._requests.update(message_id, state="running", last_status=body)
            except Exception:  # noqa: BLE001
                log.exception("discord: request monitor failed for %s", message_id)

    def _start_monitor(self, message_id: str, session_id: str, item_id: str, thread_id: str, status_message_id: str) -> None:
        self._spawn(
            lambda: self._monitor_request(message_id, session_id, item_id, thread_id, status_message_id),
            f"discord-monitor-{message_id[-8:]}",
        )

    def _resume_requests(self) -> None:
        for message_id, record in self._requests.pending():
            item_id = str(record.get("item_id") or "")
            if item_id:
                self._start_monitor(
                    message_id,
                    str(record["session_id"]),
                    item_id,
                    str(record["thread_id"]),
                    str(record["status_message_id"]),
                )
        for message_id, record in self._requests.recoverable():
            if record.get("state") == "preparing" and record.get("session_id"):
                self._spawn(
                    lambda mid=message_id, row=dict(record): self._enqueue_session_task(
                        mid,
                        str(row["session_id"]),
                        str(row["thread_id"]),
                        str(row.get("text") or ""),
                        str(row["status_message_id"]),
                    ),
                    f"discord-recover-{message_id[-8:]}",
                )
                continue
            replay_event = {
                "message_id": message_id,
                "guild_id": record.get("guild_id", ""),
                "channel_id": record.get("channel_id", ""),
                "parent_id": record.get("parent_id", ""),
                "sender_id": record.get("sender_id", ""),
                "text": record.get("text", ""),
                "author_bot": False,
                "webhook_id": "",
            }
            self.handle_event(replay_event, replay=True)

    def _enqueue_session_task(self, message_id: str, session_id: str, thread_id: str, text: str, status_message_id: str) -> None:
        from ..webapi.mission_items import enqueue_task_command

        transport = DiscordTransport(token=self.token, channel_id=thread_id)
        result = enqueue_task_command(
            session_id,
            text,
            autostart_daemon=True,
            global_root=self.global_root,
        )
        item = (result or {}).get("item") or {}
        item_id = str(item.get("id") or "")
        if not item_id:
            transport.edit(status_message_id, "❌ Argus could not queue this request.")
            self._requests.update(message_id, state="failed", error="queue failed")
            return
        self._requests.update(message_id, state="queued", item_id=item_id)
        transport.edit(
            status_message_id,
            f"📥 <b>Queued</b>\nSession: <code>{session_id}</code> · Task: <code>{item_id}</code>",
        )
        self._start_monitor(message_id, session_id, item_id, thread_id, status_message_id)

    def _create_session_from_parent(self, message_id: str, text: str) -> None:
        from ..webapi.daemon_lifecycle import create_daemon

        thread_id = self._create_thread(message_id, text)
        if not thread_id:
            raise RuntimeError("Discord could not create a session thread")
        created = create_daemon(
            name=self._thread_name(text, "Argus session"),
            launch_cwd=str(self.global_root / "workspaces"),
            global_root=self.global_root,
        )
        session_id = str(created.get("sid") or "")
        if not session_id:
            raise RuntimeError("Argus could not create a session")
        self._bindings.bind(thread_id, session_id)
        transport = DiscordTransport(token=self.token, channel_id=thread_id)
        ids = transport.post(
            f"🆕 <b>Argus session</b> <code>{session_id}</code>\n"
            "Your request was durably accepted. Preparing Manager routing…"
        )
        status_id = ids[0] if ids else ""
        self._requests.update(
            message_id,
            state="preparing",
            session_id=session_id,
            thread_id=thread_id,
            status_message_id=status_id,
        )
        if status_id:
            self._enqueue_session_task(message_id, session_id, thread_id, text, status_id)

    def _handle_control(self, text: str, channel_id: str, parent_id: str, message_id: str, transport: DiscordTransport) -> bool:
        command, _separator, argument = text.strip().partition(" ")
        command = command.lower()
        if command not in {"!sessions", "!bind", "!where", "!unbind"}:
            return False
        if command == "!sessions":
            from ..daemon.life_worker import read_daemon_status

            rows = []
            for path in self._session_candidates("")[:20]:
                status = read_daemon_status(path)
                marker = "🟢" if status.alive else "⚪"
                label = self._session_label(path)
                suffix = f" — {label[:70]}" if label else ""
                rows.append(f"{marker} <code>{path.name}</code>{suffix}")
            transport.send("📚 <b>Argus sessions</b>\n\n" + ("\n".join(rows) or "No sessions found."))
            return True
        if command == "!where":
            session_id = self._bindings.session_for(channel_id)
            if session_id:
                transport.send(f"🔗 This thread is bound to <code>{session_id}</code>.")
            elif channel_id == self.channel_id:
                transport.send("The parent channel creates sessions; it is not bound to one.")
            else:
                transport.send("This thread is not bound. Use <code>!bind &lt;session-prefix&gt;</code>.")
            return True
        if command == "!unbind":
            removed = self._bindings.unbind(channel_id)
            transport.send(
                "🔓 Thread binding removed. Normal input is blocked until it is bound again."
                if removed else "This thread had no explicit session binding."
            )
            return True
        # !bind
        prefix = argument.strip()
        if not prefix:
            transport.send("Usage: !bind <session-prefix>")
            return True
        target, error = self._resolve_session(prefix)
        if target is None:
            transport.send(f"❓ {error}")
            return True
        existing_thread = self._bindings.thread_for(target.name)
        if existing_thread and existing_thread != channel_id:
            transport.send(
                f"❌ Session <code>{target.name}</code> is already bound to thread "
                f"<code>{existing_thread}</code>."
            )
            return True
        target_channel = channel_id
        target_transport = transport
        if channel_id == self.channel_id and not parent_id:
            target_channel = self._create_thread(message_id, f"Argus — {target.name}")
            if not target_channel:
                transport.send("❌ Discord could not create a binding thread.")
                return True
            target_transport = DiscordTransport(token=self.token, channel_id=target_channel)
        elif parent_id != self.channel_id:
            transport.send("Use !bind in the parent channel or one of its threads.")
            return True
        try:
            self._bindings.bind(target_channel, target.name)
        except ValueError as exc:
            target_transport.send(f"❌ {exc}")
            return True
        target_transport.send(
            f"🔗 Thread bound to <code>{target.name}</code>. Use <code>!where</code> to verify."
        )
        return True
        return True

    def handle_event(self, event: dict[str, Any], *, replay: bool = False) -> None:
        """Process one normalized Discord message event."""
        message_id = str(event.get("message_id") or "")
        guild_id = str(event.get("guild_id") or "")
        channel_id = str(event.get("channel_id") or "")
        parent_id = str(event.get("parent_id") or "")
        sender_id = str(event.get("sender_id") or "")
        text = _normalize_command_text(str(event.get("text") or ""))

        if event.get("author_bot") or event.get("webhook_id"):
            return
        if guild_id != self.guild_id or not self._channel_allowed(channel_id, parent_id):
            log.debug("discord: ignoring message outside configured guild/channel")
            return
        if not sender_allowed(sender_id, self.allowed_users):
            log.info("discord: ignoring message from sender outside the allowlist")
            return
        if not message_id or not channel_id or not text:
            return
        if not replay and not self._requests.accept(message_id, {
            "channel_id": channel_id,
            "parent_id": parent_id,
            "guild_id": guild_id,
            "sender_id": sender_id,
            "text": text,
        }):
            log.debug("discord: skipping duplicate message %s", message_id)
            return

        def _work() -> None:
            transport = DiscordTransport(token=self.token, channel_id=channel_id)
            progress = transport.begin_progress(message_id)
            failed = False
            with chat_lock(channel_id):
                try:
                    log.info("discord command: %s", text[:80])
                    if self._handle_control(text, channel_id, parent_id, message_id, transport):
                        self._requests.update(message_id, state="complete")
                        return
                    if channel_id == self.channel_id and not parent_id:
                        if text.startswith("/"):
                            transport.send(
                                "The parent channel creates sessions. Send a normal message, "
                                "use <code>!sessions</code>, or use <code>!bind &lt;session-prefix&gt;</code>."
                            )
                            self._requests.update(message_id, state="complete")
                            return
                        self._create_session_from_parent(message_id, text)
                        return
                    session_id = self._bindings.session_for(channel_id)
                    if not session_id:
                        transport.send(
                            "❌ This thread is not bound to an Argus session. Use "
                            "<code>!bind &lt;session-prefix&gt;</code>."
                        )
                        self._requests.update(message_id, state="failed", error="unbound thread")
                        return
                    target = self.global_root / "projects" / session_id
                    if not target.is_dir():
                        self._bindings.unbind(channel_id)
                        transport.send(
                            f"⚠️ Bound session <code>{session_id}</code> no longer exists. "
                            "This thread is now unbound."
                        )
                        self._requests.update(message_id, state="failed", error="missing session")
                        return
                    if text.startswith("/"):
                        router = CommandRouter(life_dir=target, transport=transport)
                        router.dispatch(text)
                        self._requests.update(message_id, state="complete")
                        return
                    from ..life.memory import LifeMemory
                    from ..life.status import select_current_running_item

                    current = select_current_running_item(LifeMemory.open(target).backlog.all())
                    if current is not None:
                        router = CommandRouter(life_dir=target, transport=transport)
                        router.dispatch(text)
                        self._requests.update(message_id, state="complete", session_id=session_id)
                        return
                    ids = transport.post(
                        f"📥 <b>Accepted</b> · session <code>{session_id}</code>\n"
                        "Preparing Manager routing…"
                    )
                    if not ids:
                        raise RuntimeError("could not post Discord request status")
                    self._requests.update(
                        message_id,
                        state="accepted",
                        session_id=session_id,
                        thread_id=channel_id,
                        status_message_id=ids[0],
                    )
                    self._enqueue_session_task(message_id, session_id, channel_id, text, ids[0])
                except Exception as exc:  # noqa: BLE001
                    failed = True
                    self._requests.update(message_id, state="failed", error=str(exc)[:500])
                    log.exception("discord: command failed")
                    transport.send("❌ Command failed. Check the Argus service log.")
                finally:
                    transport.end_progress(message_id, progress, failed=failed)

        self._spawn(_work, f"discord-command-{message_id[-8:]}")

    def _spawn(self, work: Any, name: str) -> None:
        threading.Thread(target=work, name=name, daemon=True).start()

    @staticmethod
    def _normalize(message: Any) -> dict[str, Any]:
        """Flatten a discord.py ``Message`` without importing discord.py."""
        guild = getattr(message, "guild", None)
        channel = getattr(message, "channel", None)
        parent = getattr(channel, "parent", None)
        author = getattr(message, "author", None)
        parent_id = getattr(channel, "parent_id", None) or getattr(parent, "id", None)
        return {
            "message_id": str(getattr(message, "id", "") or ""),
            "guild_id": str(getattr(guild, "id", "") or ""),
            "channel_id": str(getattr(channel, "id", "") or ""),
            "parent_id": str(parent_id or ""),
            "sender_id": str(getattr(author, "id", "") or ""),
            "author_bot": bool(getattr(author, "bot", False)),
            "webhook_id": str(getattr(message, "webhook_id", "") or ""),
            "text": str(getattr(message, "content", "") or ""),
        }

    def _run(self) -> None:
        try:
            import discord
        except ImportError:
            log.warning(
                "discord bridge enabled but discord.py is not installed; "
                "run `pip install 'argus-skill[discord]'` to activate it"
            )
            return

        intents = discord.Intents.default()
        intents.message_content = True
        intents.guilds = True
        intents.guild_messages = True
        poller = self

        class _Client(discord.Client):
            async def on_ready(self) -> None:
                log.info(
                    "discord: connected as %s (guild=%s channel=%s allowlist=%s)",
                    self.user,
                    poller.guild_id,
                    poller.channel_id,
                    poller.allowed_users,
                )
                if not poller._monitors_resumed:
                    poller._monitors_resumed = True
                    poller._resume_requests()
                loop = asyncio.get_running_loop()

                def _close_when_stopped() -> None:
                    poller._stop.wait()
                    if not loop.is_closed():
                        asyncio.run_coroutine_threadsafe(self.close(), loop)

                threading.Thread(
                    target=_close_when_stopped,
                    name="discord-stop-watcher",
                    daemon=True,
                ).start()

            async def on_message(self, message: Any) -> None:
                try:
                    poller.handle_event(poller._normalize(message))
                except Exception:  # noqa: BLE001
                    log.exception("discord: failed to handle inbound message")

        client = _Client(intents=intents)
        try:
            client.run(self.token, log_handler=None)
        except Exception:  # noqa: BLE001
            log.exception("discord: Gateway connection ended")


def main() -> int:
    """Run the global Discord session router as a foreground service."""
    import signal

    logging.basicConfig(
        level=os.environ.get("ARGUS_SKILL_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    from ..core import paths as core_paths

    root = core_paths.global_root()
    state_dir = root / "discord"
    state_dir.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(signum, lambda _signum, _frame: stop.set())
        except (OSError, ValueError):
            pass
    poller = DiscordPoller(life_dir=state_dir, global_root=root, stop_event=stop)
    if not poller.enabled:
        log.error("discord bridge is not fully configured")
        return 2
    poller._run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
