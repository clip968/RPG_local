# rpg_local (Hybrid repo index)

This is a small, local-first implementation of a "repo planning graph" index:
- Shallow summaries (batch, cheap) across the whole repo
- Deep summaries (on-demand, cached) for nodes you actually touch
- Persistent storage in SQLite + FTS5

## Quickstart

Unzip this folder somewhere, then:

```bash
# 1) Build index
./rpg.py --repo /path/to/your/repo build

# 2) Search
./rpg.py --repo /path/to/your/repo search "authentication" --k 15
./rpg.py --repo /path/to/your/repo search "token" --kind function

# 3) Fetch code
./rpg.py --repo /path/to/your/repo fetch 12345 --context 220

# 4) Explore deps or hierarchy
./rpg.py --repo /path/to/your/repo explore 12345 --edge-kind dep --direction out --depth 2
./rpg.py --repo /path/to/your/repo explore 12345 --edge-kind feature --direction out --depth 2

# 5) Deep summary workflow (on-demand)
./rpg.py --repo /path/to/your/repo ensure-deep 12345 > /tmp/deep_prompt.txt
# Paste /tmp/deep_prompt.txt into Codex (or any LLM), get back STRICT JSON, then store:
cat deep.json | ./rpg.py --repo /path/to/your/repo set-deep 12345 --validate-json

# 6) Incremental updates (commits + working tree)
./rpg.py --repo /path/to/your/repo update
# If you want commits only:
./rpg.py --repo /path/to/your/repo update --commits-only
```

## Notes

- Python: extracts function/class nodes and best-effort import dependency edges.
- JS/TS: best-effort relative import/require dependency edges (head-of-file scan).
- Other languages: currently indexed as files only (no function nodes yet).
- Ignore dirs and file extensions are configurable via CLI flags.
- Build prunes stale nodes/edges and preserves deep summaries when code_hash + prompt_ver are unchanged.

This is an MVP. Next steps typically:
- Add tree-sitter for more languages and better symbol ranges.
- Add embedding-based search + clustering to create semantic "feature" groups.
- Add git hook integration for auto-update.

## Tests

```bash
python3 -m unittest -v
```
