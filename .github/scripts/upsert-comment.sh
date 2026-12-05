#!/usr/bin/env bash
# Create or update the one bot comment that carries the preview marker.
#
# Usage: upsert-comment.sh <pr-number> <body-file> [--if-exists]
# Requires GH_TOKEN and GITHUB_REPOSITORY. Older duplicate bot comments are
# deleted so each PR keeps exactly one preview comment.
set -euo pipefail

pr="${1:?usage: upsert-comment.sh <pr-number> <body-file> [--if-exists]}"
body="${2:?usage: upsert-comment.sh <pr-number> <body-file> [--if-exists]}"
mode="${3:-}"
repo="${GITHUB_REPOSITORY:?GITHUB_REPOSITORY is required}"
marker="<!-- aicsbench-data-preview -->"

gh api --paginate --slurp "repos/$repo/issues/$pr/comments?per_page=100" \
  > "$RUNNER_TEMP/preview-comments.json"
jq -r --arg marker "$marker" \
  '(add // [])[] | select(.user.login == "github-actions[bot]" and (.body | contains($marker))) | .id' \
  "$RUNNER_TEMP/preview-comments.json" > "$RUNNER_TEMP/preview-comment-ids"
mapfile -t ids < "$RUNNER_TEMP/preview-comment-ids"

if [ "${#ids[@]}" -eq 0 ]; then
  if [ "$mode" = "--if-exists" ]; then
    echo "No preview comment to update."
    exit 0
  fi
  gh api --method POST "repos/$repo/issues/$pr/comments" -F body=@"$body" > /dev/null
  echo "Created the preview comment."
  exit 0
fi

gh api --method PATCH "repos/$repo/issues/comments/${ids[0]}" -F body=@"$body" > /dev/null
echo "Updated the preview comment ${ids[0]}."
for extra in "${ids[@]:1}"; do
  gh api --method DELETE "repos/$repo/issues/comments/$extra" > /dev/null
  echo "Deleted duplicate preview comment $extra."
done
