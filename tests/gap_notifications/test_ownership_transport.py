from unittest.mock import Mock
from lib.gap_notifications.notify_tools import SlackNotifier
from lib.gap_notifications.ownership import OwnershipPolicy


def test_isolated_blocks_survive_sdk_transport():
    policy = OwnershipPolicy({'mappings': {}}, {'components': {'default': {'slack_team_handle': 'devops'}}})
    body = '@everyone @here arbitrary body'
    blocks = policy.blocks({'status': 'failure'}, body, root=True)
    response = Mock(status_code=200, headers={})
    response.json.return_value = {'ok': True, 'channel': 'C123', 'ts': '1.2'}
    session = Mock(post=Mock(return_value=response))
    notifier = SlackNotifier('fake', 'C123', session=session)
    assert notifier.send(body, blocks=blocks, thread_ts='1.1', client_msg_id='test-id') == {'channel': 'C123', 'ts': '1.2'}
    assert session.post.call_count == 1
    args, kwargs = session.post.call_args
    assert args[0] == 'https://slack.com/api/chat.postMessage'
    payload = kwargs['json']
    assert payload['blocks'] == blocks
    assert payload['text'] == body
    assert payload['thread_ts'] == '1.1'
    assert payload['client_msg_id'] == 'test-id'
    assert payload['unfurl_links'] is False and payload['unfurl_media'] is False


def test_plain_handles_survive_sdk_transport():
    """Plain @handle mentions in verbatim:False blocks are delivered for Slack auto-resolution."""
    policy = OwnershipPolicy(
        {'mappings': {}},
        {'components': {'default': {'slack_team_handle': 'devops'}}})
    body = 'test body'
    blocks = policy.blocks({'status': 'failure'}, body, root=True)
    # Owner block has verbatim: False and contains plain @handles
    owner_block = blocks[1]
    assert owner_block['text']['verbatim'] is False
    assert '@devops' in owner_block['text']['text']
    assert '<!subteam^' not in owner_block['text']['text']
    # SDK transport sends blocks as-is
    response = Mock(status_code=200, headers={})
    response.json.return_value = {'ok': True, 'channel': 'C123', 'ts': '1.2'}
    session = Mock(post=Mock(return_value=response))
    notifier = SlackNotifier('fake', 'C123', session=session)
    notifier.send(body, blocks=blocks, thread_ts='1.1', client_msg_id='test-handle')
    payload = session.post.call_args[1]['json']
    assert payload['blocks'] == blocks
    # verbatim: False allows Slack to auto-resolve the @handle
    assert payload['blocks'][1]['text']['verbatim'] is False


def test_verbatim_true_blocks_still_sanitize_arbitrary_content():
    """Body blocks use verbatim:True, preventing Slack from resolving mentions in untrusted text."""
    policy = OwnershipPolicy(
        {'mappings': {}},
        {'components': {'default': {'slack_team_handle': 'devops'}}})
    body = '@everyone @here <!subteam^EVIL> arbitrary body'
    blocks = policy.blocks({'status': 'failure'}, body, root=True)
    # Body blocks (index 2+) use verbatim: True
    for b in blocks[2:-1]:
        assert b['text']['verbatim'] is True
    # Summary block also uses verbatim: True
    assert blocks[0]['text']['verbatim'] is True
    # SDK transport preserves verbatim flags
    response = Mock(status_code=200, headers={})
    response.json.return_value = {'ok': True, 'channel': 'C123', 'ts': '1.2'}
    session = Mock(post=Mock(return_value=response))
    notifier = SlackNotifier('fake', 'C123', session=session)
    notifier.send(body, blocks=blocks, thread_ts='1.1', client_msg_id='test-sanitize')
    payload = session.post.call_args[1]['json']
    for b in payload['blocks'][2:-1]:
        assert b['text']['verbatim'] is True
