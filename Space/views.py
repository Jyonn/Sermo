import logging
import threading

from django.views import View
from django.http import JsonResponse
from django.utils.cache import add_never_cache_headers
from django.utils import timezone, translation
from django.db import transaction
from django.db.models import Count, Q
from notificator import NotificatorAPIError
from smartdjango import analyse

from Space.admission import application_for_receipt, invite_code, receipt_hash, review_application
from Space.models import AnnualLetterPage, Space, SpaceJoinApplication, SpaceOperator
from Space.models import SpaceEmailVerificationCode, SpaceEmailCodePurposeChoice, SpacePhoneVerificationCode
from Space.params import (
    SpaceParams,
    SpaceAdmissionParams,
    SpaceEmailVerificationCodeParams,
    SpaceLookupParams,
    SpaceAdminBroadcastParams,
    SpaceOfficialLoginTicketParams,
    SpaceUserListParams,
    SpacePhoneVerificationParams,
    SpaceIdentityParams,
    SpaceOperatorParams,
    SpaceAdminChatMuteParams,
)
from Space.validators import SpaceErrors
from utils import auth
from utils.auth import Request
from Chat.models import Chat
from Friendship.models import Friendship, FriendshipStatusChoice
from Message.models import Message
from Message.params import MessageParams
from Sticker.params import StickerParams
from User.models import (
    NotificationEvent,
    NotificationPreference,
    OfficialLoginTicket,
    User,
    UserAccountKindChoice,
    UserNotificationChoice,
    UserRoleChoice,
)
from User.params import UserParams
from User.validators import UserErrors
from utils.notificator_integration import (
    send_verification_mail,
    send_verification_sms,
    send_space_identity_review_mail,
    space_administrator_name,
    verification_title,
)
from utils.qiniu import issue_message_upload, issue_space_identity_upload, validate_space_identity_key


logger = logging.getLogger(__name__)


def _send_identity_review_safely(space_id):
    try:
        send_space_identity_review_mail(Space.index(space_id))
    except Exception:
        logger.exception('Failed to send identity review notification for space %s', space_id)


def _extract_client_ip(request: Request):
    x_forwarded_for = request.headers.get('X-Forwarded-For', '')
    if x_forwarded_for:
        first_ip = x_forwarded_for.split(',')[0].strip()
        if first_ip:
            return first_ip

    x_real_ip = request.headers.get('X-Real-IP', '').strip()
    if x_real_ip:
        return x_real_ip

    meta = getattr(request, 'META', {}) or {}
    remote_addr = (meta.get('REMOTE_ADDR') or '').strip()
    return remote_addr or None


def _mask_email(email: str) -> str:
    email = (email or '').strip().lower()
    if '@' not in email:
        return '***'

    local, domain = email.split('@', 1)
    domain_name, dot, domain_suffix = domain.partition('.')

    def mask_part(value: str, keep: int = 1) -> str:
        if not value:
            return '***'
        if len(value) <= keep:
            return value[0] + '***'
        return value[:keep] + '***'

    masked_local = mask_part(local, keep=1)
    masked_domain = mask_part(domain_name, keep=1)
    return f'{masked_local}@{masked_domain}{dot}{domain_suffix}' if dot else f'{masked_local}@{masked_domain}'


def _is_notificator_timeout(error: Exception):
    message = str(error).lower()
    return 'timed out' in message or 'timeout' in message or 'read timed out' in message


def _notify_operator_change(space, user, assigned):
    official = space.ensure_official_user()
    with transaction.atomic():
        Message.create_official_notice(
            recipient=user,
            actor=official,
            event='operator_assigned' if assigned else 'operator_removed',
        )


class SpaceEmailCodeRequestView(View):
    @analyse.json(
        SpaceEmailVerificationCodeParams.slug,
        SpaceEmailVerificationCodeParams.email,
    )
    def post(self, request: Request):
        slug = request.json.slug
        email = (request.json.email or '').strip().lower()

        if slug:
            space = Space.get_by_slug(slug)
            if email and space.email != email:
                raise SpaceErrors.EMAIL_MISMATCH
            email = space.email
            purpose = SpaceEmailCodePurposeChoice.LOGIN
        else:
            space = None
            if not email:
                raise SpaceErrors.EMAIL_REQUIRED
            Space.require_email_creation_available(email)
            purpose = SpaceEmailCodePurposeChoice.REGISTER

        verify_code = SpaceEmailVerificationCode.issue(
            email=email,
            purpose=purpose,
            space=space,
        )
        language = (
            space.official_user.language
            if space is not None and space.official_user_id
            else translation.get_language()
        )
        title = verification_title('space', language)
        try:
            send_verification_mail(
                target=verify_code.email,
                code=verify_code.code,
                time=SpaceEmailVerificationCode.EXPIRE_SECONDS // 60,
                title=title,
                language=language,
                recipient_name=space_administrator_name(language),
            )
        except NotificatorAPIError as e:
            if _is_notificator_timeout(e):
                logger.warning('Space email code delivery timed out after code creation: %s', e)
                return dict(
                    expires_in=SpaceEmailVerificationCode.EXPIRE_SECONDS,
                    masked_email=_mask_email(email),
                    delivery_uncertain=True,
                )
            raise SpaceErrors.NOTIFICATOR_FAILED(details=e)
        return dict(
            expires_in=SpaceEmailVerificationCode.EXPIRE_SECONDS,
            masked_email=_mask_email(email),
        )


class SpaceView(View):
    @analyse.json(
        SpaceParams.name,
        SpaceParams.slug,
        SpaceParams.email,
        SpaceParams.language,
        SpaceEmailVerificationCodeParams.code,
    )
    def post(self, request: Request):
        space = Space.create(
            name=request.json.name,
            slug=request.json.slug,
            email=request.json.email,
            language=request.json.language,
            code=request.json.code,
        )
        return dict(
            space=space.json_private(),
            auth=auth.get_space_login_token(space),
        )


class SpaceLoginView(View):
    @analyse.json(
        SpaceParams.slug,
        SpaceEmailVerificationCodeParams.email,
        SpaceEmailVerificationCodeParams.code,
    )
    def post(self, request: Request):
        space = Space.login_by_email_code(
            slug=request.json.slug,
            email=request.json.email,
            code=request.json.code,
        )
        return dict(
            space=space.json_private(),
            auth=auth.get_space_login_token(space),
        )


class SpaceJoinView(View):
    @analyse.json(
        SpaceParams.slug,
        SpaceParams.name,
        SpaceParams.password,
        SpaceParams.language,
        SpaceParams.new_user_intent,
        SpaceParams.invite_code,
        SpaceParams.join_receipt,
    )
    def post(self, request: Request):
        space = Space.get_by_slug(request.json.slug)
        user = User.login(
            space=space,
            name=request.json.name,
            password=request.json.password,
            language=request.json.language,
            new_user_intent=request.json.new_user_intent,
            invite_code=request.json.invite_code,
            join_receipt=request.json.join_receipt,
        )
        user.log_login(ip=_extract_client_ip(request))
        return dict(
            space=space.json(),
            auth=auth.get_login_token(user, request),
        )


class SpaceJoinApplicationView(View):
    @analyse.json(SpaceParams.slug, SpaceParams.name, SpaceAdmissionParams.note, SpaceAdmissionParams.receipt)
    def post(self, request: Request):
        name = request.json.name.strip()
        User.vldt.nickname(name)
        key = receipt_hash(request.json.receipt)
        if not key:
            raise SpaceErrors.JOIN_APPLICATION_NOT_FOUND
        with transaction.atomic():
            space = Space.objects.select_for_update().get(pk=Space.get_by_slug(request.json.slug).pk)
            existing = space.join_applications.filter(receipt_hash=key).first()
            if existing is not None:
                if existing.name.lower() != name.lower():
                    raise SpaceErrors.JOIN_APPLICATION_NOT_FOUND
                return existing.receipt_json()
            if space.join_mode != 'approval':
                raise SpaceErrors.JOIN_MODE_INVALID
            if User.objects.filter(space=space, lower_name=name.lower(), is_deleted=False).exists():
                raise UserErrors.NEW_USER_NAME_TAKEN
            space.ensure_member_limit_available()
            return SpaceJoinApplication.objects.create(
                space=space, name=name, note=request.json.note.strip(), receipt_hash=key,
            ).receipt_json()


class SpaceJoinApplicationStatusView(View):
    @analyse.json(SpaceParams.slug, SpaceAdmissionParams.receipt)
    def post(self, request: Request):
        space = Space.get_by_slug(request.json.slug)
        return application_for_receipt(space, request.json.receipt).receipt_json()


def _admission_settings(space):
    return dict(
        mode=space.join_mode,
        invite_code=space.join_invite_code if space.join_mode == 'invite' else None,
    )


class SpaceAdminAdmissionView(View):
    @auth.require_space
    def get(self, request: Request):
        response = JsonResponse({'identifier': 'OK', 'body': _admission_settings(request.space)})
        add_never_cache_headers(response)
        return response

    @auth.require_space
    @analyse.json(SpaceAdmissionParams.mode, SpaceAdmissionParams.rotate)
    def post(self, request: Request):
        with transaction.atomic():
            space = Space.objects.select_for_update().get(pk=request.space.pk)
            mode = request.json.mode
            if mode != 'invite':
                space.join_invite_code = ''
            elif space.join_mode != 'invite' or not space.join_invite_code or request.json.rotate:
                space.join_invite_code = invite_code()
            space.join_mode = mode
            space.save(update_fields=['join_mode', 'join_invite_code'])
        return _admission_settings(space)


class SpaceAdminJoinApplicationsView(View):
    @auth.require_space
    @analyse.query(SpaceAdmissionParams.status, SpaceAdmissionParams.before)
    def get(self, request: Request):
        applications = request.space.join_applications.order_by('-id')
        applications = applications.filter(status='pending') if request.query.status == 'pending' else applications.exclude(status='pending')
        if request.query.before is not None:
            applications = applications.filter(id__lt=request.query.before)
        rows = list(applications[:31])
        return dict(items=[row.admin_json() for row in rows[:30]], next_before=rows[29].pk if len(rows) > 30 else None)


class SpaceAdminJoinApplicationReviewView(View):
    @auth.require_space
    @analyse.json(SpaceAdmissionParams.decision)
    def post(self, request: Request, application_id: int):
        with transaction.atomic():
            space = Space.objects.select_for_update().get(pk=request.space.pk)
            application = space.join_applications.filter(pk=application_id).first()
            if application is None:
                raise SpaceErrors.JOIN_APPLICATION_NOT_FOUND
            if request.json.decision == 'approve' and application.status == 'pending':
                if User.objects.filter(space=space, lower_name=application.name.lower(), is_deleted=False).exists():
                    raise UserErrors.NEW_USER_NAME_TAKEN
                space.ensure_member_limit_available()
            review_application(application, request.json.decision)
        return application.admin_json()


class SpaceMeView(View):
    @auth.require_user
    def get(self, request: Request):
        return request.user.space.json()


def letter_response(body):
    response = JsonResponse({'identifier': 'OK', 'body': body})
    add_never_cache_headers(response)
    return response


class AnnualLetterShareView(View):
    @staticmethod
    def check_access(user, peer):
        if not user.space.annual_recap_available or user.pk == peer or peer > 2**63 - 1:
            raise SpaceErrors.LETTER_UNAVAILABLE
        low, high = sorted((user.pk, peer))
        if not Friendship.objects.filter(
            space_id=user.space_id, user_low_id=low, user_high_id=high,
            user_low__is_deleted=False, user_high__is_deleted=False,
            status=FriendshipStatusChoice.ACCEPTED, is_system_locked=False,
        ).exists():
            raise SpaceErrors.LETTER_UNAVAILABLE

    @auth.require_user
    def post(self, request: Request, peer, page):
        from Space.annual_recap import summarize
        self.check_access(request.user, peer)
        report = summarize(request.user, personal_only=True)
        selected = next((item for item in report['pages'] if item['id'] == page), None)
        if page == 'favorites' and report['top_stickers']:
            # Only a deliberate share of this page includes personal sticker images.
            selected = {'id': page, 'fields': {}, 'stickers': report['top_stickers']}
        if selected is None:
            raise SpaceErrors.LETTER_UNAVAILABLE
        snapshot = {'year': report['year'], 'through': report['through'], 'page': selected}
        row = AnnualLetterPage.objects.create(author=request.user, recipient_id=peer, snapshot=snapshot)
        return letter_response({'key': str(row.pk)})

    @auth.require_user
    def get(self, request: Request, key):
        from Space.annual_recap import letter_portrait
        row = AnnualLetterPage.objects.select_related('author').filter(
            Q(author=request.user) | Q(recipient=request.user), pk=key,
        ).first()
        if not row:
            raise SpaceErrors.LETTER_UNAVAILABLE
        self.check_access(request.user, row.recipient_id if row.author_id == request.user.pk else row.author_id)
        page = row.snapshot['page']
        if page['id'] == 'favorites':
            page = {**page, 'stickers': [
                {**item, 'uri': request.build_absolute_uri(item['uri'])} for item in page['stickers']
            ]}
        return letter_response({**row.snapshot, 'page': page, **letter_portrait(row.author)})


class AnnualRecapView(View):
    @auth.require_user
    def get(self, request: Request):
        from Space.annual_recap import summarize

        if not request.user.space.annual_recap_available:
            raise SpaceErrors.ANNUAL_RECAP_NOT_GRANTED
        return letter_response(summarize(request.user, request=request))


class SpaceAdminSettingsView(View):
    @auth.require_space
    @analyse.json(
        SpaceParams.name,
        SpaceParams.group_square_enabled,
        SpaceParams.chat_enabled,
        SpaceParams.space_group_enabled,
        SpaceParams.square_free_post_enabled,
        SpaceParams.submission_enabled,
        SpaceParams.square_explore_enabled,
        SpaceParams.qq_binding_enabled,
        SpaceParams.oauth_developer_enabled,
        SpaceParams.research_enabled,
        SpaceParams.qixi_theme_enabled,
        SpaceParams.annual_recap_enabled,
        SpaceParams.christmas_theme_enabled,
        SpaceParams.unverified_group_policy,
        SpaceParams.member_limit,
        SpaceParams.level_names,
    )
    def post(self, request: Request):
        space = request.space.set_admin_settings(
            name=request.json.name,
            group_square_enabled=request.json.group_square_enabled,
            chat_enabled=request.json.chat_enabled,
            space_group_enabled=request.json.space_group_enabled,
            square_free_post_enabled=request.json.square_free_post_enabled,
            submission_enabled=request.json.submission_enabled,
            square_explore_enabled=request.json.square_explore_enabled,
            qq_binding_enabled=request.json.qq_binding_enabled,
            oauth_developer_enabled=request.json.oauth_developer_enabled,
            research_enabled=request.json.research_enabled,
            qixi_theme_enabled=request.json.qixi_theme_enabled,
            annual_recap_enabled=request.json.annual_recap_enabled,
            christmas_theme_enabled=request.json.christmas_theme_enabled,
            unverified_group_policy=request.json.unverified_group_policy,
            member_limit=request.json.member_limit,
            level_names=request.json.level_names() if request.json.level_names is not None else None,
        )
        return space.json_private()


class SpaceAdminOfficialLoginTicketView(View):
    @auth.require_space
    def post(self, request: Request):
        ticket = OfficialLoginTicket.issue(request.space)
        return dict(
            token=ticket.token,
            expires_in=OfficialLoginTicket.EXPIRE_SECONDS,
        )


class SpaceAdminSessionView(View):
    @auth.require_user
    def post(self, request: Request):
        space = request.user.space
        if not request.user.is_official or space.official_user_id != request.user.id:
            raise SpaceErrors.ADMIN_ACCESS_FORBIDDEN
        return dict(
            space=space.json_private(),
            auth=auth.get_space_login_token(space),
        )


class SpaceAdminDashboardView(View):
    @auth.require_space
    def get(self, request: Request):
        space = request.space
        users = User.objects.filter(
            space=space,
            is_deleted=False,
            role=UserRoleChoice.MEMBER,
        )
        threshold = User.online_heartbeat_cutoff(timezone.now())
        return dict(
            space=space.json_private(),
            operators=[item.json() for item in SpaceOperator.objects.filter(space=space).select_related('user')],
            stats=dict(
                members_count=users.count(),
                online_count=users.filter(last_heartbeat__gt=threshold).count(),
            ),
        )


class SpaceAdminOperatorView(View):
    @auth.require_space
    def get(self, request: Request):
        return [
            item.json()
            for item in SpaceOperator.objects.filter(space=request.space).select_related('user')
        ]

    @auth.require_space
    @analyse.json(SpaceOperatorParams.user_id)
    def post(self, request: Request):
        with transaction.atomic():
            space = Space.objects.select_for_update().get(id=request.space.id)
            try:
                user = User.objects.get(
                    id=request.json.user_id,
                    space=space,
                    role=UserRoleChoice.MEMBER,
                    is_deleted=False,
                )
            except User.DoesNotExist:
                raise SpaceErrors.OPERATOR_TARGET_INVALID
            if user.email_verified_at is None or user.phone_verified_at is None:
                raise SpaceErrors.OPERATOR_REQUIRES_DUAL_VERIFICATION
            existing = SpaceOperator.objects.filter(user=user).select_related('user').first()
            if existing:
                return existing.json()
            if SpaceOperator.objects.filter(space=space).count() >= SpaceOperator.MAX_PER_SPACE:
                raise SpaceErrors.OPERATOR_LIMIT_REACHED
            operator = SpaceOperator.objects.create(space=space, user=user)
        _notify_operator_change(request.space, user, True)
        return operator.json()

    @auth.require_space
    @analyse.query(SpaceOperatorParams.user_id)
    def delete(self, request: Request):
        operator = SpaceOperator.objects.filter(space=request.space, user_id=request.query.user_id).select_related('user').first()
        if operator is not None:
            user = operator.user
            operator.delete()
            _notify_operator_change(request.space, user, False)
        return {}


class SpaceAdminPhoneCodeView(View):
    @auth.require_space
    @analyse.json(SpacePhoneVerificationParams.phone)
    def post(self, request: Request):
        code = SpacePhoneVerificationCode.issue(request.space, request.json.phone)
        try:
            send_verification_sms(
                code.phone,
                code.code,
                SpacePhoneVerificationCode.EXPIRE_SECONDS // 60,
                'FRIENDEN 空间管理员认证',
                language='zh-CN',
            )
        except NotificatorAPIError as error:
            raise SpaceErrors.NOTIFICATOR_FAILED(details=error)
        return dict(expires_in=SpacePhoneVerificationCode.EXPIRE_SECONDS)


class SpaceAdminPhoneVerifyView(View):
    @auth.require_space
    @analyse.json(SpacePhoneVerificationParams.phone, SpacePhoneVerificationParams.code)
    def post(self, request: Request):
        return SpacePhoneVerificationCode.verify(
            request.space, request.json.phone, request.json.code,
        ).json_private()


class SpaceAdminIdentityUploadView(View):
    @auth.require_space
    @analyse.json(SpaceIdentityParams.file_name, SpaceIdentityParams.content_type)
    def post(self, request: Request):
        if request.space.admin_phone_verified_at is None:
            raise SpaceErrors.TIER_FEATURE_RESTRICTED
        return issue_space_identity_upload(
            request.space.id, request.json.file_name, request.json.content_type,
        )


class SpaceAdminIdentitySubmitView(View):
    @auth.require_space
    @analyse.json(SpaceIdentityParams.key)
    def post(self, request: Request):
        with transaction.atomic():
            space = Space.objects.select_for_update().get(id=request.space.id)
            if space.admin_phone_verified_at is None:
                raise SpaceErrors.TIER_FEATURE_RESTRICTED
            if space.identity_submitted_at is not None and space.identity_verified_at is None:
                raise SpaceErrors.IDENTITY_ALREADY_SUBMITTED
            space.identity_document_key = validate_space_identity_key(space.id, request.json.key)
            space.identity_submitted_at = timezone.now()
            space.identity_verified_at = None
            space.save(update_fields=['identity_document_key', 'identity_submitted_at', 'identity_verified_at'])
            transaction.on_commit(lambda: threading.Thread(
                target=_send_identity_review_safely,
                args=(space.id,),
                daemon=True,
            ).start())
        return space.json_private()


class SpaceLookupView(View):
    @analyse.query(
        SpaceLookupParams.slug,
    )
    def get(self, request: Request):
        space = Space.get_by_slug(request.query.slug)
        return space.json()


class SpaceUserListView(View):
    force_online = None

    @auth.require_user
    @analyse.query(
        SpaceUserListParams.q,
        SpaceUserListParams.online,
        SpaceUserListParams.limit,
        SpaceUserListParams.offset,
    )
    def get(self, request: Request):
        users = User.objects.filter(space=request.user.space, is_deleted=False)

        if request.query.q:
            users = users.filter(lower_name__contains=request.query.q.lower())

        online = request.query.online
        if self.force_online is not None:
            online = 1 if self.force_online else 0
        if online is not None:
            threshold = User.online_heartbeat_cutoff(timezone.now())
            if bool(online):
                users = users.filter(Q(last_heartbeat__gt=threshold) | Q(role=UserRoleChoice.OFFICIAL))
            else:
                users = users.filter(last_heartbeat__lte=threshold)

        offset = request.query.offset
        limit = request.query.limit
        rows = users.prefetch_related('resource_inventory').order_by('name_pinyin', 'lower_name', 'id')[offset:offset + limit]
        level_names = request.user.space.level_names or []
        payload = []
        for user in rows:
            item = user.jsonl()
            level_index = max(0, min(len(level_names) - 1, user.growth_level - 1))
            item['growth_level_name'] = level_names[level_index] if level_names else ''
            payload.append(item)
        return payload


class SpaceAdminUserListView(SpaceUserListView):
    @staticmethod
    def _contact_status(user):
        return dict(
            email=dict(
                bound=bool(user.email),
                verified=user.email_verified_at is not None,
            ),
            sms=dict(
                bound=bool(user.phone),
                verified=user.phone_verified_at is not None,
            ),
            bark=dict(
                bound=user.instant_notification_endpoints.exists(),
                verified=user.instant_notification_endpoints.filter(verified_at__isnull=False).exists(),
            ),
        )

    @staticmethod
    def _notification_status(user, preferences):
        rows = []
        for channel in NotificationPreference.supported_channels():
            pref = preferences.get((user.id, channel))
            rows.append(dict(
                channel=channel,
                enabled=pref.enabled if pref else NotificationPreference._default_enabled(user, channel),
                offline_threshold_minutes=(
                    None if channel == UserNotificationChoice.BARK else (
                        pref.offline_threshold_minutes
                        if pref
                        else NotificationPreference._default_threshold(channel)
                    )
                ),
            ))
        return rows

    @auth.require_space
    @analyse.query(
        SpaceUserListParams.q,
        SpaceUserListParams.online,
        SpaceUserListParams.limit,
        SpaceUserListParams.offset,
    )
    def get(self, request: Request):
        active_users = User.objects.filter(
            space=request.space,
            is_deleted=False,
            role=UserRoleChoice.MEMBER,
            account_kind=UserAccountKindChoice.MEMBER,
        ).annotate(
            admin_statement_count=Count('statements', filter=Q(statements__is_deleted=False), distinct=True),
        )

        if request.query.q:
            keyword = request.query.q.strip()
            active_users = active_users.filter(
                Q(name__icontains=keyword) |
                Q(lower_name__contains=keyword.lower())
            )

        online = request.query.online
        if self.force_online is not None:
            online = 1 if self.force_online else 0
        if online is not None:
            threshold = User.online_heartbeat_cutoff(timezone.now())
            if bool(online):
                active_users = active_users.filter(last_heartbeat__gt=threshold)
            else:
                active_users = active_users.filter(last_heartbeat__lte=threshold)

        offset = request.query.offset
        limit = request.query.limit
        active_rows = list(active_users.order_by('name_pinyin', 'lower_name', 'id'))

        deleted_rows = []
        if online is None or not bool(online):
            deleted_users = User.objects.filter(
                space=request.space,
                is_deleted=True,
                role=UserRoleChoice.MEMBER,
                account_kind=UserAccountKindChoice.MEMBER,
            ).order_by('name_pinyin', 'name', 'id')
            if request.query.q:
                keyword = request.query.q.strip()
                deleted_users = deleted_users.filter(name__icontains=keyword)
            deleted_rows = [user for user in deleted_users if user.has_removal_residue()]

        rows = active_rows + deleted_rows
        paged_rows = rows[offset:offset + limit]
        user_ids = [user.id for user in paged_rows]
        preferences = {
            (pref.user_id, pref.channel): pref
            for pref in NotificationPreference.objects.filter(user_id__in=user_ids)
        }
        payload = []
        for user in paged_rows:
            item = user.json_admin()
            level_names = request.space.level_names or []
            level_index = max(0, min(len(level_names) - 1, user.growth_level - 1))
            item['growth_level_name'] = level_names[level_index] if level_names else ''
            item['contacts'] = self._contact_status(user)
            item['notification_preferences'] = self._notification_status(user, preferences)
            item['friend_count'] = Friendship.objects.filter(
                space=request.space,
                status=FriendshipStatusChoice.ACCEPTED,
            ).filter(Q(user_low=user) | Q(user_high=user)).count()
            item['statement_count'] = getattr(user, 'admin_statement_count', 0)
            payload.append(item)
        return payload


class SpaceAdminStickerView(View):
    explore = False

    @auth.require_space
    @analyse.query(StickerParams.offset, StickerParams.limit)
    def get(self, request: Request):
        from Sticker.library import sticker_library_payload, sticker_explore_payload
        official = request.space.ensure_official_user()
        # Sticker source labels must use the official account's space visibility.
        request.user = official
        loader = sticker_explore_payload if self.explore else sticker_library_payload
        return loader(official, request.query.offset, request.query.limit, request)


class SpaceAdminBroadcastView(View):
    @auth.require_space
    @analyse.json(
        SpaceAdminBroadcastParams.content,
        SpaceAdminBroadcastParams.type,
        SpaceAdminBroadcastParams.broadcast_id,
        MessageParams.live_transcript_receipt,
    )
    def post(self, request: Request):
        official = request.space.ensure_official_user()
        recipients = list(User.objects.filter(
            space=request.space,
            is_deleted=False,
            role=UserRoleChoice.MEMBER,
        ).order_by('id'))
        created_count = 0
        notification_event_ids = []

        with transaction.atomic():
            for recipient in recipients:
                Friendship.ensure_locked_friendship(official, recipient)
                chat = Chat.get_or_create_direct(official, recipient)
                message = Message.create(
                    chat=chat,
                    user=official,
                    message_type=request.json.type,
                    content=request.json.content,
                    client_message_id=request.json.broadcast_id,
                )
                if not getattr(message, '_was_created', True):
                    continue
                from Message.recording_transcript import attach
                attach(message, official, request.json.live_transcript_receipt)
                created_count += 1
                events = NotificationEvent.emit_message_notifications(
                    message,
                    actor=official,
                    enqueue=False,
                )
                notification_event_ids.extend(event.id for event in events)

            NotificationEvent._enqueue_deliveries_after_commit(notification_event_ids)

        return dict(
            recipients_count=len(recipients),
            sent_count=created_count,
            duplicate_count=len(recipients) - created_count,
        )


class SpaceAdminBroadcastUploadView(View):
    @auth.require_space
    @analyse.json(
        MessageParams.kind,
        MessageParams.file_name,
        MessageParams.content_type,
    )
    def post(self, request: Request):
        if request.json.kind in {'video', 'file'} and request.space.verification_tier == 'email':
            raise SpaceErrors.TIER_FEATURE_RESTRICTED
        return issue_message_upload(
            kind=request.json.kind,
            file_name=request.json.file_name,
            content_type=request.json.content_type,
        )


class SpaceAdminUserRemoveView(View):
    @auth.require_space
    @analyse.query(
        UserParams.admin_user_id,
    )
    def delete(self, request: Request):
        user = request.query.user
        if user.space_id != request.space.id:
            raise UserErrors.USER_FORBIDDEN
        user.remove()
        return {}


class SpaceAdminChatMuteView(View):
    @staticmethod
    def _target(space, user):
        if user.space_id != space.id or user.is_deleted or user.is_official:
            raise UserErrors.USER_FORBIDDEN
        return user

    @auth.require_space
    @analyse.json(SpaceAdminChatMuteParams.user_id, SpaceAdminChatMuteParams.duration)
    def post(self, request: Request):
        from utils.chat_moderation import resolve_chat_mute

        user = self._target(request.space, request.json.user)
        permanent, muted_until = resolve_chat_mute(request.json.duration)
        with transaction.atomic():
            user.chat_muted_permanently = permanent
            user.chat_muted_until = muted_until
            user.save(update_fields=['chat_muted_permanently', 'chat_muted_until'])
            official = request.space.ensure_official_user()
            Message.create_official_notice(
                user,
                official,
                'global_chat_muted',
                duration=request.json.duration,
            )
        return dict(user_id=user.id, **user.chat_mute_payload())

    @auth.require_space
    @analyse.query(SpaceAdminChatMuteParams.user_id)
    def delete(self, request: Request):
        user = self._target(request.space, request.query.user)
        was_active = user.chat_mute_payload()['active']
        with transaction.atomic():
            user.chat_muted_permanently = False
            user.chat_muted_until = None
            user.save(update_fields=['chat_muted_permanently', 'chat_muted_until'])
            if was_active:
                official = request.space.ensure_official_user()
                Message.create_official_notice(user, official, 'global_chat_unmuted')
        return dict(user_id=user.id, **user.chat_mute_payload())


class SpaceOfficialLoginExchangeView(View):
    @analyse.json(
        SpaceOfficialLoginTicketParams.token,
    )
    def post(self, request: Request):
        user = OfficialLoginTicket.exchange(request.json.token)
        user.log_login(ip=_extract_client_ip(request))
        return dict(
            space=user.space.json(),
            auth=auth.get_login_token(user, request),
        )
