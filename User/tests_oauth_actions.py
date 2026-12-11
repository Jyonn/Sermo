from datetime import timedelta
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from Chat.models import Chat, ChatMember, ChatMemberStatusChoice, ChatTypeChoice, Submission, SubmissionStatusChoice
from Friendship.models import Friendship, FriendshipStatusChoice
from Message.models import Message, MessageTypeChoice
from Space.models import Space
from Square.models import Statement, StatementComment, StatementVisibilityChoice, SquareMute
from User.models import OAuthGrant, SquareCommentMode, User
from User.oauth import OAuthError, authorize, exchange
from User.oauth_requests import create
from User.oauth_registry import DELEGATED_SCOPES, RegistryError, approved, configuration, mutate
from User.oauth_scopes import FRIENDS_LINK_SCOPE, FRIENDS_READ_SCOPE, available_scopes, catalog, permission_groups
from User import tests_oauth as base
from User import tests_oauth_chat as chat_fixture
from utils.auth import get_login_token


@override_settings(OAUTH_DELEGATED_ACTIONS_ENABLED=True)
class FiveDomainTests(TestCase):
    def setUp(self):
        base.OAuthTests.setUp(self)
        self.user.is_permanent_vip=True
        self.user.save(update_fields=['is_permanent_vip'])
        revision=approved('stillfolio')
        revision.scopes=sorted(set(revision.scopes)|DELEGATED_SCOPES)
        revision.save(update_fields=['scopes'])
        self.space.admin_phone_verified_at=timezone.now()
        self.space.group_square_enabled=True
        self.space.submission_enabled=True
        self.space.save(update_fields=['admin_phone_verified_at','group_square_enabled','submission_enabled'])
        self.official=self.space.ensure_official_user()
        self.peer=User.create(self.space,'peer',verified=True)
        self.content_check=patch('User.oauth_actions.check_user_text').start()
        self.addCleanup(patch.stopall)

    token=chat_fixture.DelegatedChatTests.token
    headers=chat_fixture.DelegatedChatTests.headers

    def call(self,method,path,scopes,body=None):
        header=self.headers(self.token(scopes))
        return getattr(self.client,method)('/users/oauth/'+path,body or {},content_type='application/json',**header) if method=='post' else getattr(self.client,method)('/users/oauth/'+path,**header)

    def test_catalog_is_five_domains_and_rejects_unimplemented_or_excluded_permissions(self):
        rows=catalog()
        delegated=[row for row in rows if '.' in row['scope']]
        self.assertEqual(len(delegated),17)
        self.assertEqual({row['domain'] for row in delegated},{'chat','square','submission','contacts','personal'})
        self.assertEqual(len([row for row in delegated if row['available']]),15)
        for scope in ('square.modify','personal.write','plugins.read','security.modify','notifications.read','chat.events','chat.send'):
            with self.assertRaises(OAuthError): self.token(scope)
        revision=approved('stillfolio')
        config=dict(name=revision.name,redirect_uris=revision.redirect_uris,scopes=['chat.read'])
        with override_settings(OAUTH_DELEGATED_ACTIONS_ENABLED=False):
            self.assertEqual(available_scopes(),{'profile','email','phone','vip'})
            with self.assertRaises(RegistryError): configuration(config)
            self.assertFalse(any(row['available'] for row in catalog() if '.' in row['scope']))
        self.assertEqual(permission_groups(['chat.read','email']),[{'key':'chat','scopes':['chat.read']},{'key':'personal','scopes':['email']}])

    def test_metadata_describes_every_scope_and_admin_proof_cannot_delegate_actions(self):
        params=dict(client_id='stillfolio',redirect_uri=approved('stillfolio').redirect_uris[0],
                    scope=' '.join(sorted(DELEGATED_SCOPES)),state='s'*32,
                    code_challenge=self.challenge,code_challenge_method='S256',response_type='code')
        unbound=self.client.get('/users/oauth/metadata',params)
        self.assertEqual(unbound.status_code,400)
        flow=create({**params,'space_id':self.space.id})
        response=self.client.get('/users/oauth/metadata',{'request_id':flow['request_id']})
        self.assertEqual(response.status_code,200,response.content)
        self.assertEqual(set(scope for group in response.json()['permission_groups'] for scope in group['scopes']),DELEGATED_SCOPES)
        app=approved('stillfolio').application
        app.space_admin_proof_enabled=True
        app.save(update_fields=['space_admin_proof_enabled'])
        with self.assertRaises(OAuthError): create({**params,'purpose':'space_admin'})

    def test_shared_policy_loss_of_verification_and_rollout_apply_to_every_domain(self):
        paths={'chat':'chat/chats','square':'square/statements','submission':'submissions','contacts':'contacts','personal':'personal'}
        headers={domain:self.headers(self.token(domain+'.read')) for domain in paths}
        User.objects.filter(pk=self.user.pk).update(phone_verified_at=None)
        for domain,path in paths.items():
            self.assertEqual(self.client.get('/users/oauth/'+path,**headers[domain]).status_code,403)
        User.objects.filter(pk=self.user.pk).update(phone_verified_at=timezone.now())
        with override_settings(OAUTH_DELEGATED_ACTIONS_ENABLED=False):
            for domain,path in paths.items():
                self.assertEqual(self.client.get('/users/oauth/'+path,**headers[domain]).status_code,401)

    def test_cross_domain_scope_and_old_grant_never_gain_actions(self):
        token=self.token('profile')
        old_grant=OAuthGrant.objects.get(access_token_hash__isnull=False)
        revision=approved('stillfolio')
        self.assertIn('personal.read',revision.scopes)
        for path in ('personal','square/statements','contacts','submissions'):
            self.assertEqual(self.client.get('/users/oauth/'+path,**self.headers(token)).status_code,403)
        for path in ('personal','contacts','submissions'):
            self.assertEqual(self.call('get',path,'square.read').status_code,403)
        old_grant.refresh_from_db()
        self.assertEqual(old_grant.scopes,['profile'])

    def issue_friend_link_token(self, user, client_id='stillfolio', scope=FRIENDS_LINK_SCOPE):
        User.objects.filter(pk=user.pk).update(
            email=f'link-{user.pk}@example.test', email_verified_at=timezone.now(),
            phone=f'+86138{user.pk:08d}', phone_verified_at=timezone.now(),
        )
        callback = approved(client_id).redirect_uris[0]
        url = authorize(user, client_id=client_id, redirect_uri=callback, scope=scope,
                        state='p' * 32, code_challenge=self.challenge, code_challenge_method='S256', response_type='code')
        code = parse_qs(urlparse(url).query)['code'][0]
        return exchange(client_id=client_id, redirect_uri=callback, code=code, code_verifier=self.verifier)['access_token']

    def test_friend_list_matches_only_current_bindings_to_the_requesting_app(self):
        callback = approved('stillfolio').redirect_uris[0]
        params = dict(client_id='stillfolio', redirect_uri=callback, scope=f'profile {FRIENDS_READ_SCOPE} {FRIENDS_LINK_SCOPE}',
                      state='s' * 32, code_challenge=self.challenge, code_challenge_method='S256',
                      response_type='code')
        metadata = self.client.get('/users/oauth/metadata', params)
        self.assertEqual(metadata.status_code, 200, metadata.content)
        self.assertIn({'key': 'contacts', 'scopes': [FRIENDS_READ_SCOPE, FRIENDS_LINK_SCOPE]}, metadata.json()['permission_groups'])
        start = self.client.get('/oauth/start', {**params, 'mode': 'auto'})
        self.assertEqual(start.status_code, 302)
        self.assertEqual(parse_qs(urlparse(start['Location']).query)['scope'], [params['scope']])
        self.assertEqual(self.client.get('/users/oauth/metadata', {**params, 'scope': f'{params["scope"]} contacts.read'}).status_code, 400)

        authorization = self.client.post('/users/oauth/authorize', params, content_type='application/json',
                                         HTTP_AUTHORIZATION='Bearer ' + get_login_token(self.user)['auth'])
        self.assertEqual(authorization.status_code, 200, authorization.content)
        code = parse_qs(urlparse(authorization.json()['redirect_uri']).query)['code'][0]
        token_response = self.client.post('/users/oauth/token', dict(
            grant_type='authorization_code', client_id='stillfolio', redirect_uri=callback,
            code=code, code_verifier=self.verifier), content_type='application/json')
        self.assertEqual(token_response.status_code, 200, token_response.content)
        self.assertEqual(set(token_response.json()['scope'].split()), {'profile', FRIENDS_READ_SCOPE, FRIENDS_LINK_SCOPE})
        grant = OAuthGrant.objects.get()
        self.assertEqual(grant.target_space_id, self.space.id)
        self.assertIsNone(grant.authorization_request_id)
        headers = self.headers(token_response.json()['access_token'])
        endpoint = '/users/oauth/contacts/friends'
        link_endpoint = endpoint + '/binding'
        disconnect_endpoint = link_endpoint + '/disconnect'

        Friendship.objects.filter(space=self.space, is_system_locked=True).delete()
        self.assertEqual(self.client.get(endpoint, **headers).status_code, 403)
        self.assertEqual(self.client.post(link_endpoint, **headers).status_code, 200)
        self.assertEqual(self.client.get(endpoint, **headers).json(), {'space_id': self.space.id, 'friends': []})
        friend = self.peer
        pending = User.create(self.space, 'Pending')
        deleted = User.create(self.space, 'Deleted')
        stranger = User.create(self.space, 'Stranger')
        another_space = Space.objects.create(name='Other space', slug='other-friend-list', email='other@example.test')
        outsider = User.create(another_space, 'Outsider')
        for account, status in ((friend, FriendshipStatusChoice.ACCEPTED), (pending, FriendshipStatusChoice.PENDING),
                                (deleted, FriendshipStatusChoice.ACCEPTED), (outsider, FriendshipStatusChoice.ACCEPTED)):
            Friendship.objects.create(space=self.space, user_low=self.user, user_high=account, status=status)
        for account in (pending, deleted, stranger, outsider):
            account_headers = self.headers(self.issue_friend_link_token(account))
            self.assertEqual(self.client.post(link_endpoint, **account_headers).status_code, 200)
        User.objects.filter(pk=deleted.pk).update(is_deleted=True)

        other_app = approved('chronelle')
        other_app.scopes = [*other_app.scopes, FRIENDS_LINK_SCOPE]
        other_app.save(update_fields=['scopes'])
        other_app_headers = {**self.headers(self.issue_friend_link_token(friend, 'chronelle')), 'HTTP_X_OAUTH_CLIENT_ID': 'chronelle'}
        self.assertEqual(self.client.post(link_endpoint, **other_app_headers).status_code, 200)
        friend_headers = self.headers(self.issue_friend_link_token(friend))
        self.assertEqual(self.client.get(endpoint, **headers).json()['friends'], [])
        confirmation = self.client.post(link_endpoint, **friend_headers)
        self.assertEqual(confirmation.status_code, 200, confirmation.content)
        self.assertEqual(self.client.post(link_endpoint, **friend_headers).json(), confirmation.json())

        result = self.client.get(endpoint, {'user_id': self.official.id, 'space_id': another_space.id}, **headers)
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result['Cache-Control'], 'no-store')
        self.assertEqual(result.json(), {'space_id': self.space.id, 'friends': [
            {'user_id': friend.id, 'name': friend.name, 'sub': f'sermo:{self.space.id}:{friend.id}'},
        ]})
        self.assertEqual(self.client.get(endpoint, **{**headers, 'HTTP_X_OAUTH_CLIENT_ID': 'chronelle'}).status_code, 401)
        self.assertEqual(self.client.get('/users/oauth/contacts', **headers).status_code, 401)
        self.assertEqual(self.client.get(endpoint, **self.headers(self.token('contacts.read'))).status_code, 403)
        self.assertEqual(self.client.get(endpoint, **friend_headers).status_code, 403)

        disconnect_headers = self.headers(confirmation.json()['disconnect_token'])
        self.assertEqual(self.client.post(disconnect_endpoint, **{**disconnect_headers, 'HTTP_X_OAUTH_CLIENT_ID': 'chronelle'}).status_code, 401)
        self.assertEqual(self.client.post(disconnect_endpoint, **disconnect_headers).status_code, 200)
        self.assertEqual(self.client.post(disconnect_endpoint, **disconnect_headers).status_code, 200)
        self.assertEqual(self.client.get(endpoint, **headers).json()['friends'], [])
        self.assertEqual(self.client.post(link_endpoint, **friend_headers).status_code, 403)

        newer_headers = self.headers(self.issue_friend_link_token(friend))
        confirmation = self.client.post(link_endpoint, **newer_headers)
        self.assertEqual(confirmation.status_code, 200)
        self.assertNotEqual(confirmation.json()['disconnect_token'], disconnect_headers['HTTP_AUTHORIZATION'].removeprefix('Bearer '))
        self.assertEqual(self.client.post(disconnect_endpoint, **disconnect_headers).status_code, 200)
        OAuthGrant.objects.filter(user=friend).update(access_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.client.get(endpoint, **headers).json()['friends'], result.json()['friends'])
        Friendship.objects.filter(user_low=self.user, user_high=friend).update(status=FriendshipStatusChoice.DELETED)
        self.assertEqual(self.client.get(endpoint, **headers).json()['friends'], [])
        self.assertEqual(self.client.post(disconnect_endpoint, **self.headers(confirmation.json()['disconnect_token'])).status_code, 200)
        User.objects.filter(pk=self.user.pk).update(space=another_space)
        self.assertEqual(self.client.get(endpoint, **headers).json()['error'], 'invalid_grant')

    def test_friend_list_requires_client_approval_and_current_grant(self):
        callback = approved('chronelle').redirect_uris[0]
        response = self.client.get('/users/oauth/metadata', dict(
            client_id='chronelle', redirect_uri=callback, scope=FRIENDS_READ_SCOPE, state='s' * 32,
            code_challenge=self.challenge, code_challenge_method='S256', response_type='code'))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error'], 'invalid_scope')

        endpoint = '/users/oauth/contacts/friends'
        self.assertEqual(self.client.get(endpoint).status_code, 401)
        ordinary_token = get_login_token(self.user)['auth']
        self.assertEqual(self.client.get(endpoint, **self.headers(ordinary_token)).status_code, 401)
        self.assertEqual(self.client.get(endpoint, **self.headers(self.token('profile'))).status_code, 403)

        token = self.token(FRIENDS_READ_SCOPE)
        headers = self.headers(token)
        self.assertEqual(self.client.get(endpoint, **headers).status_code, 403)
        self.assertEqual(self.client.post(endpoint + '/binding', **headers).status_code, 403)
        self.assertEqual(self.client.get('/users/oauth/contacts', **headers).status_code, 403)
        revision = approved('stillfolio')
        revision.scopes = [scope for scope in revision.scopes if scope != FRIENDS_READ_SCOPE]
        revision.save(update_fields=['scopes'])
        self.assertEqual(self.client.get(endpoint, **headers).status_code, 401)

    @override_settings(FRIENDEN_PAGORA_FRIENDS_KEY='fixture-reader-key')
    def test_pagora_reads_existing_bindings_after_access_expiry_and_respects_revocation(self):
        scopes = {FRIENDS_READ_SCOPE, FRIENDS_LINK_SCOPE}
        mutate(actor='fixture', admin=True, data=dict(
            action='create', client_id='pagora', name='Pagora',
            redirect_uris=['https://pagora.example.test/callback'], scopes=sorted(scopes),
        ))
        endpoint = '/users/oauth/contacts/friends/binding'
        Friendship.objects.create(space=self.space, user_low=self.user, user_high=self.peer,
                                  status=FriendshipStatusChoice.ACCEPTED)

        def pagora_headers(token):
            return {**self.headers(token), 'HTTP_X_OAUTH_CLIENT_ID': 'pagora'}

        def bind(user, scope):
            token = self.issue_friend_link_token(user, 'pagora', scope)
            grant = OAuthGrant.objects.filter(user=user, client_id='pagora').latest('pk')
            response = self.client.post(endpoint, **pagora_headers(token))
            self.assertEqual(response.status_code, 200, response.content)
            return grant, response.json()['disconnect_token']

        _, peer_token = bind(self.peer, FRIENDS_LINK_SCOPE)
        _, reader_token = bind(self.user, FRIENDS_LINK_SCOPE)
        headers = {**pagora_headers(reader_token), 'HTTP_X_FRIENDEN_BINDING_READER_KEY': 'fixture-reader-key'}
        self.assertEqual(self.client.get(endpoint, **headers).status_code, 403)
        grant, confirmed = bind(self.user, ' '.join(sorted(scopes)))
        self.assertEqual(confirmed, reader_token)
        OAuthGrant.objects.filter(pk=grant.pk).update(access_expires_at=timezone.now() - timedelta(days=1))

        response = self.client.get(endpoint, {'user_id': self.official.id, 'space_id': 0}, **headers)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(response.json()['space_id'], self.space.pk)
        self.assertEqual([friend['user_id'] for friend in response.json()['friends']], [self.peer.pk])
        self.assertEqual(self.client.get(endpoint, **pagora_headers(reader_token)).status_code, 401)
        self.assertEqual(self.client.get(endpoint, **{**headers, 'HTTP_X_OAUTH_CLIENT_ID': 'chronelle'}).status_code, 401)
        self.assertEqual(self.client.get('/users/oauth/contacts', **headers).status_code, 401)

        self.assertEqual(self.client.post(endpoint + '/disconnect', **pagora_headers(peer_token)).status_code, 200)
        self.assertEqual(self.client.get(endpoint, **headers).json()['friends'], [])
        OAuthGrant.objects.filter(pk=grant.pk).update(revoked_at=timezone.now())
        self.assertEqual(self.client.get(endpoint, **headers).status_code, 401)

    def test_personal_allowlist_language_and_atomic_style_update(self):
        response=self.call('get','personal','personal.read')
        self.assertEqual(response.status_code,200,response.content)
        self.assertNotIn('email',response.json())
        self.assertNotIn('phone',response.json())
        self.assertNotIn('password',response.json())
        result=self.call('post','personal','personal.modify',{'language_preference':'en'})
        self.assertEqual(result.status_code,200,result.content)
        self.assertEqual(result.json()['language'],'en')
        for body in ({'password':'new'},{'email':'x@example.test'},{'notifications_muted':True},{'name':'x','show_self_avatar':'yes'}):
            self.assertEqual(self.call('post','personal','personal.modify',body).status_code,400)
        self.assertEqual(self.call('post','personal','personal.read',{'language_preference':'en'}).status_code,403)
        response=self.call('post','personal','personal.modify',{'language_preference':'zh-CN','chat_bubble_style':'not-owned-or-valid'})
        self.assertEqual(response.status_code,403)
        self.user.refresh_from_db()
        self.assertEqual(self.user.language,'en')

    def test_square_text_visibility_and_anonymous_identity_redaction(self):
        own=Statement.objects.create(space=self.space,user=self.user,text='mine',visibility=StatementVisibilityChoice.FRIENDS)
        private=Statement.objects.create(space=self.space,user=self.peer,text='not your friend',visibility=StatementVisibilityChoice.FRIENDS)
        anonymous=Statement.objects.create(space=self.space,user=self.peer,text='public anonymous',is_anonymous=True)
        data=self.call('get','square/statements?scope=all','square.read').json()
        self.assertIn(own.id,[item['statement_id'] for item in data['statements']])
        self.assertNotIn(private.id,[item['statement_id'] for item in data['statements']])
        self.assertIsNone(next(item for item in data['statements'] if item['statement_id']==anonymous.id)['user'])
        self.assertNotIn('media',data['statements'][0])
        self.assertEqual(self.call('get',f'square/statements/{private.id}/comments','square.read').status_code,403)
        self.assertEqual(self.call('post','square/statements','square.read',{'text':'denied','visibility':'public'}).status_code,403)
        self.assertEqual(self.call('post','square/statements','square.write',{'text':'denied','visibility':'public','pin':True}).status_code,400)
        result=self.call('post','square/statements','square.write',{'text':'fixture published','visibility':'friends'})
        self.assertEqual(result.status_code,200,result.content)
        comment=self.call('post',f'square/statements/{own.id}/comments','square.write',{'text':'fixture comment'})
        self.assertEqual(comment.status_code,200,comment.content)
        self.assertEqual(self.call('get',f"square/statements/{own.id}/comments",'square.read').json()['comments'][0]['text'],'fixture comment')
        self.space.square_free_post_enabled=False
        self.space.save(update_fields=['square_free_post_enabled'])
        self.assertEqual(self.call('post','square/statements','square.write',{'text':'no','visibility':'public'}).status_code,403)
        self.space.square_free_post_enabled=True
        self.space.save(update_fields=['square_free_post_enabled'])
        SquareMute.objects.create(space=self.space,user=self.user,reason='fixture mute')
        self.assertEqual(self.call('post',f'square/statements/{own.id}/comments','square.write',{'text':'muted'}).status_code,403)

    def test_square_friends_mode_filters_comments_and_redacts_hidden_parent(self):
        self.peer.square_comment_mode = SquareCommentMode.FRIENDS
        self.peer.save(update_fields=['square_comment_mode'])
        statement = Statement.objects.create(space=self.space, user=self.peer, text='Friends mode')
        hidden = StatementComment.objects.create(statement=statement, user=self.peer, text='Hidden')
        reply = StatementComment.objects.create(statement=statement, user=self.user, parent=hidden, text='My reply')
        endpoint = f'square/statements/{statement.id}/comments'
        response = self.call('get', endpoint, 'square.read')
        self.assertEqual(response.status_code, 200, response.content)
        item, = response.json()['comments']
        self.assertEqual(item['comment_id'], reply.id)
        self.assertIsNone(item['parent_id'])
        Friendship.ensure_locked_friendship(self.user, self.peer)
        first, second = self.call('get', endpoint, 'square.read').json()['comments']
        self.assertEqual(first['comment_id'], hidden.id)
        self.assertEqual(second['parent_id'], hidden.id)

    def test_contacts_only_own_requests_and_same_space(self):
        result=self.call('post','contacts','contacts.write',{'peer_user_id':self.peer.id})
        self.assertEqual(result.status_code,200,result.content)
        request_id=result.json()['request']['request_id']
        self.assertEqual(self.call('post',f'contacts/requests/{request_id}/respond','contacts.modify',{'accept':True}).status_code,403)
        data=self.call('get','contacts','contacts.read').json()
        self.assertTrue(data['requests'])
        self.assertNotIn('email',str(data))
        requester=User.create(self.space,'requester',verified=True)
        incoming=Friendship.create(requester,self.user)
        accepted=self.call('post',f'contacts/requests/{incoming.id}/respond','contacts.modify',{'accept':True})
        self.assertEqual(accepted.status_code,200,accepted.content)
        self.assertTrue(self.call('get','contacts','contacts.read').json()['friends'])
        other=Space.objects.create(name='other',slug='action-other',email='other@example.test')
        outsider=User.create(other,'outside')
        self.assertEqual(self.call('post','contacts','contacts.write',{'peer_user_id':outsider.id}).status_code,403)

    def test_submission_author_reviewer_state_and_visibility_enforced(self):
        body=dict(peer_user_id=self.official.id,title='fixture draft',client_draft_id='fixture-draft',content='draft private',client_message_id='draft-1')
        created=self.call('post','submissions','submission.write',body)
        self.assertEqual(created.status_code,200,created.content)
        chat_id=created.json()['submission']['chat_id']
        self.assertEqual(self.call('get',f'submissions/{chat_id}/messages','submission.read').json()['messages'][0]['content'],'draft private')
        self.assertEqual(self.call('get',f'chat/chats/{chat_id}/messages','chat.read').status_code,403)
        self.assertEqual(self.call('post',f'submissions/{chat_id}/review','submission.modify',{'action':'ready'}).status_code,403)
        submitted=self.call('post',f'submissions/{chat_id}/submit','submission.write')
        self.assertEqual(submitted.status_code,200,submitted.content)
        self.assertEqual(submitted.json()['submission']['status'],'review')
        self.assertEqual(self.call('post',f'submissions/{chat_id}/messages','submission.write',{'content':'no','client_message_id':'no'}).status_code,403)
        self.assertEqual(self.call('post',f'submissions/{chat_id}/review','submission.modify',{'action':'terminate'}).status_code,400)
        # Reviewer fixture receives only the released round; author-only draft stays hidden.
        User.objects.filter(pk=self.official.pk).update(email='official@example.test',email_verified_at=timezone.now(),phone='+8613800138001',phone_verified_at=timezone.now())
        author=self.user
        self.user=self.official
        reviewed=self.call('post',f'submissions/{chat_id}/review','submission.modify',{'action':'revision'})
        self.assertEqual(reviewed.status_code,200,reviewed.content)
        self.user=author
        self.assertEqual(self.call('post',f'submissions/{chat_id}/messages','submission.write',{'content':'new private round','client_message_id':'round-2'}).status_code,200)
        self.user=self.official
        messages=self.call('get',f'submissions/{chat_id}/messages','submission.read').json()['messages']
        self.assertNotIn('new private round',[item['content'] for item in messages])
        self.user=self.peer
        User.objects.filter(pk=self.peer.pk).update(email='peer@example.test',email_verified_at=timezone.now(),phone='+8613800138002',phone_verified_at=timezone.now())
        self.assertEqual(self.call('get',f'submissions/{chat_id}/messages','submission.read').status_code,403)
