"""Live ownership policy with anonymous GitLab and explicit GitHub access."""
import re
import yaml
import requests
from lib.gap_component_map import normalize_component_name
from lib.gap_notifications.notify_tools import slack_ownership

JIRA_BASE = "https://gitlab.cee.redhat.com/wznoinsk/rhoai-monitoring/-/raw/main/data/"
SLACK_TEAMS_URL = ('https://api.github.com/repos/red-hat-data-services/'
                   'rhods-devops-infra/contents/src/config/team-slack-handles.yaml?ref=main')
REPOSITORY_URL = 'https://api.github.com/repos/red-hat-data-services/rhoai-ops/contents/config/automerge_team_mapping.yaml?ref=main'
GITHUB_SOURCES = {
    'automerge_team_mapping.yaml': REPOSITORY_URL,
    'team-slack-handles.yaml': SLACK_TEAMS_URL,
}
AUTHENTICATED_GITHUB_SOURCES = {
    'automerge_team_mapping.yaml',
    'team-slack-handles.yaml',
}
LIMIT = 1024 * 1024


def fetch_mapping(name, *, ca_bundle=None, github_token=None):
    github_url = GITHUB_SOURCES.get(name)
    authenticated = name in AUTHENTICATED_GITHUB_SOURCES
    options = {}
    if authenticated:
        if not isinstance(github_token, str) or not github_token.strip():
            raise ValueError("GitHub token required for repository ownership mapping")
        # Explicit credentials go only to the fixed repository mapping URL,
        # never GitLab or the public Slack mapping. Do not reuse sessions
        # between these trust domains.
        options['headers'] = {'Authorization': f'Bearer {github_token}',
                              'Accept': 'application/vnd.github.raw+json'}
    session = requests.Session()
    session.trust_env = False
    try:
        with session.get(github_url if github_url is not None else JIRA_BASE + name,
                         timeout=(5, 15), allow_redirects=False,
                         stream=True, verify=True if github_url is not None else (ca_bundle or True),
                         **options) as response:
            if response.status_code != 200:
                if name == 'automerge_team_mapping.yaml':
                    raise ValueError("repository ownership mapping unavailable")
                if name == 'team-slack-handles.yaml':
                    raise ValueError("Slack ownership mapping unavailable")
                raise ValueError("ownership mapping unavailable")
            body = bytearray()
            for chunk in response.iter_content(8192):
                body.extend(chunk)
                if len(body) > LIMIT:
                    raise ValueError("ownership mapping too large")
            return bytes(body)
    finally:
        session.close()


def _names(value):
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, list) or not values or any(
            not isinstance(v, str) or not v.strip() or len(v) > 200 for v in values):
        raise ValueError("invalid Jira ownership")
    return list(dict.fromkeys(values))


def _repository(value):
    if not isinstance(value, str):
        return None
    value = value.lower()
    for prefix in ('https://github.com/', 'github.com/'):
        if value.startswith(prefix):
            value = value[len(prefix):]
            break
    if re.fullmatch(r'[a-z0-9_.-]+', value):
        value = 'red-hat-data-services/' + value
    if not re.fullmatch(r'red-hat-data-services/[a-z0-9_.-]+', value):
        return None
    return value


class OwnershipPolicy:
    def __init__(self, jira, teams, repositories=None):
        if not isinstance(jira, dict) or not isinstance(teams, dict):
            raise ValueError("invalid ownership mapping")
        mappings = jira.get('mappings')
        if not isinstance(mappings, dict):
            raise ValueError("missing Jira mappings")
        if any(not isinstance(k, str) or not k.strip() for k in mappings):
            raise ValueError("invalid Jira ownership key")
        self.jira = {k: _names(v) for k, v in mappings.items()}
        self.default_jira = _names(jira.get('_default', 'DevOps'))
        components = teams.get('components')
        if not isinstance(components, dict) or not isinstance(components.get('default'), dict):
            raise ValueError("missing Slack default")
        default_handle = components['default'].get('slack_team_handle')
        if (not isinstance(default_handle, str) or default_handle == 'unknown'
                or default_handle.lower() in {'here', 'channel', 'everyone'}
                or not re.fullmatch(r'[a-zA-Z0-9_-]+', default_handle)):
            raise ValueError("invalid Slack default handle")
        self.teams = {}
        self._explicit_teams = set()
        for name, value in components.items():
            if not isinstance(name, str) or not name.strip() or not isinstance(value, dict):
                raise ValueError("invalid Slack ownership")
            handle = value.get('slack_team_handle', default_handle)
            if handle == 'unknown':
                handle = default_handle
            if (not isinstance(handle, str) or handle.lower() in {'here', 'channel', 'everyone'}
                    or not re.fullmatch(r'[a-zA-Z0-9_-]+', handle)):
                raise ValueError("invalid Slack handle")
            self.teams[name] = handle
            if name != 'default' and handle != default_handle:
                self._explicit_teams.add(name)

        self.repositories = {}
        self.repository_teams = {}
        if repositories is not None:
            if not isinstance(repositories, dict):
                raise ValueError('invalid repository ownership')
            for field, target, slack in (
                    ('repo_to_component', self.repositories, False),
                    ('repo_to_slack_handle', self.repository_teams, True)):
                mapping = repositories.get(field, {} if slack else None)
                if not isinstance(mapping, dict):
                    raise ValueError('missing repository mapping')
                for key, value in mapping.items():
                    normalized = _repository(key)
                    if normalized is None or normalized in target:
                        raise ValueError('invalid or duplicate repository')
                    if slack:
                        if (not isinstance(value, str) or value.lower() in
                                {'here', 'channel', 'everyone', 'unknown'} or
                                not re.fullmatch(r'[a-zA-Z0-9_-]+', value)):
                            raise ValueError('invalid repository Slack handle')
                        target[normalized] = value
                    else:
                        target[normalized] = _names(value)

    @classmethod
    def load(cls, fetch=None, *, ca_bundle=None, github_token=None):
        fetch = fetch or (lambda name: fetch_mapping(name, ca_bundle=ca_bundle, github_token=github_token))
        jira = yaml.safe_load(fetch('konflux-to-jira-component-map.yaml'))
        teams = yaml.safe_load(fetch('team-slack-handles.yaml'))
        repositories = yaml.safe_load(fetch('automerge_team_mapping.yaml'))
        if not isinstance(repositories, dict):
            raise ValueError('invalid fetched repository ownership')
        return cls(jira, teams, repositories)

    @staticmethod
    def _lookup(mapping, component, default):
        if not isinstance(component, str):
            return default
        return mapping.get(component, mapping.get(normalize_component_name(component), default))

    def extra_fields(self, observation):
        names = (self.repositories.get(_repository(observation.get('repository')), self.default_jira)
                 if observation.get('category') in {'conflict', 'feasibility'} else
                 self._lookup(self.jira, observation.get('component'), self.default_jira))
        return {'components': [{'name': name} for name in names]}

    def resolve_handle(self, observation):
        """Return the Slack team handle for a given observation, or None."""
        if observation.get('category') in {'conflict', 'feasibility'}:
            # Try component-level lookup first so the component team gets
            # tagged instead of a repo-level or global default.  Only use the
            # component path when the component has an explicit (non-default)
            # handle; otherwise fall through to the repo-level mapping so that
            # components with the default handle do not shadow repository_teams.
            component = observation.get('component')
            if (component in self._explicit_teams
                    or (isinstance(component, str)
                        and normalize_component_name(component) in self._explicit_teams)):
                handle = self._lookup(self.teams, component, None)
                if handle is not None:
                    return handle
            return self.repository_teams.get(
                _repository(observation.get('repository')),
                self.teams['default'],
            )
        return self._lookup(
            self.teams, observation.get('component'), self.teams['default'],
        )

    def blocks(self, observation, text, *, root=False):
        """Integrate displayed ownership with the summary without parsing mentions."""
        blocks = []
        root_failure = root and observation.get("status") == "failure"
        if root_failure:
            handle = self.resolve_handle(observation)
            fallback, owner_text, mappings = slack_ownership(handle, observation.get('category', 'build'))
            summary, _, body = text.partition("\n")
            if len(summary) > 2999:
                summary, body = fallback, text
            elif body.startswith("*Component:*"):
                component, _, remaining = body.partition("\n")
                if len(summary) + len(component) + 2 <= 3000:
                    summary, body = summary + "\n" + component, remaining
            # Full-width sections avoid long names squeezing the ownership label.
            # Explicit newlines also separate sections when copied.
            blocks.append({"type": "section", "text": {
                "type": "mrkdwn", "text": (summary or fallback) + "\n", "verbatim": True}})
            # Strip guardian from body — it is already included in owner_text
            # since the template guards the guardian line on owning_team.
            if body.startswith("*Build guardian:* "):
                _, _, body = body.partition("\n")
            # owner_text with @handles; verbatim: False allows Slack to
            # auto-resolve plain @handle mentions into group notifications.
            blocks.append({"type": "section", "text": {
                "type": "mrkdwn", "text": owner_text + "\n", "verbatim": False}})
            text = body
        blocks.extend({"type": "section", "text": {
            "type": "mrkdwn", "text": text[i:i + 3000], "verbatim": True}}
            for i in range(0, len(text), 3000))
        if root_failure:
            blocks.append({"type": "context", "elements": [{
                "type": "mrkdwn", "verbatim": True,
                "text": mappings,
            }]})
        return blocks
