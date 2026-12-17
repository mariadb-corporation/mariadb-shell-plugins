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
# What there is to read: the whole pull request the first time; after that,
# only what changed since the newest of its commits that has a Shell Plugins
# CI status - a maintainer read up to there. Changes that came from main, as
# when the branch was updated, are left out. It fetches the pull request into
# refs/ci-pr/<pr>/ of the clone it runs in, so the diff can be read there.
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

tested_state() {
    gh api "repos/$repo/commits/$1/status" \
        --jq '.statuses[] | select(.context == "Shell Plugins CI") | .state'
}
head_state="$(tested_state "$sha")"
if [ -n "$head_state" ]; then
    echo "This head commit has been tested already: $head_state."
    echo
fi

# The newest commit of the pull request, before its head, that a run tested.
tested=""
for commit in $(git rev-list --max-count=50 "$head_ref" --not "$main_ref"); do
    [ "$commit" != "$sha" ] || continue
    if [ -n "$(tested_state "$commit")" ]; then
        tested="$commit"
        break
    fi
done

if [ -z "$tested" ]; then
    echo "No commit of it before its head was tested: read the whole pull request."
    echo
    echo "Files it changes:"
    gh pr diff "$pr" -R "$repo" --name-only | sed 's/^/  /'
    echo
    echo "To read it: gh pr diff $pr"
    since="every change"
else
    # What the tested commit would be with the main the head is based on: the
    # diff from there to the head is the pull request's own, main's left out.
    main_base="$(git merge-base "$main_ref" "$head_ref")"
    from=""
    if [ "$(git merge-base "$main_ref" "$tested")" = "$main_base" ]; then
        from="$tested"
    elif merged="$(git merge-tree --write-tree "$tested" "$main_base" 2>/dev/null)"; then
        from="${merged%%$'\n'*}"
    fi
    echo "Tested before: ${tested:0:12}. New since then:"
    git log --format='  %h %an: %s' "$tested..$head_ref" --not "$main_ref"
    echo
    if [ -n "$from" ]; then
        echo "What they change, main's changes left out:"
        git diff --stat "$from" "$head_ref" | sed 's/^/  /'
        echo
        echo "To read it: git diff $from $head_ref"
        since="every change since ${tested:0:12}"
    else
        echo "Main came in with conflicts, so its changes cannot be told apart:"
        echo "read the whole pull request (gh pr diff $pr)."
        since="every change"
    fi
fi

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
