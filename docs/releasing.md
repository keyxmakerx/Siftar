# Releasing Siftar

For maintainers. A release is a version tag; GitHub Actions does the rest.

1. Pick the version, such as `0.2.0` or `0.2.0-beta.1`. Set it, written
   exactly like that, in `pyproject.toml` and `src/siftar/__init__.py` (both
   must match the tag, or the release stops).
2. In `CHANGELOG.md`, rename `## [Unreleased]` to `## [0.2.0] - YYYY-MM-DD`
   and start a new, empty `## [Unreleased]` above it.
3. Merge that to `main`, then tag it and push the tag:

   ```sh
   git tag -a v0.2.0 -m "Siftar 0.2.0"
   git push origin v0.2.0
   ```

The `release` workflow then:

- runs the linters and the tests with strict privacy logging,
- builds the CPU, Vulkan and ROCm images, starts each one without a network
  or a GPU as a smoke test, and pushes them to
  `ghcr.io/<owner>/siftar` as `0.2.0`, `0.2` and `latest` (CPU),
  `0.2.0-vulkan` and `vulkan`, and `0.2.0-rocm` and `rocm`,
- creates the GitHub release with that version's section of the changelog as
  its notes, marked as a pre-release when the version has a `-` (such as
  `0.2.0-beta.1`). If the release was already made by hand, its notes are
  refreshed instead.

A failed ROCm build doesn't hold up the others. Before 1.0.0, betas also move
`latest`, `vulkan` and `rocm`, because there is no stable release yet; from
1.0.0 on, a beta gets only its own tags (`1.1.0-beta.1`, `1.1.0-beta.1-vulkan`
and so on).

**First release only:** packages on GHCR start private. Open the package on
GitHub (your profile → Packages → siftar → Package settings), set its
visibility to public, and link it to this repository, so anyone can pull it.

To try the build without publishing, run the workflow by hand from the
Actions tab ("Run workflow"): it builds and smoke-tests every image and pushes
nothing.
