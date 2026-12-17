#!/usr/bin/env bash
# From the checkout root, package one already-built and version-tagged image.
set -euo pipefail
image=${1:?supply the tagged image}
out=${2:?supply a new output directory}
mkdir "$out"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

docker run --rm --network none --workdir /opt/nzp/app --entrypoint python3 -i \
    "$image" - check < build/release.py

mkdir "$work/nzp-coop"
python3 build/release.py compose --offline "$image" > "$work/nzp-coop/compose.yaml"
docker compose -f "$work/nzp-coop/compose.yaml" config --quiet
cp .env.example "$out/env.example"
cp .env.example NOTICE.md LICENSE "$work/nzp-coop/"
docker image save -o "$work/nzp-coop/image.tar" "$image"
tar -C "$work" -czf "$out/nzp-coop-linux-amd64.tar.gz" nzp-coop

# Ship our build scripts and patch alongside the exact engine and game sources.
git archive --prefix=nzp-coop/ HEAD | tar -x -C "$work" --one-top-level=source
for component in engine game_code; do
    repo=$(jq -er ".$component.repository" pins/artifacts.json)
    commit=$(jq -er ".$component | .source_reference // .commit" pins/artifacts.json)
    tree="$work/$component"
    git init --quiet "$tree"
    git -C "$tree" fetch --quiet --depth=1 "$repo" "$commit"
    git -C "$tree" archive --prefix="$component/" "$commit" | tar -x -C "$work/source"
done
tar -C "$work" -czf "$out/nzp-coop-source.tar.gz" source
