"""SQLite schema creation and additive migrations."""

import json
import re
import sqlite3
from typing import Literal

from .sheets import sheet_url
from .structure import (
    LEGACY_TITLE_SEPARATOR,
    TITLE_SEPARATOR,
    sheet_group_title,
    tab_name_from_title,
    workbook_url,
)

SCHEMA_VERSION = 12


def initialize_database(conn: sqlite3.Connection) -> None:
    """Create the legacy baseline and apply numbered, transactional migrations."""
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise RuntimeError("Database schema is newer than this version of gradebot")
    conn.executescript("""
    PRAGMA foreign_keys=ON;
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS groups_registry(
      id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, storage TEXT NOT NULL UNIQUE);
    CREATE TABLE IF NOT EXISTS global_admins(id INTEGER PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS members(
      id INTEGER PRIMARY KEY, name TEXT NOT NULL, username TEXT NOT NULL DEFAULT '');
    CREATE TABLE IF NOT EXISTS invitations(
      token TEXT PRIMARY KEY, expires_at REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS blocked_users(id INTEGER PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS registration_drafts(user_id INTEGER PRIMARY KEY, token TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS name_requests(
      user_id INTEGER PRIMARY KEY, name TEXT NOT NULL, created_at REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS sheets(
      id INTEGER PRIMARY KEY, title TEXT NOT NULL, url TEXT NOT NULL UNIQUE,
      header_row INTEGER NOT NULL, name_columns TEXT NOT NULL,
      proposer INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending');
    CREATE TABLE IF NOT EXISTS workbook_watch(
      url TEXT PRIMARY KEY, tabs TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS sheet_structure(
      sheet_id INTEGER PRIMARY KEY REFERENCES sheets(id) ON DELETE CASCADE,
      signature TEXT NOT NULL, invalid INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS snapshots(
      user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
      sheet_id INTEGER REFERENCES sheets(id) ON DELETE CASCADE,
      grades TEXT NOT NULL, PRIMARY KEY(user_id,sheet_id));
    CREATE TABLE IF NOT EXISTS outbox(
      id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, text TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending');
    CREATE TABLE IF NOT EXISTS sheet_cache(
      sheet_id INTEGER PRIMARY KEY REFERENCES sheets(id) ON DELETE CASCADE,
      rows TEXT NOT NULL, fetched_at REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS views(
      id TEXT PRIMARY KEY, owner INTEGER NOT NULL, pages TEXT NOT NULL,
      admin INTEGER NOT NULL DEFAULT 0, actions TEXT NOT NULL DEFAULT '[]');
    """)

    existing = {row["name"] for row in conn.execute("PRAGMA table_info(outbox)")}
    for column, definition in [
        ("view_id", "TEXT"),
        ("kind", "TEXT NOT NULL DEFAULT 'grades'"),
        ("attempts", "INTEGER NOT NULL DEFAULT 0"),
        ("next_attempt", "REAL NOT NULL DEFAULT 0"),
        ("created_at", "REAL NOT NULL DEFAULT 0"),
        ("grade_sections", "TEXT"),
    ]:
        if column not in existing:
            conn.execute(f"ALTER TABLE outbox ADD COLUMN {column} {definition}")
    if "notifications" not in {row["name"] for row in conn.execute("PRAGMA table_info(users)")}:
        conn.execute("ALTER TABLE users ADD COLUMN notifications INTEGER NOT NULL DEFAULT 1")
    if "created_at" not in {row["name"] for row in conn.execute("PRAGMA table_info(views)")}:
        conn.execute("ALTER TABLE views ADD COLUMN created_at REAL NOT NULL DEFAULT 0")
    if "parser_options" not in {row["name"] for row in conn.execute("PRAGMA table_info(sheets)")}:
        conn.execute("ALTER TABLE sheets ADD COLUMN parser_options TEXT NOT NULL DEFAULT '{}'")
    if version == 0:
        _migrate_users(conn)
    if version < 2:
        _migrate_workbooks(conn)
    if "retain_empty" not in {row["name"] for row in conn.execute("PRAGMA table_info(workbooks)")}:
        # Existing empty workbooks may have been deliberately kept after removing their last sheet.
        conn.execute("ALTER TABLE workbooks ADD COLUMN retain_empty INTEGER NOT NULL DEFAULT 1")
    if version < 3:
        with conn:
            if not conn.in_transaction:
                conn.execute("BEGIN")
            conn.execute("ALTER TABLE users ADD COLUMN birthday_public INTEGER NOT NULL DEFAULT 1")
            conn.execute("ALTER TABLE users ADD COLUMN birthday_greeting INTEGER NOT NULL DEFAULT 1")
            conn.execute("CREATE TABLE birthdays(name_key TEXT PRIMARY KEY, name TEXT NOT NULL, "
                         "month INTEGER NOT NULL, day INTEGER NOT NULL)")
            # A durable delivery ledger survives restarts and replacement of the Excel file.
            conn.execute("CREATE TABLE birthday_events(name_key TEXT NOT NULL, occurrence TEXT NOT NULL, "
                         "kind TEXT NOT NULL, recipient INTEGER NOT NULL, send_on TEXT NOT NULL, "
                         "outbox_id INTEGER REFERENCES outbox(id) ON DELETE SET NULL, "
                         "PRIMARY KEY(name_key,occurrence,kind,recipient))")
            conn.execute("CREATE INDEX birthday_events_outbox ON birthday_events(outbox_id)")
            conn.execute("PRAGMA user_version=3")
    if version < 4:
        with conn:
            conn.execute("BEGIN")
            for field, default in (("early", 1), ("short", 1), ("today", 1), ("days", 5), ("hours", 24)):
                conn.execute(f"ALTER TABLE users ADD COLUMN reminder_{field} INTEGER NOT NULL DEFAULT {default}")
            conn.execute("PRAGMA user_version=4")
    if version < 5:
        with conn:
            conn.execute("BEGIN")
            conn.execute(
                "CREATE TABLE mcp_profiles(user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, "
                "name_key TEXT NOT NULL UNIQUE)"
            )
            conn.execute(
                "CREATE TRIGGER mcp_profile_name_changed AFTER UPDATE OF name ON users "
                "WHEN OLD.name<>NEW.name BEGIN DELETE FROM mcp_profiles WHERE user_id=OLD.id; END"
            )
            conn.execute("PRAGMA user_version=5")
    if version < 6:
        with conn:
            conn.execute("BEGIN")
            _create_mcp_tables(conn, "mcp_profiles")
            conn.execute("PRAGMA user_version=6")
    if version < 7:
        _migrate_mcp_users(conn)
    if version < 8:
        with conn:
            conn.execute("BEGIN")
            conn.execute("ALTER TABLE name_requests ADD COLUMN decision_token TEXT")
            conn.execute("PRAGMA user_version=8")
    if version < 9:
        with conn:
            conn.execute("BEGIN")
            conn.execute("CREATE TABLE IF NOT EXISTS private_birthdays(digest BLOB PRIMARY KEY)")
            conn.execute("INSERT OR IGNORE INTO settings VALUES('birthday_salt',hex(randomblob(32)))")
            conn.execute("UPDATE name_requests SET decision_token=lower(hex(randomblob(12))) "
                         "WHERE decision_token IS NULL")
            conn.execute("PRAGMA user_version=9")
    if version < 10:
        with conn:
            conn.execute("BEGIN")
            conn.execute("CREATE TABLE IF NOT EXISTS bot_transitions(target INTEGER PRIMARY KEY, "
                         "source INTEGER NOT NULL, deadline REAL NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS bot_routes(target INTEGER REFERENCES bot_transitions(target), "
                         "user_id INTEGER NOT NULL, status TEXT NOT NULL, PRIMARY KEY(target,user_id))")
            conn.execute("PRAGMA user_version=10")
    if version < 11:
        with conn:
            conn.execute("BEGIN")
            conn.execute("CREATE TABLE IF NOT EXISTS sheet_repairs("
                         "sheet_id INTEGER PRIMARY KEY REFERENCES sheets(id) ON DELETE CASCADE, "
                         "revision TEXT NOT NULL, rows TEXT NOT NULL, fetched_at REAL NOT NULL)")
            conn.execute("PRAGMA user_version=11")
    if version < 12:
        with conn:
            conn.execute("BEGIN")
            conn.execute("CREATE TABLE IF NOT EXISTS tab_tracking("
                         "workbook_id INTEGER NOT NULL REFERENCES workbooks(id) ON DELETE CASCADE, "
                         "url TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('waiting','excluded','offered')), "
                         "PRIMARY KEY(workbook_id,url))")
            conn.execute("PRAGMA user_version=12")
    # Migrate CSV URLs without producing duplicate logical sheets.
    with conn:
        conn.execute("CREATE INDEX IF NOT EXISTS sheets_workbook_status ON sheets(workbook_id,status)")
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS sheets_require_parent_insert BEFORE INSERT ON sheets "
            "WHEN NEW.workbook_id IS NULL OR NEW.tab_name='' BEGIN "
            "SELECT RAISE(ABORT,'sheet requires a workbook and tab name'); END"
        )
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS sheets_require_parent_update "
            "BEFORE UPDATE OF workbook_id,tab_name ON sheets "
            "WHEN NEW.workbook_id IS NULL OR NEW.tab_name='' BEGIN "
            "SELECT RAISE(ABORT,'sheet requires a workbook and tab name'); END"
        )
        # Never reuse IDs referenced by old Telegram moderation buttons.
        maximum = conn.execute("SELECT COALESCE(MAX(id),0) AS n FROM sheets").fetchone()["n"]
        for view in conn.execute("SELECT actions FROM views"):
            for match in re.finditer(r"(?:approve|reject|configure):(\d+)", view["actions"]):
                maximum = max(maximum, int(match[1]))
        conn.execute(
            "INSERT INTO settings VALUES('sheet_sequence',?) ON CONFLICT(key) "
            "DO UPDATE SET value=MAX(CAST(settings.value AS INTEGER),CAST(excluded.value AS INTEGER))",
            (str(maximum),),
        )
        for row in conn.execute("SELECT id,url FROM sheets"):
            conn.execute("UPDATE sheets SET url=? WHERE id=?", (sheet_url(row["url"]), row["id"]))


def _create_mcp_tables(conn: sqlite3.Connection, parent: Literal["mcp_profiles", "users"]) -> None:
    """Create OAuth storage with the account identity appropriate to the schema version."""
    primary_key = "id" if parent == "users" else "user_id"
    conn.execute(f"""
        CREATE TABLE mcp_requests(
          id TEXT PRIMARY KEY, bootstrap_hash TEXT UNIQUE, browser_hash TEXT, approval_hash TEXT UNIQUE,
          client_id TEXT NOT NULL, client_key TEXT NOT NULL, redirect_uri TEXT NOT NULL,
          redirect_explicit INTEGER NOT NULL, state TEXT, challenge TEXT NOT NULL,
          expires_at INTEGER NOT NULL, code_hash TEXT UNIQUE, denied INTEGER NOT NULL DEFAULT 0,
          user_id INTEGER REFERENCES {parent}({primary_key}) ON DELETE CASCADE)
    """)
    conn.execute(f"""
        CREATE TABLE mcp_connections(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          user_id INTEGER NOT NULL REFERENCES {parent}({primary_key}) ON DELETE CASCADE,
          client_id TEXT NOT NULL, client_key TEXT NOT NULL, access_hash TEXT NOT NULL UNIQUE,
          access_expires INTEGER NOT NULL, refresh_hash TEXT NOT NULL UNIQUE,
          expires_at INTEGER NOT NULL, created_at INTEGER NOT NULL)
    """)
    conn.execute("CREATE INDEX mcp_connections_user ON mcp_connections(user_id)")
    conn.execute("""
        CREATE TABLE mcp_used_refresh(
          token_hash TEXT PRIMARY KEY,
          connection_id INTEGER NOT NULL REFERENCES mcp_connections(id) ON DELETE CASCADE)
    """)
    conn.execute("CREATE INDEX mcp_used_refresh_connection ON mcp_used_refresh(connection_id)")


def _migrate_mcp_users(conn: sqlite3.Connection) -> None:
    """Attach existing OAuth state directly to active bot users."""
    with conn:
        conn.execute("BEGIN")
        conn.execute("DROP TRIGGER mcp_profile_name_changed")
        conn.execute("DROP INDEX mcp_connections_user")
        conn.execute("DROP INDEX mcp_used_refresh_connection")
        for table in ("mcp_requests", "mcp_connections", "mcp_used_refresh"):
            conn.execute(f"ALTER TABLE {table} RENAME TO {table}_v6")
        _create_mcp_tables(conn, "users")
        for table in ("mcp_requests", "mcp_connections", "mcp_used_refresh"):
            conn.execute(f"INSERT INTO {table} SELECT * FROM {table}_v6")
        # Old Telegram buttons can still reference deleted connection IDs.
        conn.execute(
            "UPDATE sqlite_sequence SET seq=MAX(seq,COALESCE("
            "(SELECT seq FROM sqlite_sequence WHERE name='mcp_connections_v6'),0)) "
            "WHERE name='mcp_connections'"
        )
        for table in ("mcp_used_refresh", "mcp_connections", "mcp_requests"):
            conn.execute(f"DROP TABLE {table}_v6")
        conn.execute("DROP TABLE mcp_profiles")
        conn.execute("""
            CREATE TRIGGER mcp_profile_name_changed AFTER UPDATE OF name ON users
            WHEN OLD.name<>NEW.name BEGIN
              DELETE FROM mcp_requests WHERE user_id=OLD.id;
              DELETE FROM mcp_connections WHERE user_id=OLD.id;
            END
        """)
        conn.execute("PRAGMA user_version=7")


def _migrate_users(conn: sqlite3.Connection) -> None:
    """Replace Telegram-keyed users with local IDs and remap grade snapshots."""
    with conn:
        conn.execute(
            "CREATE TABLE users_new(id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "telegram_id INTEGER NOT NULL UNIQUE, name TEXT NOT NULL, "
            "notifications INTEGER NOT NULL DEFAULT 1)"
        )
        conn.execute(
            "INSERT INTO users_new(telegram_id,name,notifications) "
            "SELECT id,name,notifications FROM users ORDER BY id"
        )
        conn.execute(
            "CREATE TABLE snapshots_new(user_id INTEGER REFERENCES users_new(id) ON DELETE CASCADE, "
            "sheet_id INTEGER REFERENCES sheets(id) ON DELETE CASCADE, "
            "grades TEXT NOT NULL, PRIMARY KEY(user_id,sheet_id))"
        )
        conn.execute(
            "INSERT INTO snapshots_new(user_id,sheet_id,grades) "
            "SELECT u.id,s.sheet_id,s.grades FROM snapshots s "
            "JOIN users_new u ON u.telegram_id=s.user_id"
        )
        conn.execute("DROP TABLE snapshots")
        conn.execute("DROP TABLE users")
        conn.execute("ALTER TABLE users_new RENAME TO users")
        conn.execute("ALTER TABLE snapshots_new RENAME TO snapshots")
        conn.execute("PRAGMA user_version=1")


def _migrate_workbooks(conn: sqlite3.Connection) -> None:
    """Persist one parent workbook for every existing group of tabs."""
    with conn:
        conn.execute(
            "CREATE TABLE workbooks(id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "title TEXT NOT NULL, url TEXT NOT NULL UNIQUE)"
        )
        conn.execute("ALTER TABLE sheets ADD COLUMN workbook_id INTEGER REFERENCES workbooks(id)")
        conn.execute("ALTER TABLE sheets ADD COLUMN tab_name TEXT NOT NULL DEFAULT ''")
        groups: dict[str, list[sqlite3.Row]] = {}
        for row in conn.execute("SELECT id,title,url FROM sheets ORDER BY id"):
            groups.setdefault(workbook_url(row["url"]), []).append(row)
        for url, sheets in groups.items():
            title = sheet_group_title(sheets) or str(sheets[0]["title"])
            watched = conn.execute("SELECT tabs FROM workbook_watch WHERE url=?", (url,)).fetchone()
            known_tabs = {
                sheet_url(tab["url"]): tab["name"]
                for tab in json.loads(watched["tabs"])
            } if watched else {}
            if len(sheets) == 1:
                tab_name = known_tabs.get(sheet_url(sheets[0]["url"]))
                if tab_name:
                    for separator in (TITLE_SEPARATOR, LEGACY_TITLE_SEPARATOR):
                        if title.endswith(separator + tab_name):
                            title = title.removesuffix(separator + tab_name)
                            break
            workbook_id = conn.execute(
                "INSERT INTO workbooks(title,url) VALUES(?,?)", (title, url)
            ).lastrowid
            conn.executemany(
                "UPDATE sheets SET workbook_id=?,tab_name=? WHERE id=?",
                [(
                    workbook_id,
                    known_tabs.get(sheet_url(sheet["url"]),
                                   tab_name_from_title(str(sheet["title"]), title)),
                    sheet["id"],
                ) for sheet in sheets],
            )
        conn.execute("PRAGMA user_version=2")
