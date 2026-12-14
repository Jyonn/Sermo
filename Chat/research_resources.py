"""Member-only resource spaces, with bounded project folders and flat task scopes."""
import json
from urllib.parse import urlsplit

from django.db import transaction
from django.views import View

from Chat.models import ResearchProject, ResearchResource
from Chat.research import fail, text
from Chat.research_status import research_status, normalize_tasks
from Message.models import MediaResource, MediaAsset
from utils import auth
from utils.content_safety import check_user_text, ContentSafetyScene
from utils.qiniu import sign_private_download_url


def retain_documents(project, actor, record_key, ids):
    """Retain private documents without creating any group-visible resource rows.

    The existing evidence table stores a 64-character reference. Expense IDs are UUIDs;
    handoffs and reviewer feedback use separate, server-generated namespaced keys.
    """
    from Chat.models import ResearchEvidence
    documents = list(MediaResource.objects.select_for_update().filter(
        pk__in=ids, owner=actor, library_active=True, asset__status=MediaAsset.STATUS_READY,
    ).select_related('asset').order_by('pk'))
    if len(documents) != len(ids):
        raise ValueError('Uploaded documents unavailable')
    for document in documents:
        ResearchEvidence.objects.create(project=project, reimbursement_id=record_key, media=document)
        document.recalculate_reference_count()
    return {document.pk: document for document in documents}


def preview_file(media, display_name=None):
    return dict(url=sign_private_download_url(media.asset.source_uri), name=display_name or media.file_name,
                mime_type=media.asset.mime_type, size=media.asset.file_size)


def scope(project, task_id):
    if not isinstance(task_id, str) or len(task_id) > 64:
        raise ValueError('Invalid task')
    task = next((item for item in normalize_tasks(project.tasks) if item['id'] == task_id), None)
    if task_id and not task:
        raise ValueError('Task unavailable')
    return task


def serialize(row, user, owner):
    return dict(id=row.pk, parent_id=row.parent_id, kind=row.kind, name=row.name,
                creator_id=row.creator_id, created_at=row.created_at.isoformat(),
                size=row.media.asset.file_size if row.media_id else None,
                url=row.url if row.kind == 'link' else None,
                can_delete=owner or row.creator_id == user.pk)


def parent_for(rows, parent_id, task_id, kind, moving=None):
    if parent_id is None:
        return None
    if task_id or type(parent_id) is not int or parent_id <= 0:
        raise ValueError('Invalid resource location')
    parent = rows.filter(pk=parent_id, kind='folder').first()
    if not parent:
        raise ValueError('Directory unavailable')
    if kind == 'folder' and (parent.parent_id or (moving and (
            moving.pk == parent.pk or moving.children.filter(kind='folder').exists()))):
        raise ValueError('Only two directory levels are allowed')
    return parent


class ResearchResourceView(View):
    @staticmethod
    def project(request, project_id, lock=False):
        if not request.user.space.research_enabled:
            return None
        rows = ResearchProject.objects.select_related('chat')
        if lock:
            rows = rows.select_for_update()
        project = rows.filter(pk=project_id, chat__space_id=request.user.space_id, chat__is_deleted=False).first()
        return project if project and project.chat.has_active_member(request.user) else None

    @auth.require_user
    def get(self, request, project_id):
        project = self.project(request, project_id)
        if not project:
            return fail('Project unavailable', 404)
        try:
            task_id = request.GET.get('task_id', '')
            task = scope(project, task_id)
        except ValueError as error:
            return fail(str(error))
        owner = project.chat.is_owner(request.user)
        rows = project.resources.filter(task_id=task_id).select_related('media__asset').order_by('kind', 'name', 'id')
        return dict(items=[serialize(row, request.user, owner) for row in rows],
                    writable=research_status(project.status) == 'active' and (not task or research_status(task['status']) == 'active'))

    @auth.require_user
    def post(self, request, project_id):
        try:
            if len(request.body) > 10000:
                return fail('Request too large', 413)
            body = json.loads(request.body)
            if not isinstance(body, dict):
                raise ValueError('Invalid request')
            with transaction.atomic():
                project = self.project(request, project_id, lock=True)
                if not project:
                    return fail('Project unavailable', 404)
                task_id = body.get('task_id', '')
                task = scope(project, task_id)
                rows = project.resources.filter(task_id=task_id)
                action = body.get('action')
                if action == 'open_delivery':
                    from Chat.research_delivery import open_document
                    media = open_document(project, request.user, task, body)
                    return preview_file(media) if media else fail('Resource unavailable', 404)
                if action == 'open':
                    row = rows.select_related('media__asset').filter(pk=body.get('id')).first()
                    if not row or row.kind == 'folder':
                        return fail('Resource unavailable', 404)
                    return dict(url=row.url, name=row.name) if row.kind == 'link' else preview_file(row.media, row.name)
                if research_status(project.status) != 'active' or (task and research_status(task['status']) != 'active'):
                    return fail('Archived resources are read-only', 403)
                if action in ('delete', 'edit'):
                    if type(body.get('id')) is not int:
                        raise ValueError('Invalid resource')
                    row = rows.filter(pk=body['id']).first()
                    if not row:
                        return fail('Resource unavailable', 404)
                    if row.creator_id != request.user.pk and not project.chat.is_owner(request.user):
                        return fail('Only the uploader or project owner can modify this resource', 403)
                    if action == 'edit':
                        if body.get('original_name') != row.name or body.get('original_parent') != row.parent_id:
                            return fail('Resource changed', 409)
                        name = text(body, 'name', 180)
                        parent = parent_for(rows, body.get('parent_id', row.parent_id), task_id, row.kind, row)
                        if row.kind == 'folder' and rows.filter(parent=parent, kind='folder', name=name).exclude(pk=row.pk).exists():
                            return fail('Directory already exists', 409)
                        if name != row.name:
                            check_user_text(request, name, ContentSafetyScene.PROFILE)
                        row.name = name
                        row.parent = parent
                        row.save(update_fields=['name', 'parent'])
                        return serialize(row, request.user, project.chat.is_owner(request.user))
                    if row.children.exists():
                        return fail('Directory is not empty', 409)
                    media = row.media
                    row.delete()
                    if media and media.recalculate_reference_count() == 0:
                        media.library_active = False
                        media.save(update_fields=['library_active'])
                    return dict(deleted=True)
                if action != 'add':
                    raise ValueError('Invalid action')
                if project.resources.count() >= 1000:
                    raise ValueError('Resource limit reached')
                kind = body.get('kind')
                if kind not in ('folder', 'file', 'link') or (task_id and kind == 'folder'):
                    raise ValueError('Invalid resource type')
                parent = parent_for(rows, body.get('parent_id'), task_id, kind)
                name = text(body, 'name', 180)
                if kind == 'folder' and rows.filter(parent=parent, kind='folder', name=name).exists():
                    return fail('Directory already exists', 409)
                url = ''
                media = None
                if kind == 'link':
                    url = text(body, 'url', 2048)
                    parsed = urlsplit(url)
                    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
                        raise ValueError('Only HTTP(S) links are supported')
                elif kind == 'file':
                    media = MediaResource.objects.select_related('asset').filter(pk=body.get('resource_id'), owner=request.user, library_active=True, asset__status=MediaAsset.STATUS_READY).first()
                    if not media:
                        return fail('Uploaded file unavailable', 400)
                check_user_text(request, name + '\n' + url, ContentSafetyScene.PROFILE)
                row = ResearchResource.objects.create(project=project, task_id=task_id, parent=parent,
                    creator=request.user, kind=kind, name=name, url=url, media=media)
                if media:
                    media.recalculate_reference_count()
                if kind != 'folder':
                    from Chat.research_notifications import notify_research
                    notify_research(project, request.user, 'resource', {'resource_id': row.pk, 'task_id': task_id})
                return serialize(row, request.user, project.chat.is_owner(request.user))
        except (ValueError, TypeError, KeyError) as error:
            return fail(str(error))
