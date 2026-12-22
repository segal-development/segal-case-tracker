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

arbol_main=$(git rev-parse "$GITHUB_SHA^{tree}") \
  || no "no se pudo leer el arbol de ${GITHUB_SHA:0:7}"
arbol_pr=$(git rev-parse "$head^{tree}") \
  || no "no se pudo leer el arbol del PR #$pr"
[ "$arbol_main" = "$arbol_pr" ] \
  || no "el PR #$pr no estaba al dia con main (arbol distinto)"

# Same tree is not enough: the PR's `test` ran on merge(main at that time,
# head). If main moved and came back (e.g. a revert) the tested tree differs.
# Require main before this merge to be an ancestor of head: then every main
# the PR was tested against was already inside head.
padre=$(git rev-parse "$GITHUB_SHA^1") \
  || no "no se pudo leer el padre de ${GITHUB_SHA:0:7}"
atras=$(gh api "repos/$repo/compare/$padre...$head" -q .behind_by) \
  || no "no se pudo comparar main con el PR #$pr"
[ "$atras" = "0" ] \
  || no "main antes del merge no esta contenido en el PR #$pr"

# Latest `test` check of this workflow's app (GitHub Actions) must be green.
final=$(gh api "repos/$repo/commits/$head/check-runs?check_name=test" \
  -q '[.check_runs[] | select(.app.slug == "github-actions")]
      | sort_by(.completed_at // "") | last | .conclusion // "none"') \
  || no "no se pudo leer el check del PR #$pr"
[ "$final" = "success" ] \
  || no "el check test del PR #$pr no esta en verde ($final)"

echo "saltar=true" >> "$GITHUB_OUTPUT"
echo "Mismo arbol que ${head:0:7} (PR #$pr), test en verde: no se repite."
