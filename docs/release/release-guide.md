# Preview release guide

Haris is a preview and not for production use. Use one version across the API, UI and infrastructure; Haris Preflight
keeps its own version.

## Version rules

- `0.1.0` is the first tagged preview.
- `0.1.x` releases contain bug fixes only.
- A new `0.x.0` version can add features, change defaults or introduce breaking changes. Include upgrade notes.
- `1.0.0` is reserved for when the owner decides Haris is ready for production.
- Git tags use `v` plus the version, such as `v0.1.0`. Never move or reuse a published tag; fix mistakes in a new patch version.
- Every `0.x` GitHub release is marked as a pre-release.
- Add a changelog entry in the same PR for every user-visible change.

## Owner release checklist

1. Review and merge the PR. Fill in the release date in `CHANGELOG.md` before merging.
2. Wait until all checks on `main` pass.
3. Tag the merge commit and push the tag:

   ```bash
   git checkout main
   git pull
   git tag -a v0.1.0 -m "Haris 0.1.0 (preview)"
   git push origin v0.1.0
   ```

4. Check that the UI workflow passed and the package shows `0.1.0`, `0.1` and `latest`.
5. Draft a GitHub release for `v0.1.0`, mark it as a pre-release, and use the release text below.
6. Test from a new folder: clone `v0.1.0`, run the local demo and check the preview label.
7. Start the next release spec only after the owner confirms `v0.1.0` is out.

### Release text

```markdown
# Haris 0.1.0 (preview)

This is the first tagged version of Haris. **It's a preview for evaluation and learning, not for production use.**
There is no support agreement, and features, settings and defaults can change between versions.

- Read the [known limitations](https://github.com/jamelachahbar/haris-ai/blob/v0.1.0/docs/release/known-limitations.md) before you share a deployment.
- Experimental features are off by default.
- Need a fixed setup? Use the tag `v0.1.0`, or the UI image `ghcr.io/jamelachahbar/haris-ai-ui:0.1.0`.

**Already using Haris?** Nothing changes until you update. If you use the UI image with `latest`, note that `latest`
now follows releases instead of every change on `main`.
```

## If something is wrong

- Before the tag: revert the PR.
- After the tag: fix it and release `v0.1.1`. Don't delete or move `v0.1.0`.
