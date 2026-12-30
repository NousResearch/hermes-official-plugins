# Engineering Review Packet — Weixin Group Approval Authorization

## Requirement and risk

Upstream issue: [#1329](https://github.com/NousResearch/hermes-official-plugins/issues/1329).

An excluded member of an admitted Weixin group could answer `yes` during a pending dangerous-command approval and reach the approval-dispatch path. Ordinary group admission set `dm_approved=True`; the registered sender authorization check affected indexing but not dispatch. This is an R2 authorization-boundary fix with no deployment or release action.

The required invariants are:

- A registered group-sender check must return literal `True` before dedup, index, context/media, or approval dispatch.
- `False`, `None`, non-boolean results, and authorization failures are rejected without those side effects.
- With no registered check, existing group behavior is preserved.
- A valid member keeps the bare-approval lane, and DM pairing behavior remains unchanged.

## Base and code head

- Base: `33c891aec59b045d53af2ac72910421b17b1d489` (`upstream/main`).
- Reviewed code head: `f976e697bdf7b83d99179757a7692e25e7443b19`.
- Branch: `fix/weixin-group-approval-authorization`.

The code-head commit changes only `adapter.py` and `tests/test_weixin_plaintext_approval_replies.py`. The gate is placed at the adapter trust boundary, before persistent or approval-related work. The alternative `dm_approved OR sender_authorized` was rejected because ordinary group admission already makes `dm_approved=True`, so it cannot close the bypass.

## Verification

All target-controlled tests ran inside `bwrap` with no external network, read-only source/toolchain, scratch-only `HOME`/temporary writes, and bounded CPU, memory, process, file-size, and wall-clock limits.

| Check | Status | Evidence |
|---|---|---|
| Unpatched reproduction | PASS (failed as required) | Excluded sender reached `handle_message` once; patched behavior must reject it |
| Focused approval suite | PASS | 7 passed: denied/unknown/error rejection, no-check compatibility, and authorized-member approval |
| Complete Weixin suite | PASS | 303 passed, 3 skipped after final edits and mutation restoration |
| Targeted mutation check | PASS (failed as required) | `is not True` changed to `is False`; unknown/error cases failed and were restored. This is a focused mutation, not a full `mutmut` score |
| Admission validator | PASS | `validate_plugin_dir(Path("weixin"))`: all manifest, isolated `register()`, declaration, and security-scan checks passed |
| Python syntax | PASS | Both changed files compiled in memory |
| Whitespace | PASS | `git diff --check` passed |
| Ruff | NOT RUN | Not installed; no dependency was installed for linting |
| Bootstrap manifest command | BLOCKED | The wrapper attempted dependency installation in the no-network environment and was not rerun. The direct admission validator above covers the actual admission checks |

The admission validator retains its existing private-core-import warning; it introduced no new warning. No dependencies, schema, credentials, or state migrations were added.

## Findings and independent review

- **Authorization bypass:** group-chat admission was incorrectly used as sender authorization for final dispatch. Fixed at the adapter boundary before side effects.
- **Fail-closed behavior:** denied, unknown, and failed authorization results all reject. Explicitly covered by the new parameterized tests.
- **Compatibility:** the no-check legacy group path and permitted plaintext approvals are retained.
- **Independent reviewer:** pending. Two reviewer-role attempts returned no findings before being stopped; a standard independent audit is in progress. Its verdict and any findings must be resolved before merge; this packet does not represent review as complete.

## Recovery

Revert the code-head commit(s) if the change causes an unexpected authorization regression. No stored data, schema, credentials, or migration state needs recovery. Reverting restores the prior adapter behavior and removes the gate without touching user configuration.

## Human sign-off

The independent code review is separate from merge authorization. Human approval is required before merging or releasing this change. This packet does not authorize a merge, deployment, or catalog pin update.
