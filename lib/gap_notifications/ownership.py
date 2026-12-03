"""Live ownership policy with anonymous GitLab and explicit GitHub access."""
import re
import yaml
import requests
from lib.gap_component_map import normalize_component_name
from lib.gap_notifications.notify_tools import (
    slack_ownership, BUILD_GUARDIAN_SLACK_HANDLE, BUILD_GUARDIAN_SLACK_GROUP_ID
)

BASE = "https://gitlab.cee.redhat.com/wznoinsk/rhoai-monitoring/-/raw/main/data/"
REPOSITORY_URL = 'https://api.github.com/repos/red-hat-data-services/rhoai-ops/contents/config/automerge_team_mapping.yaml?ref=main'
TEAM_HANDLES_URL = 'https://api.github.com/repos/red-hat-data-services/rhods-devops-infra/contents/src/config/team-slack-handles.yaml?ref=main'
GITHUB_SOURCES = {
    'automerge_team_mapping.yaml': REPOSITORY_URL,
    'team-slack-handles.yaml': TEAM_HANDLES_URL,
}
LIMIT = 1024 * 1024


def fetch_mapping(name, *, ca_bundle=None, github_token=None):
    github_url = GITHUB_SOURCES.get(name)
    options = {}
    if github_url is not None:
        if not isinstance(github_token, str) or not github_token.strip():
            raise ValueError("GitHub token required for repository ownership mapping")
        # Explicit credentials go only to fixed API URLs, never GitLab or
        # redirects. Do not reuse sessions between the two trust domains.
        options['headers'] = {'Authorization': f'Bearer {github_token}',
                              'Accept': 'application/vnd.github.raw+json'}
    session = requests.Session()
    session.trust_env = False
    try:
        with session.get(github_url if github_url is not None else BASE + name,
                         timeout=(5, 15), allow_redirects=False,
                         stream=True, verify=True if github_url is not None else (ca_bundle or True),
                         **options) as response:
            if response.status_code != 200:
                raise ValueError("repository ownership mapping unavailable" if github_url is not None
                                 else "ownership mapping unavailable")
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
    def __init__(self, jira, teams, repositories=None, *, team_group_ids=None):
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

        self.team_group_ids = {}
        if isinstance(team_group_ids, dict):
            for h, gid in team_group_ids.items():
                if (isinstance(h, str) and isinstance(gid, str)
                        and h.strip() and re.fullmatch(r'S[A-Z0-9]+', gid)):
                    self.team_group_ids[h] = gid

    @classmethod
    def load(cls, fetch=None, *, ca_bundle=None, github_token=None):
        fetch = fetch or (lambda name: fetch_mapping(name, ca_bundle=ca_bundle, github_token=github_token))
        jira = yaml.safe_load(fetch('konflux-to-jira-component-map.yaml'))
        teams = yaml.safe_load(fetch('rhoai-component-data.yaml'))
        repositories = yaml.safe_load(fetch('automerge_team_mapping.yaml'))
        if not isinstance(repositories, dict):
            raise ValueError('invalid fetched repository ownership')
        team_group_ids = {}
        try:
            handles_data = yaml.safe_load(fetch('team-slack-handles.yaml'))
            if isinstance(handles_data, dict):
                components = handles_data.get('components')
                if isinstance(components, dict):
                    for comp_data in components.values():
                        if isinstance(comp_data, dict):
                            handle = comp_data.get('slack_team_handle')
                            group_id = comp_data.get('slack_group_id')
                            if (isinstance(handle, str) and isinstance(group_id, str)
                                    and handle.strip() and group_id.strip()):
                                team_group_ids[handle] = group_id
        except Exception:
            pass
        return cls(jira, teams, repositories, team_group_ids=team_group_ids)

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

    def blocks(self, observation, text, *, root=False):
        """Integrate displayed ownership with the summary without parsing mentions."""
        blocks = []
        root_failure = root and observation.get("status") == "failure"
        if root_failure:
            handle = (self.repository_teams.get(_repository(observation.get('repository')), self.teams['default'])
                      if observation.get('category') in {'conflict', 'feasibility'} else
                      self._lookup(self.teams, observation.get("component"), self.teams["default"]))
            fallback, owner_text, mappings = slack_ownership(handle, observation.get('category', 'build'))
            # Transform display-only handles into real Slack group mentions.
            # BUILD_GUARDIAN is always transformed (constant group ID).
            owner_text = owner_text.replace(
                '@' + BUILD_GUARDIAN_SLACK_HANDLE,
                '<!subteam^' + BUILD_GUARDIAN_SLACK_GROUP_ID + '>')
            # Owning team is transformed only when a group_id mapping exists;
            # otherwise the backtick-wrapped display-only handle is kept.
            group_id = self.team_group_ids.get(handle)
            if group_id:
                owner_text = owner_text.replace(
                    '`@' + handle + '`',
                    '<!subteam^' + group_id + '>')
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
            # owner_text with real mentions; verbatim: False allows Slack to
            # resolve <!subteam^ID> into actual group notifications.
            blocks.append({"type": "section", "text": {
                "type": "mrkdwn", "text": owner_text + "\n", "verbatim": False}})
            # Global build guardian ping on all root failures, regardless of
            # component, ensures the guardian group is always notified.
            blocks.append({"type": "section", "text": {
                "type": "mrkdwn",
                "text": '<!subteam^' + BUILD_GUARDIAN_SLACK_GROUP_ID + '>',
                "verbatim": False}})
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
