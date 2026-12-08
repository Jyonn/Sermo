import json
from uuid import UUID
from zoneinfo import ZoneInfoNotFoundError

from django.db import transaction
from django.utils.crypto import constant_time_compare, salted_hmac

from Chat.models import Chat, ChatPurposeChoice, ChatTypeChoice
from Chat.research import fail
from Chat.research_meetings import validate_meeting_details
from Message.models import Message, MessageTypeChoice
from User.chronelle_account import BindingFailure, credentials, remote
from User.chronelle_friend_invitation import PrivateInvitationView, account_binding, calendar_groups, direct_ticket, publish_invitation_message
from User.chronelle_origins import APP_ORIGINS, authorization_site
from User.models import ChronelleAccount
from utils import auth
from utils.content_safety import ContentSafetyScene, check_user_text


SNAPSHOT_FIELDS = ('title', 'start', 'end', 'timezone', 'all_day')
BINDING_REQUIRED = {'binding_required', 'binding_revoked', 'binding_expired', 'binding_superseded'}


def invitation_chat(user, chat_id):
    chat = Chat.objects.filter(
        pk=chat_id, space_id=user.space_id, purpose=ChatPurposeChoice.NORMAL, is_deleted=False,
        chat_type__in=(ChatTypeChoice.DIRECT, ChatTypeChoice.GROUP),
    ).first()
    if not chat or not chat.has_active_member(user):
        raise BindingFailure('invitation_unavailable', 404)
    return chat


def open_invitation(user, message_id, *, lock=False):
    message = Message.objects.select_related('chat').filter(
        pk=message_id, type=MessageTypeChoice.CHRONELLE_INVITE, is_deleted=False, chat__is_deleted=False,
        chat__space_id=user.space_id, chat__purpose=ChatPurposeChoice.NORMAL,
    ).first()
    if not message or not message.chat.has_active_member(user) or not message.is_visible_to(user):
        raise BindingFailure('invitation_unavailable', 404)
    if lock:
        message = Message.objects.select_for_update().get(pk=message.pk)
    payload = Message._parse_payload(message.content)
    if not payload.get('open_signup') or not payload.get('invitation_id'):
        raise BindingFailure('invitation_unavailable', 404)
    return message, payload


def person(user):
    return {'user_id': user.pk, 'name': user.name, 'avatar_uri': user._dictify_avatar_uri(),
            'avatar_cache_key': user._dictify_avatar_cache_key()}


def invitation_people(message, payload, participants=None, client_id=None):
    inviter = {'inviter': person(message.user)}
    if not isinstance(participants, list) and 'joined_user_ids' not in payload:
        return inviter
    members = message.chat.active_members().exclude(user_id=message.user_id)
    if isinstance(participants, list):
        subjects = {value for value in participants if isinstance(value, str)}
        accounts = ChronelleAccount.objects.filter(user_id__in=members.values('user_id')).select_related('user')
        attendees = []
        for account in accounts:
            try:
                binding = account_binding(account)
            except BindingFailure:
                continue
            if binding['client_id'] == client_id and binding['subject'] in subjects:
                attendees.append(account.user)
    else:
        attendees = [member.user for member in members.filter(
            user_id__in=payload.get('joined_user_ids', []),
        ).select_related('user')]
    return {**inviter, 'attendees': [person(user) for user in sorted(attendees, key=lambda user: user.pk)]}


def binding_for(user):
    return account_binding(ChronelleAccount.objects.filter(user=user).first())


def binding_context(user_id, chat_id, binding):
    claims = [user_id, chat_id, binding['client_id'], binding['subject'], binding['binding_id']]
    return salted_hmac('chronelle-open-invitation', json.dumps(claims), algorithm='sha256').hexdigest()


def read_body(request, limit, fields):
    if request.headers.get('Origin') not in APP_ORIGINS:
        raise BindingFailure('origin_not_allowed', 403)
    if len(request.body) > limit:
        raise BindingFailure('invalid_request', 413)
    result = json.loads(request.body)
    if not isinstance(result, dict) or set(result) - fields:
        raise ValueError()
    return result


def receive_open_invitation_result(user, action, context, result):
    with transaction.atomic():
        chat = invitation_chat(user, context['chat_id'])
        binding = binding_for(user)
        if not constant_time_compare(context['binding_context'], binding_context(user.pk, chat.pk, binding)):
            raise BindingFailure('binding_superseded')
        if action == 'open_join':
            message, payload = open_invitation(user, context['message_id'], lock=True)
            if message.chat_id != chat.pk or payload['invitation_id'] != context['invitation_id'] or result.get('joined') is not True:
                raise BindingFailure('invitation_receipt_invalid', 403)
            joined_users = payload.setdefault('joined_user_ids', [])
            if user.pk not in joined_users:
                joined_users.append(user.pk)
                message.content = json.dumps(payload, ensure_ascii=False)
                message.save(update_fields=['content'])
                Message.create_invitation_response(message, user, 'open_calendar', 'joined')
            return {**result, **invitation_people(message, payload), 'chat_id': chat.pk}
        chat.require_user_message_allowed(user)
        invitation_id = str(UUID(result['id']))
        content = {
            'kind': 'chronelle_invite', 'open_signup': True, 'invitation_id': invitation_id, 'status': 'open',
            'joined_user_ids': [],
            **context['proposal'],
        }
        message, created = Message.objects.get_or_create(
            chat=chat, user=user, client_message_id=f"chronelle-open-{UUID(context['command'])}",
            defaults={'type': MessageTypeChoice.CHRONELLE_INVITE, 'content': json.dumps(content, ensure_ascii=False)},
        )
        if message.type != MessageTypeChoice.CHRONELLE_INVITE or Message._parse_payload(message.content).get('invitation_id') != invitation_id:
            raise BindingFailure('invitation_command_conflict', 409)
        if created:
            publish_invitation_message(message)
        return {'id': invitation_id, 'message_id': message.pk}


class ChronelleOpenInvitationView(PrivateInvitationView):
    @auth.require_user
    def get(self, request, chat_id):
        try:
            chat = invitation_chat(request.user, chat_id)
            chat.require_user_message_allowed(request.user)
            base, _ = authorization_site(request)
            organizer = credentials(request.user, base)
            return {'available': True, 'context': binding_context(request.user.pk, chat.pk, organizer['binding']),
                    'groups': calendar_groups(base, organizer['access_token'])}
        except BindingFailure as error:
            return fail(error.code, error.status)
        except (KeyError, TypeError, ValueError):
            return fail('chronelle_unavailable', 503)

    @auth.require_user
    def post(self, request, chat_id):
        try:
            body = read_body(request, 65_536, set(SNAPSHOT_FIELDS) - {'all_day'} | {'context', 'command_id', 'group_id', 'location', 'description'})
            command, proposal = validate_meeting_details({**body, 'all_day': False})
            chat = invitation_chat(request.user, chat_id)
            chat.require_user_message_allowed(request.user)
            binding = binding_for(request.user)
            context = binding_context(request.user.pk, chat.pk, binding)
            if not isinstance(body.get('context'), str) or not constant_time_compare(body['context'], context):
                raise BindingFailure('binding_superseded')
            check_user_text(request, '\n'.join(proposal[key] for key in ('title', 'description', 'location')), ContentSafetyScene.PROFILE)
            base, origin = authorization_site(request)
            return direct_ticket(base, origin, binding, 'open_invite', f'frienden-open-{command}',
                                 {**proposal, 'client_id': str(command)},
                                 {'actor_id': request.user.pk, 'chat_id': chat.pk, 'command': str(command),
                                  'binding_context': context, 'proposal': {key: proposal[key] for key in SNAPSHOT_FIELDS}})
        except BindingFailure as error:
            return fail(error.code, error.status)
        except (KeyError, TypeError, ValueError, AttributeError, ZoneInfoNotFoundError):
            return fail('invalid_meeting_request', 400)


class ChronelleOpenInvitationSignupView(PrivateInvitationView):
    @auth.require_user
    def get(self, request, message_id):
        try:
            message, payload = open_invitation(request.user, message_id)
            base, _ = authorization_site(request)
            try:
                authorization = credentials(request.user, base)
                token = authorization['access_token']
            except BindingFailure as error:
                if error.code not in BINDING_REQUIRED:
                    raise
                return {**{key: payload[key] for key in SNAPSHOT_FIELDS}, 'chat_id': message.chat_id,
                        **invitation_people(message, payload),
                        'organizer': message.user_id == request.user.pk,
                        'open_signup': True, 'status': 'open', 'binding_required': True, 'can_join': False}
            result = remote(base, f"/api/oauth/calendar/open-invitation/{payload['invitation_id']}/", method='GET', token=token)
            detail = {key: value for key, value in result.items() if key not in ('id', 'accepted_subjects')}
            detail.update(invitation_people(message, payload, result.get('accepted_subjects'), authorization['binding']['client_id']))
            if detail.get('can_join'):
                detail['groups'] = calendar_groups(base, token)
            return {**detail, 'chat_id': message.chat_id}
        except BindingFailure as error:
            return fail(error.code, error.status)
        except (KeyError, TypeError, ValueError):
            return fail('chronelle_unavailable', 503)

    @auth.require_user
    def post(self, request, message_id):
        try:
            body = read_body(request, 4096, {'group_id', 'proposal_version', 'request_key'})
            command = UUID(body.pop('request_key'))
            if command.version != 4 or any(type(body.get(key)) is not int or body[key] < 1 for key in ('group_id', 'proposal_version')):
                raise ValueError()
            message, payload = open_invitation(request.user, message_id)
            binding = binding_for(request.user)
            base, origin = authorization_site(request)
            return direct_ticket(base, origin, binding, 'open_join', f'frienden-join-{message_id}-{command}', body,
                                 {'actor_id': request.user.pk, 'chat_id': message.chat_id, 'message_id': message.pk,
                                  'binding_context': binding_context(request.user.pk, message.chat_id, binding),
                                  'invitation_id': payload['invitation_id']}, payload['invitation_id'])
        except BindingFailure as error:
            return fail(error.code, error.status)
        except (KeyError, TypeError, ValueError, AttributeError):
            return fail('invalid_request', 400)
