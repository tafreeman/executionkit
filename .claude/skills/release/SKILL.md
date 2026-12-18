---
name: release
description: Prepare and publish an ExecutionKit release through the repository workflows.
---

# Release ExecutionKit

Do not publish from a dirty tree or while required CI checks are failing.

## 1. Prepare the release

1. Run the full local validation skill.
2. Confirm required checks are green on the target commit.
3. Choose the semantic version:
   - major for an incompatible public API change;
   - minor for a backward-compatible feature;
   - patch for a backward-compatible fix.
4. Change `__version__` in `executionkit/__init__.py`.
5. Write `## [x.y.z] - YYYY-MM-DD` in `CHANGELOG.md` from the release notes
   GitHub generates for the merged PR titles since the last tag
   (`gh api repos/tafreeman/executionkit/releases/generate-notes -f tag_name=vx.y.z`);
   feature PRs no longer edit the changelog.
6. Leave an empty `Unreleased` section.
7. Re-run the full local validation skill.
8. Build the wheel and source distribution with `python -m build`.
9. Inspect the archive contents and confirm both report version `x.y.z`.

## 2. Commit, then create the GitHub release

Commit only the intended release changes and merge them through a pull request:

```text
chore(release): x.y.z
```

Once the release commit is on `main`, create the GitHub release, which also
creates the tag:

```bash
gh release create vx.y.z --target main --title "executionkit x.y.z" --notes-file <notes.md>
```

Use the matching changelog section for the notes, and include behavior
changes and migration steps directly.

## 3. Automated publication

Publishing the GitHub release starts `.github/workflows/publish.yml`. Pushing
a tag on its own does not. The workflow:

1. re-runs release verification;
2. builds the distributions and an SBOM;
3. waits for approval on the `pypi` environment, then publishes through PyPI
   trusted publishing.

Do not add a PyPI API token. If publication fails, fix the workflow or trusted
publisher configuration and re-run the failed jobs of that workflow run. Do not
move or recreate a published tag.

Documentation is deployed by `.github/workflows/docs.yml` after successful CI
on `main`; do not push directly to `gh-pages`.

## 4. Confirm the release

After PyPI publication succeeds, confirm the GitHub release, PyPI files, and
documentation all point to the same commit and version.
