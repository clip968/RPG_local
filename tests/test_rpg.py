import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]
RPG = ROOT / "rpg.py"


def run_rpg(repo: Path, *args, input_text: Optional[str] = None) -> subprocess.CompletedProcess:
    cmd = [sys.executable, str(RPG), "--repo", str(repo)] + [str(a) for a in args]
    return subprocess.run(cmd, input=input_text, text=True, capture_output=True)


def init_git_repo(repo: Path) -> None:
    subprocess.check_call(["git", "-C", str(repo), "init", "-q"])


def commit_all(repo: Path, message: str = "init") -> None:
    subprocess.check_call(["git", "-C", str(repo), "add", "."])
    subprocess.check_call(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-q",
            "-m",
            message,
        ]
    )


def open_db(repo: Path) -> sqlite3.Connection:
    return sqlite3.connect(str(repo / ".rpg" / "index.sqlite"))


@unittest.skipUnless(shutil.which("git"), "git required")
class TestRPG(unittest.TestCase):
    def test_build_prunes_stale_nodes(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            init_git_repo(repo)
            (repo / "a.py").write_text("def foo():\n    return 1\n")
            commit_all(repo)

            self.assertEqual(run_rpg(repo, "build").returncode, 0)
            conn = open_db(repo)
            count = conn.execute(
                "SELECT COUNT(*) FROM nodes WHERE kind='function' AND path='a.py' AND symbol='foo'"
            ).fetchone()[0]
            self.assertEqual(count, 1)
            conn.close()

            (repo / "a.py").write_text("")
            self.assertEqual(run_rpg(repo, "build").returncode, 0)
            conn = open_db(repo)
            count = conn.execute(
                "SELECT COUNT(*) FROM nodes WHERE kind='function' AND path='a.py' AND symbol='foo'"
            ).fetchone()[0]
            file_count = conn.execute(
                "SELECT COUNT(*) FROM nodes WHERE kind='file' AND path='a.py'"
            ).fetchone()[0]
            conn.close()
            self.assertEqual(count, 0)
            self.assertEqual(file_count, 1)

    def test_deep_summary_preserved_when_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            init_git_repo(repo)
            (repo / "a.py").write_text("def foo():\n    return 1\n")
            commit_all(repo)
            self.assertEqual(run_rpg(repo, "build").returncode, 0)

            conn = open_db(repo)
            row = conn.execute(
                "SELECT id FROM nodes WHERE kind='file' AND path='a.py'"
            ).fetchone()
            conn.close()
            self.assertIsNotNone(row)
            node_id = row[0]

            deep = (
                '{"purpose":"x","inputs_outputs":"","side_effects":"","error_cases":"",'
                '"key_steps":[],"direct_deps":[]}'
            )
            res = run_rpg(repo, "set-deep", str(node_id), input_text=deep)
            self.assertEqual(res.returncode, 0)

            self.assertEqual(run_rpg(repo, "build").returncode, 0)
            conn = open_db(repo)
            deep_after = conn.execute(
                "SELECT deep_summary FROM nodes WHERE kind='file' AND path='a.py'"
            ).fetchone()[0]
            conn.close()
            self.assertEqual(deep_after, deep)

            (repo / "a.py").write_text("def foo():\n    return 2\n")
            self.assertEqual(run_rpg(repo, "build").returncode, 0)
            conn = open_db(repo)
            deep_after_change = conn.execute(
                "SELECT deep_summary FROM nodes WHERE kind='file' AND path='a.py'"
            ).fetchone()[0]
            conn.close()
            self.assertTrue(deep_after_change in (None, ""))

    def test_update_includes_worktree_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            init_git_repo(repo)
            (repo / "a.py").write_text("def foo():\n    return 1\n")
            commit_all(repo)
            self.assertEqual(run_rpg(repo, "build").returncode, 0)

            (repo / "a.py").write_text("def foo():\n    return 1\n\ndef bar():\n    return 2\n")
            res = run_rpg(repo, "update", "--commits-only")
            self.assertEqual(res.returncode, 0)
            conn = open_db(repo)
            count = conn.execute(
                "SELECT COUNT(*) FROM nodes WHERE kind='function' AND path='a.py' AND symbol='bar'"
            ).fetchone()[0]
            conn.close()
            self.assertEqual(count, 0)

            res = run_rpg(repo, "update")
            self.assertEqual(res.returncode, 0)
            conn = open_db(repo)
            count = conn.execute(
                "SELECT COUNT(*) FROM nodes WHERE kind='function' AND path='a.py' AND symbol='bar'"
            ).fetchone()[0]
            conn.close()
            self.assertEqual(count, 1)

    def test_search_fts_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            init_git_repo(repo)
            (repo / "a.py").write_text("def main():\n    return 1\n")
            commit_all(repo)
            self.assertEqual(run_rpg(repo, "build").returncode, 0)
            res = run_rpg(repo, "search", "main(")
            self.assertEqual(res.returncode, 0)
            self.assertNotIn("Traceback", res.stderr)

    def test_search_empty_index_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            init_git_repo(repo)
            res = run_rpg(repo, "search", "anything")
            self.assertEqual(res.returncode, 0)
            self.assertIn("Index is empty", res.stdout)
