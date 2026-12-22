#!/usr/bin/env bash
# Decide whether a push to main can skip the test suite.
#
# Skips only when this exact tree already passed the `test` check as the head
# of the merged PR (the PR was up to date with main, so the squash commit has
# the same tree). Any doubt or API failure -> run the tests.
#
# Inputs (env): GITHUB_REPOSITORY, GITHUB_SHA, GITHUB_OUTPUT, GH_TOKEN.
# Output: saltar=true|false in $GITHUB_OUTPUT.
set -uo pipefail

repo="$GITHUB_REPOSITORY"

no() {
  echo "saltar=false" >> "$GITHUB_OUTPUT"
  echo "Se corren los tests: $1"
  exit 0
}

pr=$(gh api "repos/$repo/commits/$GITHUB_SHA/pulls" \
  -q '[.[] | select(.merged_at != null)][0].number // empty') \
  || no "no se pudo consultar el PR"
[ -n "$pr" ] || no "el commit no viene de un PR mergeado"

head=$(gh api "repos/$repo/pulls/$pr" -q .head.sha) \
  || no "no se pudo leer el PR #$pr"

git fetch --quiet --depth=1 origin "refs/pull/$pr/head" \
  || no "no se pudo traer la cabeza del PR #$pr"
[ "$(git rev-parse FETCH_HEAD)" = "$head" ] \
  || no "la cabeza del PR #$pr no coincide"

arbol_main=$(git rev-parse "$GITHUB_SHA^{tree}")
arbol_pr=$(git rev-parse "$head^{tree}")
[ "$arbol_main" = "$arbol_pr" ] \
  || no "el PR #$pr no estaba al dia con main (arbol distinto)"

ok=$(gh api "repos/$repo/commits/$head/check-runs?check_name=test" \
  -q '[.check_runs[] | select(.conclusion == "success")] | length') \
  || no "no se pudo leer el check del PR #$pr"
[ "${ok:-0}" -ge 1 ] || no "el check test del PR #$pr no esta en verde"

echo "saltar=true" >> "$GITHUB_OUTPUT"
echo "Mismo arbol que ${head:0:7} (PR #$pr), test en verde: no se repite."
