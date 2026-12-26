#!/usr/bin/env bash
# Judge the pull requests that this run on GitHub is about. Started by action.yml.
# Everything about the event is read from its file, because names in it are written by
# others and must never become part of a command.
set -euo pipefail

if [[ -n "${PULL_REQUEST:-}" ]]; then
  if [[ ! "$PULL_REQUEST" =~ ^[1-9][0-9]*$ ]]; then
    echo "the pull request must be a number" >&2
    exit 1
  fi
  numbers=$PULL_REQUEST
  sha=
else
  sha=$(jq --exit-status --raw-output .workflow_run.head_sha "$GITHUB_EVENT_PATH")
  head=$(jq --raw-output \
    '"\(.workflow_run.head_repository.owner.login):\(.workflow_run.head_branch)"' \
    "$GITHUB_EVENT_PATH")
  # The event does not list pull requests that come from a fork, so ask for them.
  numbers=$(gh api --method GET "repos/$GITHUB_REPOSITORY/pulls" \
    --raw-field state=open --raw-field per_page=100 --raw-field "head=$head" |
    jq --raw-output --arg sha "$sha" '.[] | select(.head.sha == $sha) | .number')
fi

if [[ -z "$numbers" ]]; then
  echo "Nothing was judged: no open pull request has this commit as its newest." \
    >>"$GITHUB_STEP_SUMMARY"
  exit 0
fi

failed=0
report=$(mktemp)
trap 'rm -f "$report"' EXIT
for number in $numbers; do
  : >"$report"
  answer=$(uv run --no-sync github-steward check-public-pr \
    --owner "${GITHUB_REPOSITORY%%/*}" --repo "${GITHUB_REPOSITORY#*/}" \
    --pull "$number" --report "$report") || true
  # "cannot tell" is an answer too. Only a missing answer makes the run red.
  if [[ -z "$answer" ]] || ! jq --exit-status 'has("answer")' <<<"$answer" >/dev/null; then
    failed=1
    continue
  fi
  judged=$(jq --raw-output '.head_sha // empty' <<<"$answer")
  if [[ -n "$sha" && -z "$judged" ]]; then
    # The facts did not hold still, so ask whether a newer commit was the reason.
    judged=$(gh api "repos/$GITHUB_REPOSITORY/pulls/$number" --jq .head.sha) || judged=
  fi
  if [[ -n "$sha" && -n "$judged" && "$judged" != "$sha" ]]; then
    echo "Pull request $number got a newer commit meanwhile. Its own run judges it." \
      >>"$GITHUB_STEP_SUMMARY"
    continue
  fi
  # Never print the answer: GitHub obeys commands that it finds in the log, and a check
  # can be named like one.
  printf '%s\n' "$answer" >>"$ANSWERS_FILE"
  cat "$report" >>"$GITHUB_STEP_SUMMARY"
done
exit "$failed"
