import sys

import pytest

from gradebot.bot import given_name, help_message
from gradebot.db import Database


@pytest.mark.parametrize("interval,label", [(30, "30 сек"), (60, "1 мин"), (90, "90 сек"), (3600, "1 ч")])
def test_help_displays_actual_interval_and_contact(interval, label):
    text = help_message(interval, "@group_admin")
    assert "<b>Описание</b>" in text
    assert "<b>Управление</b>" in text
    assert f"каждые {label}" in text
    assert "Для связи: @group_admin" in text
    assert text.startswith("Рад тебя видеть\n")
    assert text.endswith("<i>Кэш ещё не загружен</i>")
    assert "<b>Админ</b>" not in text and "/add" not in text
    assert "/start" not in text


def test_greetings_use_given_name_and_escape_html():
    assert given_name("Иванов Иван Иванович") == "Иван"
    assert given_name("Петров Петр") == "Петр"
    assert help_message(60, "", name="Иванов Иван Иванович").startswith("Рад тебя видеть, Иван\n\n")
    assert help_message(60, "", name="Иванов <Иван>").startswith("Рад тебя видеть, &lt;Иван&gt;\n\n")


def test_help_admin_block_and_optional_contact():
    text = help_message(60, "", admin=True)
    assert "<b>Админ</b>" in text
    assert all(command in text for command in ["/add", "/pending", "/remove"])
    assert "Для связи" not in text
    assert "@&lt;invalid&gt;" in help_message(60, "<invalid>")


@pytest.mark.parametrize(
    "environment_interval,cli_interval,expected", [(None, None, 60), ("90", None, 90), ("90", "120", 120)]
)
def test_cli_loads_env_and_respects_override_priority(
    tmp_path, monkeypatch, environment_interval, cli_interval, expected
):
    from gradebot.cli import main

    monkeypatch.chdir(tmp_path)
    for name in ["BOT_TOKEN", "DATABASE_PATH", "POLL_INTERVAL", "CONTACT_USERNAME", "PROXY_URL"]:
        monkeypatch.delenv(name, raising=False)
    (tmp_path / ".env").write_text(
        "BOT_TOKEN=fake-token\nDATABASE_PATH=group.sqlite3\nPOLL_INTERVAL=60\nCONTACT_USERNAME=group_admin\n"
    )
    db = Database(str(tmp_path / "group.sqlite3"))
    db.execute("INSERT INTO settings VALUES('admin','999')")
    db.close()
    if environment_interval:
        monkeypatch.setenv("POLL_INTERVAL", environment_interval)
    arguments = ["gradebot", "run"]
    if cli_interval:
        arguments.extend(["--interval", cli_interval])
    monkeypatch.setattr(sys, "argv", arguments)
    calls = []

    async def fake_run(db, token, interval, contact, proxy_url=None):
        calls.append((db.admin_id(), token, interval, contact))

    monkeypatch.setattr("gradebot.bot.run_bot", fake_run)
    main()
    assert calls == [(999, "fake-token", expected, "group_admin")]


def test_second_process_cannot_run_on_same_database(tmp_path):
    from gradebot.runtime import database_run_lock

    path = tmp_path / "group.sqlite3"
    with database_run_lock(path):
        with pytest.raises(RuntimeError, match="уже запущен"), database_run_lock(path):
            pytest.fail("A competing runner must not obtain the database lock")
    with database_run_lock(path):
        pass  # The first process released its lock.


def test_cli_passes_proxy_from_dotenv(tmp_path, monkeypatch):
    from gradebot.cli import main

    monkeypatch.chdir(tmp_path)
    for name in ["BOT_TOKEN", "DATABASE_PATH", "POLL_INTERVAL", "CONTACT_USERNAME", "PROXY_URL"]:
        monkeypatch.delenv(name, raising=False)
    (tmp_path / ".env").write_text(
        "BOT_TOKEN=fake-token\nDATABASE_PATH=group.sqlite3\nPROXY_URL=socks5://127.0.0.1:1080\n"
    )
    db = Database(str(tmp_path / "group.sqlite3"))
    db.execute("INSERT INTO settings VALUES('admin','999')")
    db.close()
    calls = []

    async def fake_run(db, token, interval, contact, proxy_url=None):
        calls.append(proxy_url)

    monkeypatch.setattr("gradebot.bot.run_bot", fake_run)
    monkeypatch.setattr(sys, "argv", ["gradebot", "run"])
    main()
    assert calls == ["socks5://127.0.0.1:1080"]


def test_cli_passes_mcp_private_bind_address(tmp_path, monkeypatch) -> None:
    """Enable an internal listener while retaining the public HTTPS resource URL."""
    from gradebot.cli import main
    from gradebot.mcp_auth import McpConfig

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_PATH", "group.sqlite3")
    monkeypatch.setenv("BOT_TOKEN", "fake-token")
    monkeypatch.setenv("PROXY_URL", "")
    monkeypatch.setenv("POLL_INTERVAL", "60")
    monkeypatch.setenv("MCP_PORT", "8090")
    monkeypatch.setenv("MCP_PUBLIC_ORIGIN", "https://grades.test")
    monkeypatch.setenv("MCP_BIND_HOST", "192.168.10.25")
    monkeypatch.setenv("MCP_CLIENTS", '[{"client_id":"test","client_name":"Test",'
                                    '"redirect_uris":["https://client.test/callback"]}]')
    db = Database("group.sqlite3")
    db.execute("INSERT INTO settings VALUES('admin','999')")
    db.close()
    calls: list[McpConfig] = []

    async def fake_run(*args: object, mcp_config: McpConfig, **kwargs: object) -> None:
        """Capture the validated settings handed to the real runtime."""
        calls.append(mcp_config)

    monkeypatch.setattr("gradebot.bot.run_bot", fake_run)
    monkeypatch.setattr(sys, "argv", ["gradebot", "run"])
    main()
    assert calls[0].bind_host == "192.168.10.25"
    assert calls[0].resource == "https://grades.test/mcp"
