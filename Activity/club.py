"""The space is the club. RSVPs are independent of live room membership."""
import json
from datetime import datetime, timedelta
from django.db import transaction
from django.db.models import Count, Sum, Prefetch, Q
from django.utils import timezone
from django.views import View
from Activity.game_leaderboard import ZONE, GameLeaderboardErrors as Errors, _results
from Activity.models import ClubFixture, ClubReservation, SpaceActivity
from Activity.room_lifecycle import playing_game
from Activity.table_activity import activity_run, TABLE_MODES, eligible, public_user
from PlatformAdmin.operations import require_feature
from User.models import User
from utils import auth

GAMES = (*TABLE_MODES, 'number_duel')
SEATS = {'landlord':3, 'mahjong':4, 'shuangkou':4, 'number_duel':2}
GRACE = timedelta(minutes=45)


def statistics(run, user, now):
    local = now.astimezone(ZONE)
    week = local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=local.weekday())
    end = now + timedelta(seconds=1)
    recent, field, win = _results(run, week, end)
    totals = list(recent.filter(user__space_id=user.space_id, user__is_deleted=False)
        .values('user_id').annotate(games=Count('pk'), wins=Count('pk', filter=win), points=Sum(field))
        .order_by('-points','-wins','user_id')[:10])
    members = User.objects.in_bulk(item['user_id'] for item in totals)
    for row in totals:
        row['member'] = public_user(members[row['user_id']])
    month, _, _ = _results(run, now-timedelta(days=30), end)
    personal = month.filter(user=user)
    summary = personal.aggregate(games=Count('pk'), wins=Count('pk', filter=win), points=Sum(field))
    finished = 'duel__finished_at' if field == 'points' else 'finished_at'
    rows = personal.annotate(victory=win).order_by('-'+finished,'-pk').values(field, finished, 'victory')[:30]
    history = [dict(at=row[finished].timestamp(), points=row[field], won=row['victory']) for row in rows]
    return dict(mine=summary, recent=history, weekly=totals)


def fixtures(user, now):
    return ClubFixture.objects.filter(run__space_id=user.space_id, run__campaign__enabled=True,
        host__is_deleted=False, cancelled=False, starts_at__gt=now-GRACE)


def serialize(item, user):
    members = [s.user for s in item.reservations.all()]
    index = next((idx for idx,m in enumerate(members) if m.pk == user.pk), None)
    return dict(id=item.pk, key=item.run.campaign.key, at=item.starts_at.timestamp(),
        host=public_user(item.host), owner=item.host_id==user.pk, capacity=item.capacity,
        players=[public_user(m) for m in members[:item.capacity]], waiting=max(0,len(members)-item.capacity),
        position=index)


@transaction.atomic
def change(user, data, now):
    User.objects.select_for_update().get(pk=user.pk)
    action = data.get('action')
    if action == 'create':
        key, stamp, seats = data.get('key'), data.get('at'), data.get('capacity')
        if not isinstance(key,str) or type(stamp) is not int or not now.timestamp()<stamp<(now+timedelta(days=31)).timestamp():
            raise Errors.INVALID
        when = datetime.fromtimestamp(stamp, ZONE).replace(second=0, microsecond=0)
        run = activity_run(key, user, GAMES, lock=True)
        if not run or not run.is_active(when) or when <= now:
            raise Errors.INVALID
        mode = run.campaign.config['mode']
        seats = SEATS.get(mode, seats)
        if type(seats) is not int or not 2<=seats<=6 or not eligible(user,allow_verified_contact=mode=='number_duel'):
            raise Errors.INVALID
        if fixtures(user,now).filter(host=user).count()>=5:
            raise Errors.INVALID
        item, created = ClubFixture.objects.get_or_create(host=user,starts_at=when,defaults=dict(run=run,capacity=seats))
        if not created and (item.cancelled or item.run_id!=run.pk or item.capacity!=seats):
            raise Errors.INVALID
    else:
        fid = data.get('id')
        if type(fid) is not int or not 0<fid<2**63:
            raise Errors.INVALID
        item = fixtures(user,now).select_for_update().filter(pk=fid).select_related('run__campaign').first()
        if not item or not item.run.is_active(now):
            raise Errors.UNAVAILABLE
        if action=='cancel' and item.host_id==user.pk:
            item.cancelled=True
            item.save(update_fields=['cancelled'])
            return
        if action=='leave' and item.host_id!=user.pk:
            item.reservations.filter(user=user).delete()
            return
        if action!='join' or not eligible(user,allow_verified_contact=item.run.campaign.config['mode']=='number_duel'):
            raise Errors.INVALID
    if item.reservations.filter(user=user).exists():
        return
    if item.reservations.count()>=item.capacity+12 or ClubReservation.objects.filter(
            user=user,fixture__cancelled=False,fixture__starts_at=item.starts_at).exists():
        raise Errors.INVALID
    ClubReservation.objects.create(fixture=item, user=user)


class ClubView(View):
    @auth.require_user
    def get(self, request):
        user, now = request.user, timezone.now()
        require_feature('club', user)
        key = request.GET.get('key')
        if key:
            run = activity_run(key, user, GAMES)
            if not run:
                raise Errors.UNAVAILABLE
            return statistics(run,user,now)
        seats = ClubReservation.objects.select_related('user').filter(
            user__is_deleted=False, user__space_id=user.space_id).order_by('pk')
        query = fixtures(user,now).select_related('host','run__campaign').prefetch_related(
            Prefetch('reservations',queryset=seats)).order_by('starts_at','pk')
        first = list(query.values_list('pk',flat=True)[:50])
        mine = ClubReservation.objects.filter(user=user).values('fixture_id')
        items = [serialize(row,user) for row in query.filter(Q(pk__in=first)|Q(pk__in=mine)) if row.run.is_active(now)]
        return dict(current=playing_game(user.pk,now), fixtures=items)

    @auth.require_user
    def post(self, request):
        require_feature('club',request.user)
        try:
            data = json.loads(request.body) if len(request.body)<2048 else None
        except ValueError:
            raise Errors.INVALID
        if not isinstance(data,dict):
            raise Errors.INVALID
        change(request.user,data,timezone.now())
        return dict(ok=True)
