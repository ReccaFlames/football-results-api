import hashlib
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import (
    DateTime,
    Select,
    and_,
    cast,
    delete,
    exists,
    func,
    literal,
    or_,
    select,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased, selectinload

from app.competitions import source_from_url
from app.db_models import (
    AccessRequestRow,
    CompetitionRow,
    CompetitionSeasonRow,
    MatchRow,
    OAuthCodeRow,
    OAuthGrantRow,
    OAuthTokenRow,
    SchedulerHeartbeatRow,
    ScrapeRunRow,
    TeamAliasRow,
    TeamRow,
)
from app.models import (
    AccessRequestState,
    ClientType,
    Competition,
    CompetitionSummary,
    Freshness,
    FreshnessSource,
    Match,
    MatchQuery,
    MatchResult,
    ScrapedMatch,
    ScrapeJobStatus,
    ScrapeRun,
    SeasonSource,
    Team,
)
from app.observability import ScrapeRunCount, SeasonState, WorkerHeartbeat
from app.scheduling import (
    DEFAULT_POLICY,
    SchedulePolicy,
    calculate_next_check,
    failure_backoff,
    next_check_for_kickoffs,
    rollover_target,
)
from app.seasons import season_for_date, season_years, validate_season

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(UTC)


def _source_key(match: ScrapedMatch, home_team_id: int, away_team_id: int) -> str:
    return f"{match.season}|{match.round}|{home_team_id}|{away_team_id}"


# Fixture fields a fallback refresh overwrites on stored matches; it keeps every other value.
FALLBACK_FIELDS = (
    "status",
    "played_at",
    "home_score",
    "away_score",
    "home_goals",
    "away_goals",
    "home_goals_first_half",
    "away_goals_first_half",
    "home_goals_second_half",
    "away_goals_second_half",
)


def _normalize_team_alias(name: str) -> str:
    return " ".join(name.lower().split())


def _team_slug(name: str) -> str:
    return _search_slug(name) or "team"


def _search_slug(name: str) -> str:
    normalized = name.lower().translate(str.maketrans("ąćęłńóśźż", "acelnoszz"))
    return re.sub(r"[^a-z0-9]+", "-", normalized).strip("-")


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")


# Matches without a kickoff time sort after all others in ascending order.
_KICKOFF_SORT_KEY = func.coalesce(
    MatchRow.played_at, cast(literal("infinity"), DateTime(timezone=True))
)


async def _matching_team_ids(session: AsyncSession, team: str) -> Select[tuple[int]]:
    """Teams for a ``team`` filter: an exact canonical slug, else alias or slug substring."""
    needle = team.strip()
    exact = await session.scalar(select(TeamRow.id).where(TeamRow.slug == needle.casefold()))
    if exact is not None:
        return select(TeamRow.id).where(TeamRow.id == exact)
    pattern = f"%{_escape_like(needle)}%"
    conditions = [
        exists(
            select(1).where(
                TeamAliasRow.team_id == TeamRow.id,
                TeamAliasRow.alias.ilike(pattern, escape="\\"),
            )
        )
    ]
    # Slugs are ASCII, so "wisla" also finds "Wisła"; they contain no LIKE wildcards.
    slug = _search_slug(needle)
    if slug:
        conditions.append(TeamRow.slug.like(f"%{slug}%"))
    return select(TeamRow.id).where(or_(*conditions))


def _match_model(
    row: MatchRow, competition: str, season: str, home_slug: str, away_slug: str
) -> Match:
    return Match(
        id=row.id,
        competition=competition,
        season=season,
        stage=row.stage,
        round=row.round,
        status=row.status,
        kickoff_at=row.played_at,
        home_team=row.home_team,
        away_team=row.away_team,
        home_team_slug=home_slug,
        away_team_slug=away_slug,
        home_goals=row.home_goals,
        away_goals=row.away_goals,
        home_goals_first_half=row.home_goals_first_half,
        away_goals_first_half=row.away_goals_first_half,
        home_goals_second_half=row.home_goals_second_half,
        away_goals_second_half=row.away_goals_second_half,
        home_cards=row.home_cards,
        away_cards=row.away_cards,
        home_corners=row.home_corners,
        away_corners=row.away_corners,
        home_fouls=row.home_fouls,
        away_fouls=row.away_fouls,
        first_team_to_score=row.first_team_to_score,
        first_goal_minute=row.first_goal_minute,
        source_url=row.source_url,
    )


@dataclass(frozen=True)
class RefreshTarget:
    competition: Competition
    source: SeasonSource
    run_id: int | None = None
    # A scheduled check of a current season (not a queued job); only these may use the fallback.
    scheduled: bool = False


def _season_source(row: CompetitionSeasonRow) -> SeasonSource:
    return SeasonSource(
        season=row.season,
        source_url=row.source_url,
        provider=row.provider,
        fallback_provider=row.fallback_provider,
        fallback_url=row.fallback_url,
    )


class ActiveScrapeJobConflict(ValueError):
    pass


class EmptySeasonError(ValueError):
    """A source returned no matches for a season that has stored matches (a primary failure)."""


@dataclass(frozen=True, order=True)
class AbandonedScrapeRun:
    run_id: int
    competition: str
    season: str
    worker_id: str | None


@dataclass(frozen=True)
class ScheduledRefresh:
    """The current season the scheduler refreshes next, and the job that holds it, if any."""

    competition: str
    season: str
    next_check_at: datetime
    active_run_id: int | None


@dataclass(frozen=True)
class SeasonCheckResult:
    added_seasons: list[str] = field(default_factory=list)
    rejected_sources: list[str] = field(default_factory=list)
    rolled_over_from: str | None = None
    rolled_over_to: str | None = None
    # The season that has started by date but has no known source yet.
    missing_season: str | None = None
    # Known seasons that got a discovered fallback source.
    fallback_seasons: list[str] = field(default_factory=list)


# Access request retention (ADR 0010): an approved key must be claimed within CLAIM_WINDOW;
# pending and rejected requests are deleted UNAPPROVED_RETENTION after they were created.
CLAIM_WINDOW = timedelta(days=14)
UNAPPROVED_RETENTION = timedelta(days=30)
# Cleared on claim or claim expiry; `key_name` stays, as it does in the keys file.
_ERASED_ACCESS_REQUEST_FIELDS = {
    "name": None,
    "contact_email": None,
    "intended_use": None,
    "competitions": None,
    "message": None,
    "api_key": None,
}


class AccessRequestPending(ValueError):
    """The contact email already has a pending access request."""


class AccessRequestStateConflict(ValueError):
    """The access request is no longer pending, so it cannot be approved or rejected."""

    def __init__(self, request_id: int, status: str) -> None:
        super().__init__(f"Access request {request_id} is {status}, not pending")
        self.status = status


@dataclass(frozen=True)
class StoredAccessRequest:
    """An access request without its key; personal data is None once claimed or expired."""

    id: int
    status: AccessRequestState
    client_type: ClientType
    name: str | None
    contact_email: str | None
    intended_use: str | None
    competitions: tuple[str, ...] | None
    message: str | None
    claim_secret_hash: str
    key_name: str | None
    created_at: datetime
    decided_at: datetime | None
    claimed_at: datetime | None

    @property
    def claim_expires_at(self) -> datetime | None:
        if self.status != "approved" or self.decided_at is None:
            return None
        return self.decided_at + CLAIM_WINDOW


def _access_request(row: AccessRequestRow) -> StoredAccessRequest:
    return StoredAccessRequest(
        id=row.id,
        status=row.status,  # type: ignore[arg-type]
        client_type=row.client_type,  # type: ignore[arg-type]
        name=row.name,
        contact_email=row.contact_email,
        intended_use=row.intended_use,
        competitions=None if row.competitions is None else tuple(row.competitions),
        message=row.message,
        claim_secret_hash=row.claim_secret_hash,
        key_name=row.key_name,
        created_at=row.created_at,
        decided_at=row.decided_at,
        claimed_at=row.claimed_at,
    )


# Built-in authorization server lifetimes (ADR 0012). A refresh slides the grant's expiry.
OAUTH_CODE_LIFETIME = timedelta(minutes=5)
OAUTH_ACCESS_LIFETIME = timedelta(hours=1)
OAUTH_REFRESH_LIFETIME = timedelta(days=30)


@dataclass(frozen=True)
class OAuthCode:
    """What an authorization code stands for; the key is known only by its hash."""

    client_id: str
    client_name: str
    redirect_uri: str
    code_challenge: str
    resource: str
    key_hash: str


@dataclass(frozen=True)
class OAuthGrant:
    id: int
    client_id: str
    client_name: str
    key_hash: str
    resource: str


def _oauth_grant(row: OAuthGrantRow) -> OAuthGrant:
    return OAuthGrant(row.id, row.client_id, row.client_name, row.key_hash, row.resource)


def _oauth_tokens(
    grant_id: int, access_hash: str, refresh_hash: str, now: datetime
) -> list[OAuthTokenRow]:
    return [
        OAuthTokenRow(
            token_hash=access_hash,
            grant_id=grant_id,
            kind="access",
            created_at=now,
            expires_at=now + OAUTH_ACCESS_LIFETIME,
        ),
        OAuthTokenRow(
            token_hash=refresh_hash,
            grant_id=grant_id,
            kind="refresh",
            created_at=now,
            expires_at=now + OAUTH_REFRESH_LIFETIME,
        ),
    ]


def _season_start(season: str) -> int:
    return season_years(season)[0]


class PostgresResultRepository:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions

    async def health(self) -> None:
        async with self.sessions() as session:
            await session.execute(select(1))

    async def seed_competitions(
        self,
        seeds: dict[str, Competition],
        auto_rollover: frozenset[str] = frozenset(),
    ) -> None:
        """Apply the configured competitions.

        Configured values are authoritative, with one exception: for slugs in ``auto_rollover`` the
        configured ``current_season`` is a minimum, so a newer season that the scheduler rolled over
        to stays current. Seasons that exist only in the database (discovered or fetched on request)
        are kept unchanged.
        """
        async with self.sessions.begin() as session:
            now = _now()
            existing_rows = (
                await session.scalars(
                    select(CompetitionRow).options(selectinload(CompetitionRow.seasons))
                )
            ).all()
            for existing_row in existing_rows:
                if existing_row.slug in seeds or not existing_row.is_enabled:
                    continue
                existing_row.is_enabled = False
                existing_row.updated_at = now
                for season in existing_row.seasons:
                    season.is_current = False
                    season.automatic_refresh_enabled = False
                    season.scheduler_state = "disabled"
                    season.next_check_at = None
                    season.updated_at = now
                await session.execute(
                    update(ScrapeRunRow)
                    .where(
                        ScrapeRunRow.status == "queued",
                        ScrapeRunRow.competition_season_id.in_(
                            select(CompetitionSeasonRow.id).where(
                                CompetitionSeasonRow.competition_id == existing_row.id
                            )
                        ),
                    )
                    .values(
                        status="cancelled",
                        completed_at=now,
                        error_message="Competition removed from configuration",
                    )
                )
            for seed in seeds.values():
                row = await session.scalar(
                    select(CompetitionRow).where(CompetitionRow.slug == seed.slug)
                )
                if row is None:
                    row = CompetitionRow(
                        slug=seed.slug,
                        name=seed.name,
                        country=seed.country,
                        format=seed.format,
                        season_format=seed.season_format,
                        season_start_month=seed.season_start_month,
                        is_enabled=True,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(row)
                    await session.flush()
                else:
                    row.is_enabled = True
                    row.name, row.country, row.format, row.updated_at = (
                        seed.name,
                        seed.country,
                        seed.format,
                        now,
                    )
                    row.season_format = seed.season_format
                    row.season_start_month = seed.season_start_month
                seasons = (
                    await session.scalars(
                        select(CompetitionSeasonRow).where(
                            CompetitionSeasonRow.competition_id == row.id
                        )
                    )
                ).all()
                existing = {item.season: item for item in seasons}
                current_season = seed.current_season
                stored_current = next((item.season for item in seasons if item.is_current), None)
                if (
                    seed.slug in auto_rollover
                    and current_season is not None
                    and stored_current is not None
                    and _season_start(stored_current) > _season_start(current_season)
                ):
                    current_season = stored_current
                for item in seasons:
                    item.is_current = False
                # The partial unique index allows one current season per competition.
                await session.flush()
                if current_season not in seed.seasons and current_season in existing:
                    existing[current_season].is_current = True
                for season_name, source in seed.seasons.items():
                    is_current = season_name == current_season
                    item = existing.get(season_name)
                    if item is None:
                        session.add(
                            CompetitionSeasonRow(
                                competition_id=row.id,
                                season=season_name,
                                source_url=source.source_url,
                                provider=source.provider,
                                fallback_provider=source.fallback_provider,
                                fallback_url=source.fallback_url,
                                is_current=is_current,
                                fetched_at=None,
                                automatic_refresh_enabled=is_current,
                                scheduler_state="waiting_for_schedule"
                                if is_current
                                else "disabled",
                                next_check_at=now if is_current else None,
                                consecutive_failures=0,
                                created_at=now,
                                updated_at=now,
                            )
                        )
                    else:
                        source_changed = (
                            item.source_url != source.source_url or item.provider != source.provider
                        )
                        item.is_current = is_current
                        item.source_url = source.source_url
                        item.provider = source.provider
                        item.fallback_provider = source.fallback_provider
                        item.fallback_url = source.fallback_url
                        item.updated_at = now
                        if is_current:
                            item.automatic_refresh_enabled = True
                            if source_changed:
                                item.next_check_at = now
                                item.consecutive_failures = 0
                                item.primary_consecutive_failures = 0
                                item.scheduler_state = "waiting_for_schedule"
                            else:
                                item.next_check_at = item.next_check_at or now
                            if item.scheduler_state == "disabled":
                                item.scheduler_state = "waiting_for_schedule"

    async def get_competition(self, slug: str) -> Competition | None:
        async with self.sessions() as session:
            row = await session.scalar(
                select(CompetitionRow)
                .where(CompetitionRow.slug == slug.casefold(), CompetitionRow.is_enabled.is_(True))
                .options(selectinload(CompetitionRow.seasons))
            )
            return None if row is None else self._competition(row)

    async def list_competitions(self) -> list[CompetitionSummary]:
        async with self.sessions() as session:
            rows = (
                await session.scalars(
                    select(CompetitionRow)
                    .where(CompetitionRow.is_enabled.is_(True))
                    .options(selectinload(CompetitionRow.seasons))
                    .order_by(CompetitionRow.name)
                )
            ).all()
            result = []
            for row in rows:
                current = next((item for item in row.seasons if item.is_current), None)
                result.append(
                    CompetitionSummary(
                        slug=row.slug,
                        name=row.name,
                        country=row.country,
                        format=row.format,
                        season_format=row.season_format,
                        season_start_month=row.season_start_month,
                        current_season=None if current is None else current.season,
                        available_seasons=sorted((s.season for s in row.seasons), reverse=True),
                        fetched_seasons=sorted(
                            (s.season for s in row.seasons if s.fetched_at), reverse=True
                        ),
                        automatic_refresh_enabled=(
                            False if current is None else current.automatic_refresh_enabled
                        ),
                        scheduler_state=None if current is None else current.scheduler_state,
                        next_check_at=None if current is None else current.next_check_at,
                    )
                )
            return result

    async def get_results(
        self,
        competition: str | None = None,
        season: str | None = None,
        round_number: int | None = None,
        stage: str | None = None,
        team: str | None = None,
    ) -> tuple[list[MatchResult], datetime | None]:
        home_team = aliased(TeamRow)
        away_team = aliased(TeamRow)
        query = (
            select(
                MatchRow,
                CompetitionRow.slug,
                CompetitionSeasonRow.season,
                home_team.slug,
                away_team.slug,
            )
            .select_from(MatchRow)
            .join(CompetitionSeasonRow, MatchRow.competition_season_id == CompetitionSeasonRow.id)
            .join(CompetitionRow, CompetitionSeasonRow.competition_id == CompetitionRow.id)
            .join(home_team, MatchRow.home_team_id == home_team.id)
            .join(away_team, MatchRow.away_team_id == away_team.id)
            .where(MatchRow.status == "finished", CompetitionRow.is_enabled.is_(True))
            .order_by(MatchRow.played_at, MatchRow.id)
        )
        if competition:
            query = query.where(CompetitionRow.slug == competition.casefold())
        if season:
            query = query.where(CompetitionSeasonRow.season == season)
        if round_number:
            query = query.where(MatchRow.round == round_number)
        if stage:
            pattern = f"%{_escape_like(stage)}%"
            query = query.where(MatchRow.stage.ilike(pattern, escape="\\"))
        if team:
            pattern = f"%{_escape_like(team)}%"
            query = query.where(
                or_(
                    MatchRow.home_team.ilike(pattern, escape="\\"),
                    MatchRow.away_team.ilike(pattern, escape="\\"),
                    exists(
                        select(1).where(
                            TeamAliasRow.team_id == MatchRow.home_team_id,
                            TeamAliasRow.alias.ilike(pattern, escape="\\"),
                        )
                    ),
                    exists(
                        select(1).where(
                            TeamAliasRow.team_id == MatchRow.away_team_id,
                            TeamAliasRow.alias.ilike(pattern, escape="\\"),
                        )
                    ),
                )
            )
        async with self.sessions() as session:
            rows = (await session.execute(query)).all()
            refresh = (
                select(func.max(CompetitionSeasonRow.fetched_at))
                .select_from(CompetitionSeasonRow)
                .join(CompetitionRow, CompetitionSeasonRow.competition_id == CompetitionRow.id)
                .where(CompetitionRow.is_enabled.is_(True))
            )
            if competition:
                refresh = refresh.where(CompetitionRow.slug == competition.casefold())
            if season:
                refresh = refresh.where(CompetitionSeasonRow.season == season)
            refreshed_at = await session.scalar(refresh)
        results = [
            MatchResult(
                competition=slug,
                season=season_name,
                id=row.id,
                stage=row.stage,
                round=row.round,
                home_team=row.home_team,
                away_team=row.away_team,
                home_team_slug=home_slug,
                away_team_slug=away_slug,
                home_score=row.home_score,
                away_score=row.away_score,
                home_goals=row.home_goals,
                away_goals=row.away_goals,
                home_goals_first_half=row.home_goals_first_half,
                away_goals_first_half=row.away_goals_first_half,
                home_goals_second_half=row.home_goals_second_half,
                away_goals_second_half=row.away_goals_second_half,
                home_corners=row.home_corners,
                away_corners=row.away_corners,
                home_cards=row.home_cards,
                away_cards=row.away_cards,
                home_fouls=row.home_fouls,
                away_fouls=row.away_fouls,
                first_team_to_score=row.first_team_to_score,
                first_goal_minute=row.first_goal_minute,
                played_at=row.played_at,
                source_url=row.source_url,
            )
            for row, slug, season_name, home_slug, away_slug in rows
            if row.home_score is not None and row.away_score is not None
        ]
        return results, refreshed_at

    @staticmethod
    def _scoped_matches(competition: str | None, season: str | None) -> Select:
        query = (
            select(MatchRow)
            .join(CompetitionSeasonRow, MatchRow.competition_season_id == CompetitionSeasonRow.id)
            .join(CompetitionRow, CompetitionSeasonRow.competition_id == CompetitionRow.id)
            .where(CompetitionRow.is_enabled.is_(True))
        )
        if competition:
            query = query.where(CompetitionRow.slug == competition.casefold())
        if season:
            query = query.where(CompetitionSeasonRow.season == season)
        return query

    async def find_matches(self, query: MatchQuery, limit: int | None = None) -> list[Match]:
        """Matches of any status ordered by (kickoff, id), after the ``query.after`` keyset."""
        home_team = aliased(TeamRow)
        away_team = aliased(TeamRow)
        statement = (
            self._scoped_matches(query.competition, query.season)
            .add_columns(
                CompetitionRow.slug,
                CompetitionSeasonRow.season,
                home_team.slug,
                away_team.slug,
            )
            .join(home_team, MatchRow.home_team_id == home_team.id)
            .join(away_team, MatchRow.away_team_id == away_team.id)
        )
        if query.statuses:
            statement = statement.where(MatchRow.status.in_(query.statuses))
        if query.kickoff_from is not None:
            statement = statement.where(MatchRow.played_at >= query.kickoff_from)
        if query.kickoff_until is not None:
            statement = statement.where(MatchRow.played_at < query.kickoff_until)
        if query.round is not None:
            statement = statement.where(MatchRow.round == query.round)
        if query.stage:
            pattern = f"%{_escape_like(query.stage)}%"
            statement = statement.where(MatchRow.stage.ilike(pattern, escape="\\"))
        if query.after is not None:
            kickoff, match_id = query.after
            bound = (
                cast(literal("infinity"), DateTime(timezone=True))
                if kickoff is None
                else literal(kickoff, DateTime(timezone=True))
            )
            key = tuple_(_KICKOFF_SORT_KEY, MatchRow.id)
            after = tuple_(bound, literal(match_id))
            statement = statement.where(key < after if query.descending else key > after)
        if query.descending:
            statement = statement.order_by(_KICKOFF_SORT_KEY.desc(), MatchRow.id.desc())
        else:
            statement = statement.order_by(_KICKOFF_SORT_KEY, MatchRow.id)
        if limit is not None:
            statement = statement.limit(limit)
        async with self.sessions() as session:
            if query.team:
                team_ids = await _matching_team_ids(session, query.team)
                statement = statement.where(
                    or_(MatchRow.home_team_id.in_(team_ids), MatchRow.away_team_id.in_(team_ids))
                )
            rows = (await session.execute(statement)).all()
        return [_match_model(*row) for row in rows]

    async def list_stages(self, competition: str, season: str) -> list[str]:
        """Distinct stage names of a competition-season, in order of their first kickoff."""
        scoped = self._scoped_matches(competition, season).subquery()
        statement = (
            select(scoped.c.stage)
            .group_by(scoped.c.stage)
            .order_by(func.min(scoped.c.played_at), scoped.c.stage)
        )
        async with self.sessions() as session:
            return list((await session.scalars(statement)).all())

    async def get_freshness(
        self, competition: str | None = None, season: str | None = None
    ) -> list[Freshness]:
        """Freshness per competition-season of enabled competitions within the given scope."""
        statement = (
            select(CompetitionSeasonRow, CompetitionRow.slug)
            .join(CompetitionRow, CompetitionSeasonRow.competition_id == CompetitionRow.id)
            .where(CompetitionRow.is_enabled.is_(True))
            .order_by(CompetitionRow.slug, CompetitionSeasonRow.season.desc())
        )
        if competition:
            statement = statement.where(CompetitionRow.slug == competition.casefold())
        if season:
            statement = statement.where(CompetitionSeasonRow.season == season)
        async with self.sessions() as session:
            rows = (await session.execute(statement)).all()
        return [
            Freshness(
                competition=slug,
                season=row.season,
                data_as_of=row.fetched_at,
                next_update_at=(
                    row.next_check_at if row.is_current and row.automatic_refresh_enabled else None
                ),
                automatic_refresh=row.is_current and row.automatic_refresh_enabled,
                scheduler_state=row.scheduler_state,
                source=FreshnessSource(
                    provider=row.last_success_provider or row.provider,
                    url=row.last_success_url or row.source_url,
                ),
            )
            for row, slug in rows
        ]

    async def list_teams(
        self,
        competition: str | None = None,
        season: str | None = None,
        q: str | None = None,
        limit: int | None = None,
        after_slug: str | None = None,
    ) -> list[Team]:
        """Teams that play in enabled competitions (optionally one competition-season)."""
        scoped = (
            self._scoped_matches(competition, season)
            .with_only_columns(MatchRow.home_team_id, MatchRow.away_team_id)
            .subquery()
        )
        statement = (
            select(TeamRow)
            .where(
                or_(
                    TeamRow.id.in_(select(scoped.c.home_team_id)),
                    TeamRow.id.in_(select(scoped.c.away_team_id)),
                )
            )
            .options(selectinload(TeamRow.aliases))
            .order_by(TeamRow.slug)
        )
        if after_slug is not None:
            statement = statement.where(TeamRow.slug > after_slug)
        if limit is not None:
            statement = statement.limit(limit)
        async with self.sessions() as session:
            if q:
                statement = statement.where(TeamRow.id.in_(await _matching_team_ids(session, q)))
            rows = (await session.scalars(statement)).all()
            return [
                Team(
                    slug=row.slug,
                    name=row.name,
                    aliases=sorted({alias.alias for alias in row.aliases}),
                )
                for row in rows
            ]

    async def is_cached(self, competition: str, season: str) -> bool:
        async with self.sessions() as session:
            value = await session.scalar(
                select(CompetitionSeasonRow.fetched_at)
                .select_from(CompetitionSeasonRow)
                .join(CompetitionRow, CompetitionSeasonRow.competition_id == CompetitionRow.id)
                .where(
                    CompetitionRow.is_enabled.is_(True),
                    CompetitionRow.slug == competition.casefold(),
                    CompetitionSeasonRow.season == season,
                )
            )
            return value is not None

    async def enqueue_scrape(
        self, competition: Competition, source: SeasonSource
    ) -> tuple[int, str]:
        now = _now()
        async with self.sessions.begin() as session:
            row = await session.scalar(
                select(CompetitionRow)
                .where(
                    CompetitionRow.slug == competition.slug,
                    CompetitionRow.is_enabled.is_(True),
                )
                .with_for_update()
            )
            if row is None:
                raise ValueError(f"Unknown competition: {competition.slug}")
            season = await self._ensure_season(session, row, competition, source, now)
            season = await session.scalar(
                select(CompetitionSeasonRow)
                .where(CompetitionSeasonRow.id == season.id)
                .with_for_update()
            )
            if season is None:
                raise ValueError(f"Unknown season: {competition.slug} {source.season}")
            active_run = await session.scalar(
                select(ScrapeRunRow)
                .where(
                    ScrapeRunRow.competition_season_id == season.id,
                    ScrapeRunRow.status.in_(("queued", "running")),
                )
                .order_by(ScrapeRunRow.id.desc())
                .limit(1)
                .with_for_update()
            )
            if active_run is not None:
                if active_run.source_url != source.source_url:
                    raise ActiveScrapeJobConflict(
                        f"A scrape job for {competition.slug} {source.season} is already active"
                    )
                return active_run.id, active_run.status

            run = ScrapeRunRow(
                competition_season_id=season.id,
                status="queued",
                source_url=source.source_url,
                provider=source.provider,
                queued_at=now,
                started_at=None,
                completed_at=None,
                matches_found=None,
                error_message=None,
            )
            session.add(run)
            await session.flush()
            return run.id, run.status

    async def get_scrape_job(self, run_id: int) -> ScrapeJobStatus | None:
        async with self.sessions() as session:
            row = await session.execute(
                select(ScrapeRunRow, CompetitionSeasonRow.season, CompetitionRow.slug)
                .join(
                    CompetitionSeasonRow,
                    ScrapeRunRow.competition_season_id == CompetitionSeasonRow.id,
                )
                .join(CompetitionRow, CompetitionSeasonRow.competition_id == CompetitionRow.id)
                .where(ScrapeRunRow.id == run_id)
            )
            result = row.one_or_none()
            if result is None:
                return None
            run, season, competition = result
            return ScrapeJobStatus(
                job_id=run.id,
                competition=competition,
                season=season,
                status=run.status,
                queued_at=run.queued_at,
                started_at=run.started_at,
                completed_at=run.completed_at,
                matches_found=run.matches_found,
                matches_skipped=run.matches_skipped,
                error_message=run.error_message,
            )

    async def claim_queued_scrape_runs(
        self, limit: int, worker_id: str | None = None
    ) -> list[RefreshTarget]:
        now = _now()
        async with self.sessions.begin() as session:
            rows = (
                await session.execute(
                    select(ScrapeRunRow, CompetitionSeasonRow, CompetitionRow)
                    .join(
                        CompetitionSeasonRow,
                        ScrapeRunRow.competition_season_id == CompetitionSeasonRow.id,
                    )
                    .join(CompetitionRow, CompetitionSeasonRow.competition_id == CompetitionRow.id)
                    .options(selectinload(CompetitionRow.seasons))
                    .where(
                        ScrapeRunRow.status == "queued",
                        CompetitionRow.is_enabled.is_(True),
                    )
                    .order_by(ScrapeRunRow.queued_at, ScrapeRunRow.id)
                    .limit(limit)
                    .with_for_update(skip_locked=True, of=ScrapeRunRow)
                )
            ).all()
            result = []
            for run, season, competition_row in rows:
                run.status = "running"
                run.started_at = now
                run.worker_id = worker_id
                competition = self._competition(competition_row)
                source = SeasonSource(
                    season=season.season,
                    source_url=run.source_url,
                    provider=run.provider or season.provider,
                )
                result.append(RefreshTarget(competition, source, run.id))
            return result

    async def replace_competition(
        self,
        competition: Competition,
        source: SeasonSource,
        fresh: list[ScrapedMatch],
        run_id: int | None = None,
        policy: SchedulePolicy = DEFAULT_POLICY,
        fallback: SeasonSource | None = None,
        windowed: bool = False,
    ) -> datetime:
        """Store a refresh of one competition-season in one transaction.

        ``source`` is the season's primary source. With ``fallback`` (the source ``fresh`` came
        from), the refresh is a fallback refresh (ADR 0002): it updates only the fixture fields of
        stored matches, adds new ones, never deletes, never writes provider match IDs, and skips
        (logs and counts) matches with a team that is not yet a team of the season. ``windowed``
        marks a fallback from a windowed source, for which an empty result is a success.
        """
        started = _now()
        used = fallback or source
        skipped: list[tuple[str, str, list[str]]] = []
        async with self.sessions.begin() as session:
            row = await session.scalar(
                select(CompetitionRow).where(CompetitionRow.slug == competition.slug)
            )
            if row is None:
                raise ValueError(f"Unknown competition: {competition.slug}")
            season = await self._ensure_season(session, row, competition, source, started)
            if run_id is None:
                run = ScrapeRunRow(
                    competition_season_id=season.id,
                    status="running",
                    source_url=used.source_url,
                    provider=used.provider,
                    fallback=fallback is not None,
                    queued_at=started,
                    started_at=started,
                    completed_at=None,
                    matches_found=None,
                    error_message=None,
                )
                session.add(run)
            else:
                run = await session.get(ScrapeRunRow, run_id)
                if run is None or run.competition_season_id != season.id or run.status != "running":
                    raise ValueError(f"Scrape job {run_id} is not running for {source.season}")
            now = _now()
            previous = list(
                (
                    await session.scalars(
                        select(MatchRow).where(MatchRow.competition_season_id == season.id)
                    )
                ).all()
            )
            if not fresh and previous and not (fallback is not None and windowed):
                raise EmptySeasonError(
                    f"{used.provider} returned no matches for {source.season}, "
                    f"which has {len(previous)} stored matches"
                )
            by_key = {match.source_key: match for match in previous}
            by_provider_id = {
                match.provider_match_id: match
                for match in previous
                if match.provider_match_id is not None
            }
            # Last resort after a provider switch (new match IDs, maybe no round): a league
            # pairing that occurs once in the season on both sides is the same match.
            previous_pairs = Counter((match.home_team_id, match.away_team_id) for match in previous)
            by_pair = {
                (match.home_team_id, match.away_team_id): match
                for match in previous
                if previous_pairs[(match.home_team_id, match.away_team_id)] == 1
            }
            fresh_pairs = Counter((match.home_team, match.away_team) for match in fresh)
            retained_ids: set[int] = set()
            team_ids: dict[str, int] = {}
            additions: list[MatchRow] = []
            season_team_ids = {
                team_id for item in previous for team_id in (item.home_team_id, item.away_team_id)
            }
            for match in fresh:
                if fallback is not None:
                    # A fallback never creates teams: an unmapped provider name would otherwise
                    # add a duplicate team and match that only a primary refresh could remove.
                    unknown = [
                        name
                        for name in (match.home_team, match.away_team)
                        if not await self._known_team(session, name, season_team_ids, team_ids)
                    ]
                    if unknown:
                        skipped.append((match.home_team, match.away_team, unknown))
                        continue
                home_team_id = await self._ensure_team(session, match.home_team, team_ids, now)
                away_team_id = await self._ensure_team(session, match.away_team, team_ids, now)
                existing = (
                    by_provider_id.get(match.provider_match_id)
                    if match.provider_match_id is not None and fallback is None
                    else None
                )
                existing = existing or by_key.get(_source_key(match, home_team_id, away_team_id))
                if existing is None and fresh_pairs[(match.home_team, match.away_team)] == 1:
                    candidate = by_pair.get((home_team_id, away_team_id))
                    if candidate is not None and candidate.id not in retained_ids:
                        existing = candidate
                if match.round is None and existing is not None and existing.round is not None:
                    # A provider without the round (ESPN, when ambiguous) keeps the stored one.
                    match = match.model_copy(
                        update={"round": existing.round, "stage": existing.stage}
                    )
                if fallback is not None and existing is not None:
                    for name in FALLBACK_FIELDS:
                        setattr(existing, name, getattr(match, name))
                    existing.updated_at = now
                    retained_ids.add(existing.id)
                    continue
                values = {
                    "source_key": _source_key(match, home_team_id, away_team_id),
                    "provider_match_id": None
                    if fallback is not None
                    else match.provider_match_id
                    or (None if existing is None else existing.provider_match_id),
                    "home_team_id": home_team_id,
                    "away_team_id": away_team_id,
                    "source_url": match.source_url,
                    "stage": match.stage,
                    "round": match.round,
                    "home_team": match.home_team,
                    "away_team": match.away_team,
                    "status": match.status,
                    "home_score": match.home_score,
                    "away_score": match.away_score,
                    "home_goals": match.home_goals,
                    "away_goals": match.away_goals,
                    "home_goals_first_half": match.home_goals_first_half,
                    "away_goals_first_half": match.away_goals_first_half,
                    "home_goals_second_half": match.home_goals_second_half,
                    "away_goals_second_half": match.away_goals_second_half,
                    "home_corners": match.home_corners,
                    "away_corners": match.away_corners,
                    "home_cards": match.home_cards,
                    "away_cards": match.away_cards,
                    "home_fouls": match.home_fouls,
                    "away_fouls": match.away_fouls,
                    "first_team_to_score": match.first_team_to_score,
                    "first_goal_minute": match.first_goal_minute,
                    "played_at": match.played_at,
                    "updated_at": now,
                }
                if existing is None:
                    additions.append(
                        MatchRow(
                            competition_season_id=season.id,
                            **values,
                            created_at=now,
                        )
                    )
                else:
                    for field, value in values.items():
                        setattr(existing, field, value)
                    retained_ids.add(existing.id)
            session.add_all(additions)
            if fallback is None:
                for stale_match in previous:
                    if stale_match.id not in retained_ids:
                        await session.delete(stale_match)
                season.primary_consecutive_failures = 0
            season.fetched_at = season.last_checked_at = season.last_successful_check_at = now
            season.consecutive_failures, season.updated_at = 0, now
            season.last_success_provider, season.last_success_url = used.provider, used.source_url
            if season.is_current and season.automatic_refresh_enabled:
                if fallback is None:
                    decision = calculate_next_check(fresh, competition.format, now, policy)
                else:
                    # A windowed fallback sees only part of the season; the stored matches after
                    # the merge also know the rounds outside the window.
                    kickoffs = await session.scalars(
                        select(MatchRow.played_at).where(
                            MatchRow.competition_season_id == season.id,
                            MatchRow.status == "scheduled",
                            MatchRow.played_at.is_not(None),
                        )
                    )
                    decision = next_check_for_kickoffs(
                        kickoffs.all(), competition.format, now, policy
                    )
                season.scheduler_state, season.next_check_at = (
                    decision.state,
                    decision.next_check_at,
                )
            run.status, run.completed_at, run.matches_found = "completed", now, len(fresh)
            run.matches_skipped = len(skipped)
        for home_team, away_team, unknown in skipped:
            logger.warning(
                "skipped fallback match %s - %s for %s %s: unknown teams %s; "
                "add team_aliases for them",
                home_team,
                away_team,
                competition.slug,
                source.season,
                ", ".join(unknown),
            )
        return now

    @staticmethod
    async def _known_team(
        session: AsyncSession, name: str, season_team_ids: set[int], team_ids: dict[str, int]
    ) -> bool:
        """Whether ``name`` is an alias of a team that already plays in the season."""
        normalized_alias = _normalize_team_alias(name)
        if normalized_alias in team_ids:
            return True
        alias = await session.get(TeamAliasRow, normalized_alias)
        if alias is None or alias.team_id not in season_team_ids:
            return False
        team_ids[normalized_alias] = alias.team_id
        return True

    @staticmethod
    async def _ensure_team(
        session: AsyncSession,
        name: str,
        team_ids: dict[str, int],
        now: datetime,
    ) -> int:
        normalized_alias = _normalize_team_alias(name)
        if not normalized_alias:
            raise ValueError("A scraped team name cannot be empty")
        known_id = team_ids.get(normalized_alias)
        if known_id is not None:
            return known_id
        alias = await session.get(TeamAliasRow, normalized_alias)
        if alias is not None:
            team_ids[normalized_alias] = alias.team_id
            return alias.team_id

        slug = _team_slug(name)
        existing_team = await session.scalar(select(TeamRow).where(TeamRow.slug == slug))
        if (
            existing_team is not None
            and _normalize_team_alias(existing_team.name) != normalized_alias
        ):
            suffix = hashlib.sha256(normalized_alias.encode()).hexdigest()[:10]
            slug = f"{slug[:189]}-{suffix}"
        insert_team = (
            insert(TeamRow)
            .values(
                slug=slug,
                name=name.strip(),
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(index_elements=[TeamRow.slug])
            .returning(TeamRow.id)
        )
        team_id = await session.scalar(insert_team)
        if team_id is None:
            existing_alias = await session.get(TeamAliasRow, normalized_alias)
            if existing_alias is not None:
                team_id = existing_alias.team_id
            else:
                existing_team = await session.scalar(select(TeamRow).where(TeamRow.slug == slug))
                if existing_team is None:
                    raise RuntimeError(f"Unable to create team for alias {name!r}")
                if _normalize_team_alias(existing_team.name) != normalized_alias:
                    raise RuntimeError(f"Team slug collision for {name!r}")
                team_id = existing_team.id

        await session.execute(
            insert(TeamAliasRow)
            .values(normalized_alias=normalized_alias, alias=name.strip(), team_id=team_id)
            .on_conflict_do_nothing(index_elements=[TeamAliasRow.normalized_alias])
        )
        alias = await session.get(TeamAliasRow, normalized_alias)
        if alias is None:
            raise RuntimeError(f"Unable to create team alias for {name!r}")
        team_ids[normalized_alias] = alias.team_id
        return alias.team_id

    async def record_scrape_failure(
        self,
        competition: Competition,
        source: SeasonSource,
        error: Exception,
        run_id: int | None = None,
        policy: SchedulePolicy = DEFAULT_POLICY,
        fallback: SeasonSource | None = None,
    ) -> int:
        """Record a failed refresh and return the season's primary failures in a row.

        ``source`` is the season's primary source. A failed ``fallback`` refresh is only recorded
        as a run: the primary failure before it already counted and scheduled the retry.
        """
        now = _now()
        used = fallback or source
        async with self.sessions.begin() as session:
            row = await session.scalar(
                select(CompetitionRow).where(CompetitionRow.slug == competition.slug)
            )
            if row is None:
                if run_id is not None:
                    raise ValueError(f"Unknown competition: {competition.slug}")
                return 0
            season = await self._ensure_season(session, row, competition, source, now)
            season.last_checked_at, season.updated_at = now, now
            if fallback is None:
                season.consecutive_failures += 1
                season.primary_consecutive_failures += 1
            if fallback is None and season.is_current and season.automatic_refresh_enabled:
                season.scheduler_state = "retrying"
                season.next_check_at = now + failure_backoff(season.consecutive_failures, policy)
            if run_id is not None:
                run = await session.get(ScrapeRunRow, run_id)
                if run is None or run.competition_season_id != season.id or run.status != "running":
                    raise ValueError(f"Scrape job {run_id} is not running for {source.season}")
                run.started_at = run.started_at or now
                run.status, run.completed_at, run.error_message = (
                    "failed",
                    now,
                    str(error)[:4000],
                )
            else:
                session.add(
                    ScrapeRunRow(
                        competition_season_id=season.id,
                        status="failed",
                        source_url=used.source_url,
                        provider=used.provider,
                        fallback=fallback is not None,
                        queued_at=now,
                        started_at=now,
                        completed_at=now,
                        matches_found=None,
                        error_message=str(error)[:4000],
                    )
                )
            return season.primary_consecutive_failures

    async def claim_due_seasons(
        self, limit: int, worker_id: str | None = None
    ) -> list[RefreshTarget]:
        now = _now()
        async with self.sessions.begin() as session:
            rows = (
                await session.execute(
                    select(CompetitionSeasonRow, CompetitionRow)
                    .select_from(CompetitionSeasonRow)
                    .join(CompetitionRow, CompetitionSeasonRow.competition_id == CompetitionRow.id)
                    .where(
                        CompetitionRow.is_enabled.is_(True),
                        CompetitionSeasonRow.is_current,
                        CompetitionSeasonRow.automatic_refresh_enabled,
                        CompetitionSeasonRow.next_check_at <= now,
                        ~select(ScrapeRunRow.id)
                        .where(
                            ScrapeRunRow.competition_season_id == CompetitionSeasonRow.id,
                            ScrapeRunRow.status.in_(("queued", "running")),
                        )
                        .exists(),
                    )
                    .order_by(CompetitionSeasonRow.next_check_at)
                    .limit(limit)
                    .with_for_update(skip_locked=True, of=CompetitionSeasonRow)
                )
            ).all()
            result = []
            for season, competition in rows:
                season.next_check_at = now + timedelta(minutes=10)
                source = _season_source(season)
                value = Competition(
                    slug=competition.slug,
                    name=competition.name,
                    country=competition.country,
                    format=competition.format,
                    season_format=competition.season_format,
                    season_start_month=competition.season_start_month,
                    current_season=season.season,
                    seasons={season.season: source},
                )
                run = ScrapeRunRow(
                    competition_season_id=season.id,
                    status="running",
                    source_url=source.source_url,
                    provider=source.provider,
                    queued_at=now,
                    started_at=now,
                    completed_at=None,
                    matches_found=None,
                    error_message=None,
                    worker_id=worker_id,
                )
                session.add(run)
                await session.flush()
                result.append(RefreshTarget(value, source, run.id, scheduled=True))
            return result

    async def claim_season_checks(
        self, limit: int, lease: timedelta = timedelta(minutes=10)
    ) -> list[Competition]:
        """Claim enabled competitions whose season discovery/rollover check is due."""
        now = _now()
        async with self.sessions.begin() as session:
            rows = (
                await session.scalars(
                    select(CompetitionRow)
                    .where(
                        CompetitionRow.is_enabled.is_(True),
                        or_(
                            CompetitionRow.next_season_check_at.is_(None),
                            CompetitionRow.next_season_check_at <= now,
                        ),
                    )
                    .options(selectinload(CompetitionRow.seasons))
                    .order_by(CompetitionRow.next_season_check_at.asc().nulls_first())
                    .limit(limit)
                    .with_for_update(skip_locked=True, of=CompetitionRow)
                )
            ).all()
            for row in rows:
                row.next_season_check_at = now + lease
            return [self._competition(row) for row in rows]

    async def apply_season_check(
        self,
        slug: str,
        discovered: list[SeasonSource],
        next_check_at: datetime,
        policy: SchedulePolicy = DEFAULT_POLICY,
        now: datetime | None = None,
        fallbacks: list[SeasonSource] | None = None,
    ) -> SeasonCheckResult:
        """Store newly discovered seasons and roll the current season over when it is due.

        Only seasons newer than the newest known season are added; existing seasons (configured,
        discovered earlier, or fetched on request) are never modified, except that ``fallbacks``
        (sources discovered from the fallback provider) fill in a missing fallback source of a
        known season. Rollover follows ``app.scheduling.rollover_target`` and runs only for
        ``season_rollover: auto``.
        """
        current_time = now or _now()
        async with self.sessions.begin() as session:
            row = await session.scalar(
                select(CompetitionRow)
                .where(CompetitionRow.slug == slug, CompetitionRow.is_enabled.is_(True))
                .options(selectinload(CompetitionRow.seasons))
                .with_for_update(of=CompetitionRow)
            )
            if row is None:
                return SeasonCheckResult()
            known = {item.season: item for item in row.seasons}
            newest = max((_season_start(season) for season in known), default=None)
            added: list[str] = []
            rejected: list[str] = []
            filled: list[str] = []
            for source in discovered:
                try:
                    validate_season(source.season, row.season_format)
                    if source_from_url(source.season, source.source_url) != source:
                        raise ValueError("source does not match its URL")
                except ValueError:
                    rejected.append(source.season)
                    continue
                if source.season in known or (
                    newest is not None and _season_start(source.season) <= newest
                ):
                    continue
                item = CompetitionSeasonRow(
                    competition_id=row.id,
                    season=source.season,
                    source_url=source.source_url,
                    provider=source.provider,
                    is_current=False,
                    fetched_at=None,
                    automatic_refresh_enabled=False,
                    scheduler_state="disabled",
                    next_check_at=None,
                    consecutive_failures=0,
                    created_at=current_time,
                    updated_at=current_time,
                )
                row.seasons.append(item)
                known[source.season] = item
                added.append(source.season)
            for source in fallbacks or ():
                item = known.get(source.season)
                if item is None or item.fallback_url is not None:
                    continue
                try:
                    if source_from_url(source.season, source.source_url) != source:
                        raise ValueError("source does not match its URL")
                except ValueError:
                    rejected.append(source.season)
                    continue
                if source.provider == item.provider:
                    continue
                item.fallback_provider, item.fallback_url = source.provider, source.source_url
                item.updated_at = current_time
                filled.append(source.season)
            await session.flush()

            current = next((item for item in known.values() if item.is_current), None)
            missing: str | None = None
            rolled_from: str | None = None
            target: str | None = None
            if current is not None:
                started = season_for_date(
                    current_time.date(), row.season_format, row.season_start_month
                )
                if _season_start(started) > _season_start(current.season) and started not in known:
                    missing = started
            if current is not None and policy.season_rollover == "auto":
                kickoffs = (
                    await session.scalars(
                        select(MatchRow.played_at).where(
                            MatchRow.competition_season_id == current.id,
                            MatchRow.status == "scheduled",
                            MatchRow.played_at.is_not(None),
                        )
                    )
                ).all()
                state = next_check_for_kickoffs(kickoffs, row.format, current_time, policy).state
                target = rollover_target(
                    current.season,
                    known,
                    current_time.date(),
                    row.season_format,
                    row.season_start_month,
                    state,
                )
            if current is not None and target is not None:
                rolled_from = current.season
                current.is_current = current.automatic_refresh_enabled = False
                current.scheduler_state, current.next_check_at = "disabled", None
                current.updated_at = current_time
                # The partial unique index allows one current season per competition.
                await session.flush()
                new_current = known[target]
                new_current.is_current = new_current.automatic_refresh_enabled = True
                new_current.scheduler_state = "waiting_for_schedule"
                new_current.next_check_at = current_time
                new_current.consecutive_failures = 0
                new_current.primary_consecutive_failures = 0
                new_current.updated_at = current_time
            row.next_season_check_at = next_check_at
            return SeasonCheckResult(added, rejected, rolled_from, target, missing, filled)

    async def heartbeat(self, worker_id: str, started_at: datetime) -> None:
        now = _now()
        async with self.sessions.begin() as session:
            row = await session.get(SchedulerHeartbeatRow, worker_id)
            if row is None:
                session.add(
                    SchedulerHeartbeatRow(
                        worker_id=worker_id, started_at=started_at, heartbeat_at=now
                    )
                )
            else:
                row.heartbeat_at = now

    async def fail_abandoned_scrape_runs(
        self, stale_after: timedelta, now: datetime | None = None
    ) -> list[AbandonedScrapeRun]:
        """Fail running scrape jobs whose scheduler worker stopped heartbeating.

        A worker that dies mid-scrape leaves its job ``running``; claims skip seasons with an
        active job, so without this the season would never be refreshed again. Jobs without a
        worker (created before workers were recorded) are abandoned once they are older than
        ``stale_after``.
        """
        current_time = now or _now()
        cutoff = current_time - stale_after
        live_worker = (
            select(SchedulerHeartbeatRow.worker_id)
            .where(
                SchedulerHeartbeatRow.worker_id == ScrapeRunRow.worker_id,
                SchedulerHeartbeatRow.heartbeat_at >= cutoff,
            )
            .exists()
        )
        async with self.sessions.begin() as session:
            rows = (
                await session.execute(
                    select(ScrapeRunRow, CompetitionSeasonRow.season, CompetitionRow.slug)
                    .join(
                        CompetitionSeasonRow,
                        ScrapeRunRow.competition_season_id == CompetitionSeasonRow.id,
                    )
                    .join(CompetitionRow, CompetitionSeasonRow.competition_id == CompetitionRow.id)
                    .where(
                        ScrapeRunRow.status == "running",
                        or_(
                            and_(ScrapeRunRow.worker_id.is_not(None), ~live_worker),
                            and_(
                                ScrapeRunRow.worker_id.is_(None),
                                ScrapeRunRow.started_at < cutoff,
                            ),
                        ),
                    )
                    .order_by(ScrapeRunRow.id)
                    .with_for_update(skip_locked=True, of=ScrapeRunRow)
                )
            ).all()
            abandoned = []
            for run, season, slug in rows:
                worker = f"scheduler worker {run.worker_id}" if run.worker_id else "scheduler"
                run.status = "failed"
                run.completed_at = current_time
                run.error_message = f"Abandoned: the {worker} stopped before the scrape finished"
                abandoned.append(AbandonedScrapeRun(run.id, slug, season, run.worker_id))
            return abandoned

    async def next_scheduled_refresh(self) -> ScheduledRefresh | None:
        """Return the enabled current season that is due first, with its active job, if any."""
        active_run = (
            select(func.min(ScrapeRunRow.id))
            .where(
                ScrapeRunRow.competition_season_id == CompetitionSeasonRow.id,
                ScrapeRunRow.status.in_(("queued", "running")),
            )
            .scalar_subquery()
        )
        async with self.sessions() as session:
            row = (
                await session.execute(
                    select(
                        CompetitionRow.slug,
                        CompetitionSeasonRow.season,
                        CompetitionSeasonRow.next_check_at,
                        active_run,
                    )
                    .join(CompetitionRow, CompetitionSeasonRow.competition_id == CompetitionRow.id)
                    .where(
                        CompetitionRow.is_enabled.is_(True),
                        CompetitionSeasonRow.is_current,
                        CompetitionSeasonRow.automatic_refresh_enabled,
                        CompetitionSeasonRow.next_check_at.is_not(None),
                    )
                    .order_by(CompetitionSeasonRow.next_check_at, CompetitionRow.slug)
                    .limit(1)
                )
            ).first()
            return None if row is None else ScheduledRefresh(*row)

    async def latest_scheduler_heartbeat(self) -> datetime | None:
        async with self.sessions() as session:
            return await session.scalar(select(func.max(SchedulerHeartbeatRow.heartbeat_at)))

    async def list_scrape_runs(
        self,
        competition: str | None = None,
        season: str | None = None,
        statuses: tuple[str, ...] = (),
        limit: int | None = None,
        before_id: int | None = None,
    ) -> list[ScrapeRun]:
        """Import jobs, newest first; ``before_id`` continues after the last job of a page."""
        statement = (
            select(ScrapeRunRow, CompetitionSeasonRow.season, CompetitionRow.slug)
            .join(
                CompetitionSeasonRow,
                ScrapeRunRow.competition_season_id == CompetitionSeasonRow.id,
            )
            .join(CompetitionRow, CompetitionSeasonRow.competition_id == CompetitionRow.id)
            .order_by(ScrapeRunRow.id.desc())
        )
        if competition:
            statement = statement.where(CompetitionRow.slug == competition.casefold())
        if season:
            statement = statement.where(CompetitionSeasonRow.season == season)
        if statuses:
            statement = statement.where(ScrapeRunRow.status.in_(statuses))
        if before_id is not None:
            statement = statement.where(ScrapeRunRow.id < before_id)
        if limit is not None:
            statement = statement.limit(limit)
        async with self.sessions() as session:
            rows = (await session.execute(statement)).all()
        return [
            ScrapeRun(
                job_id=run.id,
                competition=slug,
                season=season_name,
                status=run.status,
                queued_at=run.queued_at,
                started_at=run.started_at,
                completed_at=run.completed_at,
                matches_found=run.matches_found,
                matches_skipped=run.matches_skipped,
                error_message=run.error_message,
                source_url=run.source_url,
                provider=run.provider,
                fallback=run.fallback,
                worker_id=run.worker_id,
            )
            for run, season_name, slug in rows
        ]

    async def scheduler_workers(self, limit: int) -> list[WorkerHeartbeat]:
        """The most recently seen scheduler workers."""
        async with self.sessions() as session:
            rows = await session.scalars(
                select(SchedulerHeartbeatRow)
                .order_by(SchedulerHeartbeatRow.heartbeat_at.desc())
                .limit(limit)
            )
            return [
                WorkerHeartbeat(row.worker_id, row.started_at, row.heartbeat_at) for row in rows
            ]

    async def scheduled_seasons(self) -> list[SeasonState]:
        """Current seasons with automatic refresh of enabled competitions."""
        active_run = (
            select(func.min(ScrapeRunRow.id))
            .where(
                ScrapeRunRow.competition_season_id == CompetitionSeasonRow.id,
                ScrapeRunRow.status.in_(("queued", "running")),
            )
            .scalar_subquery()
        )
        statement = (
            select(CompetitionSeasonRow, CompetitionRow.slug, active_run)
            .join(CompetitionRow, CompetitionSeasonRow.competition_id == CompetitionRow.id)
            .where(
                CompetitionRow.is_enabled.is_(True),
                CompetitionSeasonRow.is_current,
                CompetitionSeasonRow.automatic_refresh_enabled,
            )
            .order_by(CompetitionRow.slug)
        )
        async with self.sessions() as session:
            rows = (await session.execute(statement)).all()
        return [
            SeasonState(
                competition=slug,
                season=row.season,
                scheduler_state=row.scheduler_state,
                fetched_at=row.fetched_at,
                next_check_at=row.next_check_at,
                last_checked_at=row.last_checked_at,
                consecutive_failures=row.consecutive_failures,
                primary_consecutive_failures=row.primary_consecutive_failures,
                fallback_active=row.last_success_url is not None
                and row.last_success_url != row.source_url,
                active_job_id=active_job_id,
            )
            for row, slug, active_job_id in rows
        ]

    async def scrape_run_counts(self) -> list[ScrapeRunCount]:
        statement = (
            select(CompetitionRow.slug, ScrapeRunRow.status, func.count(ScrapeRunRow.id))
            .join(
                CompetitionSeasonRow,
                ScrapeRunRow.competition_season_id == CompetitionSeasonRow.id,
            )
            .join(CompetitionRow, CompetitionSeasonRow.competition_id == CompetitionRow.id)
            .group_by(CompetitionRow.slug, ScrapeRunRow.status)
            .order_by(CompetitionRow.slug, ScrapeRunRow.status)
        )
        async with self.sessions() as session:
            rows = (await session.execute(statement)).all()
        return [ScrapeRunCount(slug, status, count) for slug, status, count in rows]

    async def create_access_request(
        self,
        *,
        name: str,
        contact_email: str,
        intended_use: str,
        client_type: ClientType,
        claim_secret_hash: str,
        competitions: list[str] | None = None,
        message: str | None = None,
    ) -> StoredAccessRequest:
        """Stores a pending request; raises `AccessRequestPending` if the email (ignoring case)
        already has one."""
        row = AccessRequestRow(
            status="pending",
            client_type=client_type,
            name=name,
            contact_email=contact_email.strip().lower(),
            intended_use=intended_use,
            competitions=competitions,
            message=message,
            claim_secret_hash=claim_secret_hash,
            created_at=_now(),
        )
        try:
            async with self.sessions.begin() as session:
                session.add(row)
        except IntegrityError as error:
            if "uq_access_request_pending_email" in str(error.orig):
                raise AccessRequestPending(
                    "A pending access request for this contact email already exists"
                ) from error
            raise
        return _access_request(row)

    async def get_access_request(self, request_id: int) -> StoredAccessRequest | None:
        async with self.sessions() as session:
            row = await session.get(AccessRequestRow, request_id)
            return None if row is None else _access_request(row)

    async def list_access_requests(
        self,
        statuses: tuple[str, ...] = (),
        limit: int | None = None,
        before_id: int | None = None,
    ) -> list[StoredAccessRequest]:
        """Newest first; ``before_id`` continues after the last request of a page."""
        statement = select(AccessRequestRow).order_by(AccessRequestRow.id.desc())
        if statuses:
            statement = statement.where(AccessRequestRow.status.in_(statuses))
        if before_id is not None:
            statement = statement.where(AccessRequestRow.id < before_id)
        if limit is not None:
            statement = statement.limit(limit)
        async with self.sessions() as session:
            return [_access_request(row) for row in await session.scalars(statement)]

    async def _decide_access_request(
        self, request_id: int, values: dict[str, object]
    ) -> StoredAccessRequest | None:
        async with self.sessions.begin() as session:
            row = await session.get(AccessRequestRow, request_id, with_for_update=True)
            if row is None:
                return None
            if row.status != "pending":
                raise AccessRequestStateConflict(request_id, row.status)
            for key, value in {**values, "decided_at": _now()}.items():
                setattr(row, key, value)
            return _access_request(row)

    async def approve_access_request(
        self, request_id: int, key_name: str, api_key: str
    ) -> StoredAccessRequest | None:
        """Stores the issued key until it is claimed; None for an unknown request, and
        `AccessRequestStateConflict` unless the request is pending."""
        return await self._decide_access_request(
            request_id, {"status": "approved", "key_name": key_name, "api_key": api_key}
        )

    async def reject_access_request(self, request_id: int) -> StoredAccessRequest | None:
        """None for an unknown request; `AccessRequestStateConflict` unless it is pending."""
        return await self._decide_access_request(request_id, {"status": "rejected"})

    async def claim_access_request(self, request_id: int) -> str | None:
        """The approved key, exactly once and within `CLAIM_WINDOW`, else None.

        Claiming or missing the claim window erases the key and the personal data. The caller
        checks the claim secret first.
        """
        now = _now()
        async with self.sessions.begin() as session:
            row = await session.get(AccessRequestRow, request_id, with_for_update=True)
            if row is None or row.status != "approved" or row.decided_at is None:
                return None
            key = row.api_key
            if row.decided_at + CLAIM_WINDOW <= now:
                row.status, key = "expired", None
            else:
                row.status, row.claimed_at = "claimed", now
            for field_name, value in _ERASED_ACCESS_REQUEST_FIELDS.items():
                setattr(row, field_name, value)
            return key

    async def purge_access_requests(self) -> tuple[int, int]:
        """Deletes unapproved requests older than `UNAPPROVED_RETENTION` and expires approved
        ones past `CLAIM_WINDOW`; returns (deleted, expired)."""
        now = _now()
        async with self.sessions.begin() as session:
            deleted = await session.execute(
                delete(AccessRequestRow).where(
                    AccessRequestRow.status.in_(("pending", "rejected")),
                    AccessRequestRow.created_at <= now - UNAPPROVED_RETENTION,
                )
            )
            expired = await session.execute(
                update(AccessRequestRow)
                .where(
                    AccessRequestRow.status == "approved",
                    AccessRequestRow.decided_at <= now - CLAIM_WINDOW,
                )
                .values(status="expired", **_ERASED_ACCESS_REQUEST_FIELDS)
            )
            return deleted.rowcount, expired.rowcount

    async def create_oauth_code(self, code_hash: str, code: OAuthCode) -> None:
        now = _now()
        async with self.sessions.begin() as session:
            session.add(
                OAuthCodeRow(
                    code_hash=code_hash,
                    client_id=code.client_id,
                    client_name=code.client_name,
                    redirect_uri=code.redirect_uri,
                    code_challenge=code.code_challenge,
                    resource=code.resource,
                    key_hash=code.key_hash,
                    created_at=now,
                    expires_at=now + OAUTH_CODE_LIFETIME,
                )
            )

    async def consume_oauth_code(self, code_hash: str) -> OAuthCode | None:
        """Deletes the code and returns it unless it has expired: a code works at most once."""
        async with self.sessions.begin() as session:
            row = (
                await session.execute(
                    delete(OAuthCodeRow)
                    .where(OAuthCodeRow.code_hash == code_hash)
                    .returning(OAuthCodeRow)
                )
            ).scalar_one_or_none()
            if row is None or row.expires_at <= _now():
                return None
            return OAuthCode(
                row.client_id,
                row.client_name,
                row.redirect_uri,
                row.code_challenge,
                row.resource,
                row.key_hash,
            )

    async def create_oauth_grant(
        self, code: OAuthCode, access_hash: str, refresh_hash: str
    ) -> OAuthGrant:
        now = _now()
        async with self.sessions.begin() as session:
            row = OAuthGrantRow(
                client_id=code.client_id,
                client_name=code.client_name,
                key_hash=code.key_hash,
                resource=code.resource,
                created_at=now,
                last_used_at=now,
                expires_at=now + OAUTH_REFRESH_LIFETIME,
            )
            session.add(row)
            await session.flush()
            session.add_all(_oauth_tokens(row.id, access_hash, refresh_hash, now))
            return _oauth_grant(row)

    async def rotate_oauth_refresh_token(
        self, refresh_hash: str, client_id: str, access_hash: str, new_refresh_hash: str
    ) -> OAuthGrant | None:
        """Exchanges a refresh token for new tokens; None if it is unknown, expired, or another
        client's. A second use of a rotated token revokes the whole grant (OAuth 2.1 §4.3.1)."""
        now = _now()
        async with self.sessions.begin() as session:
            found = (
                await session.execute(
                    select(OAuthTokenRow, OAuthGrantRow)
                    .join(OAuthGrantRow, OAuthGrantRow.id == OAuthTokenRow.grant_id)
                    .where(
                        OAuthTokenRow.token_hash == refresh_hash, OAuthTokenRow.kind == "refresh"
                    )
                    .with_for_update()
                )
            ).one_or_none()
            if found is None:
                return None
            token, grant = found
            if grant.client_id != client_id or min(token.expires_at, grant.expires_at) <= now:
                return None
            if token.rotated_at is not None:
                await session.delete(grant)
                logger.warning("OAuth refresh token reused; grant %s revoked", grant.id)
                return None
            # Rotated refresh tokens stay until they expire, so replaying any of them is caught.
            await session.execute(
                delete(OAuthTokenRow).where(
                    OAuthTokenRow.grant_id == grant.id, OAuthTokenRow.expires_at <= now
                )
            )
            token.rotated_at = now
            grant.last_used_at = now
            grant.expires_at = now + OAUTH_REFRESH_LIFETIME
            session.add_all(_oauth_tokens(grant.id, access_hash, new_refresh_hash, now))
            return _oauth_grant(grant)

    async def oauth_access_grant(self, access_hash: str) -> OAuthGrant | None:
        """The grant of an unexpired access token, else None."""
        now = _now()
        statement = (
            select(OAuthGrantRow)
            .join(OAuthTokenRow, OAuthTokenRow.grant_id == OAuthGrantRow.id)
            .where(
                OAuthTokenRow.token_hash == access_hash,
                OAuthTokenRow.kind == "access",
                OAuthTokenRow.expires_at > now,
                OAuthGrantRow.expires_at > now,
            )
        )
        async with self.sessions() as session:
            row = await session.scalar(statement)
            return None if row is None else _oauth_grant(row)

    async def delete_oauth_grant(self, grant_id: int) -> None:
        async with self.sessions.begin() as session:
            await session.execute(delete(OAuthGrantRow).where(OAuthGrantRow.id == grant_id))

    async def revoke_oauth_token(self, token_hash: str, client_id: str) -> bool:
        """Deletes the grant of an access or refresh token issued to ``client_id`` (RFC 7009)."""
        async with self.sessions.begin() as session:
            result = await session.execute(
                delete(OAuthGrantRow).where(
                    OAuthGrantRow.client_id == client_id,
                    OAuthGrantRow.id
                    == select(OAuthTokenRow.grant_id)
                    .where(OAuthTokenRow.token_hash == token_hash)
                    .scalar_subquery(),
                )
            )
            return result.rowcount > 0

    async def purge_oauth(self) -> tuple[int, int, int]:
        """Deletes expired codes, grants (with their tokens), and tokens; returns the counts
        (codes, grants, tokens)."""
        now = _now()
        async with self.sessions.begin() as session:
            codes = await session.execute(
                delete(OAuthCodeRow).where(OAuthCodeRow.expires_at <= now)
            )
            grants = await session.execute(
                delete(OAuthGrantRow).where(OAuthGrantRow.expires_at <= now)
            )
            tokens = await session.execute(
                delete(OAuthTokenRow).where(OAuthTokenRow.expires_at <= now)
            )
            return codes.rowcount, grants.rowcount, tokens.rowcount

    @staticmethod
    async def _ensure_season(
        session: AsyncSession,
        row: CompetitionRow,
        competition: Competition,
        source: SeasonSource,
        now: datetime,
    ) -> CompetitionSeasonRow:
        season = await session.scalar(
            select(CompetitionSeasonRow).where(
                CompetitionSeasonRow.competition_id == row.id,
                CompetitionSeasonRow.season == source.season,
            )
        )
        if season is None:
            current = source.season == competition.current_season
            season = CompetitionSeasonRow(
                competition_id=row.id,
                season=source.season,
                source_url=source.source_url,
                provider=source.provider,
                fallback_provider=source.fallback_provider,
                fallback_url=source.fallback_url,
                is_current=current,
                fetched_at=None,
                automatic_refresh_enabled=current,
                scheduler_state="waiting_for_schedule" if current else "disabled",
                next_check_at=now if current else None,
                consecutive_failures=0,
                created_at=now,
                updated_at=now,
            )
            session.add(season)
            await session.flush()
        else:
            season.source_url, season.provider, season.updated_at = (
                source.source_url,
                source.provider,
                now,
            )
        return season

    @staticmethod
    def _competition(row: CompetitionRow) -> Competition:
        current = next((season for season in row.seasons if season.is_current), None)
        return Competition(
            slug=row.slug,
            name=row.name,
            country=row.country,
            format=row.format,
            season_format=row.season_format,
            season_start_month=row.season_start_month,
            current_season=None if current is None else current.season,
            seasons={s.season: _season_source(s) for s in row.seasons},
        )
