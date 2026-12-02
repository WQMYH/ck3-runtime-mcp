# Publication checks

The repository-owned checker uses Python's standard library and Git. It runs
offline, does not install dependencies, and reports only relative paths, line
numbers, rule names, bounded counts, and the candidate fingerprint.

The local pre-commit hook checks changed staged blobs. The pre-push hook checks
actual outgoing commits and their messages, using Git's four-column pre-push
input. For a new remote ref, the advertised old object is zero, so every commit
reachable from the proposed tip is checked. Existing local tracking refs are
never used as publication baselines. A manual invocation must not invent an old
object or claim that its input came from a server.

The checker includes ignored files when they are tracked; ignore patterns do not
exempt staged blobs. Local databases, saves, credentials, machine paths, private
session locators, and raw logs are rejected. Check rules apply to the checker,
tests, examples, and documentation too. There is no broad test or docs exemption.

Before enabling hooks, inspect the existing repository-local hook configuration
and preserve any existing hooks. For a new repository with no existing hooks,
set `core.hooksPath` to `.githooks` in the repository-local Git configuration.
The two hooks must have executable mode in the index on all platforms.

Both local publication hooks require candidate-bound human review evidence.
Missing, pending, malformed, mismatched, or unverifiable evidence blocks the
operation. A license choice, AI self-review, test pass, CI pass, or a manually
edited status alone is not human approval of a candidate.

The private review state is resolved using `git rev-parse --git-path
publication-state.json`; evidence files stay beside it in
`publication-evidence`. Do not track either. The state uses schema 1 and maps
candidate fingerprints under `reviews`; the initial state has no review records.
An authorized operator records an actual review outcome only after receiving it.
Each settled item needs a unique item name, a decision of `completed`, `withdrawn`,
or `endorsed-ai-review`, and a SHA-256-bound local JSON evidence record. The
evidence binds `schema`, `source`, `candidateTreeSha256`, `reviewItem`, and
`decision`. The source must identify the actual authorized human's decision.
Private transcripts, identities, and local locators stay outside public content.

For an initial content audit, run:

```sh
python -B tools/check_git_publication.py audit-index
```

For the exact staged candidate and review check, run:

```sh
python -B tools/check_git_publication.py staged
```

CI calls the same checker on the entire candidate tree:

```sh
python3 -B tools/check_git_publication.py tree HEAD
```

The tree command is explicitly content-only. It does not read or require private
human review evidence, and its pass establishes neither human approval nor game
acceptance. Run the same tree command locally before the first push. After the
first authorized push, wait for the actual hosted CI result before reporting
publication complete. A workflow file, a local check, and a remote CI pass are
separate facts.

The outgoing checker also verifies that the proposed tips contain the same
checker, CI wrapper, workflow, and hooks as the local checked rules. It never
requires a pre-existing hosted CI run, which would deadlock initial publication.

The checker and hook structure were adapted from an existing repository-owned
publication gate. The original source and its hashes are retained in private
release preparation evidence; they are not shipped as public repository files.


## pre-commit

The same content-only tree check also runs in the shared pre-commit hook set, so
`pre-commit run --all-files` and `.github/workflows/pre-commit.yml` cover the
publication rules together with ordinary file checks.

Install and run:

```sh
pre-commit install
pre-commit run --all-files
```

This hook set is complementary to `.githooks` and
`.github/workflows/publication.yml`. Those files are unchanged.

- pre-commit: shared file checks, a narrow ruff rule set, and the tree-level
  publication check (`python -B tools/check_git_publication.py tree HEAD`).
- `.githooks`: staged-blob and outgoing-history publication guards, including
  local human-review evidence. They run when `core.hooksPath` is set to
  `.githooks`.
- `publication.yml`: the hosted content-only tree check.

Setting `core.hooksPath` replaces Git's default hook directory, so hooks
installed by `pre-commit install` will not run. Use `pre-commit run --all-files`
for this hook set, and keep `.githooks` for the commit and push publication
guards.
