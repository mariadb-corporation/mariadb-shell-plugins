#!/usr/bin/env bash
# Copyright (c) 2026, MariaDB plc.
# SPDX-License-Identifier: GPL-2.0-only
#
# Runs the CI tests of a pull request, a fork's above all, whose own run does
# not start the test VM. For maintainers, once they have read the change:
#
#   tools/ci-pr.sh <pr number> [--ref <branch>]
#
# It shows the pull request's head commit and the files it changes, asks, and
# starts Shell Plugins CI for exactly that commit. The run refuses if the pull
# request has moved on by then, and posts the "Shell Plugins CI" status that
# main requires on the commit it tested.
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
read -r state base sha fork author < <(gh pr view "$pr" -R "$repo" \
    --json state,baseRefName,headRefOid,isCrossRepository,author \
    --jq '"\(.state) \(.baseRefName) \(.headRefOid) \(.isCrossRepository) \(.author.login)"')
title="$(gh pr view "$pr" -R "$repo" --json title --jq .title)"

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
echo "Files it changes:"
gh pr diff "$pr" -R "$repo" --name-only | sed 's/^/  /'
echo
echo "The run executes this commit's code on the CI VM. Start it only if you"
echo "have read every change up to $sha."
read -r -p "Start the CI run for #$pr at ${sha:0:12}? [y/N] " answer
case "$answer" in
    y|Y|yes) ;;
    *) echo "Not started."; exit 1 ;;
esac

gh workflow run shell-plugins-ci.yml -R "$repo" --ref "$ref" -f pr="$pr" -f sha="$sha"
echo "Started. The run and its result:"
echo "  https://github.com/$repo/actions/workflows/shell-plugins-ci.yml?query=event%3Aworkflow_dispatch"
echo "  https://github.com/$repo/pull/$pr/checks"
