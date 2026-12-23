#!/usr/bin/env bash
# Commit one status file to the branch. A run can start from an old commit
# (it was queued behind another) and the other store's job may push at the
# same moment, so the file is re-applied on top of the latest commit.
set -u
file="$1"
[ -f "$file" ] || exit 0
cat "$file" >> "$GITHUB_STEP_SUMMARY"
git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
cp "$file" "$RUNNER_TEMP/status.new"
for attempt in 1 2 3 4 5; do
  git fetch -q origin "$GITHUB_REF_NAME" && git reset -q --hard "origin/$GITHUB_REF_NAME"
  cp "$RUNNER_TEMP/status.new" "$file"
  git add "$file"
  git diff --cached --quiet && exit 0
  git commit -q -m "Update $file"
  git push -q origin "HEAD:$GITHUB_REF_NAME" && exit 0
  sleep $((attempt * 5))
done
echo "::warning::Could not commit $file. The crawl results themselves are saved."
