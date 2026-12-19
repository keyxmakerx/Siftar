# Releasing Siftar

For maintainers. A release is a version tag; GitHub Actions does the rest.

1. Pick the version, such as `2.1.0`. Set it in `pyproject.toml` and
   `src/siftar/__init__.py` (both must match the tag, or the release stops).
2. In `CHANGELOG.md`, rename `## [Unreleased]` to `## [2.1.0] - YYYY-MM-DD`
   and start a new, empty `## [Unreleased]` above it.
3. Merge that to `main`, then tag it and push the tag:

   ```sh
   git tag -a v2.1.0 -m "Siftar 2.1.0"
   git push origin v2.1.0
   ```

The `release` workflow then:

- runs the linters and the tests with strict privacy logging,
- builds the CPU, Vulkan and ROCm images, starts each one without a network
  or a GPU as a smoke test, and pushes them to
  `ghcr.io/<owner>/siftar` as `2.1.0`, `2.1` and `latest` (CPU),
  `2.1.0-vulkan` and `vulkan`, and `2.1.0-rocm` and `rocm`,
- creates the GitHub release with that version's section of the changelog as
  its notes.

A failed ROCm build doesn't hold up the others. Use plain `x.y.z` versions;
pre-release tags such as `v2.1.0-rc.1` only work if `pyproject.toml` holds the
same text.

**First release only:** packages on GHCR start private. Open the package on
GitHub (your profile → Packages → siftar → Package settings), set its
visibility to public, and link it to this repository, so anyone can pull it.

To try the build without publishing, run the workflow by hand from the
Actions tab ("Run workflow"): it builds and smoke-tests every image and pushes
nothing.
