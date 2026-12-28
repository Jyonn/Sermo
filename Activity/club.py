"""Live table recovery and existing game statistics."""
from datetime import timedelta
from django.db.models import Count, Sum
from django.utils import timezone
from django.views import View
from Activity.game_leaderboard import ZONE, GameLeaderboardErrors as Errors, _results
from Activity.room_lifecycle import playing_game
from Activity.table_activity import activity_run, TABLE_MODES, public_user
from PlatformAdmin.operations import require_feature
from User.models import User
from utils import auth

GAMES = (*TABLE_MODES, 'number_duel')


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
        # Older clients still read this field. Retain past reservations without exposing a signup flow.
        return dict(current=playing_game(user.pk, now), fixtures=[])

    @auth.require_user
    def post(self, request):
        raise Errors.UNAVAILABLE
