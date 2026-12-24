import json
from datetime import datetime, timedelta

from django.test import TestCase
from django.core.cache import cache
from Friendship.models import Friendship, FriendshipStatusChoice

from Chat.models import Chat, ChatMember, ChatMemberStatusChoice, ChatTypeChoice
from Message.models import LinkPreview, Message, MessageTypeChoice
from Space.annual_recap import CUTOFF, START, summarize
from Space.models import Space, SpaceFeatureGrant, SpaceFeatureKeyChoice
from Square.models import Statement, StatementComment, StatementLike, StatementVisibilityChoice
from Sticker.models import StickerAsset, StickerSeries, UserSticker
from User.models import User
from utils.auth import get_login_token, get_space_login_token


class AnnualRecapTests(TestCase):
    def setUp(self):
        self.space = Space.objects.create(name='Recap', slug='recap', email='recap@example.test')
        for key in (self.space.pk, 'site'):
            cache.delete(f'letter:collective:{CUTOFF.isoformat()}:{key}')
        self.user = User.create(self.space, 'Member')
        self.chat = Chat.objects.create(space=self.space, chat_type=ChatTypeChoice.GROUP, created_by=self.user)
        ChatMember.objects.create(chat=self.chat, user=self.user, status=ChatMemberStatusChoice.ACTIVE)

    def enable(self):
        return self.client.post('/spaces/admin/settings', {
            'name': self.space.name, 'group_square_enabled': 0, 'chat_enabled': 1,
            'square_explore_enabled': 0, 'member_limit': 5, 'annual_recap_enabled': 1,
        }, content_type='application/json',
            HTTP_AUTHORIZATION='Bearer ' + get_space_login_token(self.space)['auth'])

    def test_recap_requires_grant_and_admin_activation(self):
        def recap():
            return self.client.get('/spaces/annual-recap',
                HTTP_AUTHORIZATION='Bearer ' + get_login_token(self.user)['auth'])

        self.assertEqual(self.enable().status_code, 403)
        SpaceFeatureGrant.set_granted(self.space, SpaceFeatureKeyChoice.ANNUAL_RECAP, True, 'root@example.test')
        self.assertEqual(recap().status_code, 403)
        self.assertEqual(self.enable().status_code, 200)
        response = recap()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['body']['year'], 2026)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertIn('private', response['Cache-Control'])
        SpaceFeatureGrant.set_granted(self.space, SpaceFeatureKeyChoice.ANNUAL_RECAP, False, 'root@example.test')
        self.assertEqual(recap().status_code, 403)

    def test_cutoff_and_personal_results(self):
        other = User.create(self.space, 'Other')
        Message.objects.filter(chat__space=self.space).update(created_at=START - timedelta(seconds=1))
        for user, sent_at, deleted in (
            (self.user, CUTOFF - timedelta(seconds=1), False),
            (self.user, CUTOFF, False),
            (self.user, CUTOFF - timedelta(hours=1), True),
            (other, CUTOFF - timedelta(hours=1), False),
        ):
            message = Message.objects.create(chat=self.chat, user=user, type=MessageTypeChoice.TEXT,
                                             content='Private text', is_deleted=deleted)
            Message.objects.filter(pk=message.pk).update(created_at=sent_at)
        result = summarize(self.user, now=CUTOFF + timedelta(days=1))
        self.assertEqual(result['space_message_count'], 2)
        self.assertEqual(result['personal_message_count'], 1)
        self.assertEqual(result['monthly_message_counts'], [0] * 11 + [1])
        self.assertEqual(result['conversation_count'], 1)
        self.assertIsNone(result['square'])
        self.assertEqual(result['favorite_chat'], {'chat_id': self.chat.id, 'count': 1, 'name': None})
        self.assertEqual(result['chat_activity']['formats']['text'], 1)
        self.assertEqual(result['chat_activity']['busiest_day'], {'date': '2026-12-23', 'count': 1})
        self.assertEqual(result['space_totals'], {'messages': 2, 'speakers': 2, 'chats': 1})
        self.assertTrue(all(all(page['fields'].values()) for page in result['pages']))

    def test_collective_pages_have_independent_scopes_and_no_private_text(self):
        other = Space.objects.create(name='Elsewhere', slug='elsewhere', email='other@example.test')
        stranger = User.create(other, 'Stranger')
        chat = Chat.objects.create(space=other, chat_type=ChatTypeChoice.GROUP, created_by=stranger)
        Message.objects.all().update(created_at=START - timedelta(days=1))
        for who, where, when in [(self.user, self.chat, START), (stranger, chat, START),
                                 (stranger, chat, CUTOFF - timedelta(seconds=1)), (stranger, chat, CUTOFF)]:
            msg = Message.objects.create(user=who, chat=where, type=MessageTypeChoice.TEXT, content='not public')
            Message.objects.filter(pk=msg.pk).update(created_at=when)
        report = summarize(self.user, now=CUTOFF)
        self.assertEqual(report['site_totals'], {'messages': 3, 'spaces': 2})
        for scope, days, count in [('site_pages', 2, 3), ('space_pages', 1, 1)]:
            pages = {p['id']: p['fields'] for p in report[scope]}
            self.assertEqual(pages['calendar']['sharedDays'], days)
            self.assertEqual(pages['postbag'], {'texts': count})
            self.assertNotIn('souvenirs', pages)
            self.assertNotIn('not public', str(pages))
            self.assertNotIn('Stranger', str(pages))

    def test_portraits_match_recipient_space_friends_and_favorite_chat(self):
        official = self.space.ensure_official_user()
        peer = User.create(self.space, 'New friend')
        Friendship.objects.create(space=self.space, user_low=self.user, user_high=peer,
                                  status=FriendshipStatusChoice.ACCEPTED, responded_at=START)
        ChatMember.objects.create(chat=self.chat, user=peer, status=ChatMemberStatusChoice.ACTIVE)
        msg = Message.objects.create(chat=self.chat, user=self.user, type=MessageTypeChoice.TEXT, content='x')
        Message.objects.filter(pk=msg.pk).update(created_at=START)
        report = summarize(self.user, now=CUTOFF)
        faces = report['portraits']
        self.assertEqual(faces['self']['avatar_uri'], self.user.avatar_uri)
        self.assertEqual(faces['space']['avatar_uri'], official.avatar_uri)
        self.assertEqual([p['name'] for p in faces['friends']], [peer.name])
        self.assertCountEqual([p['name'] for p in faces['group']], [self.user.name, peer.name])
        self.assertNotIn(peer.name, str(report['pages']))
        self.chat.chat_type = ChatTypeChoice.DIRECT
        self.chat.save(update_fields=['chat_type'])
        report = summarize(self.user, now=CUTOFF)
        self.assertEqual(report['portraits']['peer']['avatar_uri'], peer.avatar_uri)
        self.assertEqual(report['favorite_chat']['name'], peer.name)
        self.assertNotIn('group', report['portraits'])
        self.assertNotIn('portraits', summarize(self.user, now=CUTOFF, personal_only=True))

    def test_official_friend_can_send_and_receive_a_page_without_granting_other_members_access(self):
        SpaceFeatureGrant.set_granted(self.space, SpaceFeatureKeyChoice.ANNUAL_RECAP, True, 'root@example.test')
        self.assertEqual(self.enable().status_code, 200)
        official = self.space.ensure_official_user()
        stranger = User.create(self.space, 'Other member')
        relation = Friendship.ensure_locked_friendship(official, self.user)
        Friendship.ensure_locked_friendship(official, stranger)
        self.assertTrue(relation.is_system_locked)
        chat = Chat.get_or_create_direct(official, self.user)
        def auth(user):
            return dict(HTTP_AUTHORIZATION='Bearer ' + get_login_token(user)['auth'])
        for sender, recipient in [(official, self.user), (self.user, official)]:
            msg = Message.objects.create(chat=chat, user=sender, type=MessageTypeChoice.TEXT, content='Hello')
            Message.objects.filter(pk=msg.pk).update(created_at=START)
            self.assertIn(recipient, [peer for peer, _ in Friendship.friend_relations_of(sender)])
            result = self.client.post(f'/spaces/annual-recap/share/{recipient.pk}/company', **auth(sender))
            self.assertEqual(result.status_code, 200)
            url = '/spaces/annual-recap/page/' + result.json()['body']['key']
            self.assertEqual(self.client.get(url, **auth(recipient)).status_code, 200)
            self.assertEqual(self.client.get(url, **auth(stranger)).status_code, 403)
            self.assertEqual(self.client.post(f'/spaces/annual-recap/share/{recipient.pk}/missing',
                                              **auth(sender)).status_code, 403)

    def test_recipient_only_snapshot_and_access_revocation(self):
        SpaceFeatureGrant.set_granted(self.space, SpaceFeatureKeyChoice.ANNUAL_RECAP, True, 'root@example.test')
        self.assertEqual(self.enable().status_code, 200)
        friend = User.create(self.space, 'Friend')
        outsider = User.create(self.space, 'Stranger')
        def auth(user):
            return dict(HTTP_AUTHORIZATION='Bearer ' + get_login_token(user)['auth'])
        base = '/spaces/annual-recap/share/%s/' % friend.pk
        self.assertEqual(self.client.post(base + 'flight', **auth(self.user)).status_code, 403)
        pair = Friendship.objects.create(space=self.space, user_low=self.user, user_high=friend,
                                         status=FriendshipStatusChoice.ACCEPTED, responded_at=START)
        row = Message.objects.create(chat=self.chat, user=self.user, type=MessageTypeChoice.TEXT, content='secret')
        Message.objects.filter(pk=row.pk).update(created_at=START)
        self.assertEqual(self.client.post(base + 'site', **auth(self.user)).status_code, 403)
        result = self.client.post(base + 'flight', **auth(self.user))
        self.assertEqual(result.status_code, 200)
        url = '/spaces/annual-recap/page/' + result.json()['body']['key']
        for origin in ('https://frienden.6-79.cn', 'https://sermo.jyonn.space'):
            link = origin + '/app/menu?letter=' + result.json()['body']['key']
            self.assertIsNone(LinkPreview.letter_preview(link + '&x=y'))
            card = LinkPreview.queue_for_text(link)
            self.assertEqual(card.jsonl()['provider_data'], {'provider': 'annual-letter'})
        for viewer in (friend, self.user):
            response = self.client.get(url, **auth(viewer))
            self.assertIn('no-store', response['Cache-Control'])
            body = response.json()['body']
            self.assertEqual(set(body), {'name', 'avatar_uri', 'avatar_cache_key', 'year', 'through', 'page'})
            self.assertEqual(body['avatar_uri'], self.user.avatar_uri)
            self.assertNotIn('portraits', body)
            self.assertEqual(body['page']['id'], 'flight')
            self.assertEqual(set(body['page']['fields']), {'messages', 'first', 'chats'})
            self.assertNotIn('secret', str(body))
        self.assertEqual(self.client.get(url, **auth(outsider)).status_code, 403)
        pair.delete()
        self.assertEqual(self.client.get(url, **auth(friend)).status_code, 403)
        self.assertNotIn('Private text', str(result))

    def test_month_boundaries_and_current_chat_membership(self):
        former_chat = Chat.objects.create(space=self.space, chat_type=ChatTypeChoice.GROUP, created_by=self.user)
        ChatMember.objects.filter(chat=former_chat, user=self.user).delete()
        Message.objects.filter(chat__space=self.space).update(created_at=START - timedelta(seconds=1))
        for chat, sent_at, kind in (
            (self.chat, START + timedelta(days=31, seconds=-1), MessageTypeChoice.TEXT),
            (self.chat, START + timedelta(days=31), MessageTypeChoice.FLASH_IMAGE),
            (self.chat, START + timedelta(days=31), MessageTypeChoice.SYSTEM),
            (former_chat, START + timedelta(days=31), MessageTypeChoice.TEXT),
        ):
            message = Message.objects.create(chat=chat, user=self.user, type=kind, content='Private content')
            Message.objects.filter(pk=message.pk).update(created_at=sent_at)
        result = summarize(self.user, now=CUTOFF)
        self.assertEqual(result['monthly_message_counts'], [1, 1] + [0] * 10)
        self.assertEqual(result['personal_message_count'], 2)
        self.assertEqual(result['space_message_count'], 3)
        self.assertEqual(result['active_days'], 2)
        self.assertEqual(result['conversation_count'], 1)
        self.assertEqual(result['chat_activity']['formats']['image'], 1)
        self.assertEqual(sum(result['chat_activity']['formats'].values()), 2)

    def test_square_counts_respect_visibility_and_cutoff(self):
        self.space.group_square_enabled = True
        self.space.save(update_fields=['group_square_enabled'])
        other = User.create(self.space, 'Other')
        own = Statement.objects.create(space=self.space, user=self.user, text='Personal post', is_anonymous=True)
        removed = Statement.objects.create(space=self.space, user=self.user, is_deleted=True)
        friends_only = Statement.objects.create(space=self.space, user=other, visibility=StatementVisibilityChoice.FRIENDS)
        older = Statement.objects.create(space=self.space, user=other)
        Statement.objects.filter(pk__in=[own.pk, removed.pk, friends_only.pk]).update(created_at=START)
        Statement.objects.filter(pk=older.pk).update(created_at=START - timedelta(days=1))
        for statement, deleted in ((own, False), (older, False), (own, True), (friends_only, False), (removed, False)):
            comment = StatementComment.objects.create(statement=statement, user=self.user, text='Comment', is_deleted=deleted)
            StatementComment.objects.filter(pk=comment.pk).update(created_at=START)
        after = StatementComment.objects.create(statement=own, user=self.user)
        StatementComment.objects.filter(pk=after.pk).update(created_at=CUTOFF)
        like = StatementLike.objects.create(statement=own, user=other)
        self_like = StatementLike.objects.create(statement=own, user=self.user)
        StatementLike.objects.filter(pk__in=[like.pk, self_like.pk]).update(created_at=START)
        result = summarize(self.user, now=CUTOFF)
        self.assertEqual(result['square'], {'posts': 1, 'comments': 2, 'received_likes': 1})
        self.assertNotIn('Personal post', str(result))

    def test_unlisted_stickers_do_not_appear_in_collective_recaps(self):
        public = StickerAsset.objects.create(content_hash='a' * 64, storage_key='public.png')
        private = StickerAsset.objects.create(content_hash='b' * 64, storage_key='private.png')
        StickerSeries.objects.create(user=self.user, name='Published',
                                     published_snapshot={'name': 'Published', 'asset_ids': [public.pk]})
        for asset in (private, private, public):
            message = Message.objects.create(chat=self.chat, user=self.user, type=MessageTypeChoice.STICKER,
                                             content=json.dumps({'kind': 'sticker', 'asset_id': asset.pk}))
            Message.objects.filter(pk=message.pk).update(created_at=CUTOFF - timedelta(hours=1))
        result = summarize(self.user, now=CUTOFF)
        self.assertEqual(result['favorite_public_sticker'], {'uri': public.resource_uri(), 'count': 1})
        self.assertEqual(result['site_favorite_public_sticker'], result['favorite_public_sticker'])
        self.assertEqual(result['top_stickers'], [{'uri': private.resource_uri(), 'count': 2},
                                                  {'uri': public.resource_uri(), 'count': 1}])
        StickerSeries.objects.update(published_snapshot=None)
        self.assertIsNone(summarize(self.user, now=CUTOFF)['site_favorite_public_sticker'])

    def test_global_explore_uploads_rank_by_sends_even_outside_the_uploaders_space(self):
        elsewhere = Space.objects.create(name='Elsewhere', slug='elsewhere', email='remote@example.test')
        other = User.create(elsewhere, 'Uploader')
        remote = Chat.objects.create(space=elsewhere, chat_type=ChatTypeChoice.GROUP, created_by=other)
        upload, draft, pack = [StickerAsset.objects.create(content_hash=c * 64, storage_key=c+'.png')
                               for c in '789']
        UserSticker.objects.create(user=other, asset=upload, is_uploaded=True)
        UserSticker.objects.create(user=other, asset=draft, is_uploaded=True, in_home=False)
        StickerSeries.objects.create(user=other, name='Published', published_snapshot={'asset_ids': [pack.pk]})
        for asset, n, sender, room in [(upload, 3, self.user, self.chat), (upload, 2, other, remote),
                                        (draft, 6, self.user, self.chat), (pack, 1, self.user, self.chat)]:
            for _ in range(n):
                msg = Message.objects.create(user=sender, chat=room, type=MessageTypeChoice.STICKER,
                                             content=json.dumps({'asset_id': asset.pk}))
                Message.objects.filter(pk=msg.pk).update(created_at=START)
        report = summarize(self.user, now=CUTOFF)
        self.assertEqual(report['favorite_public_sticker'], {'uri': upload.resource_uri(), 'count': 3})
        self.assertEqual(report['site_favorite_public_sticker'], {'uri': upload.resource_uri(), 'count': 5})
        # Collecting the same asset must neither exclude it for this viewer nor multiply sends.
        UserSticker.objects.create(user=self.user, asset=upload)
        self.assertEqual(summarize(other, now=CUTOFF)['site_favorite_public_sticker'],
                         report['site_favorite_public_sticker'])
        UserSticker.objects.filter(asset=upload).update(in_home=False)
        self.assertEqual(summarize(self.user, now=CUTOFF)['site_favorite_public_sticker'],
                         {'uri': pack.resource_uri(), 'count': 1})

    def test_sticker_ranks_keep_scopes_separate_and_skip_invalid_or_missing_assets(self):
        elsewhere = Space.objects.create(name='Other', slug='remote', email='elsewhere@example.test')
        other = User.create(elsewhere, 'Other')
        chat = Chat.objects.create(space=elsewhere, chat_type=ChatTypeChoice.GROUP, created_by=other)
        a, b, c, d = [StickerAsset.objects.create(content_hash=ch*64, storage_key=ch+'.png') for ch in 'abcd']
        StickerSeries.objects.create(user=self.user, name='Public', published_snapshot={'asset_ids': [a.pk, b.pk]})
        for asset, count, sender, room in [(a, 2, self.user, self.chat), (b, 1, self.user, self.chat),
                                            (c, 4, self.user, self.chat), (d, 2, self.user, self.chat),
                                            (b, 7, other, chat)]:
            for i in range(count):
                msg = Message.objects.create(user=sender, chat=room, type=MessageTypeChoice.STICKER,
                                             content=json.dumps({'asset_id': asset.pk, 'variant': i}))
                Message.objects.filter(pk=msg.pk).update(created_at=START)
        for content in ['bad', 'null', '{"asset_id":true}'] + ['{"asset_id":999999}'] * 6:
            msg = Message.objects.create(user=self.user, chat=self.chat, type=MessageTypeChoice.STICKER, content=content)
            Message.objects.filter(pk=msg.pk).update(created_at=START)
        report = summarize(self.user, now=CUTOFF)
        self.assertEqual(report['top_stickers'], [{'uri': asset.resource_uri(), 'count': n}
                                                 for asset, n in [(c, 4), (a, 2), (d, 2)]])
        self.assertEqual(report['favorite_public_sticker'], {'uri': a.resource_uri(), 'count': 2})
        self.assertEqual(report['site_favorite_public_sticker'], {'uri': b.resource_uri(), 'count': 8})
        other_report = summarize(other, now=CUTOFF)
        self.assertEqual(other_report['favorite_public_sticker'], {'uri': b.resource_uri(), 'count': 7})
        self.assertNotIn(c.resource_uri(), str(other_report))

    def test_stickers_only_in_explicit_share_and_only_for_selected_friend(self):
        SpaceFeatureGrant.set_granted(self.space, SpaceFeatureKeyChoice.ANNUAL_RECAP, True, 'root@example.test')
        self.assertEqual(self.enable().status_code, 200)
        friend = User.create(self.space, 'Friend')
        stranger = User.create(self.space, 'Stranger')
        Friendship.objects.create(space=self.space, user_low=self.user, user_high=friend,
                                  status=FriendshipStatusChoice.ACCEPTED, responded_at=START)
        asset = StickerAsset.objects.create(content_hash='f'*64, storage_key='private.png')
        msg = Message.objects.create(user=self.user, chat=self.chat, type=MessageTypeChoice.STICKER,
                                     content=json.dumps({'asset_id': asset.pk}))
        Message.objects.filter(pk=msg.pk).update(created_at=START)
        def auth(user):
            return dict(HTTP_AUTHORIZATION='Bearer ' + get_login_token(user)['auth'])
        for page in ('album', 'favorites'):
            result = self.client.post(f'/spaces/annual-recap/share/{friend.pk}/{page}', **auth(self.user))
            url = '/spaces/annual-recap/page/' + result.json()['body']['key']
            self.assertEqual(self.client.get(url, **auth(stranger)).status_code, 403)
            card = self.client.get(url, **auth(friend)).json()['body']['page']
            if page == 'album':
                self.assertNotIn('stickers', card)
            else:
                self.assertEqual(card['stickers'], [{'uri': 'http://testserver' + asset.resource_uri(), 'count': 1}])

    def test_rollup_uses_shanghai_days_and_keeps_night_owl_tie_breaking(self):
        Message.objects.filter(chat__space=self.space).update(created_at=START - timedelta(seconds=1))
        other_chat = Chat.objects.create(space=self.space, chat_type=ChatTypeChoice.GROUP, created_by=self.user)
        ChatMember.objects.create(chat=other_chat, user=self.user, status=ChatMemberStatusChoice.ACTIVE)
        for chat, local_time in (
            (self.chat, '2026-01-31T23:59:59+08:00'),
            (self.chat, '2026-02-01T00:10:00+08:00'),
            (other_chat, '2026-02-01T05:45:02.900000+08:00'),
            (other_chat, '2026-02-02T05:45:02.100000+08:00'),
            (other_chat, '2026-02-02T06:00:00+08:00'),
        ):
            row = Message.objects.create(chat=chat, user=self.user, type=MessageTypeChoice.TEXT, content='Hello')
            Message.objects.filter(pk=row.pk).update(created_at=datetime.fromisoformat(local_time))
        result = summarize(self.user, now=CUTOFF)
        self.assertEqual(result['monthly_message_counts'], [1, 4] + [0] * 10)
        self.assertEqual(result['active_days'], 3)
        self.assertEqual(result['personal_message_count'], 5)
        self.assertEqual(result['conversation_count'], 2)
        self.assertEqual(result['favorite_chat']['chat_id'], other_chat.id)
        self.assertEqual(result['latest_local_time'], '2026-02-02T05:45:02.100000+08:00')
        self.assertEqual(result['chat_activity']['first_day'], '2026-01-31')
        self.assertEqual(result['chat_activity']['busiest_day'], {'date': '2026-02-01', 'count': 2})
        self.assertEqual(result['chat_activity']['longest_streak'], {'days': 3, 'start': '2026-01-31', 'end': '2026-02-02'})
        self.assertEqual(result['chat_activity']['peak_hour'], {'hour': 5, 'count': 2})
        self.assertEqual(result['chat_activity']['night_count'], 3)

    def test_activity_breakdown_and_streak_gaps(self):
        direct = Chat.objects.create(space=self.space, chat_type=ChatTypeChoice.DIRECT, created_by=self.user)
        ChatMember.objects.create(chat=direct, user=self.user, status=ChatMemberStatusChoice.ACTIVE)
        Message.objects.filter(chat__space=self.space).update(created_at=START - timedelta(seconds=1))
        for chat, day, hour, kind in (
            (direct, 0, 5, MessageTypeChoice.IMAGE),
            (direct, 0, 6, MessageTypeChoice.STICKER),
            (direct, 1, 6, MessageTypeChoice.FORWARD_BUNDLE),
            (self.chat, 3, 5, MessageTypeChoice.FLASH_IMAGE),
            (self.chat, 4, 18, MessageTypeChoice.AUDIO),
        ):
            row = Message.objects.create(chat=chat, user=self.user, type=kind)
            Message.objects.filter(pk=row.pk).update(created_at=START + timedelta(days=day, hours=hour))
        result = summarize(self.user, now=CUTOFF)
        self.assertEqual(result['chat_activity'], {
            'first_day': '2026-01-01',
            'busiest_day': {'date': '2026-01-01', 'count': 2},
            'longest_streak': {'days': 2, 'start': '2026-01-01', 'end': '2026-01-02'},
            'peak_hour': {'hour': 5, 'count': 2},
            'night_count': 2, 'direct_count': 3, 'group_count': 2,
            'formats': {'text': 0, 'image': 2, 'video': 0, 'audio': 1, 'sticker': 1,
                        'file': 0, 'location': 0, 'share': 1},
        })
        empty = summarize(self.user, now=START)['chat_activity']
        self.assertEqual(empty['direct_count'] + empty['group_count'] + sum(empty['formats'].values()), 0)
        for key in ('first_day', 'busiest_day', 'longest_streak', 'peak_hour'):
            self.assertIsNone(empty[key])
