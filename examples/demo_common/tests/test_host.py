# Copyright 2026 Anthropic PBC
# SPDX-License-Identifier: Apache-2.0

import asyncio
import logging
import os

import pytest

from commerce_common.streaming import AgentEvent
from demo_common import host as host_module
from demo_common import host_approval_default, load_demo_env, spawn_background
from demo_common.host import _background_tasks, stream_turn
from demo_common.sessions import SessionStore
from shopping_agent import ShoppingSessionState


@pytest.mark.parametrize(
    ("value", "expected"), [(None, True), ("0", False), ("1", True), ("", True), ("true", True)]
)
def test_only_an_explicit_zero_turns_host_approval_off(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("MERCHANT_REQUIRE_HOST_APPROVAL", raising=False)
    else:
        monkeypatch.setenv("MERCHANT_REQUIRE_HOST_APPROVAL", value)
    assert host_approval_default() is expected


@pytest.fixture
def env_dirs(tmp_path, monkeypatch):
    """A repo root and an example directory under ``tmp_path``, with the loader pointed at
    the former and no credential variables in the environment."""
    repo_root, example_root = tmp_path / "repo", tmp_path / "repo" / "examples" / "retail"
    example_root.mkdir(parents=True)
    monkeypatch.setattr(host_module, "REPO_ROOT", repo_root)
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "COMMERCE_DEMO_AUTH"):
        monkeypatch.delenv(name, raising=False)
    return repo_root, example_root


def test_a_key_in_the_environment_survives_a_blank_env_file(env_dirs, monkeypatch):
    repo_root, example_root = env_dirs
    (repo_root / ".env").write_text("ANTHROPIC_API_KEY=\n")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-the-shell")

    load_demo_env(example_root)

    assert os.environ["ANTHROPIC_API_KEY"] == "from-the-shell"


def test_the_example_env_file_fills_in_before_the_repo_root_one(env_dirs):
    repo_root, example_root = env_dirs
    (repo_root / ".env").write_text("ANTHROPIC_API_KEY=root-key\n")
    (example_root / ".env").write_text("ANTHROPIC_API_KEY=example-key\n")

    load_demo_env(example_root)

    assert os.environ["ANTHROPIC_API_KEY"] == "example-key"


def test_the_repo_root_env_file_is_read_when_the_example_has_none(env_dirs):
    repo_root, example_root = env_dirs
    (repo_root / ".env").write_text("ANTHROPIC_API_KEY=root-key\n")

    load_demo_env(example_root)

    assert os.environ["ANTHROPIC_API_KEY"] == "root-key"


def test_sdk_auth_clears_key_variables_and_reads_no_file(env_dirs, monkeypatch):
    repo_root, example_root = env_dirs
    (repo_root / ".env").write_text("ANTHROPIC_API_KEY=root-key\n")
    monkeypatch.setenv("COMMERCE_DEMO_AUTH", "sdk")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-the-shell")

    load_demo_env(example_root)

    assert "ANTHROPIC_API_KEY" not in os.environ


async def test_spawn_background_holds_the_task_until_it_finishes():
    started, release = asyncio.Event(), asyncio.Event()

    async def work() -> None:
        started.set()
        await release.wait()

    spawn_background(work())
    await asyncio.wait_for(started.wait(), 1)
    assert _background_tasks
    release.set()
    for _ in range(10):
        if not _background_tasks:
            break
        await asyncio.sleep(0)
    assert not _background_tasks


async def test_a_turn_without_credentials_warns_once_and_tells_the_client(caplog):
    class NoCredentialAgent:
        async def stream_turn(self, messages, session, state):
            # What the Anthropic SDK raises at request time when no credential resolves.
            raise TypeError(
                "Could not resolve authentication method. Expected one of api_key, "
                "auth_token, or credentials to be set."
            )
            yield

        async def update_memory(self, messages, session):
            raise AssertionError("memory extraction does not run after a failed turn")

    sessions = SessionStore(ShoppingSessionState)
    record = sessions.start("demo-user")
    response = stream_turn(NoCredentialAgent(), sessions, record, None, env_hint="retail/.env")
    with caplog.at_level(logging.DEBUG, logger="demo_common.host"):
        body = "".join([chunk async for chunk in response.body_iterator])

    assert body.startswith("event: error\ndata: ")
    assert "No Anthropic API credentials are configured" in body and "retail/.env" in body
    records = [r for r in caplog.records if r.name == "demo_common.host"]
    assert [(r.levelno, r.exc_info) for r in records] == [(logging.WARNING, None)]
    assert "Could not resolve authentication method" in records[0].getMessage()


async def test_another_failure_that_mentions_a_credential_keeps_its_traceback(caplog):
    class FailingAgent:
        async def stream_turn(self, messages, session, state):
            raise RuntimeError("the warehouse credential was rotated")
            yield

    sessions = SessionStore(ShoppingSessionState)
    record = sessions.start("demo-user")
    response = stream_turn(FailingAgent(), sessions, record, None, env_hint="retail/.env")
    with caplog.at_level(logging.DEBUG, logger="demo_common.host"):
        "".join([chunk async for chunk in response.body_iterator])

    (logged,) = [r for r in caplog.records if r.name == "demo_common.host"]
    assert logged.exc_info is not None and logged.exc_info[0] is RuntimeError


async def test_a_session_reset_while_its_turn_streams_stays_deleted():
    class ResettingAgent:
        async def stream_turn(self, messages, session, state):
            sessions.reset(record)
            messages.append({"role": "assistant", "content": "Done."})
            yield AgentEvent.text_delta("Done.")

        def update_memory(self, messages, session):
            raise AssertionError("memory extraction does not run after a reset")

    sessions = SessionStore(ShoppingSessionState)
    record = sessions.start("demo-user")
    response = stream_turn(ResettingAgent(), sessions, record, None, env_hint="retail/.env")
    "".join([chunk async for chunk in response.body_iterator])
    assert sessions.read_state(record.session_id) is None
    assert sessions.read_messages(record.session_id) == []
