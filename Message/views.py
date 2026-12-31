from datetime import timedelta

from django.db import transaction
from django.http import HttpResponseRedirect
from django.utils import timezone
from django.views import View
from smartdjango import analyse, OK

from Chat.models import Chat, SubmissionStatusChoice
from Chat.validators import ChatErrors
from Message.aliyun_transcription import transcribe_short_audio
from Message.recording_transcript import attach as attach_recording_transcript
from Message.models import AudioTranscript, AudioTranscriptStatusChoice, ForwardBundle, LinkPreview, MediaAsset, MediaResource, Message, MessageEvent, MessageEventTypeChoice, MessageHistoryRecovery, MessageTypeChoice, PinnedMessage
from Message.params import MessageParams
from Message.models import MessageUserState
from utils.content_safety import ContentSafetyScene, check_user_text
from Message.validators import MessageErrors
from utils.qiniu import resume_message_key
from utils.qiniu import ShortAudioTranscriptionError, issue_message_upload, build_message_image_thumbnail_uri, build_message_video_thumbnail_uri, sign_private_download_url, avatar_uri_for_key, validate_message_media_key, validate_message_media_size
from utils import auth
from utils.auth import Request
from utils.compact import compact_response
from User.models import NotificationEvent, User
from User.anonymous_persona import persona_token


def _require_message_feature(chat, user):
    if chat.submission:
        user.space.require_submission_enabled()
    else:
        user.space.require_chat_enabled()


class MessageCopyView(View):
    @auth.require_user
    @analyse.query(MessageParams.chat_id)
    @auth.require_chat_member()
    def get(self, request: Request):
        from Message.copy_suggestions import copy_suggestions
        _require_message_feature(request.query.chat, request.user)
        if request.query.chat.group:
            request.user.space.require_group_join_allowed(request.user)
        return dict(items=copy_suggestions(request.query.chat, request.user))

    @auth.require_user
    @analyse.query(MessageParams.chat_id)
    @auth.require_chat_member()
    @analyse.json(MessageParams.message_ids)
    def post(self, request: Request):
        from Message.copy_suggestions import record_copies
        _require_message_feature(request.query.chat, request.user)
        if request.query.chat.group:
            request.user.space.require_group_join_allowed(request.user)
        return dict(message_ids=record_copies(request.query.chat, request.user, list(request.json.message_ids)))


class MessageView(View):
    @auth.require_user
    @analyse.query(
        MessageParams.chat_id,
        MessageParams.limit,
        MessageParams.before,
        MessageParams.after,
    )
    @auth.require_chat_member()
    def get(self, request: Request):
        _require_message_feature(request.query.chat, request.user)
        if request.query.chat.group:
            request.user.space.require_group_join_allowed(request.user)
        before = request.query.before
        after = request.query.after

        if before is not None:
            messages = Message.older(request.query.chat, before, request.query.limit, request=request, user=request.user)
        elif after is not None:
            messages = Message.newer(request.query.chat, after, request.query.limit, request=request, user=request.user)
        else:
            messages = Message.latest(request.query.chat, request.query.limit, request=request, user=request.user)
        return compact_response(request, messages, 'messages')

    @auth.require_user
    @analyse.query(MessageParams.chat_id)
    @auth.require_chat_member()
    @analyse.json(
        MessageParams.content,
        MessageParams.type,
        MessageParams.reply_to_message_id,
        MessageParams.excerpt,
        MessageParams.client_message_id,
        MessageParams.mention_user_ids,
        MessageParams.resource_id,
        MessageParams.live_transcript_receipt,
        MessageParams.anonymous,
        persona_token,
    )
    def post(self, request: Request):
        _require_message_feature(request.query.chat, request.user)
        if request.json.type in (MessageTypeChoice.SYSTEM, MessageTypeChoice.FORWARD_BUNDLE, MessageTypeChoice.OFFICIAL_NOTICE, MessageTypeChoice.SUBMISSION_INVITE):
            raise MessageErrors.SYSTEM_MESSAGE_FORBIDDEN
        if request.query.chat.group:
            request.user.space.require_group_send_allowed(request.user)
        if request.json.type == MessageTypeChoice.TEXT:
            scene = ContentSafetyScene.FORUM if request.query.chat.submission else ContentSafetyScene.COMMENT
            check_user_text(request, request.json.content, scene)
        with transaction.atomic():
            media_resource = MediaResource.objects.select_related('asset').filter(id=request.json.resource_id).first() if request.json.resource_id else None
            if request.json.resource_id and media_resource is None:
                raise MessageErrors.MEDIA_ASSET_INVALID
            message = Message.create(
                chat=request.query.chat,
                user=request.user,
                message_type=request.json.type,
                content=request.json.content,
                reply_to=request.json.reply_to,
                excerpt=request.json().get('excerpt'),
                client_message_id=request.json.client_message_id,
                mention_user_ids=request.json.mention_user_ids,
                media_resource=media_resource,
                is_anonymous=request.json.anonymous,
                anonymous_token=request.json.anonymous_token)
            attach_recording_transcript(message, request.user, request.json.live_transcript_receipt)
            if getattr(message, '_was_created', True) and not message.chat.submission:
                NotificationEvent.emit_message_notifications(message, actor=request.user)
        return message.jsonl(request=request, include_audio_transcript=True)

    @auth.require_user
    @analyse.query(MessageParams.message_id, MessageParams.delete_scope)
    def delete(self, request: Request):
        message: Message = request.query.message
        if request.query.delete_scope == 'everyone' and message.is_weather_city_request:
            from Chat.weather_city import recall_city_request
            recall_city_request(message, request.user)
            return OK
        if message.is_protected_notice:
            raise MessageErrors.SYSTEM_MESSAGE_FORBIDDEN
        if not message.is_visible_to(request.user):
            raise MessageErrors.NOT_A_MEMBER
        if request.query.delete_scope != 'me' and message.pins.exists():
            raise MessageErrors.MESSAGE_LOCKED
        if message.chat.submission:
            submission = message.chat.submission_record
            if (
                request.query.delete_scope != 'everyone'
                or not submission.can_send(request.user)
                or message.submission_round != submission.current_round
                or message.submission_visible_at is not None
            ):
                raise MessageErrors.RECALL_WINDOW_EXPIRED
            if message.user_id != request.user.id:
                raise MessageErrors.NOT_OWNER
            with transaction.atomic():
                message.remove()
                Message.create_system(message.chat, request.user, 'message_recalled')
            return OK
        if request.query.delete_scope == 'me':
            message.hide_for(request.user)
        else:
            if message.user_id != request.user.id:
                raise MessageErrors.NOT_OWNER
            recall_window = Message.VIP_RECALL_WINDOW if request.user.is_permanent_vip else timedelta(minutes=2)
            if timezone.now() - message.created_at > recall_window:
                raise MessageErrors.RECALL_WINDOW_EXPIRED
            with transaction.atomic():
                message.remove()
                if not message.is_anonymous:
                    Message.create_system(message.chat, request.user, 'message_recalled')
        return OK


class MessageSearchView(View):
    @auth.require_user
    @analyse.query(
        MessageParams.chat_id,
        MessageParams.keyword,
        MessageParams.search_type,
        MessageParams.before,
        MessageParams.limit,
    )
    @auth.require_chat_member()
    def get(self, request: Request):
        return Message.search(
            chat=request.query.chat,
            user=request.user,
            keyword=request.query.keyword,
            message_type=request.query.search_type,
            before=request.query.before,
            limit=request.query.limit,
            request=request,
        )


class MessageHistoryManagementView(View):
    @staticmethod
    def filters(params):
        return dict(keyword=params.keyword, types=params.types, start=params.start, end=params.end,
                    snapshot=params.snapshot, retained=params.retained, time_from=params.time_from, time_to=params.time_to)

    @auth.require_user
    @analyse.query(MessageParams.chat_id, MessageParams.keyword, MessageParams.history_types,
                   MessageParams.history_start, MessageParams.history_end, MessageParams.history_snapshot,
                   MessageParams.history_time_from, MessageParams.history_time_to,
                   MessageParams.history_retained, MessageParams.before)
    @auth.require_chat_member()
    def get(self, request: Request):
        from Message.history_management import read_history
        return read_history(request.query.chat, request.user, self.filters(request.query), request.query.before, request)

    @auth.require_user
    @analyse.json(MessageParams.chat_id, MessageParams.keyword, MessageParams.history_types,
                  MessageParams.history_start, MessageParams.history_end, MessageParams.history_snapshot,
                  MessageParams.history_time_from, MessageParams.history_time_to,
                  MessageParams.history_retained, MessageParams.history_action, MessageParams.history_ids)
    def post(self, request: Request):
        from Message.history_management import manage_history
        _require_message_feature(request.json.chat, request.user)
        return manage_history(request.json.chat, request.user, self.filters(request.json), request.json.action, list(request.json.message_ids))


class MessageSearchCalendarView(View):
    @auth.require_user
    @analyse.query(
        MessageParams.chat_id,
        MessageParams.calendar_year,
        MessageParams.calendar_month,
    )
    @auth.require_chat_member()
    def get(self, request: Request):
        return Message.calendar_days(
            chat=request.query.chat,
            user=request.user,
            year=request.query.calendar_year,
            month=request.query.calendar_month,
        )


class MessageBatchView(View):
    @auth.require_user
    @analyse.json(MessageParams.message_ids)
    def delete(self, request: Request):
        message_ids = list(request.json.message_ids)
        with transaction.atomic():
            User.objects.select_for_update().get(id=request.user.id)
            messages = list(
                Message.objects.select_for_update().select_related('chat').filter(
                    id__in=message_ids,
                    is_deleted=False,
                )
            )
            if len(messages) != len(message_ids):
                raise MessageErrors.NOT_EXISTS
            for message in messages:
                if not message.chat.has_active_member(request.user):
                    raise MessageErrors.NOT_A_MEMBER
                if message.is_protected_notice:
                    raise MessageErrors.SYSTEM_MESSAGE_FORBIDDEN
            for message in messages:
                if not message.retention_marks.filter(user=request.user).exists():
                    message.hide_for(request.user)
            deleted_ids = list(MessageUserState.objects.filter(user=request.user, message_id__in=message_ids).values_list('message_id', flat=True))
        return dict(deleted_message_ids=deleted_ids)


class MessageForwardView(View):
    @auth.require_user
    @analyse.json(MessageParams.message_ids, MessageParams.target_chat_ids, MessageParams.forward_mode, MessageParams.excerpt)
    def post(self, request: Request):
        request.user.space.require_chat_enabled()
        message_ids = list(request.json.message_ids)
        target_chat_ids = list(request.json.target_chat_ids)
        source_messages = list(
            Message.objects.select_related('chat', 'user', 'media_resource__asset', 'forward_bundle')
            .filter(id__in=message_ids, is_deleted=False)
            .order_by('created_at', 'id')
        )
        if len(source_messages) != len(message_ids):
            raise MessageErrors.NOT_EXISTS
        source_chat_ids = {message.chat_id for message in source_messages}
        if len(source_chat_ids) != 1:
            raise MessageErrors.FORWARD_TARGET_INVALID
        # Direct-chat visibility filters assume membership has already been checked.
        if not source_messages[0].chat.has_active_member(request.user):
            raise MessageErrors.NOT_A_MEMBER
        allowed_types = {
            MessageTypeChoice.TEXT, MessageTypeChoice.IMAGE, MessageTypeChoice.FILE,
            MessageTypeChoice.VIDEO, MessageTypeChoice.AUDIO, MessageTypeChoice.LOCATION,
            MessageTypeChoice.STATEMENT, MessageTypeChoice.STICKER, MessageTypeChoice.ACTIVITY,
            MessageTypeChoice.PROFILE, MessageTypeChoice.RESEARCH_TASK,
            MessageTypeChoice.RESEARCH_COMMENT, MessageTypeChoice.RESEARCH_REPLY, MessageTypeChoice.FLASH_IMAGE,
        }
        for message in source_messages:
            if message.type not in allowed_types:
                raise MessageErrors.FORWARD_UNSUPPORTED
            if message.type == MessageTypeChoice.FLASH_IMAGE and message.user_id != request.user.pk:
                raise MessageErrors.FORWARD_UNSUPPORTED
            if not message.is_visible_to(request.user):
                raise MessageErrors.NOT_A_MEMBER
            if message.type in (15, 16, 17, 18):
                from Message.shared_references import payload
                payload(message.type, Message._parse_payload(message.content), request.user, require_access=True)
        excerpt_text = None
        excerpt = request.json().get('excerpt')
        if request.json.forward_mode == 'excerpt':
            if len(source_messages) != 1 or not excerpt:
                raise MessageErrors.PAYLOAD_INVALID
            request.user.require_capability('chat.message.send.text')
            excerpt_text = source_messages[0].verify_excerpt(excerpt)['text']
            if len(excerpt_text) > Message.vldt.MAX_CONTENT_LENGTH:
                raise MessageErrors.CONTENT_TOO_LONG
        elif excerpt is not None:
            raise MessageErrors.PAYLOAD_INVALID
        if request.json.forward_mode == 'individual' and any(
            message.type == MessageTypeChoice.AUDIO and message.user_id != request.user.pk for message in source_messages
        ):
            raise MessageErrors.FORWARD_AUDIO_BUNDLE_ONLY

        targets = list(Chat.objects.filter(
            id__in=target_chat_ids,
            space_id=request.user.space_id,
            is_deleted=False,
        ).select_related('space'))
        if len(targets) != len(target_chat_ids):
            raise MessageErrors.FORWARD_TARGET_INVALID
        for target in targets:
            if not target.has_active_member(request.user):
                raise MessageErrors.NOT_A_MEMBER
            if excerpt_text is not None:
                check_user_text(request, excerpt_text, ContentSafetyScene.FORUM if target.submission else ContentSafetyScene.COMMENT)
            if target.submission:
                target.submission_record.require_send_allowed(request.user)
            if target.group:
                target.space.require_group_send_allowed(request.user)

        created = []
        with transaction.atomic():
            bundle = ForwardBundle.create_from_messages(source_messages, request.user, request=request, allow_flash=True) \
                if request.json.forward_mode == 'bundle' else None
            for target in targets:
                if bundle is not None:
                    created.append(Message.forward_bundle_message(bundle, target, request.user))
                else:
                    created.extend(Message.forward_individual(source, target, request.user, excerpt_text=excerpt_text)
                                   for source in source_messages)
            for message in created:
                NotificationEvent.emit_message_notifications(message, actor=request.user)
        return dict(messages=[dict(chat_id=message.chat_id, message=message.jsonl(request=request)) for message in created])


class MessageClearView(View):
    @auth.require_user
    @analyse.json(MessageParams.chat_id)
    @auth.require_chat_member()
    def delete(self, request: Request):
        if request.json.chat.submission:
            raise ChatErrors.FORBIDDEN
        with transaction.atomic():
            deleted_count = Message.clear_for_user(request.json.chat, request.user)
            from Chat.models import ChatReadState
            ChatReadState.mark_read(request.json.chat, request.user)
            retained_count = Message.visible_for_user(request.json.chat, request.user).filter(retention_marks__user=request.user).count()
        return dict(deleted_count=deleted_count, retained_count=retained_count)


class MessageHistoryRecoveryView(View):
    @auth.require_user
    @analyse.query(MessageParams.chat_id)
    @auth.require_chat_member()
    def get(self, request: Request):
        return MessageHistoryRecovery.status_for(request.query.chat, request.user)

    @auth.require_user
    @analyse.json(MessageParams.chat_id, MessageParams.password)
    @auth.require_chat_member()
    def post(self, request: Request):
        return MessageHistoryRecovery.restore(request.json.chat, request.user, request.json.password)


class MessageReconcileView(View):
    @auth.require_user
    @analyse.json(MessageParams.chat_id, MessageParams.message_ids)
    @auth.require_chat_member()
    def post(self, request: Request):
        requested_ids = set(request.json.message_ids)
        visible_ids = set(
            Message.visible_for_user(request.json.chat, request.user)
            .filter(id__in=requested_ids)
            .values_list('id', flat=True)
        )
        return dict(deleted_message_ids=sorted(requested_ids - visible_ids))


class PinnedMessageView(View):
    @auth.require_user
    @analyse.query(MessageParams.chat_id)
    @auth.require_chat_member()
    def get(self, request: Request):
        return [
            PinnedMessage.aggregate_json(pin, request=request)
            for pin in PinnedMessage.list_for_chat(request.query.chat, request.user)
        ]

    @auth.require_user
    @analyse.query(MessageParams.message_id)
    def post(self, request: Request):
        if not request.query.message.is_visible_to(request.user):
            raise MessageErrors.NOT_A_MEMBER
        PinnedMessage.pin(request.query.message, request.user)
        pin = PinnedMessage.aggregate_for_message(request.query.message)
        return PinnedMessage.aggregate_json(pin, request=request)

    @auth.require_user
    @analyse.query(MessageParams.message_id)
    def delete(self, request: Request):
        if not request.query.message.is_visible_to(request.user):
            raise MessageErrors.NOT_A_MEMBER
        PinnedMessage.unpin(request.query.message, request.user)
        return OK


class MessageUploadView(View):
    @auth.require_user
    @analyse.json(
        MessageParams.kind,
        MessageParams.file_name,
        MessageParams.content_type,
        MessageParams.file_size,
        MessageParams.content_hash,
        MessageParams.client_message_id,
    )
    def post(self, request: Request):
        request.user.space.require_message_composer_enabled()
        validate_message_media_size(request.json.kind, request.json.file_size)
        capability = {
            'image': 'chat.message.send.image',
            'audio': 'chat.message.send.audio',
            'location': 'chat.message.send.location',
            'video': 'chat.message.send.video',
        }.get(request.json.kind)
        if capability:
            request.user.require_capability(capability)
        elif request.json.kind == 'file':
            request.user.require_capability('chat.message.send.file')
        media_kind = MediaAsset.kind_for_name(request.json.kind)
        if request.json.kind in {'video', 'file'}:
            duplicate = MediaAsset.find_duplicate(request.json.content_hash, request.json.file_size)
            if duplicate is not None:
                MediaResource.require_capacity(request.user, request.json.file_size, asset=duplicate)
                resource = MediaResource.acquire(
                    request.user, duplicate, media_kind, request.json.file_name,
                )
                return dict(
                    kind=request.json.kind,
                    instant=True,
                    resource=resource.resource_jsonl(request=request),
                    quota=MediaResource.quota_for(request.user),
                )
            MediaResource.require_capacity(request.user, request.json.file_size)
        from PlatformAdmin.operations import flags_for
        resume_id = request.json.client_message_id
        if resume_id and not flags_for(request.user)['resumable']:
            resume_id = None
        return issue_message_upload(
            kind=request.json.kind,
            file_name=request.json.file_name,
            content_type=request.json.content_type,
            resume_key=resume_message_key(request.json.kind, request.json.file_name, request.json.content_type,
                                          request.user.id, resume_id,
                                          request.json.content_hash, request.json.file_size),
        )


class MessageResourceView(View):
    @auth.require_user
    @analyse.query(
        MessageParams.resource_kind,
        MessageParams.resource_keyword,
        MessageParams.resource_offset,
        MessageParams.resource_limit,
    )
    def get(self, request: Request):
        kind_name = request.query.resource_kind
        if kind_name not in (None, 'image', 'video', 'file'):
            raise MessageErrors.MEDIA_KIND_INVALID
        kinds = [kind_name] if kind_name else ['image', 'video', 'file']
        offset = request.query.resource_offset
        limit = request.query.resource_limit
        queryset = MediaResource.objects.select_related('asset').filter(
            owner=request.user,
            kind__in=[MediaAsset.kind_for_name(name) for name in kinds],
            library_active=True,
        ).exclude(asset__status=MediaAsset.STATUS_FAILED).filter(
            MediaResource.available_reference_q(),
        )
        if request.query.resource_keyword:
            queryset = queryset.filter(file_name__icontains=request.query.resource_keyword.strip())
        queryset = queryset.distinct().order_by('-asset__created_at', '-id')
        total_count = queryset.count()
        page = list(queryset[offset:offset + limit + 1])
        has_more = len(page) > limit
        resources = page[:limit]
        return dict(
            items=[resource.resource_jsonl(request=request) for resource in resources],
            total_count=total_count,
            quota=MediaResource.quota_for(request.user),
            has_more=has_more,
            next_offset=offset + len(resources),
        )

    @auth.require_user
    @analyse.query(MessageParams.resource_id)
    @transaction.atomic
    def delete(self, request: Request):
        resource = MediaResource.objects.select_for_update().filter(id=request.query.resource_id, owner=request.user, library_active=True).first()
        if resource is None or resource.kind not in {MediaAsset.KIND_VIDEO, MediaAsset.KIND_FILE}:
            raise MessageErrors.MEDIA_ASSET_INVALID
        if resource.recalculate_reference_count() > 0:
            raise MessageErrors.MEDIA_ASSET_IN_USE
        resource.library_active = False
        resource.save(update_fields=['library_active'])
        return dict(quota=MediaResource.quota_for(request.user))


class MessageResourceFinalizeView(View):
    @auth.require_user
    @analyse.json(
        MessageParams.kind,
        MessageParams.file_name,
        MessageParams.content_type,
        MessageParams.file_size,
        MessageParams.content_hash,
        MessageParams.content,
        MessageParams.duration_seconds,
    )
    def post(self, request: Request):
        kind_name = request.json.kind
        if kind_name not in {'image', 'video', 'audio', 'file'}:
            raise MessageErrors.MEDIA_KIND_INVALID
        capability = {
            'image': 'chat.message.send.image',
            'video': 'chat.message.send.video',
            'audio': 'chat.message.send.audio',
            'file': 'chat.message.send.file',
        }[kind_name]
        request.user.require_capability(capability)
        kind = MediaAsset.kind_for_name(kind_name)
        key = validate_message_media_key(kind_name, request.json.content)
        file_size = validate_message_media_size(kind_name, request.json.file_size)
        with transaction.atomic():
            User.objects.select_for_update().get(id=request.user.id)
            if kind_name in {'video', 'file'}:
                duplicate = MediaAsset.find_duplicate(request.json.content_hash, file_size)
                if duplicate is not None:
                    MediaResource.require_capacity(request.user, file_size, asset=duplicate)
                    resource = MediaResource.acquire(request.user, duplicate, kind, request.json.file_name)
                    return dict(resource=resource.resource_jsonl(request=request), instant=True, quota=MediaResource.quota_for(request.user))
                MediaResource.require_capacity(request.user, file_size)
            asset = MediaAsset.queue(
                key,
                avatar_uri_for_key(key),
                kind,
                content_hash=request.json.content_hash,
                mime_type=request.json.content_type,
                file_size=file_size,
                duration_seconds=request.json.duration_seconds,
            )
            if kind not in {MediaAsset.KIND_IMAGE, MediaAsset.KIND_VIDEO}:
                asset.status = MediaAsset.STATUS_READY
            asset.save(update_fields=['status', 'updated_at'])
            resource = MediaResource.acquire(request.user, asset, kind, request.json.file_name)
        return dict(resource=resource.resource_jsonl(request=request), instant=False, quota=MediaResource.quota_for(request.user))


class MessageEventSyncView(View):
    @auth.require_user
    @analyse.query(MessageParams.after, MessageParams.limit)
    def get(self, request: Request):
        return MessageEvent.sync_for_user(
            user=request.user,
            after=request.query.after or 0,
            limit=request.query.limit,
            request=request,
        )


class MessageEventSyncBaselineView(View):
    @auth.require_user
    def get(self, request: Request):
        return MessageEvent.sync_baseline_for_user(request.user)


class MessageLinkPreviewView(View):
    @auth.require_user
    @analyse.query(MessageParams.message_id)
    def get(self, request: Request):
        message: Message = request.query.message
        if not message.chat.has_active_member(request.user) or not message.is_visible_to(request.user):
            raise MessageErrors.NOT_A_MEMBER
        if message.type != MessageTypeChoice.TEXT:
            return dict(status='none')
        link_preview = LinkPreview.queue_for_text(message.content, requester=request.user)
        if link_preview is None:
            return dict(status='none')
        return link_preview.jsonl()


class ExternalMediaPreviewView(View):
    @auth.require_user
    @analyse.json(MessageParams.preview_text)
    def post(self, request: Request):
        link_preview = LinkPreview.queue_for_text(request.json.preview_text, requester=request.user)
        if link_preview is None:
            return dict(status='none', supported=False)
        payload = link_preview.jsonl()
        payload['supported'] = True
        return payload


class ExternalMediaPreviewRefreshView(View):
    @auth.require_user
    @analyse.json(MessageParams.preview_id, MessageParams.force_refresh, MessageParams.confirmed_parse,
                  MessageParams.background_parse, MessageParams.parse_revision)
    def post(self, request: Request):
        from Message.providers.justone import JustOneProvider
        link_preview = LinkPreview.objects.filter(id=request.json.preview_id).first()
        if link_preview is None:
            return dict(status='none', supported=False)
        if (request.json.background_parse and request.json.force_refresh and request.json.confirmed_parse
                and JustOneProvider.supports(link_preview.url)):
            link_preview.schedule_social_refresh(request.user, request.json.parse_revision)
            return dict(link_preview.jsonl(), supported=True, refreshed=False)
        link_preview, refreshed = LinkPreview.refresh_now(
            link_preview.id,
            force=request.json.force_refresh,
            requester_id=request.user.id,
            confirmed=request.json.confirmed_parse,
        )
        payload = link_preview.jsonl()
        payload.update(supported=True, refreshed=refreshed)
        return payload


class MessageAudioTranscriptView(View):
    @staticmethod
    def _require_audio_message(message, user):
        if not message.chat.has_active_member(user) or not message.is_visible_to(user):
            raise MessageErrors.NOT_A_MEMBER
        if message.type != MessageTypeChoice.AUDIO:
            raise MessageErrors.TYPE_INVALID
        if not message.media_resource_id or message.media_resource.asset.kind != MediaAsset.KIND_AUDIO:
            raise MessageErrors.MEDIA_ASSET_INVALID
        return message.media_resource.asset

    @auth.require_user
    @analyse.query(MessageParams.message_id)
    def get(self, request: Request):
        message: Message = request.query.message
        asset = self._require_audio_message(message, request.user)
        transcript = AudioTranscript.objects.filter(asset=asset).first()
        return transcript.jsonl(cached=True) if transcript is not None else {
            'status': 'none',
            'text': '',
            'cached': False,
        }

    @auth.require_user
    @analyse.query(MessageParams.message_id)
    def post(self, request: Request):
        message: Message = request.query.message
        asset = self._require_audio_message(message, request.user)
        transcript, should_process = AudioTranscript.claim(asset)
        if not should_process:
            return transcript.jsonl(
                cached=transcript.status == AudioTranscriptStatusChoice.READY,
            )

        try:
            signed_uri = sign_private_download_url(asset.source_uri, expire_seconds=10 * 60)
            text, request_id = transcribe_short_audio(signed_uri)
        except ShortAudioTranscriptionError as err:
            transcript.mark_failed(err, request_id=err.request_id)
        except Exception as err:
            transcript.mark_failed(err)
        else:
            with transaction.atomic():
                transcript.mark_ready(text, request_id=request_id)
                MessageEvent.objects.create(message=message, chat=message.chat, actor=request.user,
                                            type=MessageEventTypeChoice.UPDATED)
        return transcript.jsonl()


class MessageMediaMetadataView(View):
    @auth.require_user
    @analyse.query(MessageParams.message_id)
    def get(self, request: Request):
        message: Message = request.query.message
        if not message.is_visible_to(request.user):
            raise MessageErrors.NOT_A_MEMBER
        kind = {
            MessageTypeChoice.IMAGE: MediaAsset.KIND_IMAGE,
            MessageTypeChoice.VIDEO: MediaAsset.KIND_VIDEO,
        }.get(message.type)
        if kind is None:
            raise MessageErrors.TYPE_INVALID
        metadata = message.media_resource.asset if message.media_resource_id else None
        if metadata is None:
            metadata = MediaAsset.queue(
                message.source_media_key(), message.source_media_uri(), kind,
            )
        return metadata.jsonl()


class MessageBlobView(View):
    @staticmethod
    def _redirect(url: str):
        response = HttpResponseRedirect(url)
        response['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response['Pragma'] = 'no-cache'
        response['Expires'] = '0'
        return response

    def get(self, request: Request, blob_slug: str):
        asset = MediaAsset.objects.filter(blob_slug=str(blob_slug or '').strip().lower()).first()
        if asset is None or not asset.resources.filter(MediaResource.available_reference_q()).exists():
            raise MessageErrors.NOT_EXISTS
        if asset.raw_metadata.get('bgm_public'):
            return self._redirect(asset.source_uri)
        from Message.media_delivery import media_delivery_response
        return media_delivery_response(asset, download=request.path.endswith('/download'), chat=True)


class MessageBlobThumbnailView(View):
    def get(self, request: Request, blob_slug: str):
        asset = MediaAsset.objects.filter(blob_slug=str(blob_slug or '').strip().lower()).first()
        if asset is None or asset.kind not in (MediaAsset.KIND_IMAGE, MediaAsset.KIND_VIDEO) or not asset.resources.filter(
            MediaResource.available_reference_q(),
        ).exists():
            raise MessageErrors.NOT_EXISTS
        if asset.kind == MediaAsset.KIND_VIDEO:
            return MessageBlobView._redirect(build_message_video_thumbnail_uri(asset.source_uri))
        return MessageBlobView._redirect(build_message_image_thumbnail_uri(asset.source_uri))
