#!/bin/sh
# Fails when a workflow uses a remote action or reusable workflow that is not
# pinned to a full commit SHA with a version comment (the lint job in ci.yml
# runs it). Local actions (./...) are exempt; docker:// images must be pinned
# by digest (@sha256:...).
#
#   uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
#
# A tag or branch can be moved by its owner; a commit SHA cannot.
#
# Usage: sh scripts/check-action-pins.sh [workflow-file ...]
# With no arguments it checks every workflow under .github/.
set -eu

die() {
    echo "check-action-pins: $*" >&2
    exit 1
}

if [ "$#" -eq 0 ]; then
    ROOT=$(cd "$(dirname "$0")/.." && pwd)
    cd "$ROOT"
    set -- .github/workflows/*.yml .github/workflows/*.yaml .github/actions/*/action.y*ml
fi

# Every `uses:` line of the given files, except local actions and docker
# images pinned by digest.
USES=$(grep -n -H -E '^[[:space:]]*(-[[:space:]]+)?uses:' "$@" 2> /dev/null \
    | grep -v -E 'uses:[[:space:]]*["'\'']?\./' \
    | grep -v -E 'uses:[[:space:]]*["'\'']?docker://[^[:space:]]+@sha256:[0-9a-f]{64}' || true)
if [ -z "$USES" ]; then
    die "no remote uses: lines were found in the workflow files"
fi

# A remote use must name a 40-hex commit SHA, then a comment with a version.
BAD=$(printf '%s\n' "$USES" | grep -v -E '@[0-9a-f]{40}["'\'']?[[:space:]]+#[[:space:]]*v[0-9]' || true)
if [ -n "$BAD" ]; then
    printf '%s\n' "$BAD" >&2
    die "unpinned actions above: pin them as 'uses: owner/repo@<40-hex SHA> # vX.Y.Z'"
fi

COUNT=$(printf '%s\n' "$USES" | wc -l | tr -d ' ')
echo "check-action-pins: all $COUNT remote action references are pinned by SHA"
