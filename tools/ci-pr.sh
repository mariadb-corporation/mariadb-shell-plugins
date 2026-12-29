#!/usr/bin/env bash
# Copyright (c) 2026, MariaDB plc.
# SPDX-License-Identifier: GPL-2.0-only
#
# Runs the CI tests of a pull request, a fork's above all, whose own run does
# not start the test VM. For maintainers, once they have read the change:
#
#   tools/ci-pr.sh <pr number> [--ref <branch>]
#
# It shows the pull request's head commit and what there is to read, asks, and
# starts Shell Plugins CI for exactly that commit. The run refuses if the pull
# request has moved on by then, and posts the "Shell Plugins CI" status that
# main requires on the commit it tested.
#
# What there is to read: the whole pull request, or, once one of its commits
# has a Shell Plugins CI status - tested on our CI, so read by a maintainer
# or ours - only what changed since the newest such commit, main's changes
# left out. The pull request is fetched into refs/ci-pr/ of this clone.
#
# --ref runs the workflow of another branch of this repository instead of
# main's, to try a change to the workflow itself.

set -euo pipefail

usage() {
    echo "Usage: $0 <pr number> [--ref <branch>]" >&2
    exit 2
}

pr=""
ref="main"
while [ $# -gt 0 ]; do
    case "$1" in
        --ref) [ $# -ge 2 ] || usage; ref="$2"; shift 2 ;;
        -h|--help) usage ;;
        *) [ -z "$pr" ] || usage; pr="$1"; shift ;;
    esac
done
[[ "$pr" =~ ^[0-9]+$ ]] || usage

repo="mariadb-corporation/mariadb-shell-plugins"
# The title last: read gives it the rest of the line, spaces and all.
read -r state base sha fork author title < <(gh pr view "$pr" -R "$repo" \
    --json state,baseRefName,headRefOid,isCrossRepository,author,title \
    --jq '"\(.state) \(.baseRefName) \(.headRefOid) \(.isCrossRepository) \(.author.login) \(.title)"')

if [ "$state" != "OPEN" ]; then
    echo "Pull request #$pr is $state." >&2
    exit 1
fi
if [ "$base" != "main" ]; then
    echo "Pull request #$pr targets $base, not main." >&2
    exit 1
fi

echo "Pull request #$pr: $title"
echo "Author:       $author$([ "$fork" = "true" ] && echo " (from a fork)")"
echo "Head commit:  $sha"
echo

# The pull request and main, in refs of their own.
head_ref="refs/ci-pr/$pr/head"
main_ref="refs/ci-pr/main"
git fetch --quiet --no-tags "https://github.com/$repo.git" \
    "+refs/pull/$pr/head:$head_ref" "+refs/heads/main:$main_ref"
if [ "$(git rev-parse "$head_ref")" != "$sha" ]; then
    echo "Pull request #$pr moved on while it was fetched; start again." >&2
    exit 1
fi

# Each commit of the pull request, oldest first, with its Shell Plugins CI
# state if it has one: the head's, and the newest one tested before it.
# shellcheck disable=SC2016 # $n is the GraphQL query's variable.
states="$(gh api graphql -F n="$pr" -f query='
    query($n: Int!) { repository(owner: "mariadb-corporation", name: "mariadb-shell-plugins") {
      pullRequest(number: $n) { commits(last: 100) { nodes { commit {
        oid status { context(name: "Shell Plugins CI") { state } } } } } } } }' \
    --jq '.data.repository.pullRequest.commits.nodes[].commit
          | "\(.oid) \(.status.context.state // "" | ascii_downcase)"')"
head_state="$(awk -v head="$sha" '$1 == head { print $2 }' <<< "$states")"
tested="$(awk -v head="$sha" '$1 != head && $2 != "" { last = $1 } END { print last }' <<< "$states")"
if [ -n "$head_state" ]; then
    echo "This head commit has been tested already: $head_state."
    echo
fi

# From where to read: the pull request's base on main, or the tested commit
# rebuilt on that base - the diff from there to the head is then the pull
# request's own, main's changes left out.
main_base="$(git merge-base "$main_ref" "$head_ref")"
from="$main_base"
since="every change"
if [ -z "$tested" ]; then
    echo "No commit of it before its head was tested: read the whole pull request."
elif merged="$(git merge-tree --write-tree "$tested" "$main_base" 2>/dev/null)"; then
    from="${merged%%$'\n'*}"
    since="every change since ${tested:0:12}"
    echo "Tested before: ${tested:0:12}. New since then:"
    git log --format='  %h %an: %s' "$tested..$head_ref" --not "$main_ref"
else
    echo "Main came in with conflicts since ${tested:0:12}, so its changes cannot"
    echo "be told apart: read the whole pull request."
fi
echo
echo "What there is to read:"
git diff --stat "$from" "$head_ref" | sed 's/^/  /'
echo
echo "To read it: git diff $from $head_ref"

echo
echo "The run executes this commit's code on the CI VM. Start it only if you"
echo "have read $since, up to $sha."
read -r -p "Start the CI run for #$pr at ${sha:0:12}? [y/N] " answer
case "$answer" in
    y|Y|yes) ;;
    *) echo "Not started."; exit 1 ;;
esac

# gh prints the run's address.
gh workflow run shell-plugins-ci.yml -R "$repo" --ref "$ref" -f pr="$pr" -f sha="$sha"
echo "Its result shows as the Shell Plugins CI status on https://github.com/$repo/pull/$pr"
