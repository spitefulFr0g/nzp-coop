# Public installs without Archive.org

Checked 2026-12-17 against revision `3a67c51`. The [release workflow](../.github/workflows/release.yml) now packages all 24 maps. No release was published during verification.

**Build once per version and publish one self-contained linux/amd64 image to GitHub Container Registry (GHCR).** Complete the [redistribution checks](#what-can-ship) before publication. Put the matching Compose file, source, checksums and install instructions on GitHub Releases. Anyone can pull a public image without a GitHub login. Under current pricing this can cost $0 for both builds and downloads, subject to [GitHub’s usage policy][aup]. [Registry access][access] · [Billing][packages] · [Actions][actions]

## What downloads today

The [source build](../README.md#quick-start-docker-compose) fetches its own inputs. Only the five community ZIPs come from Archive.org, totalling 42,262,788 bytes. The pinned client and two engine archives come from GitHub and total 104,922,700 bytes. These counts exclude the QuakeC checkout, packages and base image. [Pins](../pins/artifacts.json) · [Fetch script](../build/fetch_artifacts.py) · [Dockerfile](../Dockerfile)

The [download cache](updating-nzp.md#downloads) helps subsequent builds on the same builder. A new host starts without that cache. The finished image already contains the game files. The server and browser use the same release, and each player's browser gets its files from the installed server. A startup ZIP installer would add a network dependency and need to keep the map catalogue, release ID and browser cache in sync across upgrades and rollbacks. [Assembly](../build/assemble_image.py) · [Build decision](adr/0006-pinned-verified-build.md)

## Local measurements

| Package | Maps in catalogue | Compressed image layers | Largest layer |
| --- | ---: | ---: | ---: |
| Stock only | 19 | 155.3 MB | 99.6 MB |
| Existing private build | 24 | 193.6 MB | 137.9 MB |

I built a temporary copy with `maps` set to `[]` in the pins. The fetch stage ran with the existing BuildKit cache, verified the client and engine files and had no Archive.org URLs to fetch. I compared the result with the existing five-map candidate `7cb85c495ea2`. For both [Docker image exports][save] I summed the compressed layer sizes in the linux/amd64 manifest, checked the stock pack's SHA-256 against the pins, counted the maps with the [application catalogue](../web/maps.py) and checked the community pack lists against `client.json`. These are decimal MB estimates for a fresh pull. Network overhead and metadata are extra. I did not test a live registry pull or gameplay.

At 1,000 fresh 24-map installs the registry would serve about 194 GB. [Docker reuses unchanged layers][pull] on updates. The [Dockerfile](../Dockerfile) already copies the large game directory separately from the application. Changing a map can replace that entire game layer. Splitting out maps could help later if they change frequently.

## What can ship

- **Community maps.** [NOTICE.md](../NOTICE.md#community-maps) records no redistribution license for any of the five. I also found no license in the Archive.org item metadata for [Kino][kino], [Town][town], [Der Riese][der], [Harvest Festival][harvest] or [Croft Manor][croft]. The [upstream release standard][standard] explains why authors use Archive.org. It gives packaging instructions without granting permission to republish. Keep these files out of public image layers, ZIPs and exported build caches until permission covers repacking and distribution. [Licensing guidance][license]
- **Stock files.** Resolve the undeclared terms for `default.fmf` and `nzportable.ico` or replace them before publishing. Keep `game.pk3` intact with its attributions, preserve the notices and review its third-party restrictions. Removing five maps alone does not establish permission for every other file. [Notices](../NOTICE.md) · [Upstream assets license][assets]
- **Source.** Provide the complete corresponding source for the GPL binaries, including the matching engine and QuakeC revisions, patch and build scripts. Check the other shipped packages too. Offer recipients equivalent access alongside each binary version, for example a matching source package in the registry and a copy on the release page. GitHub's automatic source ZIP only captures this repository. [GPL v2 §3][gpl] · [Pinned revisions](../NOTICE.md#images-you-build-and-give-to-others) · [Release contents][releases]

## Publishing a release

The workflow is manual. A push, pull request, merge or tag alone never publishes.
The maintainer must confirm redistribution rights. The confirmation records their
decision and grants no permission itself.

1. Run the [project checks](verification.md) on the commit to release. Check that
   the repository and release assets will be accessible to recipients. Ensure Actions
   can write packages and releases. For free standard hosted builds use a public
   repository. The workflow must exist on the default branch and on the release tag.
2. After clearing the rights above, create and push a fresh `vX.Y.Z` tag on that commit.
   Use [GitHub CLI](https://cli.github.com/manual/gh_workflow_run) to run the workflow
   **on the tag**. For example, for an existing tag named `v1.2.3` run
   `gh workflow run release.yml --ref v1.2.3 -f redistribution_confirmed=true`.
3. The build uses the pinned inputs including the five Archive.org downloads. It runs
   the build, supervisor and web tests, then checks the image's catalogue, server
   links and browser pack hashes without network access. [Packaging](../build/package.sh)
   saves that same tagged image and collects the matching sources before any push.
   If an upstream download fails, existing releases still work.
4. The workflow pushes to GHCR under the lowercased repository path. It takes the
   resulting digest for the online Compose file and publishes the [release assets](release-notes.md).
   If the release fails after the push, check the registry and any draft before
   retrying. Use a fresh version for a replacement release.
5. Check the package's [visibility][access] separately. New packages default to
   private and making a package public is irreversible. For anonymous installs,
   make the cleared package public and test both methods from a clean host without
   credentials. Preserve the previous version and source downloads for rollback.

### Local rehearsal

From a clean checkout, build and [save][save] the private package without uploading
anything. Use a fresh output directory and a matching checkout because the source
archive uses `git archive HEAD`.

```sh
docker build -t nzp-coop:rehearsal .
bash build/package.sh nzp-coop:rehearsal verification/out/rehearsal
```

The offline tarball contains `nzp-coop/compose.yaml`, `image.tar`, a settings
template and notices. [Load][load] the image before [starting Compose][compose-up].
The release workflow adds the online Compose file and checksums after the push.

## Free hosting limits

- **GHCR** allows anonymous public pulls. GitHub currently charges nothing for container image storage or bandwidth and promises at least a month's notice of changes. Its guide specifies 10 GB per layer and a 10-minute upload timeout. It gives no numeric pull allowance. GitHub can throttle excessive usage, so free hosting carries no guarantee of unlimited traffic. [Registry limits][ghcr] · [Billing][packages] · [Usage policy §9][aup]
- **GitHub Releases** allows up to 1,000 files per release, each under 2 GiB, with no published aggregate size or bandwidth cap. Releases follow repository read access. Both measured images fit comfortably as individual archives. [Release limits][releases]
- **Docker Hub** limits anonymous users to 100 pulls per IPv4 address or IPv6 /64 per six hours. Many installs behind a shared address can exhaust that allowance. [Pull limits][pulls]
- **GitHub Actions** includes standard hosted runners for public repositories. Larger runners incur charges. Private builds use a monthly compute allowance. Keep the build on standard runners and distribute through GHCR and Releases. [Actions billing][actions]

[access]: https://docs.github.com/en/packages/learn-github-packages/configuring-a-packages-access-control-and-visibility
[ghcr]: https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry
[packages]: https://docs.github.com/en/billing/concepts/product-billing/github-packages
[releases]: https://docs.github.com/en/repositories/releasing-projects-on-github/about-releases
[aup]: https://docs.github.com/en/site-policy/acceptable-use-policies/github-acceptable-use-policies
[pulls]: https://docs.docker.com/docker-hub/usage/pulls/
[actions]: https://docs.github.com/en/billing/concepts/product-billing/github-actions
[pull]: https://docs.docker.com/reference/cli/docker/image/pull/
[save]: https://docs.docker.com/reference/cli/docker/image/save/
[load]: https://docs.docker.com/reference/cli/docker/image/load/
[compose-up]: https://docs.docker.com/reference/cli/docker/compose/up/
[gpl]: https://spdx.org/licenses/GPL-2.0-or-later.html
[assets]: https://github.com/nzp-team/assets/blob/main/LICENSE.md
[standard]: https://github.com/nzp-team/nzportable/discussions/159
[license]: https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/licensing-a-repository
[kino]: https://archive.org/metadata/kino_20251029
[town]: https://archive.org/metadata/town-update
[der]: https://archive.org/metadata/derriese_20240825_1215
[harvest]: https://archive.org/metadata/harvest-festival
[croft]: https://archive.org/metadata/croft-manor
