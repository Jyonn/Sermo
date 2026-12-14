"""Space-gated research workspace; chat membership is the authority source."""
import json
import uuid
from Chat.research_status import research_status, normalize_tasks
from datetime import date
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views import View
from Chat.models import Chat, ChatMember, ChatPurposeChoice, ChatTypeChoice, ChatMemberRoleChoice, ChatMemberStatusChoice, ResearchProject
from Chat.validators import ChatErrors
from User.models import User
from utils import auth
from utils.content_safety import check_user_text, ContentSafetyScene


def fail(message, status=400):
    return JsonResponse({'code': status, 'message': message, 'body': None}, status=status)


def text(body, key, limit, required=True):
    value = body.get(key, '')
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError('Invalid ' + key)
    return value.strip()


def period(body):
    start = date.fromisoformat(body['start'])
    end = date.fromisoformat(body['end']) if body.get('end') else None
    if end and end < start:
        raise ValueError('Invalid date range')
    return start, end


def members(project):
    return project.chat.active_members()


def payload(project, viewer=None):
    from Chat.models import SubmissionInvite, SubmissionInviteStatusChoice
    rows = project.chat.ordered_members()
    from Chat.research_workflow import serialize, visible_tasks
    project.status = research_status(project.status)
    project.tasks = normalize_tasks(project.tasks)
    workflow = serialize(project, viewer) if viewer else {}
    pending = []
    if viewer and any(row.user_id == viewer.pk and row.role == ChatMemberRoleChoice.OWNER for row in rows):
        pending = list(SubmissionInvite.objects.filter(
            chat=project.chat, status=SubmissionInviteStatusChoice.PENDING, expires_at__gt=timezone.now(),
        ).values_list('invitee_id', flat=True))
    return dict(id=project.pk, chat_id=project.chat_id, title=project.chat.title, description=project.description,
                workflow=workflow, start=project.start.isoformat(), end=project.end.isoformat() if project.end else None,
                status=project.status, revision=project.revision, tasks=visible_tasks(project, viewer),
                pending_invitee_ids=pending,
                members=[dict(id=row.user_id, name=row.user.name, owner=row.role == ChatMemberRoleChoice.OWNER,
                              **row.user.dictify('avatar_uri', 'avatar_cache_key', 'avatar_frame_style')) for row in rows])


def incoming_invitations(user):
    """Only actionable, unexpired invitations for this viewer. Never expose another project's work."""
    from django.db.models import Exists, OuterRef
    from Chat.models import SubmissionInvite, SubmissionInviteStatusChoice
    active = ChatMember.objects.filter(chat_id=OuterRef('chat_id'), status=ChatMemberStatusChoice.ACTIVE)
    return SubmissionInvite.objects.filter(
        Exists(active.filter(user_id=OuterRef('inviter_id'), role=ChatMemberRoleChoice.OWNER)),
        ~Exists(active.filter(user=user)),
        invitee=user, status=SubmissionInviteStatusChoice.PENDING, expires_at__gt=timezone.now(),
        chat__space_id=user.space_id, chat__is_deleted=False, chat__purpose=ChatPurposeChoice.RESEARCH,
        chat__research_project__status='active',
    ).order_by('-pk')


class ResearchView(View):
    @auth.require_user
    def get(self, request, project_id=None):
        if not request.user.space.research_enabled:
            return fail('Research is disabled in this space', 403)
        rows = ResearchProject.objects.filter(chat__space_id=request.user.space_id, chat__is_deleted=False,
            chat__chat_members__user=request.user, chat__chat_members__status=ChatMemberStatusChoice.ACTIVE).select_related('chat')
        if project_id:
            if 'revision' in request.GET:
                from Chat.research_workflow import today
                revision = rows.filter(pk=project_id).values_list('revision', flat=True).first()
                if revision is None:
                    return fail('Project unavailable', 404)
                if (request.GET['revision'] == str(revision)
                        and request.GET.get('day') == today().isoformat()):
                    return dict(unchanged=True)
            project = rows.filter(pk=project_id).first()
            return payload(project, request.user) if project else fail('Project unavailable', 404)
        from django.db.models import F
        from Chat.research_workflow import pending_work, response_status, today
        day = today()
        directory = []
        desk = request.GET.get('desk') == '1'
        # Deep links, the chat panel and legacy clients only need identifiers and titles.
        columns = ['chat__title', 'status', 'start', 'end']
        if desk:
            columns.extend(['tasks', 'workflow'])
        projects = rows.annotate(my_role=F('chat__chat_members__role')).only(*columns).order_by('-updated_at')[:200]
        for project in projects.iterator(chunk_size=8):
            owner = project.my_role == ChatMemberRoleChoice.OWNER
            project.status = research_status(project.status)
            summary = dict(id=project.pk, chat_id=project.chat_id, title=project.chat.title,
                           status=project.status, start=project.start.isoformat(),
                           end=project.end.isoformat() if project.end else None, owner=owner)
            if desk and project.status == 'active':
                project.tasks = response_status(normalize_tasks(project.tasks))
                tasks = [task for task in project.tasks if task['status'] == 'active'
                         and (owner or request.user.pk in task['assignees'])]
                due = sorted(task['end'] for task in tasks if task.get('end'))
                work = pending_work(project, request.user, owner, day)
                work.sort(key=lambda row: row['kind'] not in ('response', 'reimbursement'))
                summary.update(active_tasks=len(tasks), next_due=due[0] if due else None,
                               overdue=sum(1 for end in due if end < day.isoformat()),
                               todo_count=len(work), pending=[{key: val for key, val in row.items() if key != 'body'}
                                                              for row in work[:4]])
            directory.append(summary)
        if desk and request.GET.get('invitations') == '1':
            invites = incoming_invitations(request.user).values(
                'id', 'chat__title', 'inviter__name', 'expires_at',
            )[:200]
            return dict(projects=directory, invitations=[
                dict(id=row['id'], title=row['chat__title'], inviter=row['inviter__name'],
                     expires_at=row['expires_at'].timestamp()) for row in invites
            ])
        return directory

    @auth.require_user
    def post(self, request, project_id=None):
        if not request.user.space.research_enabled:
            return fail('Research is disabled in this space', 403)
        try:
            if len(request.body) > 100000:
                return fail('Request too large', 413)
            body = json.loads(request.body)
            if not isinstance(body, dict):
                raise ValueError('Invalid request')
            calendar_revoke = None
            if project_id and body.get('action') in ('leave','remove','dissolve'):
                from Chat.research_calendar import project_for
                from User.chronelle_account import revocation_credentials, BindingFailure
                from User.chronelle_origins import authorization_site
                try:
                    snapshot = project_for(request.user,project_id)
                    if body['action'] != 'leave' and not snapshot.chat.is_owner(request.user):
                        return fail('Only the project owner can manage this project',403)
                    base,_ = authorization_site(request)
                    tokens = {}
                    for display in snapshot.calendar_displays:
                        if display['until'] > timezone.now().timestamp():
                            tokens[display['owner']] = revocation_credentials(User.objects.get(pk=display['owner']),base)
                    calendar_revoke = (base,tokens)
                except BindingFailure as error:
                    return fail(error.code,error.status)
            with transaction.atomic():
                if project_id is None:
                    request.user.require_capability('chat.group.create')
                    if ResearchProject.objects.filter(chat__space_id=request.user.space_id, chat__is_deleted=False).count() >= 200:
                        return fail('Project limit reached')
                    title = text(body, 'title', 50)
                    description = text(body, 'description', 20000, False)
                    start, end = period(body)
                    check_user_text(request, title+'\n'+description, ContentSafetyScene.PROFILE)
                    chat = Chat.objects.create(space=request.user.space, chat_type=ChatTypeChoice.GROUP, purpose=ChatPurposeChoice.RESEARCH, title=title, created_by=request.user)
                    ChatMember.objects.create(chat=chat, user=request.user, role=ChatMemberRoleChoice.OWNER, status=ChatMemberStatusChoice.ACTIVE, joined_at=timezone.now(), invited_by=request.user)
                    project = ResearchProject.objects.create(chat=chat, description=description, start=start, end=end)
                else:
                    project = ResearchProject.objects.select_for_update().select_related('chat').filter(pk=project_id, chat__space_id=request.user.space_id, chat__is_deleted=False).first()
                    if not project or not project.chat.has_active_member(request.user):
                        return fail('Project unavailable', 404)
                    if type(body.get('revision')) is not int or body['revision'] != project.revision:
                        return fail('Project changed. Refresh and try again.', 409)
                    project.status = research_status(project.status)
                    project.tasks = normalize_tasks(project.tasks)
                    from Chat.research_workflow import response_status
                    project.tasks = response_status(project.tasks)
                    action = body.get('action')
                    notify_ids = None
                    previous_task = None
                    owner = project.chat.is_owner(request.user)
                    if action not in ('submit_delivery', 'task_step', 'progress', 'progress_edit', 'progress_delete', 'leave', 'resolve_request', 'reimbursement', 'reimbursement_open', 'reimbursement_resubmit') and not owner:
                        return fail('Only the project owner can manage this project', 403)
                    if project.status == 'archived' and action not in ('settings', 'leave', 'dissolve', 'transfer', 'reimbursement_open'):
                        return fail('Archived projects are read-only', 403)
                    active = set(members(project).values_list('user_id', flat=True))
                    if calendar_revoke:
                        from Chat.research_calendar import revoke_displays
                        try:
                            revoke_displays(project,*calendar_revoke)
                        except BindingFailure as error:
                            return fail(error.code,error.status)
                    def clean_text(value, key, limit, required=True):
                        result = text(value, key, limit, required)
                        check_user_text(request, result, ContentSafetyScene.PROFILE)
                        return result

                    if action in ('milestone', 'reward_types', 'award', 'award_edit', 'resolve_request', 'reimbursement', 'reimbursement_review', 'reimbursement_open', 'reimbursement_resubmit'):
                        from Chat.research_workflow import mutate
                        result = mutate(project, request.user, body, active, owner, clean_text)
                        if result is not None:
                            return result
                    elif action == 'invite':
                        user = User.objects.filter(pk=body.get('user_id'), space_id=request.user.space_id, is_deleted=False).first()
                        if not user:
                            return fail('Member unavailable', 404)
                        if user.pk in active:
                            return fail('User is already a project member')
                        request.user.require_capability('chat.group.invite')
                        Chat._require_friend_of(request.user, user)
                        request.user.space.require_group_join_allowed(user)
                        from Chat.models import SubmissionInvite, SubmissionMemberRoleChoice
                        from Message.models import Message
                        invitation = SubmissionInvite.create_invitation(project.chat, request.user, user, SubmissionMemberRoleChoice.AUTHOR)
                        Message.create_submission_invite(invitation)
                    elif action in ('leave', 'remove'):
                        user_id = request.user.pk if action == 'leave' else body.get('user_id')
                        member = members(project).filter(user_id=user_id).first()
                        if not member or member.role == ChatMemberRoleChoice.OWNER:
                            return fail('Transfer ownership before leaving or removing the owner')
                        from Chat.research_delivery import close_deliveries
                        for task in project.tasks:
                            close_deliveries(task, {member.user_id})
                        member.status = ChatMemberStatusChoice.LEFT if action == 'leave' else ChatMemberStatusChoice.KICKED
                        member.left_at = timezone.now()
                        member.save()
                    elif action == 'transfer':
                        target = members(project).filter(user_id=body.get('user_id')).first()
                        if not target or target.user_id == request.user.pk:
                            return fail('Choose another active member')
                        from Chat.research_delivery import close_deliveries
                        for task in project.tasks:
                            close_deliveries(task, {target.user_id})
                        members(project).filter(user=request.user).update(role=ChatMemberRoleChoice.MEMBER)
                        target.role = ChatMemberRoleChoice.OWNER
                        target.save()
                        from Chat.models import SubmissionInvite, SubmissionInviteStatusChoice
                        SubmissionInvite.objects.filter(chat=project.chat,status=SubmissionInviteStatusChoice.PENDING).update(status=SubmissionInviteStatusChoice.EXPIRED)
                    elif action == 'dissolve':
                        project.chat.is_deleted = True
                        project.chat.save(update_fields=['is_deleted'])
                    elif action == 'settings':
                        if not any(key in body for key in ('title', 'status', 'description', 'start', 'end')):
                            raise ValueError('No settings provided')
                        if 'title' in body:
                            project.chat.title = text(body, 'title', 50)
                            check_user_text(request, project.chat.title, ContentSafetyScene.PROFILE)
                            project.chat.save(update_fields=['title'])
                        if 'status' in body:
                            project.status = research_status(body['status'])
                        if 'description' in body:
                            description = text(body, 'description', 20000, False)
                            check_user_text(request, description, ContentSafetyScene.PROFILE)
                            project.description = description
                        if 'start' in body or 'end' in body:
                            project.start, project.end = period(dict(start=body.get('start', project.start.isoformat()), end=body.get('end', project.end.isoformat() if project.end else None)))
                            for flag in project.workflow.get('milestones', []):
                                flag_date = date.fromisoformat(flag['date'])
                                if flag_date < project.start or (project.end and flag_date > project.end):
                                    raise ValueError('Project dates must include existing milestones')
                    elif action in ('task', 'task_edit'):
                        if action == 'task' and len(project.tasks) >= 100:
                            raise ValueError('Task limit reached')
                        title = text(body, 'title', 160)
                        content = text(body, 'body', 20000)
                        start, end = period(body)
                        assignees = body.get('assignees')
                        if not isinstance(assignees, list) or not assignees or any(type(i) is not int or i not in active for i in assignees):
                            raise ValueError('Choose active members')
                        from Chat.research_workflow import reporting, state
                        rules = reporting(body, state(project)['reward_types'])
                        fields = dict(title=title, body=content, start=start.isoformat(), end=end.isoformat() if end else None, assignees=list(set(assignees)), reporting=rules)
                        from Chat.research_tasks import editor_fields
                        if action == 'task_edit':
                            task = next((t for t in project.tasks if t['id'] == body.get('task_id')), None)
                            if not task:
                                raise ValueError('Task unavailable')
                            previous_task = task.copy()
                        fields.update(editor_fields(body, previous_task or {}, end, text))
                        if 'requires_review' in body:
                            enabled = body['requires_review']
                            if type(enabled) is not bool or (enabled and set(assignees) == {request.user.pk}):
                                raise ValueError('Select a student for review')
                            fields['requires_review'] = enabled
                        titles = [step['title'] for step in fields.get('steps', [])]
                        check_user_text(request, '\n'.join([title, content, *titles]), ContentSafetyScene.PROFILE)
                        if action == 'task_edit':
                            from Chat.research_delivery import close_deliveries
                            remaining = set(assignees) if fields.get('requires_review', task.get('requires_review')) else set()
                            close_deliveries(task, set(task['assignees']) - remaining)
                            task.update(fields)
                        else:
                            project.tasks.append(dict(id=str(uuid.uuid4()), status='active', progress=[], **fields))
                    elif action in ('submit_delivery', 'review_delivery'):
                        from Chat.research_delivery import submit, review
                        task = next((t for t in project.tasks if t['id'] == body.get('task_id')), None)
                        if not task or task['status'] != 'active' or not task.get('requires_review'):
                            return fail('Review unavailable', 403)
                        if action == 'submit_delivery':
                            if owner or request.user.pk not in task['assignees']:
                                return fail('Only assignees can submit work', 403)
                            changed = submit(project, task, request.user, body, clean_text)
                        else:
                            changed = review(project, task, request.user, active, body, clean_text)
                        if not changed:
                            return fail('Submission already processed', 409)
                    elif action in ('task_step', 'report_reminder', 'task_status', 'task_dates', 'progress', 'progress_edit', 'progress_delete'):
                        task = next((t for t in project.tasks if t['id'] == body.get('task_id')), None)
                        if not task:
                            return fail('Task unavailable', 404)
                        previous_task = task.copy()
                        if action in ('task_step', 'report_reminder'):
                            from Chat.research_tasks import check_step, remind_pending
                            if task['status'] != 'active' or not (owner or request.user.pk in task['assignees']):
                                return fail('Only active task participants can update a step', 403)
                            if action == 'task_step':
                                if not check_step(task, request.user, body):
                                    return payload(project, request.user)
                            else:
                                notify_ids = remind_pending(task, active, request.user.pk)
                                if not notify_ids:
                                    return fail('No outstanding reports or already reminded today', 409)
                        elif action == 'task_status':
                            task['status'] = research_status(body.get('status'))
                        elif action == 'task_dates':
                            start, end = period(body)
                            task['start'] = start.isoformat()
                            task['end'] = end.isoformat() if end else None
                            if not end:
                                task['deadline_alert'] = False
                        elif action == 'progress':
                            if task['status'] == 'archived':
                                return fail('Archived tasks are read-only', 403)
                            if len(task['progress']) >= 500:
                                raise ValueError('Progress limit reached')
                            content = text(body, 'body', 20000)
                            reply = body.get('reply_to')
                            if reply and not any(p['id'] == reply and not p.get('deleted_at') for p in task['progress']):
                                raise ValueError('Reply unavailable')
                            check_user_text(request, content, ContentSafetyScene.PROFILE)
                            entry = dict(id=str(uuid.uuid4()), user_id=request.user.pk, body=content, created_at=timezone.now().isoformat(), reply_to=reply)
                            from Chat.research_workflow import progress_fields
                            progress_fields(project, task, request.user, body, entry, active, owner)
                            task['progress'].insert(0, entry)
                        else:
                            if task['status'] == 'archived':
                                return fail('Archived tasks are read-only', 403)
                            entry = next((item for item in task['progress'] if item['id'] == body.get('progress_id') and not item.get('deleted_at')), None)
                            if entry is None:
                                return fail('Progress unavailable', 404)
                            if entry['user_id'] != request.user.pk:
                                return fail('Only the author can change this progress entry', 403)
                            if action == 'progress_edit':
                                content = text(body, 'body', 20000)
                                check_user_text(request, content, ContentSafetyScene.PROFILE)
                                if entry['body'] == content:
                                    return payload(project, request.user)
                                entry.update(body=content, edited_at=timezone.now().isoformat())
                            else:
                                # Keep the report period and reward links for accounting and deduplication.
                                entry.update(body='', deleted_at=timezone.now().isoformat())
                                entry.pop('response_to', None)
                            project.tasks = response_status(project.tasks)
                    else:
                        raise ValueError('Unknown action')
                    if len(json.dumps(project.tasks)) > 2000000:
                        raise ValueError('Project content limit reached')
                    project.revision += 1
                    project.save()
                    from Chat.research_inbox import acknowledge_response
                    from Chat.research_notifications import notify_research
                    acknowledge_response(project, request.user, action, body)
                    notify_research(project, request.user, action, body, targets=notify_ids, previous_task=previous_task)
                if project_id is None or body.get('action') in ('invite', 'remove', 'leave', 'transfer', 'dissolve'):
                    previous_members = active if project_id else {request.user.pk}
                    transaction.on_commit(lambda: project.chat._emit_state_changed(previous_members))
                return payload(project, request.user)
        except (ValueError, TypeError, KeyError):
            return fail('Invalid research request')
