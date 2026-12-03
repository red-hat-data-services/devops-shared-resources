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


def test_subteam_mentions_survive_sdk_transport():
    """<!subteam^ID> mentions in verbatim:False blocks are delivered for Slack resolution."""
    policy = OwnershipPolicy(
        {'mappings': {}},
        {'components': {'default': {'slack_team_handle': 'devops'}}},
        team_group_ids={'devops': 'S09GR16TGLA'})
    body = 'test body'
    blocks = policy.blocks({'status': 'failure'}, body, root=True)
    # Owner block has verbatim: False and contains subteam mentions
    owner_block = blocks[1]
    assert owner_block['text']['verbatim'] is False
    assert '<!subteam^S09GR16TGLA>' in owner_block['text']['text']
    assert '<!subteam^S0ABFF86BNE>' in owner_block['text']['text']
    # Guardian tag block also has verbatim: False
    guardian_block = blocks[2]
    assert guardian_block['text']['verbatim'] is False
    assert '<!subteam^S0ABFF86BNE>' in guardian_block['text']['text']
    # SDK transport sends blocks as-is
    response = Mock(status_code=200, headers={})
    response.json.return_value = {'ok': True, 'channel': 'C123', 'ts': '1.2'}
    session = Mock(post=Mock(return_value=response))
    notifier = SlackNotifier('fake', 'C123', session=session)
    notifier.send(body, blocks=blocks, thread_ts='1.1', client_msg_id='test-subteam')
    payload = session.post.call_args[1]['json']
    assert payload['blocks'] == blocks
    # verbatim: False allows Slack to resolve the subteam mention
    assert payload['blocks'][1]['text']['verbatim'] is False
    assert payload['blocks'][2]['text']['verbatim'] is False


def test_verbatim_true_blocks_still_sanitize_arbitrary_content():
    """Body blocks use verbatim:True, preventing Slack from resolving mentions in untrusted text."""
    policy = OwnershipPolicy(
        {'mappings': {}},
        {'components': {'default': {'slack_team_handle': 'devops'}}},
        team_group_ids={'devops': 'S09GR16TGLA'})
    body = '@everyone @here <!subteam^EVIL> arbitrary body'
    blocks = policy.blocks({'status': 'failure'}, body, root=True)
    # Body blocks (index 3+) use verbatim: True
    for b in blocks[3:-1]:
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
    for b in payload['blocks'][3:-1]:
        assert b['text']['verbatim'] is True
