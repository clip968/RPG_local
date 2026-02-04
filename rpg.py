#!/usr/bin/env python3
"""
rpg.py — Local, persistent repo index ("hybrid": shallow batch summaries + deep on-demand summaries)

MVP features:
- SQLite index at <repo>/.rpg/index.sqlite (or custom --db)
- Nodes: dir/file/class/function (Python), plus edges: feature (hierarchy) and dep (best-effort)
- Shallow summaries: batch-generated cheaply (docstrings/comments + symbol list)
- Deep summaries: on-demand storage (you paste in JSON/text), cached with code_hash + prompt_ver
- Commands: build, search, fetch, explore, ensure-deep, set-deep, update

No external deps (stdlib only). Python 3.9+ recommended.
"""
from __future__ import annotations

import argparse
import ast
import dataclasses
import datetime as _dt
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

DEFAULT_PROMPT_VER = "deep_v1"
DEFAULT_IGNORE_DIRS = {
    ".git", ".hg", ".svn",
    "node_modules", "dist", "build", "out", "target",
    ".venv", "venv", "__pycache__",
    ".rpg", ".mypy_cache", ".pytest_cache",
}
DEFAULT_EXTS = {
    ".py", ".js", ".jsx", ".ts", ".tsx",
    ".c", ".h", ".cc", ".cpp", ".hpp",
    ".java", ".go", ".rs",
    ".md", ".toml", ".yaml", ".yml", ".json",
}

# -------------------------
# DB
# -------------------------

SCHEMA_SQL = r"""
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS meta (
  k TEXT PRIMARY KEY,
  v TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS nodes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,            -- dir|file|class|function
  path TEXT NOT NULL,            -- repo-relative path (dir ends with /; file uses normal)
  symbol TEXT,                   -- name, or Class.method for python methods
  lang TEXT,                     -- python/js/...
  span_start INTEGER,            -- 1-based line number (optional)
  span_end INTEGER,              -- inclusive (optional)
  shallow_summary TEXT,
  shallow_keywords TEXT,
  deep_summary TEXT,
  deep_updated_at TEXT,
  code_hash TEXT NOT NULL,
  prompt_ver TEXT NOT NULL,
  model_id TEXT,
  meta_json TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_nodes_kind_path_symbol ON nodes(kind, path, COALESCE(symbol,''));
CREATE INDEX IF NOT EXISTS idx_nodes_path ON nodes(path);
CREATE INDEX IF NOT EXISTS idx_nodes_kind ON nodes(kind);

CREATE TABLE IF NOT EXISTS edges (
  src_id INTEGER NOT NULL,
  dst_id INTEGER NOT NULL,
  kind TEXT NOT NULL,            -- feature|dep
  meta_json TEXT,
  PRIMARY KEY (src_id, dst_id, kind),
  FOREIGN KEY (src_id) REFERENCES nodes(id) ON DELETE CASCADE,
  FOREIGN KEY (dst_id) REFERENCES nodes(id) ON DELETE CASCADE
);

-- FTS (rowid == nodes.id). We manage syncing manually.
CREATE VIRTUAL TABLE IF NOT EXISTS fts_nodes USING fts5(
  path, symbol, shallow_summary, shallow_keywords, deep_summary,
  tokenize='porter'
);
"""

def utcnow_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

def _safe_symbol(sym: Optional[str]) -> str:
    return sym or ""

def sha1_bytes(b: bytes) -> str:
    return hashlib.sha1(b).hexdigest()

def file_sha1(p: Path) -> str:
    try:
        return sha1_bytes(p.read_bytes())
    except Exception:
        return sha1_bytes(b"")

def read_text_head(p: Path, max_lines: int = 80, max_chars: int = 8000) -> str:
    # Robust text read (best-effort).
    try:
        txt = p.read_text(errors="ignore")
    except Exception:
        return ""
    lines = txt.splitlines()
    head = "\n".join(lines[:max_lines])
    return head[:max_chars]

class RPGDB:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.conn = sqlite3.connect(str(db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON;")

    def close(self):
        self.conn.close()

    def init_schema(self):
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()

    def set_meta(self, k: str, v: str):
        self.conn.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))

    def get_meta(self, k: str) -> Optional[str]:
        row = self.conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return None if row is None else str(row["v"])

    def upsert_node(self, node: Dict[str, Any]) -> int:
        # Upsert by unique (kind, path, symbol)
        kind = node["kind"]
        path = node["path"]
        symbol = node.get("symbol") or ""
        # Try find existing id
        row = self.conn.execute(
            "SELECT id FROM nodes WHERE kind=? AND path=? AND COALESCE(symbol,'')=?",
            (kind, path, symbol),
        ).fetchone()
        if row:
            node_id = int(row["id"])
            cols = []
            vals = []
            for k, v in node.items():
                if k in ("id",):
                    continue
                cols.append(f"{k}=?")
                vals.append(v)
            vals.append(node_id)
            self.conn.execute(f"UPDATE nodes SET {', '.join(cols)} WHERE id=?", vals)
        else:
            keys = [k for k in node.keys() if k != "id"]
            q = ", ".join(["?"] * len(keys))
            self.conn.execute(
                f"INSERT INTO nodes({', '.join(keys)}) VALUES({q})",
                tuple(node[k] for k in keys),
            )
            node_id = int(self.conn.execute("SELECT last_insert_rowid()").fetchone()[0])

        # Sync FTS
        self.sync_fts(node_id)
        return node_id

    def sync_fts(self, node_id: int):
        row = self.conn.execute("SELECT id, path, symbol, shallow_summary, shallow_keywords, deep_summary FROM nodes WHERE id=?", (node_id,)).fetchone()
        if not row:
            return
        # Remove previous
        self.conn.execute("DELETE FROM fts_nodes WHERE rowid=?", (node_id,))
        self.conn.execute(
            "INSERT INTO fts_nodes(rowid, path, symbol, shallow_summary, shallow_keywords, deep_summary) VALUES(?,?,?,?,?,?)",
            (
                node_id,
                row["path"],
                row["symbol"] or "",
                row["shallow_summary"] or "",
                row["shallow_keywords"] or "",
                row["deep_summary"] or "",
            ),
        )

    def delete_nodes_under_path(self, repo_path_prefix: str):
        # Delete nodes whose path startswith prefix (including children)
        like = repo_path_prefix + "%"
        ids = [int(r["id"]) for r in self.conn.execute("SELECT id FROM nodes WHERE path LIKE ?", (like,)).fetchall()]
        for nid in ids:
            self.conn.execute("DELETE FROM fts_nodes WHERE rowid=?", (nid,))
        self.conn.execute("DELETE FROM nodes WHERE path LIKE ?", (like,))

    def clear_edges_for_src(self, src_id: int, kind: Optional[str] = None):
        if kind:
            self.conn.execute("DELETE FROM edges WHERE src_id=? AND kind=?", (src_id, kind))
        else:
            self.conn.execute("DELETE FROM edges WHERE src_id=?", (src_id,))

    def add_edge(self, src_id: int, dst_id: int, kind: str, meta: Optional[dict] = None):
        self.conn.execute(
            "INSERT OR IGNORE INTO edges(src_id, dst_id, kind, meta_json) VALUES(?,?,?,?)",
            (src_id, dst_id, kind, json.dumps(meta or {})),
        )

    def search(self, query: str, k: int = 20, kind_filter: Optional[str] = None, path_prefix: Optional[str] = None) -> List[sqlite3.Row]:
        # Basic FTS query; wrap simple strings in quotes to avoid syntax issues
        q = query.strip()
        if not q:
            return []
        # If user didn't include operators, quote it
        if not re.search(r'["*:\(\)\\]| AND | OR | NOT ', q, flags=re.I):
            q = f'"{q}"'
        sql = """
        SELECT n.*, bm25(fts_nodes) AS score
        FROM fts_nodes
        JOIN nodes n ON n.id = fts_nodes.rowid
        WHERE fts_nodes MATCH ?
        """
        params: List[Any] = [q]
        if kind_filter:
            sql += " AND n.kind=?"
            params.append(kind_filter)
        if path_prefix:
            sql += " AND n.path LIKE ?"
            params.append(path_prefix.rstrip("/") + "%")
        sql += " ORDER BY score LIMIT ?"
        params.append(k)
        try:
            return list(self.conn.execute(sql, params).fetchall())
        except sqlite3.OperationalError as e:
            msg = str(e).lower()
            if "fts5" not in msg or "syntax" not in msg:
                raise
            safe = query.replace('"', " ").strip()
            if not safe:
                return []
            params[0] = f'"{safe}"'
            return list(self.conn.execute(sql, params).fetchall())

    def get_node(self, node_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()

    def neighbors(self, node_id: int, kind: str, direction: str, depth: int) -> List[Tuple[int,int,str]]:
        # BFS returning (src_id, dst_id, kind) traversed edges in the requested direction
        # direction: out|in
        visited = set([node_id])
        frontier = [node_id]
        edges_out: List[Tuple[int,int,str]] = []
        for _ in range(depth):
            new_frontier = []
            for nid in frontier:
                if direction == "out":
                    rows = self.conn.execute("SELECT src_id, dst_id, kind FROM edges WHERE src_id=? AND kind=?", (nid, kind)).fetchall()
                    for r in rows:
                        dst = int(r["dst_id"])
                        edges_out.append((int(r["src_id"]), dst, str(r["kind"])))
                        if dst not in visited:
                            visited.add(dst)
                            new_frontier.append(dst)
                else:
                    rows = self.conn.execute("SELECT src_id, dst_id, kind FROM edges WHERE dst_id=? AND kind=?", (nid, kind)).fetchall()
                    for r in rows:
                        src = int(r["src_id"])
                        edges_out.append((src, int(r["dst_id"]), str(r["kind"])))
                        if src not in visited:
                            visited.add(src)
                            new_frontier.append(src)
            frontier = new_frontier
            if not frontier:
                break
        return edges_out

def _preserve_deep_if_unchanged(db: RPGDB, node: Dict[str, Any], prompt_ver: str) -> Dict[str, Any]:
    kind = node.get("kind")
    path = node.get("path")
    symbol = _safe_symbol(node.get("symbol"))
    row = db.conn.execute(
        "SELECT code_hash, prompt_ver FROM nodes WHERE kind=? AND path=? AND COALESCE(symbol,'')=?",
        (kind, path, symbol),
    ).fetchone()
    if row and str(row["code_hash"]) == str(node.get("code_hash")) and str(row["prompt_ver"]) == str(prompt_ver):
        node.pop("deep_summary", None)
        node.pop("deep_updated_at", None)
        node.pop("model_id", None)
    return node

def _db_has_nodes(db: RPGDB) -> bool:
    row = db.conn.execute("SELECT 1 FROM nodes LIMIT 1").fetchone()
    return row is not None

# -------------------------
# Indexing helpers
# -------------------------

def guess_lang(path: Path) -> str:
    suf = path.suffix.lower()
    if suf == ".py":
        return "python"
    if suf in (".js", ".jsx", ".ts", ".tsx"):
        return "javascript"
    if suf in (".c", ".h", ".cc", ".cpp", ".hpp"):
        return "cpp"
    if suf == ".java":
        return "java"
    if suf == ".go":
        return "go"
    if suf == ".rs":
        return "rust"
    if suf in (".md",):
        return "markdown"
    if suf in (".toml", ".yaml", ".yml", ".json"):
        return "config"
    return "text"

def should_index_file(p: Path, exts: set) -> bool:
    if not p.is_file():
        return False
    return p.suffix.lower() in exts

def iter_repo_files(repo: Path, ignore_dirs: set, exts: set) -> Iterable[Path]:
    for root, dirs, files in os.walk(repo):
        root_p = Path(root)
        # prune
        dirs[:] = [d for d in dirs if d not in ignore_dirs]
        for fn in files:
            fp = root_p / fn
            if should_index_file(fp, exts):
                yield fp

def relpath(repo: Path, p: Path) -> str:
    return str(p.relative_to(repo)).replace("\\", "/")

def dir_relpath(repo: Path, d: Path) -> str:
    rp = relpath(repo, d)
    if rp == ".":
        return ""  # root
    if not rp.endswith("/"):
        rp += "/"
    return rp

def extract_shallow_python(file_path: Path) -> Tuple[str, str, List[Dict[str, Any]], List[Tuple[str, Optional[str], int, int]]]:
    """
    Returns:
      shallow_summary, keywords, nodes (class/function), imports (module, rel_path, startline, endline)
    """
    txt = file_path.read_text(errors="ignore")
    try:
        tree = ast.parse(txt)
    except Exception:
        return ("", "", [], [])
    mod_doc = ast.get_docstring(tree) or ""
    funcs: List[str] = []
    clss: List[str] = []
    nodes: List[Dict[str, Any]] = []

    # imports
    imports: List[Tuple[str, Optional[str], int, int]] = []

    def fn_sig(n: ast.FunctionDef) -> str:
        try:
            args = []
            for a in n.args.args:
                args.append(a.arg)
            if n.args.vararg:
                args.append("*" + n.args.vararg.arg)
            for a in n.args.kwonlyargs:
                args.append(a.arg)
            if n.args.kwarg:
                args.append("**" + n.args.kwarg.arg)
            return f"{n.name}({', '.join(args)})"
        except Exception:
            return n.name + "(...)"

    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imports.append((alias.name, None, getattr(node, "lineno", 1), getattr(node, "end_lineno", getattr(node, "lineno", 1))))
            else:
                mod = node.module or ""
                # Represent relative level too
                level = getattr(node, "level", 0) or 0
                rel = "." * level + mod
                imports.append((rel, None, getattr(node, "lineno", 1), getattr(node, "end_lineno", getattr(node, "lineno", 1))))
        elif isinstance(node, ast.FunctionDef):
            funcs.append(node.name)
            doc = ast.get_docstring(node) or ""
            nodes.append({
                "kind": "function",
                "symbol": node.name,
                "span_start": getattr(node, "lineno", None),
                "span_end": getattr(node, "end_lineno", getattr(node, "lineno", None)),
                "shallow_summary": (doc.splitlines()[0] if doc else f"Python function {fn_sig(node)}"),
            })
        elif isinstance(node, ast.ClassDef):
            clss.append(node.name)
            cdoc = ast.get_docstring(node) or ""
            nodes.append({
                "kind": "class",
                "symbol": node.name,
                "span_start": getattr(node, "lineno", None),
                "span_end": getattr(node, "end_lineno", getattr(node, "lineno", None)),
                "shallow_summary": (cdoc.splitlines()[0] if cdoc else f"Python class {node.name}"),
            })
            # methods
            for sub in node.body:
                if isinstance(sub, ast.FunctionDef):
                    mdoc = ast.get_docstring(sub) or ""
                    nodes.append({
                        "kind": "function",
                        "symbol": f"{node.name}.{sub.name}",
                        "span_start": getattr(sub, "lineno", None),
                        "span_end": getattr(sub, "end_lineno", getattr(sub, "lineno", None)),
                        "shallow_summary": (mdoc.splitlines()[0] if mdoc else f"Method {node.name}.{fn_sig(sub)}"),
                    })

    # shallow summary: docstring first line + symbols
    first = (mod_doc.splitlines()[0] if mod_doc else "").strip()
    if not first:
        first = f"Python module at {file_path.name}"
    parts = [first]
    if clss:
        parts.append("Classes: " + ", ".join(clss[:8]) + ("..." if len(clss) > 8 else ""))
    if funcs:
        parts.append("Functions: " + ", ".join(funcs[:10]) + ("..." if len(funcs) > 10 else ""))
    shallow = " | ".join(parts)

    # keywords: identifiers + a few doc words
    kw = set()
    for n in (clss + funcs):
        for tok in re.split(r"[^A-Za-z0-9_]+", n):
            if tok:
                kw.add(tok.lower())
    for w in re.findall(r"[A-Za-z]{3,}", mod_doc.lower())[:25]:
        kw.add(w)
    keywords = ", ".join(sorted(list(kw))[:30])

    return shallow, keywords, nodes, imports

def extract_shallow_generic(file_path: Path) -> Tuple[str, str, List[str]]:
    head = read_text_head(file_path, max_lines=60, max_chars=6000)
    # take initial comment block or first non-empty lines
    lines = [l.rstrip() for l in head.splitlines()]
    comment_lines: List[str] = []
    for l in lines:
        s = l.strip()
        if not s:
            if comment_lines:
                break
            continue
        if s.startswith(("#", "//", "/*", "*", "--")):
            comment_lines.append(re.sub(r"^(\#|//|\*|/\*|\*/|--)\s*", "", s).strip())
            if len(comment_lines) >= 6:
                break
        else:
            break
    summary = " ".join(comment_lines).strip()
    if not summary:
        summary = f"File at {file_path.name}"
    # keywords: from filename and top comment words
    kw = set()
    for tok in re.split(r"[^A-Za-z0-9_]+", file_path.stem):
        if tok:
            kw.add(tok.lower())
    for w in re.findall(r"[A-Za-z]{3,}", summary.lower())[:25]:
        kw.add(w)
    keywords = ", ".join(sorted(list(kw))[:30])
    return summary, keywords, comment_lines

def resolve_python_import(repo: Path, file_dir: Path, imp: str) -> Optional[Path]:
    """
    Best-effort resolve of python imports to a file path under repo.
    imp can be like:
      - "os" (absolute)
      - ".utils" (relative)
      - "..core" (relative)
    """
    if not imp:
        return None
    # Relative
    if imp.startswith("."):
        m = re.match(r"^(\.+)(.*)$", imp)
        if not m:
            return None
        dots = len(m.group(1))
        mod = m.group(2).lstrip(".")
        base = file_dir
        for _ in range(dots - 1):
            base = base.parent
        if mod:
            parts = mod.split(".")
            cand = base.joinpath(*parts)
        else:
            cand = base
        # try module.py and module/__init__.py
        for p in (cand.with_suffix(".py"), cand / "__init__.py"):
            if p.exists() and p.is_file() and repo in p.parents:
                return p
        return None
    # Absolute: try <repo>/<imp>.py or <repo>/<imp>/__init__.py
    parts = imp.split(".")
    cand = repo.joinpath(*parts)
    for p in (cand.with_suffix(".py"), cand / "__init__.py"):
        if p.exists() and p.is_file():
            return p
    return None

JS_IMPORT_RE = re.compile(r"""(?:import\s+.*?\s+from\s+|import\s*\(\s*|require\s*\()\s*['"]([^'"]+)['"]""")

def resolve_js_import(repo: Path, file_dir: Path, target: str) -> Optional[Path]:
    if not target or not target.startswith((".", "/")):
        return None
    cand = (file_dir / target).resolve()
    # Normalize to repo
    try:
        cand.relative_to(repo.resolve())
    except Exception:
        return None
    # Try common extensions
    if cand.is_file():
        return cand
    for ext in (".js", ".jsx", ".ts", ".tsx", ".json"):
        p = Path(str(cand) + ext)
        if p.exists() and p.is_file():
            return p
    # index files
    for ext in (".js", ".jsx", ".ts", ".tsx"):
        p = cand / ("index" + ext)
        if p.exists() and p.is_file():
            return p
    return None

def parse_js_deps(repo: Path, file_path: Path) -> List[Path]:
    head = read_text_head(file_path, max_lines=200, max_chars=15000)
    deps: List[Path] = []
    for m in JS_IMPORT_RE.finditer(head):
        target = m.group(1)
        rp = resolve_js_import(repo, file_path.parent, target)
        if rp:
            deps.append(rp)
    return deps

def infer_dir_summary(child_summaries: List[str], dir_name: str) -> str:
    # cheap aggregation
    s = [c for c in child_summaries if c]
    s = s[:12]
    if not s:
        return f"Directory {dir_name}"
    joined = " ".join(s)
    # compress by taking first ~240 chars
    joined = re.sub(r"\s+", " ", joined).strip()
    return (joined[:240] + ("..." if len(joined) > 240 else ""))

# -------------------------
# Build / Update
# -------------------------

@dataclasses.dataclass
class BuildConfig:
    repo: Path
    db_path: Path
    ignore_dirs: set
    exts: set
    prompt_ver: str
    model_id: str

def ensure_db_path(repo: Path, db_path: Optional[Path]) -> Path:
    if db_path:
        return db_path
    return repo / ".rpg" / "index.sqlite"

def ensure_rpg_dir(repo: Path):
    d = repo / ".rpg"
    d.mkdir(parents=True, exist_ok=True)

def git_head(repo: Path) -> Optional[str]:
    try:
        out = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], stderr=subprocess.DEVNULL).decode().strip()
        return out
    except Exception:
        return None

def _parse_name_status_z(data: bytes) -> List[Tuple[str, str]]:
    if not data:
        return []
    parts = data.decode(errors="ignore").split("\0")
    changes: List[Tuple[str, str]] = []
    i = 0
    while i < len(parts):
        st = parts[i]
        if not st:
            break
        i += 1
        if st.startswith(("R", "C")):
            if i + 1 >= len(parts):
                break
            old = parts[i]
            new = parts[i + 1]
            i += 2
            if old:
                changes.append(("D", old))
            if new:
                changes.append(("A", new))
        else:
            if i >= len(parts):
                break
            path = parts[i]
            i += 1
            if path:
                changes.append((st, path))
    return changes

def git_changed_files(repo: Path, base: str, head: str) -> List[Tuple[str, str]]:
    """
    Return list of (status, path) for changes between base..head.
    status is one of A/M/D/R etc (best-effort).
    """
    try:
        out = subprocess.check_output(["git", "-C", str(repo), "diff", "--name-status", "-z", f"{base}..{head}"])
    except Exception:
        return []
    return _parse_name_status_z(out)

def git_worktree_changes(repo: Path) -> List[Tuple[str, str]]:
    changes: List[Tuple[str, str]] = []
    try:
        out = subprocess.check_output(["git", "-C", str(repo), "diff", "--name-status", "-z"])
        changes.extend(_parse_name_status_z(out))
    except Exception:
        pass
    try:
        out = subprocess.check_output(["git", "-C", str(repo), "diff", "--cached", "--name-status", "-z"])
        changes.extend(_parse_name_status_z(out))
    except Exception:
        pass
    try:
        out = subprocess.check_output(["git", "-C", str(repo), "ls-files", "--others", "--exclude-standard", "-z"])
        parts = out.decode(errors="ignore").split("\0")
        for p in parts:
            if p:
                changes.append(("A", p))
    except Exception:
        pass
    return changes

def merge_changes(base: List[Tuple[str, str]], overlay: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    by_path: Dict[str, str] = {}
    order: List[str] = []

    def add(st: str, p: str):
        if p in by_path:
            by_path[p] = st
            return
        by_path[p] = st
        order.append(p)

    for st, p in base:
        add(st, p)
    for st, p in overlay:
        add(st, p)
    return [(by_path[p], p) for p in order]

def build_full(cfg: BuildConfig):
    ensure_rpg_dir(cfg.repo)
    cfg.db_path.parent.mkdir(parents=True, exist_ok=True)

    db = RPGDB(cfg.db_path)
    db.init_schema()
    db.set_meta("repo_root", str(cfg.repo.resolve()))
    db.set_meta("prompt_ver", cfg.prompt_ver)
    db.set_meta("model_id", cfg.model_id)
    db.set_meta("built_at", utcnow_iso())

    head = git_head(cfg.repo)
    if head:
        db.set_meta("git_head", head)

    # Reset edges to avoid stale links
    db.conn.execute("DELETE FROM edges")
    # Track nodes seen in this build to prune stale nodes afterward
    db.conn.execute("CREATE TEMP TABLE IF NOT EXISTS seen_nodes(kind TEXT NOT NULL, path TEXT NOT NULL, symbol TEXT NOT NULL, PRIMARY KEY(kind,path,symbol))")
    db.conn.execute("DELETE FROM seen_nodes")

    def mark_seen(kind: str, path: str, symbol: Optional[str]):
        db.conn.execute(
            "INSERT OR IGNORE INTO seen_nodes(kind, path, symbol) VALUES(?,?,?)",
            (kind, path, _safe_symbol(symbol)),
        )

    # Index dirs and files
    # 1) Create dir nodes (including root and any dir encountered)
    dir_nodes: Dict[str, int] = {}
    def upsert_dir(dir_rel: str) -> int:
        if dir_rel in dir_nodes:
            return dir_nodes[dir_rel]
        p = dir_rel
        if p and not p.endswith("/"):
            p += "/"
        node = {
            "kind": "dir",
            "path": p,
            "symbol": None,
            "lang": None,
            "span_start": None,
            "span_end": None,
            "shallow_summary": None,
            "shallow_keywords": None,
            "deep_summary": None,
            "deep_updated_at": None,
            "code_hash": sha1_bytes(p.encode()),
            "prompt_ver": cfg.prompt_ver,
            "model_id": None,
            "meta_json": json.dumps({}),
        }
        node = _preserve_deep_if_unchanged(db, node, cfg.prompt_ver)
        nid = db.upsert_node(node)
        mark_seen(node["kind"], node["path"], node.get("symbol"))
        dir_nodes[p] = nid
        return nid

    upsert_dir("")  # root

    # 2) Upsert files and python symbols
    file_id_by_rel: Dict[str, int] = {}
    children_summaries_by_dir: Dict[str, List[str]] = {}

    for fp in iter_repo_files(cfg.repo, cfg.ignore_dirs, cfg.exts):
        rel = relpath(cfg.repo, fp)
        lang = guess_lang(fp)
        code_hash = file_sha1(fp)
        shallow = ""
        keywords = ""
        child_nodes: List[Dict[str, Any]] = []
        py_imports: List[Tuple[str, Optional[str], int, int]] = []
        if lang == "python":
            shallow, keywords, child_nodes, py_imports = extract_shallow_python(fp)
        else:
            shallow, keywords, _ = extract_shallow_generic(fp)

        file_node = {
            "kind": "file",
            "path": rel,
            "symbol": None,
            "lang": lang,
            "span_start": 1,
            "span_end": None,
            "shallow_summary": shallow,
            "shallow_keywords": keywords,
            "deep_summary": None,
            "deep_updated_at": None,
            "code_hash": code_hash,
            "prompt_ver": cfg.prompt_ver,
            "model_id": None,
            "meta_json": json.dumps({"size": fp.stat().st_size}),
        }
        file_node = _preserve_deep_if_unchanged(db, file_node, cfg.prompt_ver)
        file_id = db.upsert_node(file_node)
        mark_seen(file_node["kind"], file_node["path"], file_node.get("symbol"))
        file_id_by_rel[rel] = file_id

        # Ensure dir nodes up the chain and feature edges
        d = fp.parent
        while True:
            dr = dir_relpath(cfg.repo, d)
            did = upsert_dir(dr)
            # dir -> file edge for immediate dir only
            if dir_relpath(cfg.repo, fp.parent) == dr:
                db.add_edge(did, file_id, "feature", {"rel": rel})
                children_summaries_by_dir.setdefault(dr, []).append(shallow)
            if d == cfg.repo:
                break
            d = d.parent

        # Create python class/function nodes and feature edges file->child
        if lang == "python":
            for cn in child_nodes:
                kind = cn["kind"]
                sym = cn["symbol"]
                ss = cn.get("shallow_summary") or ""
                # hash based on file + symbol range (cheap)
                span_s = cn.get("span_start")
                span_e = cn.get("span_end")
                h = sha1_bytes((code_hash + "|" + str(sym) + "|" + str(span_s) + "|" + str(span_e)).encode())
                n = {
                    "kind": kind,
                    "path": rel,
                    "symbol": sym,
                    "lang": "python",
                    "span_start": span_s,
                    "span_end": span_e,
                    "shallow_summary": ss,
                    "shallow_keywords": "",  # later: derive from sym + doc
                    "deep_summary": None,
                    "deep_updated_at": None,
                    "code_hash": h,
                    "prompt_ver": cfg.prompt_ver,
                    "model_id": None,
                    "meta_json": json.dumps({}),
                }
                n = _preserve_deep_if_unchanged(db, n, cfg.prompt_ver)
                cid = db.upsert_node(n)
                mark_seen(n["kind"], n["path"], n.get("symbol"))
                db.add_edge(file_id, cid, "feature", {"owner": rel})

    # 3) Dir summaries (shallow) batch: aggregate child summaries
    for dr, did in dir_nodes.items():
        if dr == "":
            dir_name = cfg.repo.name
        else:
            dir_name = dr.rstrip("/").split("/")[-1]
        agg = infer_dir_summary(children_summaries_by_dir.get(dr, []), dir_name)
        db.conn.execute("UPDATE nodes SET shallow_summary=? WHERE id=?", (agg, did))
        db.sync_fts(did)

    # 4) Dependency edges (best-effort) after file ids exist
    for rel, fid in file_id_by_rel.items():
        fp = cfg.repo / rel
        lang = guess_lang(fp)
        if lang == "python":
            # parse imports again (cheap: from ast)
            try:
                txt = fp.read_text(errors="ignore")
                tree = ast.parse(txt)
            except Exception:
                continue
            deps: List[Path] = []
            for node in tree.body:
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        rp = resolve_python_import(cfg.repo, fp.parent, alias.name)
                        if rp:
                            deps.append(rp)
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    level = getattr(node, "level", 0) or 0
                    imp = "." * level + mod
                    rp = resolve_python_import(cfg.repo, fp.parent, imp)
                    if rp:
                        deps.append(rp)
            for dp in deps:
                drel = relpath(cfg.repo, dp)
                dst = file_id_by_rel.get(drel)
                if dst:
                    db.add_edge(fid, dst, "dep", {"via": "import"})
        elif lang == "javascript":
            for dp in parse_js_deps(cfg.repo, fp):
                drel = relpath(cfg.repo, dp)
                dst = file_id_by_rel.get(drel)
                if dst:
                    db.add_edge(fid, dst, "dep", {"via": "import"})
        else:
            continue

    # Prune stale nodes not seen in this build
    db.conn.execute("""
        DELETE FROM nodes
        WHERE NOT EXISTS (
            SELECT 1 FROM seen_nodes s
            WHERE s.kind = nodes.kind
              AND s.path = nodes.path
              AND s.symbol = COALESCE(nodes.symbol,'')
        )
    """)
    db.conn.execute("DELETE FROM fts_nodes WHERE rowid NOT IN (SELECT id FROM nodes)")

    db.conn.commit()
    db.close()

def reindex_file(cfg: BuildConfig, db: RPGDB, rel: str):
    fp = cfg.repo / rel
    if not fp.exists() or not fp.is_file():
        return
    lang = guess_lang(fp)
    code_hash = file_sha1(fp)

    shallow = ""
    keywords = ""
    child_nodes: List[Dict[str, Any]] = []
    if lang == "python":
        shallow, keywords, child_nodes, _ = extract_shallow_python(fp)
        if not shallow and not keywords and not child_nodes:
            # Fallback if Python parse failed
            shallow, keywords, _ = extract_shallow_generic(fp)
            child_nodes = []
    else:
        shallow, keywords, _ = extract_shallow_generic(fp)

    # Delete existing nodes for this file path (file + python symbols)
    # Nodes store path=rel for file and for children; so delete nodes where path == rel (exact)
    ids = [int(r["id"]) for r in db.conn.execute("SELECT id FROM nodes WHERE path=?", (rel,)).fetchall()]
    for nid in ids:
        db.conn.execute("DELETE FROM fts_nodes WHERE rowid=?", (nid,))
    db.conn.execute("DELETE FROM nodes WHERE path=?", (rel,))

    file_node = {
        "kind": "file",
        "path": rel,
        "symbol": None,
        "lang": lang,
        "span_start": 1,
        "span_end": None,
        "shallow_summary": shallow,
        "shallow_keywords": keywords,
        "deep_summary": None,            # keep deep only on demand
        "deep_updated_at": None,
        "code_hash": code_hash,
        "prompt_ver": cfg.prompt_ver,
        "model_id": None,
        "meta_json": json.dumps({"size": fp.stat().st_size}),
    }
    file_id = db.upsert_node(file_node)

    # Ensure dir nodes and feature edge for immediate parent
    # (Dir nodes might exist; update if missing)
    dir_nodes: Dict[str,int] = {}
    for row in db.conn.execute("SELECT id, path FROM nodes WHERE kind='dir'").fetchall():
        dir_nodes[str(row["path"])] = int(row["id"])

    def upsert_dir(dr: str) -> int:
        p = dr
        if p and not p.endswith("/"):
            p += "/"
        if p in dir_nodes:
            return dir_nodes[p]
        node = {
            "kind": "dir",
            "path": p,
            "symbol": None,
            "lang": None,
            "span_start": None,
            "span_end": None,
            "shallow_summary": None,
            "shallow_keywords": None,
            "deep_summary": None,
            "deep_updated_at": None,
            "code_hash": sha1_bytes(p.encode()),
            "prompt_ver": cfg.prompt_ver,
            "model_id": None,
            "meta_json": json.dumps({}),
        }
        nid = db.upsert_node(node)
        dir_nodes[p] = nid
        return nid

    parent_dr = dir_relpath(cfg.repo, fp.parent)
    did = upsert_dir(parent_dr)
    db.add_edge(did, file_id, "feature", {"rel": rel})

    # python child nodes
    if lang == "python":
        for cn in child_nodes:
            kind = cn["kind"]
            sym = cn["symbol"]
            ss = cn.get("shallow_summary") or ""
            span_s = cn.get("span_start")
            span_e = cn.get("span_end")
            h = sha1_bytes((code_hash + "|" + str(sym) + "|" + str(span_s) + "|" + str(span_e)).encode())
            n = {
                "kind": kind,
                "path": rel,
                "symbol": sym,
                "lang": "python",
                "span_start": span_s,
                "span_end": span_e,
                "shallow_summary": ss,
                "shallow_keywords": "",
                "deep_summary": None,
                "deep_updated_at": None,
                "code_hash": h,
                "prompt_ver": cfg.prompt_ver,
                "model_id": None,
                "meta_json": json.dumps({}),
            }
            cid = db.upsert_node(n)
            db.add_edge(file_id, cid, "feature", {"owner": rel})

    # Dep edges for this file: clear and re-add
    db.clear_edges_for_src(file_id, kind="dep")

    if lang == "python":
        try:
            txt = fp.read_text(errors="ignore")
            tree = ast.parse(txt)
        except Exception:
            return
        deps: List[Path] = []
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    rp = resolve_python_import(cfg.repo, fp.parent, alias.name)
                    if rp:
                        deps.append(rp)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                level = getattr(node, "level", 0) or 0
                imp = "." * level + mod
                rp = resolve_python_import(cfg.repo, fp.parent, imp)
                if rp:
                    deps.append(rp)
        for dp in deps:
            drel = relpath(cfg.repo, dp)
            row = db.conn.execute("SELECT id FROM nodes WHERE kind='file' AND path=?", (drel,)).fetchone()
            if row:
                db.add_edge(file_id, int(row["id"]), "dep", {"via": "import"})
    elif lang == "javascript":
        for dp in parse_js_deps(cfg.repo, fp):
            drel = relpath(cfg.repo, dp)
            row = db.conn.execute("SELECT id FROM nodes WHERE kind='file' AND path=?", (drel,)).fetchone()
            if row:
                db.add_edge(file_id, int(row["id"]), "dep", {"via": "import"})

def update_incremental(cfg: BuildConfig, base_ref: Optional[str], head_ref: Optional[str], commits_only: bool = False):
    ensure_rpg_dir(cfg.repo)
    db = RPGDB(cfg.db_path)
    db.init_schema()

    base = base_ref or db.get_meta("git_head")
    head = head_ref or git_head(cfg.repo)
    if not base or not head:
        print("No git base/head found. Falling back to full rebuild.")
        db.close()
        build_full(cfg)
        return

    commit_changes = git_changed_files(cfg.repo, base, head)
    worktree_changes: List[Tuple[str, str]] = []
    if not commits_only:
        worktree_changes = git_worktree_changes(cfg.repo)
    changes = merge_changes(commit_changes, worktree_changes)
    if not changes:
        print("No changes detected.")
        db.set_meta("git_head", head)
        db.set_meta("updated_at", utcnow_iso())
        db.conn.commit()
        db.close()
        return

    # Apply changes
    for st, p in changes:
        if p.startswith(".rpg/") or p.startswith(".git/"):
            continue
        fp = cfg.repo / p
        if st.startswith("D"):
            # delete nodes for exact path
            ids = [int(r["id"]) for r in db.conn.execute("SELECT id FROM nodes WHERE path=?", (p,)).fetchall()]
            for nid in ids:
                db.conn.execute("DELETE FROM fts_nodes WHERE rowid=?", (nid,))
            db.conn.execute("DELETE FROM nodes WHERE path=?", (p,))
        else:
            # add/modify
            if fp.exists() and should_index_file(fp, cfg.exts):
                reindex_file(cfg, db, p)

    # Update dir summaries for touched directories (cheap: recompute from children file summaries)
    touched_dirs = set()
    for st, p in changes:
        d = str(Path(p).parent).replace("\\", "/")
        if d == ".":
            touched_dirs.add("")
        else:
            if not d.endswith("/"):
                d += "/"
            touched_dirs.add(d)

    for dr in touched_dirs:
        # list child files
        rows = db.conn.execute("""
            SELECT n.shallow_summary
            FROM edges e
            JOIN nodes d ON d.id=e.src_id
            JOIN nodes n ON n.id=e.dst_id
            WHERE e.kind='feature' AND d.kind='dir' AND d.path=? AND n.kind='file'
        """, (dr,)).fetchall()
        child_sums = [str(r["shallow_summary"] or "") for r in rows]
        name = cfg.repo.name if dr == "" else dr.rstrip("/").split("/")[-1]
        agg = infer_dir_summary(child_sums, name)
        row = db.conn.execute("SELECT id FROM nodes WHERE kind='dir' AND path=?", (dr,)).fetchone()
        if row:
            did = int(row["id"])
            db.conn.execute("UPDATE nodes SET shallow_summary=? WHERE id=?", (agg, did))
            db.sync_fts(did)

    db.set_meta("git_head", head)
    db.set_meta("updated_at", utcnow_iso())
    db.conn.commit()
    db.close()
    summary = f"Updated index from {base[:8]}..{head[:8]} with {len(changes)} file change(s)."
    if not commits_only:
        summary += f" (commits: {len(commit_changes)}, worktree: {len(worktree_changes)})"
    print(summary)

# -------------------------
# Deep summary helpers
# -------------------------

DEEP_TEMPLATE = {
  "purpose": "One sentence of what this node does.",
  "inputs_outputs": "Key inputs/outputs and meaning.",
  "side_effects": "I/O, global state, network, db, etc.",
  "error_cases": "Exceptions / failure modes / edge cases.",
  "key_steps": ["Step 1", "Step 2", "Step 3"],
  "direct_deps": ["Important calls / modules / files"]
}

def deep_prompt_for_node(repo: Path, node: sqlite3.Row, context_lines: int = 180) -> str:
    path = str(node["path"])
    kind = str(node["kind"])
    symbol = (node["symbol"] or "")
    span_s = node["span_start"]
    span_e = node["span_end"]
    abs_path = repo / path
    code = ""
    if abs_path.exists() and abs_path.is_file():
        lines = abs_path.read_text(errors="ignore").splitlines()
        if kind in ("function", "class") and span_s:
            s = max(1, int(span_s) - 1)
            e = int(span_e) if span_e else min(len(lines), s + context_lines)
            snippet = lines[s-1:e]
        else:
            snippet = lines[:min(len(lines), context_lines)]
        code = "\n".join(snippet)
    return (
        "You are writing a DEEP summary for a code index.\n"
        f"Node: kind={kind} path={path} symbol={symbol}\n"
        "Return STRICT JSON matching this schema (no markdown):\n"
        + json.dumps(DEEP_TEMPLATE, indent=2)
        + "\n\nCODE SNIPPET:\n"
        + code
    )

def needs_deep(node: sqlite3.Row, prompt_ver: str) -> bool:
    if (node["deep_summary"] or "").strip() == "":
        return True
    if (node["prompt_ver"] or "") != prompt_ver:
        return True
    return False

# -------------------------
# CLI
# -------------------------

def load_cfg(args) -> BuildConfig:
    repo = Path(args.repo).resolve()
    ensure_rpg_dir(repo)
    db_path = ensure_db_path(repo, Path(args.db) if getattr(args, "db", None) else None)
    return BuildConfig(
        repo=repo,
        db_path=db_path,
        ignore_dirs=set(DEFAULT_IGNORE_DIRS) | set(getattr(args, "ignore", []) or []),
        exts=set(DEFAULT_EXTS) if not getattr(args, "exts", None) else set(args.exts),
        prompt_ver=getattr(args, "prompt_ver", DEFAULT_PROMPT_VER),
        model_id=getattr(args, "model_id", ""),
    )

def cmd_build(args):
    cfg = load_cfg(args)
    build_full(cfg)
    print(f"Built index: {cfg.db_path}")

def cmd_search(args):
    cfg = load_cfg(args)
    db = RPGDB(cfg.db_path)
    db.init_schema()
    if not _db_has_nodes(db):
        print("Index is empty. Run: tools/rpg build")
        db.close()
        return
    try:
        rows = db.search(args.query, k=args.k, kind_filter=args.kind, path_prefix=args.path_prefix)
    except sqlite3.OperationalError:
        print('FTS query syntax error. Try quoting your query like "..."')
        db.close()
        return
    if args.json:
        out = []
        for r in rows:
            out.append({k: r[k] for k in r.keys()})
        print(json.dumps(out, indent=2))
    else:
        for r in rows:
            nid = r["id"]
            kind = r["kind"]
            path = r["path"]
            sym = r["symbol"] or ""
            summ = (r["deep_summary"] or r["shallow_summary"] or "").replace("\n", " ")
            summ = (summ[:140] + "...") if len(summ) > 140 else summ
            print(f"[{nid:6d}] {kind:8s} {path} {sym}".rstrip())
            if summ:
                print(f"         {summ}")
    db.close()

def _read_lines(repo: Path, rel: str) -> List[str]:
    p = repo / rel
    if not p.exists():
        return []
    try:
        return p.read_text(errors="ignore").splitlines()
    except Exception:
        return []

def cmd_fetch(args):
    cfg = load_cfg(args)
    db = RPGDB(cfg.db_path)
    db.init_schema()
    if not _db_has_nodes(db):
        print("Index is empty. Run: tools/rpg build")
        db.close()
        return
    node = db.get_node(args.id)
    if not node:
        print("Node not found.")
        return
    rel = str(node["path"])
    lines = _read_lines(cfg.repo, rel)
    kind = str(node["kind"])
    sym = node["symbol"] or ""
    s = 1
    e = min(len(lines), args.context)
    if kind in ("function", "class") and node["span_start"]:
        s = max(1, int(node["span_start"]) - args.context//2)
        e = min(len(lines), (int(node["span_end"]) if node["span_end"] else int(node["span_start"]) + args.context//2))
    print(f"ID {node['id']} | {kind} | {rel}" + (f" | {sym}" if sym else ""))
    print(f"Hash: {node['code_hash']}  prompt_ver: {node['prompt_ver']}")
    if node["shallow_summary"]:
        print(f"Shallow: {node['shallow_summary']}")
    if node["deep_summary"]:
        print(f"Deep: {node['deep_summary'][:240]}" + ("..." if len(node["deep_summary"]) > 240 else ""))
    print("-" * 80)
    for i in range(s, e+1):
        print(f"{i:5d}: {lines[i-1]}")
    db.close()

def cmd_explore(args):
    cfg = load_cfg(args)
    db = RPGDB(cfg.db_path)
    db.init_schema()
    if not _db_has_nodes(db):
        print("Index is empty. Run: tools/rpg build")
        db.close()
        return
    node = db.get_node(args.id)
    if not node:
        print("Node not found.")
        return
    kind = args.edge_kind
    direction = args.direction
    edges = db.neighbors(args.id, kind=kind, direction=direction, depth=args.depth)
    if not edges:
        print("No edges found.")
        return
    # Print unique nodes encountered
    seen = set()
    print(f"Explore {kind} edges ({direction}, depth={args.depth}) from node {args.id}")
    for (src, dst, k) in edges:
        a = db.get_node(src)
        b = db.get_node(dst)
        if not a or not b:
            continue
        a_label = f"[{a['id']}] {a['kind']} {a['path']} {(a['symbol'] or '')}".rstrip()
        b_label = f"[{b['id']}] {b['kind']} {b['path']} {(b['symbol'] or '')}".rstrip()
        if (src, dst, k) not in seen:
            print(f"  {a_label}  --{k}-->  {b_label}")
            seen.add((src, dst, k))
    db.close()

def cmd_deep_prompt(args):
    cfg = load_cfg(args)
    db = RPGDB(cfg.db_path)
    db.init_schema()
    node = db.get_node(args.id)
    if not node:
        print("Node not found.")
        return
    print(deep_prompt_for_node(cfg.repo, node, context_lines=args.context))
    db.close()

def cmd_set_deep(args):
    cfg = load_cfg(args)
    db = RPGDB(cfg.db_path)
    db.init_schema()
    node = db.get_node(args.id)
    if not node:
        print("Node not found.")
        return

    if args.from_file:
        deep = Path(args.from_file).read_text(errors="ignore")
    else:
        deep = sys.stdin.read()
    deep = deep.strip()
    if not deep:
        print("Empty deep summary; nothing stored.")
        return

    # validate JSON if requested
    if args.validate_json:
        try:
            json.loads(deep)
        except Exception as e:
            print(f"Deep summary is not valid JSON: {e}")
            return

    db.conn.execute(
        "UPDATE nodes SET deep_summary=?, deep_updated_at=?, prompt_ver=?, model_id=? WHERE id=?",
        (deep, utcnow_iso(), cfg.prompt_ver, (args.model_id or cfg.model_id or None), args.id),
    )
    db.sync_fts(args.id)
    db.conn.commit()
    db.close()
    print(f"Stored deep summary for node {args.id}.")

def cmd_ensure_deep(args):
    cfg = load_cfg(args)
    db = RPGDB(cfg.db_path)
    db.init_schema()
    node = db.get_node(args.id)
    if not node:
        print("Node not found.")
        return

    if not needs_deep(node, cfg.prompt_ver):
        print("Deep summary already present and up-to-date.")
        return

    # Print prompt; optionally write to file
    prompt = deep_prompt_for_node(cfg.repo, node, context_lines=args.context)
    if args.out:
        Path(args.out).write_text(prompt)
        print(f"Wrote deep prompt to {args.out}")
    else:
        print(prompt)
    db.close()

def cmd_update(args):
    cfg = load_cfg(args)
    update_incremental(cfg, base_ref=args.base, head_ref=args.head, commits_only=args.commits_only)

def make_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="rpg", description="Local repo index (hybrid summaries)")

    p.add_argument("--repo", required=True, help="Repository root path")
    p.add_argument("--db", default=None, help="Path to SQLite db (default: <repo>/.rpg/index.sqlite)")
    p.add_argument("--prompt-ver", default=DEFAULT_PROMPT_VER, help="Deep prompt version tag")
    p.add_argument("--model-id", default="", help="Model identifier used for deep summaries (optional)")
    p.add_argument("--ignore", action="append", default=[], help="Extra dir name to ignore (repeatable)")
    p.add_argument("--exts", nargs="*", default=None, help="File extensions to index (space-separated)")

    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="Full build of the index")
    b.set_defaults(func=cmd_build)

    s = sub.add_parser("search", help="Search nodes (FTS over path/symbol/shallow/deep)")
    s.add_argument("query", help="FTS query; simple text is auto-quoted")
    s.add_argument("--k", type=int, default=20)
    s.add_argument("--kind", choices=["dir","file","class","function"], default=None)
    s.add_argument("--path-prefix", default=None, help="Limit to nodes under path prefix")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_search)

    f = sub.add_parser("fetch", help="Fetch a node and show code context")
    f.add_argument("id", type=int)
    f.add_argument("--context", type=int, default=180, help="Context lines")
    f.set_defaults(func=cmd_fetch)

    e = sub.add_parser("explore", help="Explore graph edges around a node")
    e.add_argument("id", type=int)
    e.add_argument("--edge-kind", choices=["feature","dep"], default="dep")
    e.add_argument("--direction", choices=["out","in"], default="out")
    e.add_argument("--depth", type=int, default=1)
    e.set_defaults(func=cmd_explore)

    dp = sub.add_parser("deep-prompt", help="Print a deep-summary prompt for a node (paste into Codex/LLM)")
    dp.add_argument("id", type=int)
    dp.add_argument("--context", type=int, default=220)
    dp.set_defaults(func=cmd_deep_prompt)

    ed = sub.add_parser("ensure-deep", help="If missing/stale, print deep prompt (or write to file)")
    ed.add_argument("id", type=int)
    ed.add_argument("--context", type=int, default=220)
    ed.add_argument("--out", default=None)
    ed.set_defaults(func=cmd_ensure_deep)

    sd = sub.add_parser("set-deep", help="Store deep summary for a node (read from stdin or --from-file)")
    sd.add_argument("id", type=int)
    sd.add_argument("--from-file", default=None, help="Read deep summary from file; otherwise read stdin")
    sd.add_argument("--validate-json", action="store_true", help="Require valid JSON")
    sd.add_argument("--model-id", default=None, help="Override model id")
    sd.set_defaults(func=cmd_set_deep)

    u = sub.add_parser("update", help="Incremental update using git diff (base..head)")
    u.add_argument("--base", default=None, help="Base git ref/commit (default: last indexed HEAD)")
    u.add_argument("--head", default=None, help="Head git ref/commit (default: current HEAD)")
    u.add_argument("--commits-only", action="store_true", help="Only use git commits (ignore working tree)")
    u.set_defaults(func=cmd_update)

    return p

def main(argv: Sequence[str]) -> int:
    parser = make_parser()
    args = parser.parse_args(argv)
    return args.func(args) or 0

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
