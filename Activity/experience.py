"""The published page contract for configurable activities."""

from hashlib import sha256
import json

from Activity.presentation import presentation


PROGRESS_FIELDS = ('personal', 'space')
ACTIONS = ('publish', 'claim_points', 'contribute', 'claim_personal', 'claim_space')


def activity_experience(config):
    source = config.get('experience')
    if not isinstance(source, dict) or type(source.get('schema')) is not int or source['schema'] != 1:
        return None

    sections = source.get('sections', [])
    actions = source.get('actions', [])
    if not isinstance(sections, list) or len(sections) > 12 or not isinstance(actions, list) or len(actions) > len(ACTIONS):
        return None
    if any(action not in ACTIONS for action in actions) or len(set(actions)) != len(actions):
        return None

    blocks = []
    for section in sections:
        if not isinstance(section, dict) or section.get('kind') not in ('text', 'image', 'progress', 'rules'):
            return None
        kind = section['kind']
        block = {'kind': kind}
        for field, limit in (('title', 100), ('title_en', 120), ('body', 1500), ('body_en', 1800)):
            if field in section:
                value = section[field]
                if not isinstance(value, str) or len(value) > limit:
                    return None
                block[field] = value.strip()
        if kind == 'image':
            visual = presentation({'presentation': {'artwork_url': section.get('url')}})
            if not visual:
                return None
            block['url'] = visual['artwork_url']
        if kind == 'progress':
            if section.get('metric') not in PROGRESS_FIELDS:
                return None
            block['metric'] = section['metric']
        blocks.append(block)

    result = {'schema': 1, 'sections': blocks, 'actions': actions}
    revision = json.dumps([presentation(config), result], ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return {**result, 'revision': sha256(revision.encode()).hexdigest()[:16]}


def activity_catalog_item(payload):
    fields = (
        'key', 'original_key', 'edition', 'title', 'title_en', 'summary', 'summary_en',
        'theme', 'presentation', 'starts_at', 'ends_at', 'newly_claimed', 'space_total', 'target',
    )
    item = {key: payload[key] for key in fields if key in payload}
    if data := payload.get('record_shop'):
        item['record_shop'] = {key: data[key] for key in ('points', 'thresholds')}
    if data := payload.get('explorer'):
        item['explorer'] = {
            'completed_count': data['completed_count'],
            'rewards': [{'claimable': reward['claimable']} for reward in data['rewards']],
        }
    if data := payload.get('bgm'):
        item['bgm'] = {'tracks': [{'owned': track['owned']} for track in data['tracks']]}
    if data := payload.get('friendly_neighbor'):
        item['friendly_neighbor'] = {
            'web_points': data['web_points'],
            'rewards': [{key: reward[key] for key in ('key', 'threshold', 'resource_type')} for reward in data['rewards']],
        }
    if data := payload.get('starry_night'):
        item['starry_night'] = {key: data[key] for key in ('streak_days', 'target_days', 'window_start', 'window_end')}
    return item


def activity_card(campaign, run):
    from Activity.reruns import edition_fields

    theme = {
        'annual_explorer': 'explorer', 'bgm_collection': 'bgm', 'number_duel': 'number_duel',
        'landlord': 'landlord', 'shuangkou': 'shuangkou', 'mahjong': 'mahjong',
    }.get(campaign.config.get('mode'), campaign.config.get('theme', ''))
    return dict(
        **edition_fields(campaign), key=campaign.key, title=campaign.title, title_en=campaign.title_en,
        summary=campaign.summary, summary_en=campaign.summary_en, theme=theme,
        starts_at=run.claimed_at.timestamp(), ends_at=run.ends_at.timestamp() if run.ends_at else None,
        active=run.is_active(), presentation=presentation(campaign.config),
    )
