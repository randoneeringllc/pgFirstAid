#!/usr/bin/env bash
set -euo pipefail

base_ref="refs/heads/${1:?Specify the default branch}"
ref=refs/heads/chore/postgres-catalog-refresh
email='41898282+github-actions[bot]@users.noreply.github.com'
subject='chore(advisories): refresh PostgreSQL catalog'
files=(data/cves.json data/known_bugs.json data/postgres_versions.json
       pgFirstAid.sql view_pgFirstAid.sql view_pgFirstAid_managed.sql)
base=$(git rev-parse HEAD)
if git diff --quiet "$base" -- "${files[@]}"; then
  needs_update=false
  tree=$(git rev-parse "$base^{tree}")
else
  needs_update=true
  for path in "${files[@]}"; do
    if [[ ! -f $path ]]; then
      printf 'Missing refresh output: %s\n' "$path" >&2
      exit 1
    fi
  done
  export GIT_INDEX_FILE
  GIT_INDEX_FILE="$(mktemp -d)/index"
  git read-tree "$base"
  git add -- "${files[@]}"
  tree=$(git write-tree)
fi
parents=(-p "$base")
oid=
if remote=$(git ls-remote --exit-code origin "$ref"); then
  oid=${remote%%$'\t'*}
  git fetch --no-tags origin "$ref" >&2
  if [[ $(git rev-parse FETCH_HEAD) != "$oid" ]]; then
    echo 'Catalog branch moved during fetch. Retry against the new branch.' >&2
    exit 1
  fi
  if [[ $(git show -s --format='%ce %s' "$oid") != "$email $subject" ]]; then
    echo 'Catalog branch contains an unexpected commit. Review it before retrying.' >&2
    exit 1
  fi
  changed_outputs=$(git diff --name-only "$oid" "$tree" -- "${files[@]}")
  if [[ -z $changed_outputs ]]; then
    if [[ $needs_update == true ]]; then echo unchanged; else echo none; fi
    exit 0
  fi
  parents+=(-p "$oid")
else
  rc=$?
  if [[ $rc -ne 2 ]]; then exit "$rc"; fi
  if [[ $needs_update == false ]]; then
    echo none
    exit 0
  fi
fi

upstream=$(git ls-remote --exit-code origin "$base_ref")
if [[ ${upstream%%$'\t'*} != "$base" ]]; then
  echo 'Default branch changed during refresh. Retry against its current tip.' >&2
  exit 1
fi
if [[ $needs_update == false ]]; then
  echo stale
  exit 0
fi
export GIT_AUTHOR_NAME='github-actions[bot]' GIT_AUTHOR_EMAIL="$email"
export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME" GIT_COMMITTER_EMAIL="$email"
commit=$(git commit-tree "$tree" "${parents[@]}" -m "$subject")
if [[ -n $oid ]]; then
  git merge-base --is-ancestor "$oid" "$commit"
fi
git push --force-with-lease="$ref:$oid" origin "$commit:$ref" >&2
echo changed
