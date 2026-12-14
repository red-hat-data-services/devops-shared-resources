# Component ownership

The production monitor hook fetches `data/konflux-to-jira-component-map.yaml`
from the `main` branch of `https://gitlab.cee.redhat.com/wznoinsk/rhoai-monitoring`
and `src/config/team-slack-handles.yaml` from the `main` branch of
`https://github.com/red-hat-data-services/rhods-devops-infra` once per active
pass with observations. No production snapshot is embedded. Disabled and monitor
dry-run paths do not fetch; preview fetches mappings but does not contact Jira
or Slack. Direct Dispatcher callers retain previous behavior unless supplied
an ownership policy.

Internal GitLab access must work anonymously from the runner for the Jira map.
The Slack-team map is fetched anonymously from public `raw.githubusercontent.com`
with TLS verification enabled; the optional corporate CA bundle applies only to
the internal GitLab request. TLS verification stays enabled;
corporate CA chains may be supplied explicitly through the hook's
`ownership_ca_bundle` argument (a CA bundle path), or the explicit non-secret
`GAP_OWNERSHIP_CA_BUNDLE` environment setting for deployed CLI/workflow runs.
The explicit hook argument wins. Active default mapping loads also read `GH_TOKEN`
(or `GITHUB_TOKEN` as fallback), including in preview, for the private GitHub mapping
below. Preview never reads Jira/Slack credentials or creates their clients/journal;
injected offline mapping loads do not read GitHub credentials. Disabled/dry-run
paths and passes without observations do not read the GitHub token.
TLS verification remains enabled with the supplied bundle. GitLab requests remain
anonymous. No netrc, ambient proxies, or redirects are used for mapping fetches. Responses are capped
at 1 MiB and use 5-second connect / 15-second read timeouts. Fetches and schema
or safe-YAML parsing failures isolate the notification pass: delivery stops,
without affecting promotion decisions. No stale-map fallback is used.

Exact component keys win; only the existing numeric multi-segment release
suffix normalization is applied afterward (`api-v3-4`, not intrinsic `api-v2`).
Incident identity remains unchanged. Failed task names and conforma suppression
metadata do not influence ownership. Jira string or list values become Jira
components only on creation; existing issues are never reassigned. Jira ownership
entries come from the root `mappings` object; `_default` is read from the root.
Metadata, task-routing, and suppression keys are ignored. Missing
components (including repository-scoped conflict/feasibility incidents) use
`_default`, or DevOps when absent.

Slack always mentions `@openshift-ai-devops-build-guardian` on root failure
notifications. It also tags the mapped component team using
`components.<name>.slack_team_handle`, falling back to
`components.default.slack_team_handle` for absent/unknown components or missing
handles, including explicit `unknown` handles. `slack_team_channel` is ignored: explicit notification channel routing
is unchanged. Root failures use a single-column layout: failure summary/component,
then **Owning team:** @mapped-handle on its own full-width line, followed by
repository and failure details. Explicit line endings keep these sections
separate when copied. Handles are emitted as plain `@handle` text in one dedicated block with
`verbatim: false`; `chat.postMessage` is called with `link_names: true`, so
Slack resolves and notifies the named user groups. All non-mention sections
remain `verbatim: true`.
A compact context footer links directly to the Slack-team map on GitHub and the
Jira-component map on GitLab, so readers can find where ownership is maintained.
Replies and recovery do not add this ownership/footer layout or re-ping teams.
All section text respects Slack's 3000-character limit, with oversized summary
text retained in the body. Two-column fields are avoided so long component
names do not squeeze or run into the ownership label.
Top-level fallback text is unchanged. Reserved broadcast handles (`here`,
`channel`, `everyone`) and malformed handles are rejected before delivery. No
usergroup lookup API or `usergroups:read` scope is required; `link_names: true`
lets Slack resolve the validated group handles while posting. Slack-side handle
existence is not verified by offline tests. Root failures notify the build
guardian and mapped component team; replies and recovery do not re-ping teams.
Existing replay suppression is unchanged. Runner Python HTTPS trust/access to
internal GitLab is assumed; no CA provisioning or trust-store changes are made.
TLS verification and the optional CA override remain in place. Tests inject
mapping fetches and fake services; they require no authenticated access.

### Repository ownership for conflict and feasibility

Active policy loads additionally fetch the live private
[rhoai-ops repository mapping](https://github.com/red-hat-data-services/rhoai-ops/blob/main/config/automerge_team_mapping.yaml)
once from the fixed GitHub Contents API endpoint on `api.github.com`, using its
raw response media type and `ref=main`. The monitor explicitly passes its existing
`GH_TOKEN` (or `GITHUB_TOKEN`) as a bearer token. The app installation/token must
have Contents read access to `red-hat-data-services/rhoai-ops`; the monitor's
ordinary GitHub repository access does not prove this permission. No new token
is provisioned by this change, and installation access remains to be verified
on the runner.

Only this fixed API request receives the token. Each fetch uses a separate
session with ambient authentication/proxies disabled, bounded size/time, TLS
verification, no redirects, and no internal GitLab CA override for GitHub.
Missing tokens, denied access (including private-file 404), and redirects fail
closed without anonymous fallback or notification delivery. Direct policy callers
using default fetching must pass `github_token` explicitly; injected fetchers
remain supported for offline tests without credentials.
`repo_to_component` (string or list of Jira component names) is required.
`repo_to_slack_handle` (one explicit handle) is optional and defaults to an empty
mapping for compatibility before the upstream rollout; when present it must be
a mapping. Invalid schema fails policy loading conservatively. Repository keys are case-normalized;
collisions are rejected. Bare slugs apply only to GitHub's
`red-hat-data-services` organization, never other organizations or hosts.

Only conflict/feasibility use these maps; build routing stays component-based.
Unmapped repositories use configured Jira and Slack defaults independently.
A mapped Jira owner does not imply a Slack owner: missing explicit Slack handles
still use the Slack default, never inferred or multi-team mentions. Repository
incident footers link to this source. Existing issues are not reassigned on replay.
