#!/usr/bin/env bash
set -euo pipefail

REPO="$(git rev-parse --show-toplevel)"
cd "$REPO"

# 0) Basic checks
if [ ! -f "rpg.py" ]; then
  echo "ERROR: rpg.py not found at repo root ($REPO). Put rpg.py in the repo root first."
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "ERROR: python3 not found in PATH."
  echo "Hint: install Python 3 or adjust tools/rpg to use your python executable."
  exit 1
fi

# 1) Create wrapper command: tools/rpg
mkdir -p tools

cat > tools/rpg <<'WRAP'
#!/usr/bin/env bash
set -euo pipefail
REPO="$(git rev-parse --show-toplevel)"
python3 "$REPO/rpg.py" --repo "$REPO" "$@"
WRAP

chmod +x tools/rpg

# 2) Ensure .rpg/ is ignored
if [ -f .gitignore ]; then
  if ! grep -qxF ".rpg/" .gitignore; then
    printf "\n.rpg/\n" >> .gitignore
  fi
else
  printf ".rpg/\n" > .gitignore
fi

# 3) Build index now
echo "Building RPG index..."
tools/rpg build

echo ""
echo "DONE."
echo "- Wrapper: tools/rpg"
echo "- Index DB: .rpg/index.sqlite (ignored by git)"
echo ""
echo "Try:"
echo "  tools/rpg search \"login\" --k 15"
echo "  tools/rpg fetch <id>"
echo "  tools/rpg explore <id> --edge-kind dep --direction out --depth 2"
echo "After code changes:"
echo "  tools/rpg update"
