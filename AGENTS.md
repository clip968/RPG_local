## Repo navigation policy (must follow)

When locating code, understanding flows, or making changes:
- Do not start with manual grep/search.
- Use the local RPG index first.

Required workflow:
1) tools/rpg search "<keywords>" --k 30
2) tools/rpg fetch <id> --context 300
3) (Recommended) tools/rpg explore <id> --edge-kind dep --direction out --depth 2
   Use --direction in to find callers when needed.
4) After code changes: tools/rpg update

Hybrid summaries:
- Shallow summaries are built automatically by `tools/rpg build`.
- If a node is important and needs a deep summary:
  tools/rpg ensure-deep <id> > /tmp/deep_prompt.txt
  Paste the prompt to Codex, get STRICT JSON, save as deep.json
  cat deep.json | tools/rpg set-deep <id> --validate-json

## Mandatory step after any code changes

Before finishing a task that changes code:
1) run `tools/rpg update`
2) re-run at least one `tools/rpg search` and `tools/rpg fetch` to confirm affected areas
