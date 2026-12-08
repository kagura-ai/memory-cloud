#!/usr/bin/env bats
# =============================================================================
# Regression guard for the #1310 pin-divergence hazard: the postgres image is
# digest-pinned as a LITERAL in six sites across four files. YAML does not
# enforce that the literals agree — this test does. Dependabot bumps only the
# compose files (#2524), so this also fails on its PR until the workflow sites
# are updated by hand, which is the point. Static conformance — no docker, no
# network.
# =============================================================================

REPO_ROOT="$BATS_TEST_DIRNAME/../../../.."

PIN_FILES=(
    "docker-compose.yml"
    "terraform/single-server/docker-compose.prod.yml"
    ".github/workflows/ci.yml"
    ".github/workflows/eval-nightly.yml"
)

@test "postgres image pin is identical across every site" {
    cd "$REPO_ROOT"
    for f in "${PIN_FILES[@]}"; do [ -r "$f" ]; done
    run bash -o pipefail -c \
        'grep -hoE "postgres:[0-9][^\"[:space:]]*@sha256:[a-f0-9]{64}" "$@" | sort -u | wc -l' \
        _ "${PIN_FILES[@]}"
    [ "$status" -eq 0 ]
    [ "$output" -eq 1 ]
}

@test "all six pin sites are present (guard not vacuous)" {
    # 2 compose files + 3 ci.yml service blocks + eval-nightly. If a service
    # block is added or removed, update this floor deliberately.
    cd "$REPO_ROOT"
    run bash -o pipefail -c \
        'grep -hoE "postgres:[0-9][^\"[:space:]]*@sha256:[a-f0-9]{64}" "$@" | wc -l' \
        _ "${PIN_FILES[@]}"
    [ "$status" -eq 0 ]
    [ "$output" -ge 6 ]
}

# The caddy image (#3131) is pinned the same way in the two single-server
# compose files; the live suites only read docker-compose.prod.yml, so the two
# must agree for docker-compose.app.yml hosts to run the tested image.
CADDY_PIN_FILES=(
    "terraform/single-server/docker-compose.prod.yml"
    "terraform/single-server/docker-compose.app.yml"
)

@test "caddy image pin is identical in both single-server compose files" {
    cd "$REPO_ROOT"
    for f in "${CADDY_PIN_FILES[@]}"; do [ -r "$f" ]; done
    run bash -o pipefail -c \
        'grep -hoE "caddy:[0-9][^\"[:space:]]*@sha256:[a-f0-9]{64}" "$@" | sort -u | wc -l' \
        _ "${CADDY_PIN_FILES[@]}"
    [ "$status" -eq 0 ]
    [ "$output" -eq 1 ]
    # Every caddy image line is pinned (no floating tag left in either file).
    run bash -c 'grep -hE "^[[:space:]]*image:[[:space:]]*caddy:" "$@" | grep -vcE "@sha256:[a-f0-9]{64}"' \
        _ "${CADDY_PIN_FILES[@]}"
    [ "$output" -eq 0 ]
    run bash -c 'grep -hE "^[[:space:]]*image:[[:space:]]*caddy:" "$@" | wc -l' \
        _ "${CADDY_PIN_FILES[@]}"
    [ "$output" -eq 2 ]
}
