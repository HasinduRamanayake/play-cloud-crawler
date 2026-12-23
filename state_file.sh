#!/usr/bin/env bash
# Keep a crawler's memory in a release of this repo, encrypted, because release
# files of a public repo can be downloaded by anyone.
#   state_file.sh restore TAG NAME.sqlite3
#   state_file.sh save    TAG NAME.sqlite3
set -euo pipefail
action="$1" tag="$2" name="$3"
file="state/$name" packed="$name.gz" sealed="$name.gz.enc"

if [ "${#STATE_KEY}" -lt 24 ]; then
  echo "::error::Add a repository secret STATE_KEY of at least 24 random characters. It encrypts the crawler's saved state."
  exit 1
fi
cipher() { openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -md sha256 -pass env:STATE_KEY "$@"; }
assets() { gh release view "$tag" --json assets -q '.assets[].name'; }

restore() {
  mkdir -p state
  if ! gh release view "$tag" > /dev/null 2>&1; then
    echo "No saved state: starting from nothing."
    gh release create "$tag" --title "Crawler state ($name)" \
      --notes "The crawler's memory, encrypted and replaced by every run."
    return
  fi
  local names; names="$(assets)"
  # A saved state must load. Starting empty here would overwrite it.
  if grep -qx "$sealed" <<< "$names"; then
    gh release download "$tag" -p "$sealed" -D state --clobber
    if ! cipher -d -in "state/$sealed" | gunzip > "$file.part"; then
      rm -f "$file.part"
      echo "::error::Could not decrypt $sealed. STATE_KEY must be the key it was saved with."
      exit 1
    fi
  elif grep -qx "$packed" <<< "$names"; then
    echo "Reading an unencrypted state file; this run will replace it with an encrypted one."
    gh release download "$tag" -p "$packed" -D state --clobber
    gunzip -c "state/$packed" > "$file.part"
  else
    echo "::error::Release $tag exists but holds no $sealed or $packed. Upload a seed file to it, or delete the release to start from nothing."
    exit 1
  fi
  # Only a complete file gets the real name, so a failed restore can never be saved.
  mv "$file.part" "$file"
}

save() {
  [ -f "$file" ] || { echo "No state file to save."; return; }
  gzip -1 -c "$file" | cipher -salt -out "state/$sealed"
  local attempt saved="" old
  for attempt in 1 2 3; do
    gh release upload "$tag" "state/$sealed" --clobber && { saved=1; break; }
    sleep "${RETRY_WAIT:-20}"
  done
  [ -n "$saved" ] || { echo "::error::Could not save the state file; this run's progress is lost."; exit 1; }
  # Earlier versions stored readable files here. Remove them once the encrypted one is safe.
  for old in $(assets | grep -E '\.(sqlite3|csv)\.gz$' || true); do
    gh release delete-asset "$tag" "$old" --yes || echo "::warning::Could not remove the readable file $old."
  done
}

"$action"
