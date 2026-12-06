"""The export loader (scripts/load_export.py) and the Cloud SQL guard it shares with `flask init-db`."""
import gzip
import importlib.util
import os

import pytest

from app.dbsetup import is_cloud_sql

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts", "load_export.py")
spec = importlib.util.spec_from_file_location("load_export", SCRIPT)
load_export = importlib.util.module_from_spec(spec)
spec.loader.exec_module(load_export)

DUMP = """-- MySQL dump
/*!40101 SET NAMES utf8mb4 */;
CREATE DATABASE /*!32312 IF NOT EXISTS*/ `resql` /*!40100 DEFAULT CHARACTER SET utf8mb4 */;

USE `resql`;
CREATE TABLE `T` (
  `id` int NOT NULL,
  PRIMARY KEY (`id`)
);
INSERT INTO `T` VALUES (1),(2);
/*!50001 CREATE ALGORITHM=UNDEFINED */
/*!50013 DEFINER=`root`@`%` SQL SECURITY DEFINER */
/*!50001 VIEW `V` AS select 1 AS `x` */;
DELIMITER ;;
CREATE TRIGGER t BEFORE INSERT ON T FOR EACH ROW BEGIN SET NEW.id = NEW.id; END ;;
DELIMITER ;
"""


def test_statements_follow_mysqldump_layout():
    stmts = [s for s, _ in load_export.statements(DUMP.splitlines(keepends=True))]
    assert stmts[0] == "/*!40101 SET NAMES utf8mb4 */"
    assert load_export.CREATE_DB.match(stmts[1]).group(2) == "resql"
    assert load_export.USE_DB.match(stmts[2])
    assert stmts[3].startswith("CREATE TABLE `T`") and stmts[3].endswith(")")
    assert stmts[4] == "INSERT INTO `T` VALUES (1),(2)"
    assert stmts[6].startswith("CREATE TRIGGER t") and stmts[6].endswith("END")
    assert len(stmts) == 7


def test_definer_is_removed_from_views_only():
    view = next(s for s, _ in load_export.statements(DUMP.splitlines(keepends=True)) if "VIEW" in s)
    cleaned = load_export.DEFINER.sub("", view)
    assert "DEFINER=" not in cleaned and "SQL SECURITY DEFINER" in cleaned


def test_gzip_exports_report_their_size(tmp_path):
    path = tmp_path / "export.sql.gz"
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write(DUMP)
    lines, size = load_export.open_export(str(path))
    with lines:
        assert size == len(DUMP.encode("utf-8"))
        assert "".join(lines) == DUMP


class FakeConn:
    def __init__(self, version):
        self.version = version

    def cursor(self):
        conn = self

        class Cur:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql):
                pass

            def fetchone(self):
                return {"v": conn.version}
        return Cur()


@pytest.mark.parametrize("version,expected", [("8.4.11-google", True), ("8.0.31-google-log", True),
                                              ("8.0.46-0ubuntu0.24.04.4", False), ("8.4.3", False)])
def test_is_cloud_sql(version, expected):
    assert is_cloud_sql(FakeConn(version)) is expected


def test_init_db_refuses_cloud_sql_even_on_localhost(app, monkeypatch):
    import app.dbsetup as dbsetup
    monkeypatch.setattr(dbsetup, "is_cloud_sql", lambda conn: True)
    result = app.test_cli_runner().invoke(args=["init-db", "--drop", "--force"])
    assert result.exit_code == 1
    assert "This is Google Cloud SQL" in result.output
