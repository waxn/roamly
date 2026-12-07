#!/usr/bin/env bash
# Pre-flight for an Android release: run before `git tag mobile-vX.Y.Z`.
#
#   scripts/release_check.sh mobile-v1.47.0 [--skip-tests]
#
# Checks, against the working tree:
#   1. the tag is mobile-vX.Y.Z and X.Y.Z equals versionName;
#   2. versionCode is greater than the one at the previous mobile-v* tag
#      (Android and the in-app updater refuse a build that is not newer);
#   3. mobile/changelog/X.Y.Z.md exists and is not empty (CI puts it at the
#      top of the release body);
#   4. the unit tests pass (./gradlew testDebugUnitTest), unless --skip-tests.
# Extra Gradle arguments can be passed in GRADLE_ARGS (for example a local
# JDK 17 via -Porg.gradle.java.installations.paths=...).
#
# It changes nothing: no tag, no commit, no push. Exit 0 means ready to tag.
set -euo pipefail

die() { echo "release_check: $*" >&2; exit 1; }

[[ $# -ge 1 ]] || die "usage: $0 mobile-vX.Y.Z [--skip-tests]"
tag=$1
skip_tests=false
[[ ${2:-} == "--skip-tests" ]] && skip_tests=true
[[ $# -le 2 ]] || die "usage: $0 mobile-vX.Y.Z [--skip-tests]"

[[ $tag =~ ^mobile-v([0-9]+\.[0-9]+\.[0-9]+)$ ]] || die "'$tag' is not of the form mobile-vX.Y.Z"
version=${BASH_REMATCH[1]}

root=$(git rev-parse --show-toplevel)
gradle_file="$root/mobile/app/build.gradle.kts"
[[ -f $gradle_file ]] || die "missing $gradle_file"

# versionCode = 81 / versionName = "1.46.1" (one assignment each in defaultConfig).
read_code() { sed -nE 's/^[[:space:]]*versionCode[[:space:]]*=[[:space:]]*([0-9]+).*/\1/p' | head -n1; }
read_name() { sed -nE 's/^[[:space:]]*versionName[[:space:]]*=[[:space:]]*"([^"]+)".*/\1/p' | head -n1; }

code=$(read_code < "$gradle_file")
name=$(read_name < "$gradle_file")
[[ -n $code ]] || die "could not read versionCode from $gradle_file"
[[ -n $name ]] || die "could not read versionName from $gradle_file"

[[ $name == "$version" ]] || die "versionName is \"$name\" but the tag says $version — bump versionName"
echo "ok   versionName $name matches $tag"

# The newest mobile-v* tag that is not this one and sorts below it.
prev=$( { git tag -l 'mobile-v*' | grep -E '^mobile-v[0-9]+\.[0-9]+\.[0-9]+$' | grep -vx "$tag" || true; echo "$tag"; } \
    | sort -V | awk -v t="$tag" '$0 == t { print last; exit } { last = $0 }')
if [[ -z $prev ]]; then
    echo "ok   no earlier mobile-v* tag; versionCode $code not compared"
else
    prev_code=$(git show "$prev:mobile/app/build.gradle.kts" 2>/dev/null | read_code || true)
    [[ -n $prev_code ]] || die "could not read versionCode at $prev"
    (( code > prev_code )) || die "versionCode $code is not greater than $prev_code at $prev — bump it"
    echo "ok   versionCode $code > $prev_code ($prev)"
fi

changelog="$root/mobile/changelog/$version.md"
[[ -s $changelog ]] || die "missing or empty $changelog — write the user-facing summary"
echo "ok   changelog mobile/changelog/$version.md"

if $skip_tests; then
    echo "skip unit tests (--skip-tests)"
else
    echo "run  unit tests…"
    # shellcheck disable=SC2086  # GRADLE_ARGS is deliberately word-split
    (cd "$root/mobile" && ./gradlew --console=plain ${GRADLE_ARGS:-} testDebugUnitTest) \
        || die "unit tests failed"
    echo "ok   unit tests"
fi

echo "ready: tag with  git tag $tag && git push origin $tag"
