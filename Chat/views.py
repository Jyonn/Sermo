import json
from datetime import timedelta
from django.db import transaction
from django.utils import timezone
from django.views import View
from smartdjango import analyse, OK

from Chat.models import Chat, ChatMember, ChatMemberStatusChoice, ChatPurposeChoice, ChatReadState, ChatUserPreference, Submission, SubmissionInvite, SubmissionInviteStatusChoice, SubmissionMemberRoleChoice
from Chat.params import ChatParams, ChatMemberParams, ChatPreferenceParams
from Chat.validators import ChatErrors
from Chat.compact import compact_chat_list
from Message.models import MediaResource, Message, MessageTypeChoice
from Message.params import MessageParams
from Message.validators import MessageErrors
from Friendship.models import Friendship, FriendshipStatusChoice
from Space.models import SpaceOperator
from User.activity_presence import friend_activities
from utils import auth
from utils.content_safety import ContentSafetyScene, check_user_text


class ChatListView(View):
    @staticmethod
    def build_chat_payload(chat, user, request):
        data = chat.json(include_last_message=False)
        if chat.submission:
            data['submission'] = chat.submission_record.jsonl(user)
            data['submission_role'] = chat.submission_record.role_for(user)
        last_message = Message.latest_preview_for_user(chat, user)
        if last_message is not None:
            data['last_message'] = last_message.jsonl(request=request, include_audio_transcript=True)
            data['last_chat_at'] = last_message.created_at.timestamp()
        else:
            data['last_message'] = None
            data['last_chat_at'] = chat.created_at.timestamp()
        preference = ChatUserPreference.objects.filter(chat=chat, user=user).first()
        read_state = ChatReadState.objects.filter(chat=chat, user=user).first() or ChatReadState()
        data.update(read_state.snapshot(chat, user))
        data['pinned'] = bool(preference and preference.pinned)
        data['organizer'] = preference.organizer() if preference else None
        data['online_reminder_enabled'] = bool(preference and preference.online_reminder_enabled)
        data['statement_reminder_enabled'] = bool(preference and preference.statement_reminder_enabled)
        data['notifications_muted'] = bool(preference and preference.notifications_muted)
        data['unread_badge_muted'] = bool(preference and preference.unread_badge_muted)
        data['use_personal_background'] = bool(preference and preference.use_personal_background)
        data['send_restriction'] = chat.send_restriction_for(user)
        return data

    @auth.require_user
    def get(self, request):
        purpose = ChatPurposeChoice.SUBMISSION if request.GET.get('purpose') == 'submission' else ChatPurposeChoice.NORMAL
        if purpose == ChatPurposeChoice.SUBMISSION:
            request.user.space.require_submission_enabled()
        else:
            request.user.space.require_chat_enabled()
        submission_role = request.GET.get('role') if purpose == ChatPurposeChoice.SUBMISSION else None
        if submission_role not in (None, 'author', 'reviewer'):
            raise ChatErrors.FORBIDDEN
        chats = Chat.get_user_chats(request.user, purpose=purpose, submission_role=submission_role)
        payloads = [self.build_chat_payload(chat, request.user, request) for chat in chats]
        own = None
        if purpose == ChatPurposeChoice.NORMAL:
            direct = []
            for row in payloads:
                if row['group'] or row.get('purpose', 'normal') != 'normal':
                    continue
                peers = [m['user_id'] for m in row['members'] if m['user_id'] != request.user.pk]
                if len(peers) == 1:
                    direct.append((row, peers[0]))
            ids = {uid for _, uid in direct}
            if request.GET.get('self_activities') == '1':
                ids.add(request.user.pk)
            activities = friend_activities(request.user, ids, timezone.now())
            own = activities.get(request.user.pk)
            for row, uid in direct:
                if uid in activities:
                    row['activities'] = activities[uid]
        payloads.sort(key=lambda item: (bool(item['pinned']), item['last_chat_at']), reverse=True)
        if request.GET.get('format') == 'compact-v1':
            return compact_chat_list(payloads, self_activities=own,
                                     accept_gzip='gzip' in request.headers.get('Accept-Encoding', '').lower())
        return payloads


class DirectChatView(View):
    @auth.require_user
    @analyse.json(ChatParams.peer_user_id)
    def post(self, request):
        request.user.space.require_chat_enabled()
        chat = Chat.get_or_create_direct(request.user, request.json.peer_user)
        return chat.json()


class GroupChatView(View):
    @auth.require_user
    @analyse.json(ChatParams.users, ChatParams.title.copy().null().default(None))
    def post(self, request):
        request.user.space.require_chat_enabled()
        check_user_text(request, request.json.title, ContentSafetyScene.PROFILE)
        chat = Chat.create_group(request.user, request.json.users, request.json.title)
        return chat.json()

    @auth.require_user
    @analyse.query(ChatParams.chat_id)
    @auth.require_chat_owner()
    def delete(self, request):
        chat: Chat = request.query.chat
        if not chat.group:
            raise ChatErrors.NOT_GROUP_CHAT(chat=chat.id)
        chat.remove()
        return OK


class SubmissionRecipientView(View):
    @staticmethod
    def _relationship(user, target):
        if user.id == target.id:
            return 'self'
        relation = Friendship.between(user, target)
        if relation is None:
            return 'none'
        return {
            FriendshipStatusChoice.PENDING: 'pending',
            FriendshipStatusChoice.ACCEPTED: 'friend',
        }.get(relation.status, 'none')

    @auth.require_user
    def get(self, request):
        request.user.space.require_submission_enabled()
        recipients = []
        official = request.user.space.official_user
        if official and not official.is_deleted and official.id != request.user.id:
            recipients.append(dict(
                user=official.json_friend(request.user),
                relationship=self._relationship(request.user, official),
                role='official',
            ))
        for item in SpaceOperator.objects.filter(space=request.user.space).select_related('user'):
            if item.user_id == request.user.id or item.user.is_deleted:
                continue
            recipients.append(dict(
                user=item.user.json_friend(request.user),
                relationship=self._relationship(request.user, item.user),
                role='operator',
            ))
        return recipients


class SubmissionStartView(View):
    @auth.require_user
    @analyse.json(
        ChatParams.peer_user_id,
        ChatParams.title,
        ChatParams.client_draft_id,
        MessageParams.content,
        MessageParams.type,
        MessageParams.client_message_id,
        MessageParams.resource_id,
    )
    def post(self, request):
        request.user.space.require_submission_enabled()
        if request.json.type in (MessageTypeChoice.SYSTEM, MessageTypeChoice.FORWARD_BUNDLE, MessageTypeChoice.OFFICIAL_NOTICE, MessageTypeChoice.SUBMISSION_INVITE):
            raise MessageErrors.SYSTEM_MESSAGE_FORBIDDEN
        check_user_text(
            request,
            request.json.title,
            ContentSafetyScene.FORUM,
            title=request.json.title,
        )
        if request.json.type == MessageTypeChoice.TEXT:
            check_user_text(request, request.json.content, ContentSafetyScene.FORUM, title=request.json.title)
        with transaction.atomic():
            chat, created = Chat.create_submission(
                request.user,
                request.json.peer_user,
                request.json.title,
                request.json.client_draft_id,
            )
            media_resource = MediaResource.objects.select_related('asset').filter(
                id=request.json.resource_id,
            ).first() if request.json.resource_id else None
            if request.json.resource_id and media_resource is None:
                raise MessageErrors.MEDIA_ASSET_INVALID
            message = Message.create(
                chat=chat,
                user=request.user,
                message_type=request.json.type,
                content=request.json.content,
                client_message_id=request.json.client_message_id,
                media_resource=media_resource,
            )
            if created:
                chat._emit_state_changed()
        payload = ChatListView.build_chat_payload(chat, request.user, request)
        return dict(chat=payload, message=message.jsonl(request=request))


class SubmissionSubmitView(View):
    @auth.require_user
    @analyse.query(ChatParams.chat_id)
    @auth.require_submission_participant()
    def post(self, request):
        chat = request.query.chat
        if not chat.submission:
            raise ChatErrors.FORBIDDEN
        with transaction.atomic():
            submission = Submission.objects.select_for_update().get(chat=chat)
            submission.submit(request.user)
        return ChatListView.build_chat_payload(chat, request.user, request)


class SubmissionStatusView(View):
    @auth.require_user
    @analyse.query(ChatParams.chat_id)
    @analyse.json(ChatParams.submission_action)
    @auth.require_submission_participant()
    def post(self, request):
        chat = request.query.chat
        if not chat.submission:
            raise ChatErrors.FORBIDDEN
        with transaction.atomic():
            submission = Submission.objects.select_for_update().get(chat=chat)
            submission.review(request.user, request.json.submission_action)
        return ChatListView.build_chat_payload(chat, request.user, request)


class SubmissionWithdrawView(View):
    @auth.require_user
    @analyse.query(ChatParams.chat_id)
    @auth.require_submission_participant()
    def post(self, request):
        chat = request.query.chat
        if not chat.submission:
            raise ChatErrors.FORBIDDEN
        with transaction.atomic():
            submission = type(chat.submission_record).objects.select_for_update().get(chat=chat)
            submission.withdraw(request.user)
        chat.refresh_from_db()
        return ChatListView.build_chat_payload(chat, request.user, request)


class SubmissionDeleteView(View):
    @auth.require_user
    @analyse.query(ChatParams.chat_id)
    @auth.require_submission_participant()
    def delete(self, request):
        chat = request.query.chat
        if not chat.submission:
            raise ChatErrors.FORBIDDEN
        with transaction.atomic():
            submission = Submission.objects.select_for_update().get(chat=chat)
            if submission.author_id != request.user.id:
                raise ChatErrors.FORBIDDEN
            if submission.published_statement_id:
                submission.published_statement.delete()
            chat.delete()
        return OK


class SubmissionInviteView(View):
    @auth.require_user
    @analyse.query(ChatMemberParams.chat_id)
    @analyse.json(ChatMemberParams.user_id, ChatMemberParams.submission_role)
    @auth.require_chat_member()
    def post(self, request):
        role = {
            'author': SubmissionMemberRoleChoice.AUTHOR,
            'reviewer': SubmissionMemberRoleChoice.REVIEWER,
        }[request.json.submission_role]
        invitation, message = request.query.chat.invite_submission_member(request.user, request.json.user, role)
        return dict(
            invitation=invitation.jsonl(request.user),
            message=message.jsonl(request=request),
        )

    @auth.require_user
    @analyse.query(ChatMemberParams.chat_id)
    @auth.require_chat_member()
    def get(self, request):
        chat = request.query.chat
        if not chat.submission or chat.submission_record.role_for(request.user) not in ('author', 'reviewer'):
            raise ChatErrors.FORBIDDEN
        rows = SubmissionInvite.objects.filter(
            chat=chat,
            status=SubmissionInviteStatusChoice.PENDING,
            expires_at__gt=timezone.now(),
        ).select_related('chat', 'chat__submission_record', 'invitee', 'inviter').order_by('-created_at')
        payloads = [invitation.jsonl(request.user) for invitation in rows]
        return [payload for payload in payloads if payload['status'] == 'pending']


class SubmissionInviteDetailView(View):
    @staticmethod
    def _get_invitation(invite_id, user):
        invitation = SubmissionInvite.objects.filter(id=invite_id).select_related(
            'chat', 'chat__submission_record', 'inviter', 'invitee',
        ).first()
        if invitation is None or user.id not in (invitation.inviter_id, invitation.invitee_id):
            raise ChatErrors.SUBMISSION_INVITE_FORBIDDEN
        return invitation

    @auth.require_user
    @analyse.query(ChatMemberParams.invite_id)
    def get(self, request):
        invitation = self._get_invitation(request.query.invite_id, request.user)
        return invitation.jsonl(request.user)

    @auth.require_user
    @analyse.query(ChatMemberParams.invite_id)
    def post(self, request):
        invitation = self._get_invitation(request.query.invite_id, request.user)
        invitation.accept(request.user)
        invitation.refresh_from_db()
        return dict(
            invitation=invitation.jsonl(request.user),
            chat=ChatListView.build_chat_payload(invitation.chat, request.user, request),
        )

    @auth.require_user
    @analyse.query(ChatMemberParams.invite_id)
    def delete(self, request):
        invitation = self._get_invitation(request.query.invite_id, request.user)
        invitation.decline(request.user)
        invitation.refresh_from_db()
        return invitation.jsonl(request.user)


class GroupChatNameView(View):
    @auth.require_user
    @analyse.query(ChatParams.chat_id)
    @analyse.json(ChatParams.title)
    @auth.require_chat_member()
    def post(self, request):
        chat: Chat = request.query.chat
        check_user_text(request, request.json.title, ContentSafetyScene.PROFILE)
        chat.rename(request.user, request.json.title)
        return chat.json()


class GroupChatBackgroundView(View):
    @auth.require_user
    @analyse.query(ChatParams.chat_id)
    @analyse.json(ChatParams.background_theme)
    @auth.require_chat_owner()
    def post(self, request):
        chat: Chat = request.query.chat
        chat.set_group_background(request.user, request.json.background_theme)
        return ChatListView.build_chat_payload(chat, request.user, request)


class GroupChatMemberView(View):
    @auth.require_user
    @analyse.query(ChatMemberParams.chat_id)
    @analyse.json(ChatMemberParams.users)
    @auth.require_chat_member()
    def post(self, request):
        chat: Chat = request.query.chat
        chat.invite_members(request.user, request.json.users)
        return chat.json()

    @auth.require_user
    @analyse.query(ChatMemberParams.chat_id)
    @analyse.json(ChatMemberParams.users)
    @auth.require_chat_owner()
    def delete(self, request):
        chat: Chat = request.query.chat
        chat.remove_members(request.user, request.json.users)
        return chat.json()


class GroupChatOwnerView(View):
    @auth.require_user
    @analyse.query(ChatMemberParams.chat_id)
    @analyse.json(ChatMemberParams.user_id)
    @auth.require_chat_owner()
    def post(self, request):
        chat: Chat = request.query.chat
        chat.transfer_ownership(request.user, request.json.user)
        return chat.json()


class GroupChatMuteView(View):
    @auth.require_user
    @analyse.query(ChatMemberParams.chat_id)
    @analyse.json(ChatMemberParams.user_id, ChatMemberParams.mute_duration)
    @auth.require_chat_member()
    def post(self, request):
        chat: Chat = request.query.chat
        chat.mute_member(request.user, request.json.user, request.json.duration)
        return chat.json()

    @auth.require_user
    @analyse.query(ChatMemberParams.chat_id, ChatMemberParams.user_id)
    @auth.require_chat_member()
    def delete(self, request):
        chat: Chat = request.query.chat
        chat.unmute_member(request.user, request.query.user)
        return chat.json()


class GroupChatInviteRespondView(View):
    @auth.require_user
    @analyse.query(ChatMemberParams.chat_id)
    @analyse.json(ChatMemberParams.accept)
    def post(self, request):
        chat: Chat = request.query.chat
        chat.respond_invite(request.user, bool(request.json.accept))
        return chat.json()


class GroupChatInviteListView(View):
    @auth.require_user
    def get(self, request):
        return ChatMember.pending_for_user(request.user, limit=100)


class GroupChatLeaveView(View):
    @auth.require_user
    @analyse.query(ChatParams.chat_id)
    @auth.require_chat_member()
    def post(self, request):
        chat: Chat = request.query.chat
        if not chat.group:
            raise ChatErrors.NOT_GROUP_CHAT(chat=chat.id)
        chat.leave(request.user)
        return OK


class OrganizerView(View):
    @auth.require_user
    @transaction.atomic
    def post(self, request):
        from PlatformAdmin.operations import require_feature
        from User.models import UserStateEvent, UserStateEventKindChoice
        require_feature('organizer', request.user)
        try:
            body = json.loads(request.body) if len(request.body) < 12000 else {}
        except (ValueError, UnicodeError):
            raise ChatErrors.FORBIDDEN
        ids = body.get('ids') if isinstance(body, dict) else None
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 100
                or any(type(pk) is not int or not 0 < pk < 2**63 for pk in ids)):
            raise ChatErrors.FORBIDDEN
        chats = list(Chat.objects.select_for_update().filter(
            space=request.user.space, is_deleted=False, pk__in=ids,
            purpose__in=[ChatPurposeChoice.NORMAL, ChatPurposeChoice.RESEARCH] if request.user.space.research_enabled else [ChatPurposeChoice.NORMAL],
            chat_members__user=request.user, chat_members__status=ChatMemberStatusChoice.ACTIVE).order_by('pk'))
        if len(chats) != len(set(ids)):
            raise ChatErrors.FORBIDDEN
        action, value = body.get('action'), body.get('value')
        items = []
        for chat in chats:
            if action == 'read':
                through = (body.get('through') or {}).get(str(chat.pk)) if isinstance(body.get('through'),dict) else None
                if type(through) is not int:
                    raise ChatErrors.FORBIDDEN
                items.append(ChatReadState.mark_read(chat, request.user, through).snapshot(chat, request.user))
                continue
            pref = ChatUserPreference.ensure(chat, request.user)
            if action in ('priority','archived','pinned') and type(value) is bool:
                setattr(pref, action, value)
            elif action == 'folder' and isinstance(value, str) and len(value) <= 24 and (not value or value.isprintable()):
                pref.folder = value.strip()
            elif action == 'snoozed_until' and type(value) is int and value in (0,60,480,1440,10080):
                pref.snoozed_until = timezone.now()+timedelta(minutes=value) if value else None
            else:
                raise ChatErrors.FORBIDDEN
            pref.save(update_fields=[action,'updated_at'])
            items.append(dict(chat_id=chat.pk, organizer=pref.organizer(), pinned=pref.pinned))
        if action != 'read':
            UserStateEvent.emit(request.user, UserStateEventKindChoice.CHATS_CHANGED)
        return dict(items=items)


class ChatReadView(View):
    @auth.require_user
    @analyse.query(ChatParams.chat_id)
    @auth.require_chat_member()
    def post(self, request):
        raw = request.GET.get('through')
        try:
            through = int(raw) if raw is not None else None
        except ValueError:
            raise ChatErrors.FORBIDDEN
        state = ChatReadState.mark_read(request.query.chat, request.user, through)
        return state.snapshot(request.query.chat, request.user)


class ChatPreferenceView(View):
    @auth.require_user
    @analyse.query(ChatParams.chat_id)
    @auth.require_chat_member()
    def get(self, request):
        return ChatUserPreference.ensure(request.query.chat, request.user).json()

    @auth.require_user
    @analyse.query(ChatParams.chat_id)
    @analyse.json(
        ChatPreferenceParams.pinned,
        ChatPreferenceParams.online_reminder_enabled,
        ChatPreferenceParams.statement_reminder_enabled,
        ChatPreferenceParams.notifications_muted,
        ChatPreferenceParams.unread_badge_muted,
        ChatPreferenceParams.use_personal_background,
    )
    @auth.require_chat_member()
    def post(self, request):
        if request.json.online_reminder_enabled:
            request.user.require_capability('chat.reminder.online')
        preference = ChatUserPreference.update(
            request.query.chat,
            request.user,
            pinned=request.json.pinned,
            online_reminder_enabled=request.json.online_reminder_enabled,
            statement_reminder_enabled=request.json.statement_reminder_enabled,
            notifications_muted=request.json.notifications_muted,
            unread_badge_muted=request.json.unread_badge_muted,
            use_personal_background=request.json.use_personal_background,
        )
        return preference.json()
