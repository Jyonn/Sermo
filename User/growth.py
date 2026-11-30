import re
from dataclasses import dataclass


GROWTH_THRESHOLDS = [
    0, 40, 100, 180, 280, 400, 550, 730, 950,
    1200, 1500, 1850, 2250, 2700, 3200, 3800, 4500, 5300,
]

DAILY_GROWTH_LIMIT = 40
WEEKLY_GROWTH_LIMIT = 100


@dataclass(frozen=True)
class GrowthEventRule:
    key: str
    category: str
    title: str
    points: int
    period: str = 'once'


EVENT_RULES = {
    rule.key: rule for rule in (
        GrowthEventRule('explore:avatar', 'explore', '更换头像', 20),
        GrowthEventRule('explore:image', 'explore', '首次发送图片', 20),
        GrowthEventRule('explore:audio', 'explore', '首次发送语音', 20),
        GrowthEventRule('explore:location', 'explore', '首次分享位置', 25),
        GrowthEventRule('explore:video', 'explore', '首次发送视频', 25),
        GrowthEventRule('explore:file', 'explore', '首次发送文件', 15),
        GrowthEventRule('explore:link', 'explore', '首次发送链接卡片', 10),
        GrowthEventRule('explore:sticker_collect', 'explore', '首次收藏表情包', 10),
        GrowthEventRule('explore:sticker_create', 'explore', '首次制作表情包', 20),
        GrowthEventRule('explore:sticker_send', 'explore', '首次发送表情包', 10),
        GrowthEventRule('explore:message_reply', 'explore', '首次引用回复消息', 10),
        GrowthEventRule('explore:map_access', 'explore', '首次分享足迹', 20),
        GrowthEventRule('explore:share_statement', 'explore', '首次在聊天中分享发言', 15),
        GrowthEventRule('explore:pin_message', 'explore', '首次锁定消息', 10),
        GrowthEventRule('explore:square_statement', 'explore', '首次发表发言', 20),
        GrowthEventRule('explore:square_image', 'explore', '首次发表图片发言', 15),
        GrowthEventRule('explore:square_audio', 'explore', '首次发表语音发言', 20),
        GrowthEventRule('explore:square_video', 'explore', '首次发表视频发言', 25),
        GrowthEventRule('explore:square_friends', 'explore', '首次发表好友圈发言', 10),
        GrowthEventRule('explore:square_comment', 'explore', '首次评论发言', 15),
        GrowthEventRule('explore:square_reply', 'explore', '首次回复评论', 15),
        GrowthEventRule('explore:square_like', 'explore', '首次点赞发言', 5),
        GrowthEventRule('explore:square_comment_like', 'explore', '首次点赞评论', 5),
        GrowthEventRule('explore:install_webapp', 'explore', '安装 WebApp', 40),
        GrowthEventRule('explore:first_personalization', 'explore', '首次使用个性化', 15),
        GrowthEventRule('explore:welcome', 'explore', '自定义欢迎消息', 15),
        GrowthEventRule('explore:create_group', 'explore', '首次创建群聊', 30),
        GrowthEventRule('explore:online_reminder', 'explore', '开启上线提醒', 15),
        GrowthEventRule('explore:custom_background', 'explore', '上传聊天背景', 25),
        GrowthEventRule('social:qr_friend', 'social', '二维码结识认证好友', 40),
        GrowthEventRule('security:password', 'security', '设置密码', 20),
        GrowthEventRule('security:email', 'security', '认证邮箱', 30),
        GrowthEventRule('security:phone', 'security', '绑定手机', 30),
        GrowthEventRule('security:bark', 'security', '绑定即时提醒', 15),
        GrowthEventRule('vip:permanent', 'vip', '获得永久 VIP', 500),
        GrowthEventRule('achievement:conversations_100', 'achievement', '完成 100 次有效会话', 80),
        GrowthEventRule('achievement:contacts_10', 'achievement', '与 10 位联系人有效互动', 60),
        GrowthEventRule('achievement:active_months_5', 'achievement', '连续活跃 5 个月', 120),
        GrowthEventRule('achievement:groups_5', 'achievement', '参与 5 个活跃群聊', 80),
        GrowthEventRule('achievement:weekly_goals_10', 'achievement', '完成 10 次周目标', 100),
    )
}

PERIODIC_EVENT_RULES = (
    (re.compile(r'^activity:rerun:[1-9][0-9]*:[a-f0-9]{32}$'), GrowthEventRule('', 'activity', '返场奖励兑换', 10)),
    (re.compile(r'^daily:first_verified_communication:\d{4}-\d{2}-\d{2}$'), GrowthEventRule('', 'daily', '今日首次有效沟通', 5, 'daily')),
    (re.compile(r'^daily:verified_conversation:\d{4}-\d{2}-\d{2}:[^:]+$'), GrowthEventRule('', 'daily', '完成有效双向会话', 8, 'daily')),
    (re.compile(r'^daily:verified_group:\d{4}-\d{2}-\d{2}:[^:]+$'), GrowthEventRule('', 'daily', '参与有效群聊', 6, 'daily')),
    (re.compile(r'^daily:verified_media:\d{4}-\d{2}-\d{2}:[^:]+:(image|audio|video|location)$'), GrowthEventRule('', 'daily', '使用有效媒体消息', 4, 'daily')),
    (re.compile(r'^daily:different_contact:\d{4}-\d{2}-\d{2}:[^:]+$'), GrowthEventRule('', 'daily', '与不同联系人沟通', 4, 'daily')),
    (re.compile(r'^daily:verified_reply:\d{4}-\d{2}-\d{2}:[^:]+$'), GrowthEventRule('', 'daily', '完成有效回复', 3, 'daily')),
    (re.compile(r'^weekly:active_3_days:\d{4}-W\d{2}$'), GrowthEventRule('', 'weekly', '本周活跃 3 天', 20, 'weekly')),
    (re.compile(r'^weekly:active_5_days:\d{4}-W\d{2}$'), GrowthEventRule('', 'weekly', '本周活跃 5 天', 25, 'weekly')),
    (re.compile(r'^weekly:contacts_3:\d{4}-W\d{2}$'), GrowthEventRule('', 'weekly', '本周联系 3 位好友', 20, 'weekly')),
    (re.compile(r'^weekly:groups_2:\d{4}-W\d{2}$'), GrowthEventRule('', 'weekly', '本周参与 2 个群聊', 15, 'weekly')),
    (re.compile(r'^weekly:media_3:\d{4}-W\d{2}$'), GrowthEventRule('', 'weekly', '本周使用 3 类媒体', 10, 'weekly')),
    (re.compile(r'^weekly:new_friend_conversation:\d{4}-W\d{2}:[^:]+$'), GrowthEventRule('', 'social', '与新认证好友首次双向沟通', 20, 'weekly')),
    (re.compile(r'^social:qr_friend:\d{4}-\d{2}:[12]$'), GrowthEventRule('', 'social', '二维码结识认证好友', 40, 'monthly')),
    (re.compile(r'^social:group_discussion:\d{4}-W\d{2}:[^:]+$'), GrowthEventRule('', 'social', '促成群聊有效讨论', 30, 'weekly')),
    (re.compile(r'^social:active_4_weeks:\d{4}-W\d{2}$'), GrowthEventRule('', 'social', '连续活跃 4 周', 60, 'once')),
)


def resolve_event_rule(event_key):
    entry = re.fullmatch(r'activity:number_duel_(entry|refund):[0-9a-f]{32}:(10|20|50)', event_key)
    if entry:
        spend = entry.group(1) == 'entry'
        return GrowthEventRule('', 'activity', '数字交锋入场' if spend else '数字交锋退款', int(entry.group(2)) * (-1 if spend else 1))
    duel = re.fullmatch(r'activity:number_duel:[0-9a-f]{32}:(10|20|40|50|100)', event_key)
    if duel:
        return GrowthEventRule('', 'activity', '数字交锋对局奖励', int(duel.group(1)))
    rule = EVENT_RULES.get(event_key)
    if rule is not None:
        return rule
    for pattern, periodic_rule in PERIODIC_EVENT_RULES:
        if pattern.fullmatch(event_key):
            return periodic_rule
    return None


CAPABILITY_LEVEL_FALLBACKS = {
    'chat.message.send.image': 2,
    'chat.message.send.audio': 3,
    'chat.message.send.location': 3,
    'menu.profile.avatar.custom': 4,
    'chat.group.create': 4,
    'chat.group.invite': 4,
    'menu.profile.nickname': 5,
    'chat.group.rename': 5,
    'chat.message.send.video': 5,
    'menu.profile.welcome': 6,
    'menu.sticker.create': 6,
    'chat.reminder.online': 7,
    'chat.message.download.audio': 8,
    'menu.personalization.background': 1,
    'menu.personalization.background.use.custom': 8,
}

CHAT_BACKGROUND_LEVELS = {
    'default': 1, 'paper': 2, 'mint': 3, 'comic': 5,
    'zen': 6, 'dragon': 8, 'bauhaus': 8, 'mosaic': 9,
    'aurora-sky': 14, 'newsprint': 15, 'hologram': 15,
    'frienden-night': 17, 'frienden-garden': 17, 'noir-film': 18,
    'custom': 8,
}

@dataclass(frozen=True)
class SingerAvatarFrame:
    level: int
    title: str
    title_en: str
    rarity: str


SINGER_AVATAR_FRAMES = {
    'joker-xue': SingerAvatarFrame(14, '薛之谦 · 星舱来信', 'Joker Xue · Signal from Orbit', 'epic'),
    'khalil-fong': SingerAvatarFrame(15, '方大同 · 木弦留声', 'Khalil Fong · Acoustic Soul', 'epic'),
    'gem': SingerAvatarFrame(17, '邓紫棋 · 赤金耀光', 'G.E.M. · Golden Radiance', 'legendary'),
    'eason-chan': SingerAvatarFrame(18, '陈奕迅 · 梦幕回响', 'Eason Chan · Encore in the Dark', 'legendary'),
}


PERSONALIZATION_LEVELS = {
    'chat_bubble_style': {
        'default': 1, 'comic': 2, 'typewriter': 4,
        'zen': 6, 'newspaper': 7, 'hero': 9,
        'bauhaus': 10, 'receipt': 11, 'dragon': 12, 'mosaic': 13,
        'liquid-glass': 14, 'niko': 16, 'fufu': 17,
    },
    'avatar_frame_style': {
        'none': 1, 'orbit': 2, 'polaroid': 3, 'aurora': 7,
        'papercut': 9, 'mechanical': 13, 'niko-run': 16, 'fufu-wave': 17,
        **{style: frame.level for style, frame in SINGER_AVATAR_FRAMES.items()},
    },
}

ACTIVITY_PERSONALIZATION = {
    'chat_background_theme': {'starry-night', 'explorer-duality'},
    'chat_bubble_style': {'baxian-lv', 'baxian-zhongli', 'baxian-he', 'explorer-ai'},
    'avatar_frame_style': {'spider-web', 'explorer-conan'},
}

VIP_OR_LEVEL_PERSONALIZATION = {
    ('chat_bubble_style', 'niko'), ('chat_bubble_style', 'fufu'),
    ('avatar_frame_style', 'niko-run'), ('avatar_frame_style', 'fufu-wave'),
}

RESOURCE_REWARD_CATEGORIES = {'background', 'bubble', 'frame', 'statement', 'identity', 'profile'}

PERMANENT_VIP_RESOURCES = (
    ('vip', 'vip.permanent', 'founding-100'),
    ('bubble', 'bubble.vip', 'vip'),
    ('frame', 'frame.vip', 'vip'),
    ('statement', 'statement.vip', 'vip'),
    ('bubble', 'bubble.niko.vip', 'niko'),
    ('bubble', 'bubble.fufu.vip', 'fufu'),
    ('frame', 'frame.niko.vip', 'niko-run'),
    ('frame', 'frame.fufu.vip', 'fufu-wave'),
    ('statement', 'statement.niko.vip', 'niko'),
    ('statement', 'statement.fufu.vip', 'fufu'),
)


def _reward(reward_id, level, category, title, rarity, asset_key=None, capability_key=None, status='live'):
    preview_kind = 'live' if category in {'background', 'bubble', 'frame', 'profile'} else 'image'
    destination = {
        'background': '/app/menu/personalization/background',
        'bubble': '/app/menu/personalization/bubble',
        'frame': '/app/menu/personalization/frame',
        'profile': '/app/menu?panel=personalization/profile-card',
        'capability': '/app/menu/growth',
        'identity': '/app/menu/growth',
    }[category]
    return {
        'id': reward_id,
        'level': level,
        'category': category,
        'title': title,
        'title_key': f'growth.reward.{reward_id}.title',
        'description_key': f'growth.reward.{reward_id}.description',
        'rarity': rarity,
        'asset_key': asset_key,
        'capability_key': capability_key,
        'implementation_status': status,
        'preview_kind': preview_kind,
        'destination': destination,
        'vip_exclusive': False,
        'vip_access': 'level_or_vip' if (category, asset_key) in {
            ('bubble', 'niko'), ('bubble', 'fufu'),
            ('frame', 'niko-run'), ('frame', 'fufu-wave'),
        } else None,
    }


MUSIC_PROFILE_REWARDS = {
    13: _reward('profile.accusefive', 13, 'profile', '告五人 · 月台夜歌', 'rare', 'accusefive'),
    14: _reward('profile.landlords-cat', 14, 'profile', '房东的猫 · 窗边小调', 'rare', 'landlords-cat'),
    15: _reward('profile.she', 15, 'profile', 'S.H.E · 三色和声', 'epic', 'she'),
    16: _reward('profile.mayday', 16, 'profile', '五月天 · 蓝色主场', 'legendary', 'mayday'),
}
MUSIC_PROFILE_UNLOCK_LEVELS = {reward['asset_key']: level for level, reward in MUSIC_PROFILE_REWARDS.items()}


LEVEL_REWARDS = {
    1: [_reward('capability.basic', 1, 'capability', '基础沟通', 'common', capability_key='basic'), _reward('background.default', 1, 'background', '默认背景', 'common', 'default'), _reward('bubble.default', 1, 'bubble', '默认气泡', 'common', 'default'), _reward('frame.none', 1, 'frame', '无边框', 'common', 'none')],
    2: [_reward('capability.image', 2, 'capability', '发送图片', 'rare', capability_key='send_image'), _reward('background.paper', 2, 'background', '纸张背景', 'common', 'paper'), _reward('bubble.comic', 2, 'bubble', '漫画气泡', 'uncommon', 'comic'), _reward('frame.orbit', 2, 'frame', '轨道头像框', 'uncommon', 'orbit')],
    3: [_reward('capability.audio', 3, 'capability', '发送语音', 'rare', capability_key='send_audio'), _reward('capability.location', 3, 'capability', '分享位置', 'uncommon', capability_key='send_location'), _reward('identity.level_tag', 3, 'identity', '等级签', 'uncommon'), _reward('background.mint', 3, 'background', '薄荷背景', 'common', 'mint'), _reward('frame.polaroid', 3, 'frame', '拍立得头像框', 'common', 'polaroid')],
    4: [_reward('capability.group', 4, 'capability', '创建群聊并邀请好友', 'rare', capability_key='create_group'), _reward('capability.avatar', 4, 'capability', '自定义头像', 'rare', capability_key='custom_avatar'), _reward('bubble.typewriter', 4, 'bubble', '打字机气泡', 'uncommon', 'typewriter')],
    5: [_reward('capability.video', 5, 'capability', '发送视频', 'rare', capability_key='send_video'), _reward('capability.group_name', 5, 'capability', '修改群名称', 'uncommon', capability_key='rename_group'), _reward('capability.nickname_365', 5, 'capability', '昵称每 365 天可改', 'uncommon', capability_key='rename_nickname'), _reward('background.comic', 5, 'background', '漫画背景', 'uncommon', 'comic')],
    6: [_reward('capability.welcome', 6, 'capability', '自定义欢迎消息与广场招呼', 'rare', capability_key='welcome_message'), _reward('capability.sticker', 6, 'capability', '制作个人表情包', 'rare', capability_key='create_sticker'), _reward('background.zen', 6, 'background', '枯山水背景', 'rare', 'zen'), _reward('bubble.zen', 6, 'bubble', '禅意气泡', 'common', 'zen')],
    7: [_reward('capability.online', 7, 'capability', '好友上线提醒', 'rare', capability_key='online_reminder'), _reward('bubble.newspaper', 7, 'bubble', '报纸气泡', 'common', 'newspaper'), _reward('frame.aurora', 7, 'frame', '极光头像框', 'epic', 'aurora')],
    8: [_reward('capability.audio_download', 8, 'capability', '下载语音', 'uncommon', capability_key='download_audio'), _reward('capability.nickname_30', 8, 'capability', '昵称每 30 天可改', 'rare', capability_key='rename_nickname'), _reward('capability.custom_background', 8, 'capability', '上传自定义聊天背景', 'epic', capability_key='custom_chat_background'), _reward('background.dragon', 8, 'background', '游龙背景', 'uncommon', 'dragon'), _reward('background.bauhaus', 8, 'background', '包豪斯背景', 'uncommon', 'bauhaus')],
    9: [_reward('background.mosaic', 9, 'background', '马赛克背景', 'rare', 'mosaic'), _reward('bubble.hero', 9, 'bubble', '英雄气泡', 'uncommon', 'hero'), _reward('frame.papercut', 9, 'frame', '剪纸头像框', 'uncommon', 'papercut')],
    10: [_reward('bubble.bauhaus', 10, 'bubble', '包豪斯气泡', 'uncommon', 'bauhaus')],
    11: [_reward('bubble.receipt', 11, 'bubble', '小票气泡', 'rare', 'receipt')],
    12: [_reward('capability.nickname_7', 12, 'capability', '昵称每 7 天可改', 'epic', capability_key='rename_nickname'), _reward('bubble.dragon', 12, 'bubble', '游龙气泡', 'rare', 'dragon'), _reward('profile.card_theme', 12, 'identity', '个人名片主题系统', 'legendary', status='planned')],
    13: [_reward('bubble.mosaic', 13, 'bubble', '马赛克气泡', 'common', 'mosaic'), _reward('frame.mechanical', 13, 'frame', '机械头像框', 'uncommon', 'mechanical')],
    14: [
        _reward('background.aurora_sky', 14, 'background', '极光天幕背景', 'epic', 'aurora-sky'),
        {
            **_reward('bubble.liquid-glass', 14, 'bubble', '液态玻璃气泡', 'epic', 'liquid-glass'),
            'destination': '/app/menu?panel=personalization/chat-page&section=bubbles&rarity=epic',
        },
    ],
    15: [_reward('background.newsprint', 15, 'background', '报刊背景', 'rare', 'newsprint'), _reward('background.hologram', 15, 'background', '幻彩膜背景', 'epic', 'hologram')],
    16: [_reward('bubble.niko', 16, 'bubble', 'Niko 气泡', 'legendary', 'niko'), _reward('frame.niko', 16, 'frame', 'Niko Run 头像框', 'legendary', 'niko-run'), _reward('growth.report', 16, 'identity', '成长报告', 'epic')],
    17: [_reward('background.frienden_night', 17, 'background', '夜航友间背景', 'epic', 'frienden-night'), _reward('background.frienden_garden', 17, 'background', '午后花房背景', 'epic', 'frienden-garden'), _reward('bubble.fufu', 17, 'bubble', 'Fufu 气泡', 'legendary', 'fufu'), _reward('frame.fufu', 17, 'frame', 'Fufu Wave 头像框', 'legendary', 'fufu-wave')],
    18: [_reward('background.noir', 18, 'background', '黑色电影背景', 'legendary', 'noir-film'), _reward('identity.final_badge', 18, 'identity', '“尽兴”永久成长徽记', 'legendary'), _reward('profile.final_slot', 18, 'identity', '满级个人名片展示位', 'legendary')],
}
for level, reward in MUSIC_PROFILE_REWARDS.items():
    LEVEL_REWARDS[level].append(reward)
for style, frame in SINGER_AVATAR_FRAMES.items():
    LEVEL_REWARDS[frame.level].append(
        _reward(f'frame.{style}', frame.level, 'frame', frame.title, frame.rarity, style)
    )


def level_unlock_titles(level):
    return [reward['title'] for reward in LEVEL_REWARDS.get(level, [])]
