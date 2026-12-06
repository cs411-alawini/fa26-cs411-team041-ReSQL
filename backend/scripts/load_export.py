"""Load a Cloud SQL export into a LOCAL MySQL server, so the app can run without Cloud SQL.

From the backend folder, with the virtual environment active:

    python scripts/load_export.py "C:/path/to/Cloud_SQL_Export_....sql.gz"
    python scripts/load_export.py export.sql.gz --database resql --user root --replace

It reads the .sql.gz directly (no need to unzip) and loads it into the database you name (default: resql).
Two fixes are applied on the way in: view DEFINERs are dropped (the export's 'root'@'%' usually does not exist
locally), and the six triggers from database/triggers.sql are added, because Cloud SQL exports leave them out.

The password is asked for unless --password or the MYSQL_PWD environment variable gives it. The script only
talks to a local server and refuses Google Cloud SQL, even through the Cloud SQL Auth Proxy.
"""
from __future__ import annotations

import argparse
import getpass
import gzip
import os
import re
import struct
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import pymysql  # noqa: E402

from app.dbsetup import DATABASE_DIR, is_cloud_sql, split_sql  # noqa: E402

LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
CREATE_DB = re.compile(r"(?is)^CREATE\s+DATABASE\s+(/\*!32312\s+IF\s+NOT\s+EXISTS\s*\*/\s*|IF\s+NOT\s+EXISTS\s+)?`([^`]+)`")
USE_DB = re.compile(r"(?is)^USE\s+`([^`]+)`$")
DEFINER = re.compile(r"DEFINER\s*=\s*(`[^`]*`|'[^']*'|\S+?)@(`[^`]*`|'[^']*'|\S+?)\s+")
SKIP = re.compile(r"(?is)^(/\*!\d+\s+)?SET\s+@@(GLOBAL\.GTID_PURGED|SESSION\.SQL_LOG_BIN)")
SUMMARY_TABLES = ("Crash", "Vehicle", "Person", "WeatherStation", "DailyWeather", "GridCell", "CellRiskScore",
                  "AppUser", "SavedLocation", "CrashReport", "RouteRequest", "Subscription", "Alert")


def open_export(path: str):
    """The export as text lines, plus its uncompressed size in bytes for progress (a gzip file records it)."""
    with open(path, "rb") as fh:
        magic = fh.read(2)
        if magic == b"\x1f\x8b":
            fh.seek(-4, os.SEEK_END)
            size = struct.unpack("<I", fh.read(4))[0]          # size modulo 4 GB; fine for progress
            return gzip.open(path, "rt", encoding="utf-8", newline="\n"), size
    return open(path, "rt", encoding="utf-8", newline="\n"), os.path.getsize(path)


def statements(lines):
    """Yield (statement, bytes read so far) from mysqldump output, honouring DELIMITER."""
    buf: list[str] = []
    delimiter, read = ";", 0
    for line in lines:
        read += len(line.encode("utf-8"))
        stripped = line.strip()
        m = re.match(r"(?i)^DELIMITER\s+(\S+)$", stripped)
        if m and not buf:
            delimiter = m.group(1)
            continue
        if not buf and (not stripped or stripped.startswith("--")):
            continue
        buf.append(line.rstrip("\n"))
        if stripped.endswith(delimiter):
            stmt = "\n".join(buf).rstrip()[: -len(delimiter)].strip()
            buf = []
            if stmt:
                yield stmt, read
    if "".join(buf).strip():
        yield "\n".join(buf).strip(), read


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("file", help="the Cloud SQL export (.sql or .sql.gz)")
    p.add_argument("--database", default="resql", help="local database to load into (default: resql)")
    p.add_argument("--replace", action="store_true", help="drop that database first if it already exists")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=3306)
    p.add_argument("--user", default="root")
    p.add_argument("--password", help="MySQL password (asked for if not given; MYSQL_PWD also works)")
    p.add_argument("--no-triggers", action="store_true", help="do not add database/triggers.sql afterwards")
    args = p.parse_args()

    if not re.fullmatch(r"[A-Za-z0-9_]+", args.database):
        p.error("--database may only contain letters, digits and _")
    if args.host not in LOCAL_HOSTS:
        p.error("this script only loads into a MySQL server on this computer (--host 127.0.0.1 or localhost)")
    if not os.path.isfile(args.file):
        p.error(f"file not found: {args.file}")
    password = args.password if args.password is not None else os.environ.get("MYSQL_PWD")
    if password is None:
        password = getpass.getpass(f"MySQL password for {args.user}@{args.host}:{args.port}: ")

    try:
        conn = pymysql.connect(host=args.host, port=args.port, user=args.user, password=password,
                               charset="utf8mb4", autocommit=True, connect_timeout=10)
    except pymysql.err.OperationalError as exc:
        code = exc.args[0] if exc.args else None
        if code == 2003:
            print(f"Can't reach MySQL at {args.host}:{args.port}. Make sure MySQL Server is installed and running "
                  "(Windows: the MySQL service in Services, or Workbench > Server > Startup/Shutdown).")
        elif code == 1045:
            print(f"MySQL rejected the user name or password for {args.user}.")
        else:
            print(f"Can't connect: {exc}")
        return 1

    with conn.cursor() as cur:
        if is_cloud_sql(conn):
            print("This server is Google Cloud SQL (probably through the Cloud SQL Auth Proxy). This script only loads "
                  "into a local MySQL. Stop the proxy, or point --port at your local server.")
            return 1
        cur.execute("SELECT VERSION()")
        version = cur.fetchone()[0]
        cur.execute("SELECT 1 FROM information_schema.schemata WHERE schema_name = %s", (args.database,))
        if cur.fetchone():
            if not args.replace:
                print(f"Database {args.database} already exists on this server. Add --replace to drop it and load the "
                      f"export again, or choose another name with --database.")
                return 1
            cur.execute(f"DROP DATABASE `{args.database}`")
            print(f"dropped the old {args.database}")

        print(f"Loading {os.path.basename(args.file)} into {args.database} on MySQL {version} at {args.host}:{args.port}")
        lines, total = open_export(args.file)
        started, next_report, source_db, count = time.time(), 5, None, 0
        with lines:
            for stmt, read in statements(lines):
                m = CREATE_DB.match(stmt)
                if m:
                    if source_db and m.group(2) != source_db:
                        print(f"The export holds more than one database ({source_db}, {m.group(2)}); "
                              f"this script loads one. Export a single database instead.")
                        return 1
                    source_db = m.group(2)
                    stmt = f"CREATE DATABASE `{args.database}` /*!40100 DEFAULT CHARACTER SET utf8mb4 */"
                elif USE_DB.match(stmt):
                    stmt = f"USE `{args.database}`"
                elif SKIP.match(stmt):
                    continue
                elif not stmt.startswith("INSERT"):
                    stmt = DEFINER.sub("", stmt)      # views and routines only, never data rows
                if source_db is None and not stmt.upper().startswith(("/*!", "SET ")):
                    # an export of tables without CREATE DATABASE: create the target ourselves
                    cur.execute(f"CREATE DATABASE IF NOT EXISTS `{args.database}` DEFAULT CHARACTER SET utf8mb4")
                    cur.execute(f"USE `{args.database}`")
                    source_db = "(none)"
                try:
                    cur.execute(stmt)
                except pymysql.err.MySQLError as exc:
                    print(f"\nMySQL stopped at statement {count + 1}: {exc}\n  {stmt[:200]}")
                    if exc.args and exc.args[0] in (1153, 2006, 2013):
                        print("  The statement may be larger than max_allowed_packet; raise it in my.ini "
                              "(max_allowed_packet=64M) and restart MySQL.")
                    return 1
                count += 1
                pct = 100 * read / total if total else 100
                if pct >= next_report:
                    print(f"  {min(pct, 100):5.1f}%  {time.time() - started:6.0f}s", flush=True)
                    next_report = (int(pct) // 5 + 1) * 5

        cur.execute(f"USE `{args.database}`")
        if not args.no_triggers:
            with open(os.path.join(DATABASE_DIR, "triggers.sql"), encoding="utf-8") as fh:
                creates = split_sql(fh.read())
            try:
                for stmt in creates:
                    name = re.search(r"(?i)CREATE\s+TRIGGER\s+`?(\w+)`?", stmt)
                    if name:
                        cur.execute(f"DROP TRIGGER IF EXISTS `{name.group(1)}`")
                    cur.execute(stmt)
                print(f"added {len(creates)} triggers from database/triggers.sql")
            except pymysql.err.MySQLError as exc:
                print(f"Could not add the triggers ({exc}). The app works without them. To add them later, run "
                      "SET PERSIST log_bin_trust_function_creators = 1; as root, then database/triggers.sql.")

        # The app's view must be there (an export can lack it, or name it in another letter case).
        cur.execute("SELECT LOWER(table_name) FROM information_schema.views WHERE table_schema = %s", (args.database,))
        if "cellriskcurrent" not in {r[0] for r in cur.fetchall()}:
            with open(os.path.join(DATABASE_DIR, "views.sql"), encoding="utf-8") as fh:
                for stmt in split_sql(fh.read()):
                    cur.execute(stmt)
            print("added the CellRiskCurrent view from database/views.sql")

        print(f"\nDone in {time.time() - started:.0f}s ({count:,} statements). Rows loaded:")
        for t in SUMMARY_TABLES:
            try:
                cur.execute(f"SELECT COUNT(*) FROM `{t}`")
                print(f"  {t:<16}{cur.fetchone()[0]:>12,}")
            except pymysql.err.MySQLError:
                pass
    conn.close()
    print(f"\nPoint the app at it in backend/.env:\n  DB_HOST={args.host}\n  DB_PORT={args.port}\n  DB_USER={args.user}\n"
          f"  DB_PASSWORD=<your MySQL password>\n  DB_NAME={args.database}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
