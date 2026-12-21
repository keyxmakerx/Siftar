# Releasing Siftar

For maintainers. A release is a version change merged to `main`; GitHub
Actions does the rest.

1. Pick the version, such as `0.2.0` or `0.2.0-beta.1`. Set it, written
   exactly like that, in `pyproject.toml` and `src/siftar/__init__.py`. Both
   must match, or the release stops.
2. In `CHANGELOG.md`, rename `## [Unreleased]` to `## [0.2.0] - YYYY-MM-DD`
   and start a new, empty `## [Unreleased]` above it.
3. Merge that to `main`.

On every push to `main`, the `release` workflow checks whether the version in
`pyproject.toml` already has a tag. If it has none, and isn't a `.dev`
version, the workflow:

- runs the linters and the tests with strict privacy logging,
- runs the CPU image against brand new Immich servers (the current v3 and v4)
  with generated pictures: tags, rules and transfers are written and undone,
  and the library must end up as it began. It also runs the model converter's
  hand-off with the real converter. If either fails, nothing is published,
- builds the CPU, Vulkan and ROCm images, starts each one without a network
  or a GPU as a smoke test, and pushes them to `ghcr.io/<owner>/siftar` as
  `0.2.0`, `0.2` and `latest` (CPU), `0.2.0-vulkan` and `vulkan`, and
  `0.2.0-rocm` and `rocm`,
- creates the tag `v0.2.0` and the GitHub release, with that version's section
  of the changelog as its notes, marked as a pre-release when the version has
  a `-` (such as `0.2.0-beta.1`).

If the tag already exists, the run stops after the check, so ordinary merges
publish nothing. "Run workflow" on the Actions tab does the same check for
`main` straight away, which is handy when a release run failed part way.
Pushing a `v0.2.0` tag by hand works too, as long as it matches
`pyproject.toml`.

A failed ROCm build doesn't hold up the others. Before 1.0.0, betas also move
`latest`, `vulkan` and `rocm`, because there is no stable release yet; from
1.0.0 on, a beta gets only its own tags (`1.1.0-beta.1`, `1.1.0-beta.1-vulkan`
and so on).

**First release only:** packages on GHCR start private. Open the package on
GitHub (your profile → Packages → siftar → Package settings), set its
visibility to public, and link it to this repository, so anyone can pull it.
