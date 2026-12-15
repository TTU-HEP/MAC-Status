#!/usr/bin/env python3
"""
Local-login model backend for the web app (developer testing without an API key).

server.py normally talks to Claude through the Anthropic API. This module
offers the same question/answer loop through the Claude Agent SDK instead,
which drives a local `claude` CLI subprocess signed in with your own Claude
login (the pattern web_ui.py / nl_query_agent_local.py already use).

One CLI subprocess per browser session, each with its own in-process MCP
server that exposes exactly the web app's tools and nothing else. The model
gets no built-in tools at all (no files, shell or network), and nothing is
read from the user's Claude settings, MCP configuration, skills or commands.

    backend = LocalBackend(TOOLS, handle_tool, system_prompt, base.MODEL,
                           base.MAX_TOOL_TURNS)
    out = await backend.ask(session_key, question, emit)
    # -> {"tokens": int, "tool_runs": int,
    #     "status": "ok" | "error" | "too_many_queries", "error": str | None}

ask() emits only `delta` / `text_done` (plus whatever the tools emit); the
caller turns the returned status into `notice` / `error` / `usage` events.

Set MACDB_LOCAL_DEBUG=1 to print a one-line trace of every SDK message.
"""

import asyncio
import glob
import os
import shutil
import sys
import tempfile
import time
from collections import OrderedDict

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

import nl_query_agent as base  # noqa: E402

try:
    import claude_agent_sdk as _sdk
    from claude_agent_sdk import (
        AssistantMessage,
        ClaudeAgentOptions,
        ClaudeSDKClient,
        ResultMessage,
        StreamEvent,
        SystemMessage,
        TextBlock,
        ToolAnnotations,
        ToolUseBlock,
        create_sdk_mcp_server,
        tool,
    )
    _SDK_ERROR = None
except ImportError as _err:  # reported by LocalBackend.available()
    _sdk = None
    _SDK_ERROR = str(_err)

SERVER_NAME = "macdb"            # the model sees tools as mcp__macdb__<name>
MAX_SESSIONS = 4                 # each live session holds a CLI subprocess
INTERRUPT_GRACE_S = 10           # wait this long for an interrupted turn to wind down
TOOL_ORDER_WAIT_S = 2            # a tool waits this long for its text_done to go out
TOOL_RESULT_INLINE_CHARS = 200_000  # keep tool results in context, never in a file
DEBUG = os.getenv("MACDB_LOCAL_DEBUG", "").lower() in ("1", "true", "yes")

# Same list as web_ui.py. `tools=[]` already removes every built-in tool;
# this is the second lock on the same door.
DISALLOWED_TOOLS = ["Bash", "Read", "Write", "Edit", "Glob", "Grep",
                    "WebFetch", "WebSearch", "NotebookEdit", "Task"]

BUNDLED_CLI_GLOB = os.path.expanduser(
    "~/Library/Application Support/Claude/claude-code/*/*/claude.app/Contents/MacOS/claude"
)

SESSION_ENDED = "local Claude session ended; ask again"
LOGIN_HINT = (" — the local Claude CLI is not signed in: run it once in a terminal, "
              "type /login, finish in the browser, and exit")


def find_cli():
    """A `claude` on PATH, else the newest CLI bundled with the Claude desktop
    app (as nl_query_agent_local.find_claude_cli), else the copy shipped inside
    the SDK. Returns None when there is none."""
    on_path = shutil.which("claude")
    if on_path:
        return on_path
    candidates = glob.glob(BUNDLED_CLI_GLOB)
    if candidates:
        return max(candidates, key=os.path.getmtime)
    if _sdk is not None:
        shipped = os.path.join(os.path.dirname(_sdk.__file__), "_bundled", "claude")
        if os.path.isfile(shipped) and os.access(shipped, os.X_OK):
            return shipped
    return None


def _debug(*parts):
    if DEBUG:
        print("[local]", *parts, flush=True)


def _reply(text: str, error: bool = False) -> dict:
    out = {"content": [{"type": "text", "text": text}]}
    if error:
        out["is_error"] = True
    return out


class _Refused(Exception):
    """The CLI session does not look like the locked-down one we asked for."""


class _Session:
    def __init__(self, key: str):
        self.key = key
        self.client = None        # ClaudeSDKClient once connected
        self.prompt = None        # system prompt the client was created with
        self.lock = asyncio.Lock()
        self.emit = None          # emit of the question being answered right now
        self.turn = 0             # bumped per question; stale tool calls compare
        self.tool_runs = 0
        self.tool_blocks = 0      # tool_use blocks the answer loop has reached
        self.tool_calls = 0       # tool calls started (both per question)


class LocalBackend:
    def __init__(self, tools: list[dict], handle_tool, system_prompt, model: str,
                 max_turns: int):
        self._tools = list(tools)
        self._handle_tool = handle_tool
        self._system_prompt = system_prompt
        self._model = model
        self._max_turns = max_turns
        self._allowed = [f"mcp__{SERVER_NAME}__{t['name']}" for t in self._tools]
        self._sessions: OrderedDict[str, _Session] = OrderedDict()  # LRU first
        self._closing: set = set()   # background disconnect tasks
        self._cwd = None             # empty scratch directory the CLIs run in

    # ------------------------------------------------------------ public API
    @staticmethod
    def available() -> tuple[bool, str]:
        """(usable?, reason). Does not check the login: a signed-out CLI shows
        up as status "error" on the first question."""
        if _SDK_ERROR:
            return False, f"claude-agent-sdk is not importable ({_SDK_ERROR})"
        cli = find_cli()
        if not cli:
            return False, ("no `claude` CLI found (not on PATH, no Claude desktop "
                           "app, no copy bundled with the SDK)")
        return True, f"local Claude CLI: {cli}"

    async def ask(self, session_key: str, question: str, emit) -> dict:
        out = {"tokens": 0, "tool_runs": 0, "status": "ok", "error": None}

        def fail(text, status="error"):
            out.update(status=status, error=text)
            return out

        sess = self._sessions.get(session_key)
        if sess is None:
            if not self._make_room():
                return fail("all local Claude sessions are busy; try again in a moment")
            sess = self._sessions[session_key] = _Session(session_key)
        self._sessions.move_to_end(session_key)
        if sess.lock.locked():
            return fail("still answering the previous question in this session")

        async with sess.lock:
            sess.turn += 1
            sess.emit = emit
            sess.tool_runs = sess.tool_blocks = sess.tool_calls = 0
            streamed_ids = set()   # API message ids whose text arrived as deltas
            live = None            # text of the API message being streamed
            guard = base.ReplyGuard()
            calls = {}             # API message id -> usage (one entry per model call)
            result = None
            api_error = None
            try:
                await self._ensure_client(sess)
                await sess.client.query(question)
                async for msg in sess.client.receive_response():
                    if isinstance(msg, StreamEvent):
                        if msg.parent_tool_use_id:
                            continue
                        ev = msg.event
                        kind = ev.get("type")
                        if kind == "message_start":
                            if live:  # a retried model call: discard the partial text
                                await emit({"type": "text_done", "text": ""})
                            live = ""
                            guard = base.ReplyGuard()
                            streamed_ids.add((ev.get("message") or {}).get("id"))
                        elif kind == "content_block_delta":
                            delta = ev.get("delta") or {}
                            if delta.get("type") == "text_delta" and delta.get("text"):
                                live = (live or "") + delta["text"]
                                piece = guard.feed(delta["text"])
                                if piece:      # checked while it streams
                                    await emit({"type": "delta", "text": piece})
                        elif (kind == "content_block_start" and
                              (ev.get("content_block") or {}).get("type") == "tool_use"):
                            # The CLI runs a tool as soon as its block is complete,
                            # before the message ends. Close the text first so the
                            # page gets text_done ahead of the tool's events, as on
                            # the API path (_run_tool waits for this).
                            if live is not None:
                                await emit({"type": "text_done",
                                            "text": base.scrub_reply(live)})
                                live = None
                            sess.tool_blocks += 1
                        elif kind == "message_stop" and live is not None:
                            await emit({"type": "text_done",
                                        "text": base.scrub_reply(live)})
                            live = None
                    elif isinstance(msg, AssistantMessage):
                        _debug("assistant", msg.message_id, msg.error, msg.stop_reason,
                               [type(b).__name__ for b in msg.content])
                        if msg.parent_tool_use_id:
                            continue
                        text = "".join(b.text for b in msg.content
                                       if isinstance(b, TextBlock))
                        if msg.error:  # synthetic "API Error: ..." message from the CLI
                            api_error = text.strip() or str(msg.error)
                            continue
                        if msg.usage and msg.message_id:
                            calls[msg.message_id] = msg.usage
                        if msg.message_id not in streamed_ids:
                            # no partial events for this message: show it whole
                            if text:
                                await emit({"type": "text_done",
                                            "text": base.scrub_reply(text)})
                            sess.tool_blocks += sum(isinstance(b, ToolUseBlock)
                                                    for b in msg.content)
                    elif isinstance(msg, SystemMessage):
                        _debug("system", msg.subtype)
                        if msg.subtype == "init":
                            self._check_init(msg.data)
                    elif isinstance(msg, ResultMessage):
                        _debug("result", msg.subtype, "is_error", msg.is_error,
                               "turns", msg.num_turns, "reason", msg.terminal_reason,
                               "usage", msg.usage)
                        result = msg
                    else:
                        _debug(type(msg).__name__)
            except asyncio.CancelledError:
                # browser went away: stop the model, then let the cancel through
                sess.emit = None
                await self._interrupt(sess)
                raise
            except _Refused as err:
                self._drop(sess)
                return fail(str(err))
            except Exception as err:  # CLI missing/crashed, broken pipe, bad output...
                print(f"[local] session error: {type(err).__name__}: {err}")
                what = (SESSION_ENDED if sess.client is not None
                        else "could not start a local Claude session")
                self._drop(sess)
                text = f"{what} ({type(err).__name__}: {err})"
                return fail(text + (LOGIN_HINT if _is_login_error(str(err)) else ""))
            finally:
                sess.emit = None
                out["tool_runs"] = sess.tool_runs
                # per-call usage is all there is when no result arrives; it runs
                # a little low (output tokens as of the start of each reply)
                out["tokens"] = sum(base.count_usage_tokens(u) for u in calls.values())

            if live is not None:  # stream ended without message_stop
                await emit({"type": "text_done", "text": base.scrub_reply(live)})
            if result is None:  # stream closed under us: reset(), or the CLI died
                self._drop(sess)
                return fail(SESSION_ENDED)
            # the result carries the usage of the whole question (all model calls)
            out["tokens"] = max(out["tokens"], base.count_usage_tokens(result.usage or {}))
            if not self._alive(sess.client):
                self._drop(sess)
            if result.subtype == "error_max_turns" or result.terminal_reason == "max_turns":
                return fail("too many tool turns for one question", "too_many_queries")
            if result.is_error or api_error:
                text = str(api_error or result.result
                           or "; ".join(result.errors or []) or result.subtype)
                return fail(text + (LOGIN_HINT if _is_login_error(text) else ""))
            return out

    async def reset(self, session_key: str) -> None:
        """Forget that session's conversation. A question in flight on it ends
        with status "error"."""
        sess = self._sessions.get(session_key)
        if sess is not None:
            self._drop(sess)
            await self._settle()

    async def close(self) -> None:
        for sess in list(self._sessions.values()):
            self._drop(sess)
        await self._settle()
        if self._cwd:
            shutil.rmtree(self._cwd, ignore_errors=True)
            self._cwd = None

    # -------------------------------------------------------------- sessions
    def _make_room(self) -> bool:
        """Evict least-recently-used idle sessions until a new one fits."""
        while len(self._sessions) >= MAX_SESSIONS:
            idle = [s for s in self._sessions.values() if not s.lock.locked()]
            if not idle:
                return False
            self._drop(idle[0])
        return True

    def _drop(self, sess: _Session) -> None:
        """Forget a session now; its subprocess is shut down in the background
        (so this is safe to call from a task that is being cancelled)."""
        if self._sessions.get(sess.key) is sess:
            del self._sessions[sess.key]
        client, sess.client = sess.client, None
        if client is not None:
            task = asyncio.ensure_future(self._disconnect(client))
            self._closing.add(task)
            task.add_done_callback(self._closing.discard)

    @staticmethod
    async def _disconnect(client) -> None:
        try:
            await client.disconnect()
        except Exception as err:
            print(f"[local] disconnect: {type(err).__name__}: {err}")

    async def _settle(self) -> None:
        if self._closing:
            await asyncio.gather(*list(self._closing), return_exceptions=True)

    @staticmethod
    def _alive(client) -> bool:
        """False when the CLI subprocess is known to have exited. (Reads SDK
        internals defensively; when in doubt the next write/read fails and is
        handled the same way.)"""
        if client is None:
            return False
        process = getattr(getattr(client, "_transport", None), "_process", None)
        return getattr(process, "returncode", None) is None

    async def _ensure_client(self, sess: _Session) -> None:
        prompt = await self._system_prompt()
        if not isinstance(prompt, str):  # tolerate Anthropic-style text blocks
            prompt = "".join(b.get("text", "") for b in prompt)
        if sess.client is not None and not self._alive(sess.client):
            raise ConnectionError("the CLI subprocess exited")
        if sess.client is not None and sess.prompt != prompt:
            # the system prompt is rebuilt daily: start over with the new one
            old, sess.client = sess.client, None
            await self._disconnect(old)
        if sess.client is None:
            client = ClaudeSDKClient(options=self._options(sess, prompt))
            await client.connect()  # disconnects itself if this fails or is cancelled
            if self._sessions.get(sess.key) is not sess:  # reset()/close() meanwhile
                await self._disconnect(client)
                raise ConnectionError("the session was reset")
            sess.client, sess.prompt = client, prompt

    def _options(self, sess: _Session, prompt: str):
        cli = find_cli()
        if not cli:
            raise FileNotFoundError("no `claude` CLI found")
        if self._cwd is None:
            self._cwd = tempfile.mkdtemp(prefix="macdb-local-")
        server = create_sdk_mcp_server(
            name=SERVER_NAME, version="1.0.0",
            tools=[self._sdk_tool(sess, spec) for spec in self._tools])
        return ClaudeAgentOptions(
            cli_path=cli,
            cwd=self._cwd,                       # an empty directory, not the repo
            system_prompt=prompt,
            model=self._model,
            max_turns=self._max_turns,
            mcp_servers={SERVER_NAME: server},
            strict_mcp_config=True,              # no user/project/claude.ai MCP servers
            tools=[],                            # no built-in tools at all
            allowed_tools=list(self._allowed),   # our tools run without a prompt
            disallowed_tools=list(DISALLOWED_TOOLS),
            permission_mode="dontAsk",           # anything not allowed above is denied
            setting_sources=[],                  # no settings files, hooks, CLAUDE.md
            include_partial_messages=True,       # text deltas as StreamEvent
            thinking={"type": "disabled"},       # as on the API path: no extended thinking
            verbatim_prompts=True,               # no @file expansion, no /commands
            extra_args={"no-session-persistence": None,   # no transcript on disk
                        "disable-slash-commands": None},  # no skills or commands
        )

    def _check_init(self, data: dict) -> None:
        """The CLI lists its tools and MCP servers at the start of every turn.
        Refuse to go on if it has anything besides ours."""
        extra = sorted(set(data.get("tools") or []) - set(self._allowed))
        servers = sorted(str(s.get("name")) for s in data.get("mcp_servers") or []
                         if s.get("name") != SERVER_NAME)
        _debug("init", "tools", data.get("tools"), "mcp", data.get("mcp_servers"),
               "mode", data.get("permissionMode"), "cli", data.get("claude_code_version"),
               "cwd", data.get("cwd"), "skills", data.get("skills"),
               "commands", data.get("slash_commands"), "auth", data.get("apiKeySource"))
        if extra or servers:
            raise _Refused("refusing to use the local Claude session: it exposes "
                           f"unexpected tools {extra} / MCP servers {servers}")

    async def _interrupt(self, sess: _Session) -> None:
        """Stop the turn in flight and read up to its result so the session
        stays usable; if that does not work out quickly, drop the session."""
        client = sess.client
        if client is None:
            return

        async def stop():
            await client.interrupt()
            async for msg in client.receive_response():
                if isinstance(msg, ResultMessage):
                    _debug("interrupted:", msg.subtype, msg.terminal_reason)
                    return True
            return False

        try:
            ok = await asyncio.wait_for(stop(), INTERRUPT_GRACE_S)
            if not ok or not self._alive(client):
                self._drop(sess)
        except (Exception, asyncio.CancelledError) as err:  # timeout, dead CLI, cancelled again
            _debug("interrupt failed:", type(err).__name__, err)
            self._drop(sess)

    # ----------------------------------------------------------------- tools
    def _sdk_tool(self, sess: _Session, spec: dict):
        name = spec["name"]
        schema = spec.get("input_schema") or {}
        if "properties" not in schema or not isinstance(schema.get("type"), str):
            schema = {**schema, "type": "object",
                      "properties": schema.get("properties", {})}

        @tool(name, spec.get("description", ""), schema,
              annotations=ToolAnnotations(maxResultSizeChars=TOOL_RESULT_INLINE_CHARS))
        async def run(args):
            return await self._run_tool(sess, name, args)

        return run

    async def _run_tool(self, sess: _Session, name: str, args: dict) -> dict:
        emit, turn = sess.emit, sess.turn
        if emit is None:
            return _reply("Cancelled: nobody is waiting for this answer any more.", True)

        async def routed(event):
            # only while the question that made this call is still being answered
            if sess.turn == turn and sess.emit is emit:
                await emit(event)

        # let the answer loop catch up to this call's tool_use block (it closes
        # the text before it); bounded, in case no stream events are coming
        sess.tool_calls += 1
        mine, deadline = sess.tool_calls, time.monotonic() + TOOL_ORDER_WAIT_S
        while (sess.turn == turn and sess.tool_blocks < mine
               and time.monotonic() < deadline):
            await asyncio.sleep(0.01)

        _debug("tool", name, args)
        try:
            text, ran = await self._handle_tool(name, dict(args or {}), routed)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            # the API path ends the question here; locally the model is told
            print(f"[local] tool {name} failed: {type(err).__name__}: {err}")
            return _reply(f"Tool error: {type(err).__name__}: {err}", True)
        if sess.turn == turn and sess.emit is emit:
            sess.tool_runs += bool(ran)
        return _reply(str(text))


def _is_login_error(text: str) -> bool:
    low = text.lower()
    return any(w in low for w in ("/login", "log in", "logged in", "authent",
                                  "oauth", "invalid api key"))
