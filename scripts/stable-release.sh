#!/bin/bash
# Plan or publish stable releases in the order PRs reached main.

set -euo pipefail

readonly stable_pattern='^v[0-9]+\.[0-9]+\.[0-9]+$'
readonly sha_pattern='^[0-9a-f]{40}$'
readonly tag_message='GenreUpdater automatic stable release'
readonly gh_bin="${RELEASE_GH:-gh}"
readonly repository="${GITHUB_REPOSITORY:?GITHUB_REPOSITORY is required}"
readonly mode="${1:-plan}"
readonly requested_bump="${RELEASE_BUMP:-patch}"

die() {
    printf '%s\n' "$*" >&2
    exit 1
}

github() {
    local endpoint="$1"
    shift
    "$gh_bin" api "repos/$repository/$endpoint" "$@"
}

ancestor() {
    local status=0
    git merge-base --is-ancestor "$1" "$2" || status=$?
    if (( status > 1 )); then
        die "Cannot check Git ancestry for $1 and $2"
    fi
    return "$status"
}

passed_gate() {
    local sha="$1" runs run_id jobs gate
    runs=$(github "actions/workflows/ci.yml/runs?event=push&branch=main&head_sha=$sha&per_page=1") \
        || die "Could not read CI runs for $sha"
    run_id=$(jq -r --arg sha "$sha" '.workflow_runs[0] // empty | select(.head_sha == $sha) | .id' <<< "$runs") \
        || die "Unexpected CI response for $sha"
    [[ -n "$run_id" ]] || return 1
    jobs=$(github "actions/runs/$run_id/jobs?filter=latest&per_page=100") || die "Could not read Gate (push) for $sha"
    gate=$(jq 'any(.jobs[]; .name == "Gate (push)" and .conclusion == "success")' <<< "$jobs") \
        || die "Unexpected Gate response for $sha"
    [[ "$gate" == true ]]
}

runtime_requirements() {
    local sha="$1" directory
    directory=$(mktemp -d "$scratch/dependencies.XXXXXXXX") || die "Could not prepare dependency comparison"
    git show "$sha:pyproject.toml" > "$directory/pyproject.toml" || die "No project metadata at $sha"
    git show "$sha:uv.lock" > "$directory/uv.lock" || die "No dependency lockfile at $sha"
    uv export --project "$directory" --no-cache --offline --frozen --no-dev --no-emit-project --no-annotate --no-header --quiet \
        || die "Could not export deployment dependencies at $sha"
}

release_bump() {
    local before="$1" sha="$2" pull_number="$3" pull files hints hints_count bump old_requirements new_requirements
    pull=$(github "pulls/$pull_number") || die "Could not read PR #$pull_number"
    hints=$(jq -c '[.labels[].name | select(. == "release:patch" or . == "release:minor" or . == "release:major" or . == "release:skip")]' <<< "$pull") \
        || die "Unexpected label response for PR #$pull_number"
    hints_count=$(jq 'length' <<< "$hints")
    if (( hints_count > 1 )); then
        die "PR #$pull_number has conflicting release labels"
    fi
    bump=$(jq -r '.[0] // "release:patch" | ltrimstr("release:")' <<< "$hints")
    [[ "$bump" != skip ]] || return 0

    files=$(github "pulls/$pull_number/files?per_page=100" --paginate --slurp | jq -c '[.[][]]') \
        || die "Could not read files for PR #$pull_number"
    if [[ "$(jq 'length' <<< "$files")" != "$(jq '.changed_files' <<< "$pull")" ]]; then
        die "Incomplete file list for PR #$pull_number"
    fi

    local paths
    paths=$(jq -c '[.[] | .filename, (.previous_filename // empty)]' <<< "$files")
    if jq -e 'any(.[]; . == "main.py" or (test("^(src|applescripts)/") and (test("\\.(md|pyi)$") | not)))' <<< "$paths" > /dev/null; then
        printf '%s\n' "$bump"
    elif jq -e 'any(.[]; . == "uv.lock" or . == "pyproject.toml")' <<< "$paths" > /dev/null; then
        old_requirements=$(runtime_requirements "$before") || return 1
        new_requirements=$(runtime_requirements "$sha") || return 1
        if [[ "$old_requirements" != "$new_requirements" ]]; then
            printf '%s\n' "$bump"
        fi
    fi
}

next_version() {
    local major minor patch
    IFS=. read -r major minor patch <<< "${1#v}"
    case "$2" in
        major) printf 'v%d.0.0\n' "$((10#$major + 1))" ;;
        minor) printf 'v%d.%d.0\n' "$((10#$major))" "$((10#$minor + 1))" ;;
        patch) printf 'v%d.%d.%d\n' "$((10#$major))" "$((10#$minor))" "$((10#$patch + 1))" ;;
        *) die "Unsupported release bump: $2" ;;
    esac
}

write_release() {
    local name="$1" sha="$2" verify_gate="${3:-false}" result payload
    if result=$(github "releases/tags/$name" 2>&1); then
        return 0
    elif [[ "$result" != *"(HTTP 404)"* ]]; then
        die "Could not check GitHub Release $name: $result"
    fi
    if [[ "$verify_gate" == true ]] && ! passed_gate "$sha"; then
        die "Missing Gate (push) for existing automatic tag $name"
    fi
    payload=$(jq -cn --arg tag "$name" --arg sha "$sha" \
        '{tag_name:$tag, target_commitish:$sha, generate_release_notes:true, make_latest:"true"}')
    github releases --method POST --input - <<< "$payload" > /dev/null
}

publish_tag() {
    local name="$1" sha="$2" annotation payload
    printf '%s: %s at %s\n' "$mode" "$name" "$sha"
    [[ "$mode" != plan ]] || return 0
    payload=$(jq -cn --arg tag "$name" --arg sha "$sha" --arg message "$tag_message" \
        '{tag:$tag, object:$sha, type:"commit", message:$message,
          tagger:{name:"github-actions[bot]", email:"41898282+github-actions[bot]@users.noreply.github.com"}}')
    annotation=$(github git/tags --method POST --input - <<< "$payload" | jq -er '.sha')
    payload=$(jq -cn --arg ref "refs/tags/$name" --arg sha "$annotation" '{ref:$ref, sha:$sha}')
    github git/refs --method POST --input - <<< "$payload" > /dev/null
    write_release "$name" "$sha"
}

case "$mode" in
    plan|publish|bootstrap) ;;
    *) die "Usage: $0 {plan|publish|bootstrap}" ;;
esac
[[ "${GITHUB_REF:-}" == refs/heads/main ]] || die "Stable release automation requires the main workflow"
scratch=$(mktemp -d) || die "Could not prepare temporary release workspace"
trap 'rm -rf "$scratch"' EXIT

latest=$(git tag --list 'v*' --sort=-v:refname | awk '/^v[0-9]+\.[0-9]+\.[0-9]+$/ && !found { print; found = 1 }')
[[ "$latest" =~ $stable_pattern ]] || die "A stable release tag is required as a version baseline"
base=$(git rev-parse "refs/tags/$latest^{commit}")
main=$(git rev-parse refs/remotes/origin/main)
ancestor "$base" "$main" || die "Latest stable tag $latest is outside main history"
target="$main"
if [[ "$mode" == plan || "$mode" == bootstrap ]]; then
    target="${GITHUB_SHA:?GITHUB_SHA is required}"
    if [[ ! "$target" =~ $sha_pattern ]] || ! ancestor "$target" "$main"; then
        die "Requested SHA is outside main history"
    fi
fi
if [[ "$mode" == bootstrap ]] && { [[ "$target" != "$main" ]] || ! passed_gate "$target"; }; then
    die "Bootstrap requires the current main SHA and its successful Gate (push)"
fi

# A retry may find the exact tag already present if the GitHub Release request had failed.
if [[ "$mode" != plan && "$(git for-each-ref --format='%(objecttype) %(contents:subject)' "refs/tags/$latest")" == "tag $tag_message" ]]; then
    write_release "$latest" "$base" true
fi

if [[ "$mode" == bootstrap ]]; then
    if [[ "$target" != "$base" ]]; then
        publish_tag "$(next_version "$latest" "$requested_bump")" "$target"
    fi
    exit 0
fi

# An older read-only workflow may finish after another workflow has already released it.
if ancestor "$target" "$base"; then
    exit 0
fi

if [[ "$mode" == plan ]]; then
    preview_after="${RELEASE_PREVIEW_AFTER:-}"
    if [[ "$preview_after" =~ $sha_pattern ]] && ancestor "$base" "$preview_after" && ancestor "$preview_after" "$target"; then
        base="$preview_after"
    fi
fi

# The serialized publisher rechecks all untagged releases in first-parent order.
# Resolve the merge SHA so a multi-commit or rebased PR still gets exactly one tag.
history=$(git rev-list --first-parent --reverse "$base..$target")
while IFS= read -r sha; do
    [[ -n "$sha" ]] || continue
    pull_number=$(github "commits/$sha/pulls?per_page=100" --paginate --slurp | jq -r --arg sha "$sha" '
        [.[][] | select(.merged_at and .base.ref == "main")] as $pulls
        | [$pulls[] | select(.merge_commit_sha == $sha)] as $merged
        | if ($pulls | length) == 0 then error("No merged main PR is associated with \($sha)")
          elif ($merged | length) > 1 then error("Multiple merged PRs for \($sha)")
          else $merged[0].number // empty
          end
    ')
    [[ -n "$pull_number" ]] || continue
    bump=$(release_bump "$base" "$sha" "$pull_number")
    [[ -n "$bump" ]] || continue
    if ! passed_gate "$sha"; then
        printf 'Waiting for Gate (push) on %s from PR #%s\n' "$sha" "$pull_number"
        break
    fi
    latest=$(next_version "$latest" "$bump")
    publish_tag "$latest" "$sha"
    base="$sha"
done <<< "$history"
