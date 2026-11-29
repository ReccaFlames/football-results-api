import asyncio
import itertools
import logging
import re
import time
from collections import Counter, OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Literal, Protocol
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup

from app.competitions import (
    ESPN_HOST,
    OPENLIGADB_HOST,
    THESPORTSDB_HOST,
    espn_source_url,
    football_data_source_url,
    openligadb_source_url,
    provider_competition_code,
    thesportsdb_source_url,
)
from app.models import (
    Competition,
    MatchResult,
    ScrapedMatch,
    SeasonSource,
)
from app.seasons import season_year_for_month, season_years, validate_season

logger = logging.getLogger(__name__)

ROUND_RE = re.compile(r"^Kolejka\s+(\d+)\b", re.IGNORECASE)
SCORE_RE = re.compile(r"^(\d{1,2})-(\d{1,2})$")
DETAIL_SCORE_RE = re.compile(r"^(\d{1,2})\s*-\s*(\d{1,2})$")
GOAL_MINUTE_RE = re.compile(r"(\d{1,3}(?:\+\d{1,2})?)\s*(?:\(s\))?$")
DATE_RE = re.compile(
    r"(\d{1,2})\s+([a-ząćęłńóśźż]+),\s*(\d{1,2}):(\d{2})",
    re.IGNORECASE,
)
POLISH_MONTHS = {
    "stycznia": 1,
    "lutego": 2,
    "marca": 3,
    "kwietnia": 4,
    "maja": 5,
    "czerwca": 6,
    "lipca": 7,
    "sierpnia": 8,
    "września": 9,
    "października": 10,
    "listopada": 11,
    "grudnia": 12,
}

MATCH_STATISTICS = frozenset(
    {
        "home_goals",
        "away_goals",
        "home_goals_first_half",
        "away_goals_first_half",
        "home_goals_second_half",
        "away_goals_second_half",
        "home_corners",
        "away_corners",
        "home_cards",
        "away_cards",
        "home_fouls",
        "away_fouls",
        "first_team_to_score",
        "first_goal_minute",
    }
)
DERIVED_GOAL_STATISTICS = frozenset(
    {
        "home_goals",
        "away_goals",
        "home_goals_first_half",
        "away_goals_first_half",
        "home_goals_second_half",
        "away_goals_second_half",
        "first_team_to_score",
        "first_goal_minute",
    }
)


@dataclass(frozen=True)
class ProviderCapabilities:
    """What a provider can supply; see docs/PROVIDERS.md.

    ``statistics`` lists the optional ScrapedMatch statistic fields the provider may fill.
    Every other statistic must stay ``None``. A ``windowed`` provider returns only the matches
    around today, not a whole season, so it may only be a fallback source (ADR 0003).
    """

    statistics: frozenset[str]
    season_discovery: bool
    scheduled_fixtures: bool = True
    requires_api_token: bool = False
    windowed: bool = False

    def __post_init__(self) -> None:
        unknown = self.statistics - MATCH_STATISTICS
        if unknown:
            raise ValueError(f"unknown statistics: {sorted(unknown)}")


class CompetitionScraper(Protocol):
    """Provider contract. The full contract is documented in docs/PROVIDERS.md."""

    name: str
    capabilities: ProviderCapabilities

    async def scrape(
        self, competition: Competition, source: SeasonSource
    ) -> list[ScrapedMatch]: ...

    async def discover_seasons(self, competition: Competition) -> list[SeasonSource]: ...


def _clean(value: str) -> str:
    return " ".join(value.split())


def _played_at(text: str, season: str, season_start_month: int) -> datetime | None:
    match = DATE_RE.search(_clean(text))
    if not match:
        return None
    day, month_name, hour, minute = match.groups()
    month = POLISH_MONTHS.get(month_name.casefold())
    if month is None:
        return None
    return datetime(
        season_year_for_month(season, month, season_start_month),
        month,
        int(day),
        int(hour),
        int(minute),
        tzinfo=ZoneInfo("Europe/Warsaw"),
    )


def _stage_before(
    element: object,
    competition: Competition,
) -> tuple[str, int | None] | None:
    for header in element.find_all_previous("u"):
        stage = _clean(header.get_text())
        round_match = ROUND_RE.match(stage)
        cup_stage = any(
            marker in stage.casefold() for marker in ("runda", "faza ligowa", "play-off", "finał")
        )
        if round_match:
            return stage, int(round_match.group(1))
        if competition.format == "cup" and cup_stage:
            return stage, None
    return None


def parse_ninety_minut_matches(
    html: str,
    competition: Competition,
    source: SeasonSource,
) -> list[ScrapedMatch]:
    soup = BeautifulSoup(html, "html.parser")
    matches: list[ScrapedMatch] = []
    seen: set[tuple[object, ...]] = set()

    for row in soup.find_all("tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) < 4:
            continue
        played_at = next(
            (
                value
                for cell in cells
                if (
                    value := _played_at(
                        cell.get_text(), source.season, competition.season_start_month
                    )
                )
                is not None
            ),
            None,
        )
        if played_at is None:
            continue
        match_cell_index = next(
            (
                index
                for index, cell in enumerate(cells)
                if SCORE_RE.fullmatch(_clean(cell.get_text())) or _clean(cell.get_text()) == "-"
            ),
            None,
        )
        if match_cell_index is None or match_cell_index == 0 or match_cell_index + 1 >= len(cells):
            continue
        stage_details = _stage_before(row, competition)
        if stage_details is None:
            continue
        stage, round_number = stage_details
        home_team = _clean(cells[match_cell_index - 1].get_text())
        away_team = _clean(cells[match_cell_index + 1].get_text())
        if not home_team or not away_team:
            continue

        match_cell = cells[match_cell_index]
        score_match = SCORE_RE.fullmatch(_clean(match_cell.get_text()))
        status = "finished" if score_match else "scheduled"
        home_score, away_score = map(int, score_match.groups()) if score_match else (None, None)
        score_link = match_cell.find(
            "a",
            href=re.compile(r"(?:^|/)mecz\.php\?id_mecz=\d+"),
        )
        if status == "finished" and competition.format == "league" and score_link is None:
            continue
        match_url = (
            str(httpx.URL(source.source_url).join(score_link["href"]))
            if score_link
            else source.source_url
        )
        provider_id = re.search(r"[?&]id_mecz=(\d+)", match_url)
        key = (stage, home_team, away_team, played_at)
        if key in seen:
            continue
        seen.add(key)
        matches.append(
            ScrapedMatch(
                competition=competition.slug,
                season=source.season,
                stage=stage,
                round=round_number,
                home_team=home_team,
                away_team=away_team,
                status=status,
                home_score=home_score,
                away_score=away_score,
                home_goals=home_score,
                away_goals=away_score,
                played_at=played_at,
                source_url=match_url,
                provider_match_id=None if provider_id is None else provider_id.group(1),
            )
        )
    return matches


def parse_results(
    html: str,
    competition: Competition,
    source: SeasonSource,
) -> list[MatchResult]:
    return [
        result
        for match in parse_ninety_minut_matches(html, competition, source)
        if (result := match.as_result()) is not None
    ]


def parse_ninety_minut_details(
    html: str,
    match: ScrapedMatch,
) -> dict[str, int | str | None]:
    """Extract statistics which 90minut exposes on an individual match page."""
    soup = BeautifulSoup(html, "html.parser")
    title_score = soup.find(
        "nobr",
        string=lambda value: bool(value and DETAIL_SCORE_RE.fullmatch(_clean(value))),
    )
    match_table = title_score.find_parent("table") if title_score is not None else None
    if match_table is None:
        raise ValueError(f"90minut detail page has no match table: {match.source_url}")

    goals: list[tuple[int, int, str | None]] = []
    previous_home = previous_away = 0
    for row in match_table.find_all("tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) != 3:
            continue
        score = DETAIL_SCORE_RE.fullmatch(_clean(cells[1].get_text()))
        has_goal_icon = any(
            image.get("src", "").endswith(("goal.gif", "own.gif")) for image in row.find_all("img")
        )
        if score is None or not has_goal_icon:
            continue
        home_score, away_score = map(int, score.groups())
        if home_score == previous_home + 1 and away_score == previous_away:
            side, scorer_cell = "home", cells[0]
        elif away_score == previous_away + 1 and home_score == previous_home:
            side, scorer_cell = "away", cells[2]
        else:
            raise ValueError(f"Invalid goal progression on {match.source_url}")
        minute_match = GOAL_MINUTE_RE.search(_clean(scorer_cell.get_text()))
        goals.append(
            (
                home_score,
                away_score,
                minute_match.group(1) if minute_match is not None else None,
            )
        )
        previous_home, previous_away = home_score, away_score

    expected = (match.home_score or 0, match.away_score or 0)
    if (previous_home, previous_away) != expected and (expected != (0, 0) or goals):
        raise ValueError(f"Goal events do not match the final score on {match.source_url}")

    home_cards = away_cards = 0
    for row in match_table.find_all("tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) != 3:
            continue
        for index, side in ((0, "home"), (2, "away")):
            count = sum(
                image.get("src", "").endswith(("yel.gif", "red.gif"))
                for image in cells[index].find_all("img")
            )
            if side == "home":
                home_cards += count
            else:
                away_cards += count

    # Score progression is cumulative, so count which side changed instead of
    # treating every event with a non-zero cumulative score as that side's goal.
    previous_home = previous_away = 0
    home_first_half = away_first_half = 0
    first_side: str | None = None
    has_all_goal_minutes = all(minute is not None for _, _, minute in goals)
    for home_score, away_score, minute in goals:
        side = "home" if home_score > previous_home else "away"
        if minute is not None and int(minute.split("+")[0]) <= 45:
            if side == "home":
                home_first_half += 1
            else:
                away_first_half += 1
        if first_side is None:
            first_side = side
        previous_home, previous_away = home_score, away_score

    return {
        "home_goals_first_half": home_first_half if has_all_goal_minutes else None,
        "away_goals_first_half": away_first_half if has_all_goal_minutes else None,
        "home_goals_second_half": expected[0] - home_first_half if has_all_goal_minutes else None,
        "away_goals_second_half": expected[1] - away_first_half if has_all_goal_minutes else None,
        "home_cards": home_cards,
        "away_cards": away_cards,
        "first_team_to_score": (
            match.home_team if first_side == "home" else match.away_team if first_side else None
        ),
        "first_goal_minute": goals[0][2] if goals else None,
    }


class NinetyMinutScraper:
    name = "90minut"
    capabilities = ProviderCapabilities(
        statistics=DERIVED_GOAL_STATISTICS | {"home_cards", "away_cards"},
        season_discovery=False,
    )

    def __init__(
        self,
        timeout: float,
        user_agent: str,
        min_interval_seconds: float = 2.0,
        detail_cache_max_entries: int = 512,
    ) -> None:
        self.timeout = timeout
        self.user_agent = user_agent
        self.min_interval_seconds = min_interval_seconds
        self.detail_cache_max_entries = detail_cache_max_entries
        self._detail_cache: OrderedDict[str, dict[str, int | str | None]] = OrderedDict()
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._last_request_at: dict[str, float] = {}

    async def _get(self, client: httpx.AsyncClient, url: str) -> httpx.Response:
        host = httpx.URL(url).netloc
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with lock:
            previous_request_at = self._last_request_at.get(host)
            if previous_request_at is not None:
                delay = self.min_interval_seconds - (time.monotonic() - previous_request_at)
                if delay > 0:
                    await asyncio.sleep(delay)
            self._last_request_at[host] = time.monotonic()
            return await client.get(url)

    def _cache_details(self, url: str, details: dict[str, int | str | None]) -> None:
        if self.detail_cache_max_entries == 0:
            return
        self._detail_cache[url] = details
        self._detail_cache.move_to_end(url)
        if len(self._detail_cache) > self.detail_cache_max_entries:
            self._detail_cache.popitem(last=False)

    async def discover_seasons(self, competition: Competition) -> list[SeasonSource]:
        # 90minut assigns an unrelated page ID to every season; sources are configured by hand.
        return []

    async def scrape(
        self,
        competition: Competition,
        source: SeasonSource,
    ) -> list[ScrapedMatch]:
        async with httpx.AsyncClient(
            timeout=self.timeout,
            headers={"User-Agent": self.user_agent},
            follow_redirects=False,
        ) as client:
            response = await self._get(client, source.source_url)
            response.raise_for_status()
            matches = parse_ninety_minut_matches(
                response.content.decode("iso-8859-2"),
                competition,
                source,
            )
            enriched: list[ScrapedMatch] = []
            for match in matches:
                if match.status != "finished" or "mecz.php?id_mecz=" not in match.source_url:
                    enriched.append(match)
                    continue
                details = self._detail_cache.get(match.source_url)
                if details is None:
                    try:
                        detail_response = await self._get(client, match.source_url)
                        detail_response.raise_for_status()
                        details = parse_ninety_minut_details(
                            detail_response.content.decode("iso-8859-2"), match
                        )
                    except (httpx.HTTPError, UnicodeDecodeError, ValueError) as error:
                        logger.warning(
                            "failed to fetch 90minut details for %s; leaving detail fields null: %s",
                            match.source_url,
                            error,
                        )
                        enriched.append(match)
                        continue
                    self._cache_details(match.source_url, details)
                else:
                    self._detail_cache.move_to_end(match.source_url)
                enriched.append(match.model_copy(update=details))
        return enriched


def parse_matches(
    html: str,
    competition: Competition,
    source: SeasonSource,
) -> list[ScrapedMatch]:
    """Backward-compatible name for the original 90minut parser."""
    return parse_ninety_minut_matches(html, competition, source)


def parse_football_data_matches(
    payload: dict[str, object],
    competition: Competition,
    source: SeasonSource,
) -> list[ScrapedMatch]:
    matches: list[ScrapedMatch] = []
    raw_matches = payload.get("matches")
    if not isinstance(raw_matches, list):
        raise TypeError("football-data.org response does not contain a matches list")
    for raw_match in raw_matches:
        if not isinstance(raw_match, dict):
            continue
        raw_matchday = raw_match.get("matchday")
        matchday = raw_matchday if isinstance(raw_matchday, int) and raw_matchday >= 1 else None
        stage = _football_data_stage(raw_match, matchday)
        utc_date = raw_match.get("utcDate")
        home = raw_match.get("homeTeam")
        away = raw_match.get("awayTeam")
        if (
            stage is None
            or not isinstance(utc_date, str)
            or not isinstance(home, dict)
            or not isinstance(away, dict)
            or not isinstance(home.get("name"), str)
            or not isinstance(away.get("name"), str)
        ):
            continue
        try:
            played_at = datetime.fromisoformat(utc_date)
        except ValueError:
            continue
        provider_status = raw_match.get("status")
        score = raw_match.get("score")
        full_time = score.get("fullTime") if isinstance(score, dict) else None
        raw_home_score = full_time.get("home") if isinstance(full_time, dict) else None
        raw_away_score = full_time.get("away") if isinstance(full_time, dict) else None
        finished = (
            provider_status in {"FINISHED", "AWARDED"}
            and isinstance(raw_home_score, int)
            and isinstance(raw_away_score, int)
        )
        inactive = provider_status in {"SUSPENDED", "POSTPONED", "CANCELLED"}
        status = "finished" if finished else "inactive" if inactive else "scheduled"
        half_time = score.get("halfTime") if isinstance(score, dict) else None
        home_first_half = half_time.get("home") if isinstance(half_time, dict) else None
        away_first_half = half_time.get("away") if isinstance(half_time, dict) else None
        has_half_time = isinstance(home_first_half, int) and isinstance(away_first_half, int)
        home_second_half = raw_home_score - home_first_half if finished and has_half_time else None
        away_second_half = raw_away_score - away_first_half if finished and has_half_time else None
        bookings = raw_match.get("bookings")
        home_cards = _team_card_count(bookings, home) if finished else None
        away_cards = _team_card_count(bookings, away) if finished else None
        first_team_to_score, first_goal_minute = (
            _first_goal(raw_match.get("goals")) if finished else (None, None)
        )
        match_id = raw_match.get("id")
        match_url = (
            f"https://api.football-data.org/v4/matches/{match_id}"
            if isinstance(match_id, int)
            else source.source_url
        )
        matches.append(
            ScrapedMatch(
                competition=competition.slug,
                season=source.season,
                stage=stage,
                round=matchday,
                home_team=home["name"],
                away_team=away["name"],
                status=status,
                home_score=raw_home_score if finished else None,
                away_score=raw_away_score if finished else None,
                home_goals=raw_home_score if finished else None,
                away_goals=raw_away_score if finished else None,
                home_goals_first_half=home_first_half if finished and has_half_time else None,
                away_goals_first_half=away_first_half if finished and has_half_time else None,
                home_goals_second_half=home_second_half,
                away_goals_second_half=away_second_half,
                home_cards=home_cards,
                away_cards=away_cards,
                first_team_to_score=first_team_to_score,
                first_goal_minute=first_goal_minute,
                played_at=played_at,
                source_url=match_url,
                provider_match_id=str(match_id) if isinstance(match_id, int) else None,
            )
        )
    return matches


def _football_data_label(value: str) -> str:
    return " ".join(part.capitalize() for part in value.split("_")) if value.isupper() else value


def _football_data_stage(raw_match: dict[object, object], matchday: int | None) -> str | None:
    """Name a fixture's stage; league fixtures keep the historical ``Matchweek N`` form."""
    raw_stage = raw_match.get("stage")
    if raw_stage in (None, "REGULAR_SEASON"):
        return None if matchday is None else f"Matchweek {matchday}"
    if not isinstance(raw_stage, str) or not raw_stage:
        return None
    parts = [_football_data_label(raw_stage)]
    group = raw_match.get("group")
    if isinstance(group, str) and group:
        parts.append(_football_data_label(group))
    if matchday is not None:
        parts.append(f"Matchday {matchday}")
    return ", ".join(parts)


def parse_football_data_seasons(
    payload: dict[str, object],
    competition: Competition,
    code: str,
) -> list[SeasonSource]:
    """Map a football-data.org ``/v4/competitions/<CODE>`` response to season sources."""
    raw_seasons = payload.get("seasons")
    if not isinstance(raw_seasons, list):
        raise TypeError("football-data.org response does not contain a seasons list")
    sources: dict[str, SeasonSource] = {}
    for raw_season in raw_seasons:
        start_date = raw_season.get("startDate") if isinstance(raw_season, dict) else None
        if not isinstance(start_date, str):
            continue
        try:
            start_year = date.fromisoformat(start_date).year
        except ValueError:
            continue
        season = (
            str(start_year)
            if competition.season_format == "calendar"
            else f"{start_year}-{start_year + 1}"
        )
        sources[season] = SeasonSource(
            season=season,
            source_url=football_data_source_url(code, season),
            provider="football-data",
        )
    return [sources[season] for season in sorted(sources, reverse=True)]


def _team_card_count(bookings: object, team: dict[object, object]) -> int | None:
    """Count a team's cards; a second yellow (``YELLOW_RED``) is one yellow and one red card."""
    if not isinstance(bookings, list):
        return None
    team_id = team.get("id")
    team_name = team.get("name")
    count = 0
    for booking in bookings:
        booking_team = booking.get("team") if isinstance(booking, dict) else None
        if not isinstance(booking_team, dict):
            continue
        id_matches = team_id is not None and booking_team.get("id") == team_id
        name_matches = team_name is not None and booking_team.get("name") == team_name
        if id_matches or name_matches:
            count += 2 if booking.get("card") == "YELLOW_RED" else 1
    return count


def _first_goal(goals: object) -> tuple[str | None, str | None]:
    if not isinstance(goals, list):
        return None, None
    valid = [
        goal
        for goal in goals
        if isinstance(goal, dict)
        and isinstance(goal.get("minute"), int)
        and isinstance(goal.get("team"), dict)
        and isinstance(goal["team"].get("name"), str)
    ]
    if not valid:
        return None, None
    goal = min(
        valid,
        key=lambda item: (
            item["minute"],
            item.get("injuryTime") if isinstance(item.get("injuryTime"), int) else 0,
        ),
    )
    injury_time = goal.get("injuryTime")
    minute = str(goal["minute"])
    if isinstance(injury_time, int) and injury_time > 0:
        minute = f"{minute}+{injury_time}"
    return goal["team"]["name"], minute


class FootballDataScraper:
    name = "football-data"
    capabilities = ProviderCapabilities(
        statistics=DERIVED_GOAL_STATISTICS | {"home_cards", "away_cards"},
        season_discovery=True,
        requires_api_token=True,
    )

    def __init__(
        self,
        timeout: float,
        user_agent: str,
        api_token: str | None,
        min_interval_seconds: float,
    ) -> None:
        self.timeout = timeout
        self.user_agent = user_agent
        self.api_token = api_token
        self.min_interval_seconds = min_interval_seconds
        self._lock = asyncio.Lock()
        self._last_request_at = 0.0

    @property
    def available(self) -> bool:
        return bool(self.api_token and self.api_token.strip())

    async def _get_json(self, url: str) -> dict[str, object]:
        if not self.available:
            raise ValueError(
                "FOOTBALL_RESULTS_FOOTBALL_DATA_API_TOKEN is required for football-data.org"
            )
        async with self._lock:
            delay = self.min_interval_seconds - (time.monotonic() - self._last_request_at)
            if delay > 0:
                await asyncio.sleep(delay)
            async with httpx.AsyncClient(
                timeout=self.timeout,
                headers={
                    "User-Agent": self.user_agent,
                    "X-Auth-Token": self.api_token,
                    "X-Unfold-Goals": "true",
                    "X-Unfold-Bookings": "true",
                },
                follow_redirects=True,
            ) as client:
                response = await client.get(url)
            self._last_request_at = time.monotonic()
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise TypeError("football-data.org response is not a JSON object")
        return payload

    async def scrape(self, competition: Competition, source: SeasonSource) -> list[ScrapedMatch]:
        payload = await self._get_json(source.source_url)
        return parse_football_data_matches(payload, competition, source)

    async def discover_seasons(self, competition: Competition) -> list[SeasonSource]:
        codes = {
            code
            for source in competition.seasons.values()
            if (code := provider_competition_code(source)) is not None
        }
        if len(codes) != 1:
            raise ValueError(
                f"cannot determine the football-data.org competition code for {competition.slug}"
            )
        code = codes.pop()
        payload = await self._get_json(f"https://api.football-data.org/v4/competitions/{code}")
        return parse_football_data_seasons(payload, competition, code)


ESPN_SCOREBOARD_LIMIT = 1000
ESPN_MINUTE_RE = re.compile(r"^(\d{1,3})'?(?:\s*\+\s*(\d{1,2})'?)?$")
ESPN_INACTIVE_STATUSES = frozenset(
    {
        "STATUS_POSTPONED",
        "STATUS_CANCELED",
        "STATUS_CANCELLED",
        "STATUS_ABANDONED",
        "STATUS_SUSPENDED",
    }
)
EspnSide = Literal["home", "away"]


def parse_espn_matches(
    payloads: list[dict[str, object]],
    competition: Competition,
    source: SeasonSource,
) -> list[ScrapedMatch]:
    """Map ESPN scoreboard responses (one per calendar year) to one season's fixtures.

    ESPN has no matchweek, so league rounds are derived from the schedule
    (``derive_league_rounds``), with ``stage`` ``Matchweek N``; a match whose round cannot be
    derived has ``round`` ``None`` and the competition name as ``stage``.
    """
    start_year, _ = season_years(source.season)
    matches: dict[str, ScrapedMatch] = {}
    for payload in payloads:
        events = payload.get("events")
        if not isinstance(events, list):
            raise TypeError("ESPN scoreboard response does not contain an events list")
        for event in events:
            match = _parse_espn_event(event, competition, source, start_year)
            if match is not None and match.provider_match_id is not None:
                matches[match.provider_match_id] = match
    ordered = sorted(matches.values(), key=lambda item: item.played_at)
    if competition.format != "league":
        return ordered
    rounds = derive_league_rounds(ordered)
    return [
        match
        if round_number is None
        else match.model_copy(update={"round": round_number, "stage": f"Matchweek {round_number}"})
        for match, round_number in zip(ordered, rounds, strict=True)
    ]


# Kickoffs of one league round lie at most about a day apart (Friday evening to Monday evening).
ROUND_CLUSTER_GAP = timedelta(hours=36)


def derive_league_rounds(matches: list[ScrapedMatch]) -> list[int | None]:
    """Derive each match's round of a complete round-robin season from kickoff order alone.

    Seeds are matches that are both teams' n-th match and lie in round n's main kickoff cluster,
    which must hold most of the round. The other matches get the only round in which neither
    team has a match yet; a match with several candidate rounds stays ``None`` rather than
    guessed. A round played entirely out of order gets the number of its position.
    """
    unknown: list[int | None] = [None] * len(matches)
    teams = Counter(team for match in matches for team in (match.home_team, match.away_team))
    per_team = set(teams.values())
    if len(teams) < 4 or len(teams) % 2 or len(per_team) != 1:
        return unknown
    round_count, per_round = per_team.pop(), len(teams) // 2
    if len(matches) != round_count * per_round:
        return unknown
    order = sorted(range(len(matches)), key=lambda index: matches[index].played_at)
    played: Counter[str] = Counter()
    candidates: dict[int, list[int]] = {}
    for index in order:
        match = matches[index]
        played[match.home_team] += 1
        played[match.away_team] += 1
        if played[match.home_team] == played[match.away_team]:
            candidates.setdefault(played[match.home_team], []).append(index)
    rounds: dict[int, int] = {}
    busy: dict[str, set[int]] = {team: set() for team in teams}

    def assign(index: int, round_number: int) -> None:
        rounds[index] = round_number
        busy[matches[index].home_team].add(round_number)
        busy[matches[index].away_team].add(round_number)

    for round_number, indexes in candidates.items():
        clusters = [[indexes[0]]]
        for previous, current in itertools.pairwise(indexes):
            gap = matches[current].played_at - matches[previous].played_at
            if gap > ROUND_CLUSTER_GAP:
                clusters.append([])
            clusters[-1].append(current)
        main = max(clusters, key=len)
        if 2 * len(main) > per_round:
            for index in main:
                assign(index, round_number)
    progress = True
    while progress:
        progress = False
        for index in order:
            if index in rounds:
                continue
            match = matches[index]
            free = [
                round_number
                for round_number in range(1, round_count + 1)
                if round_number not in busy[match.home_team]
                and round_number not in busy[match.away_team]
            ]
            if len(free) == 1:
                assign(index, free[0])
                progress = True
    return [rounds.get(index) for index in range(len(matches))]


def _parse_espn_event(
    event: object, competition: Competition, source: SeasonSource, start_year: int
) -> ScrapedMatch | None:
    if not isinstance(event, dict):
        return None
    event_season = event.get("season")
    if not isinstance(event_season, dict) or event_season.get("year") != start_year:
        return None
    event_id = event.get("id")
    raw_date = event.get("date")
    status = event.get("status")
    status_type = status.get("type") if isinstance(status, dict) else None
    competitions = event.get("competitions")
    fixture = competitions[0] if isinstance(competitions, list) and competitions else None
    if (
        not isinstance(event_id, str)
        or not event_id.isdigit()
        or not isinstance(raw_date, str)
        or not isinstance(status_type, dict)
        or not isinstance(fixture, dict)
    ):
        return None
    try:
        played_at = datetime.fromisoformat(raw_date)
    except ValueError:
        return None
    competitors = _espn_competitors(fixture)
    if played_at.tzinfo is None or competitors is None:
        return None
    home, away = competitors
    home_score = _espn_int(home.get("score"))
    away_score = _espn_int(away.get("score"))
    inactive = status_type.get("name") in ESPN_INACTIVE_STATUSES
    finished = (
        not inactive
        and status_type.get("completed") is True
        and home_score is not None
        and away_score is not None
    )
    statistics = (
        _espn_statistics(fixture, home, away, home_score, away_score)
        if finished and home_score is not None and away_score is not None
        else {}
    )
    return ScrapedMatch(
        competition=competition.slug,
        season=source.season,
        stage=competition.name,
        round=None,
        home_team=home["team"]["displayName"],
        away_team=away["team"]["displayName"],
        status="finished" if finished else "inactive" if inactive else "scheduled",
        home_score=home_score if finished else None,
        away_score=away_score if finished else None,
        played_at=played_at,
        source_url=f"https://www.espn.com/soccer/match/_/gameId/{event_id}",
        provider_match_id=event_id,
        **statistics,
    )


def _espn_competitors(
    fixture: dict[object, object],
) -> tuple[dict[object, object], dict[object, object]] | None:
    competitors = fixture.get("competitors")
    if not isinstance(competitors, list):
        return None
    sides = {
        item.get("homeAway"): item
        for item in competitors
        if isinstance(item, dict)
        and isinstance(item.get("team"), dict)
        and isinstance(item["team"].get("displayName"), str)
    }
    home, away = sides.get("home"), sides.get("away")
    return None if home is None or away is None else (home, away)


def _espn_int(value: object) -> int | None:
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _espn_minute(detail: dict[object, object]) -> tuple[int, int] | None:
    clock = detail.get("clock")
    display = clock.get("displayValue") if isinstance(clock, dict) else None
    match = ESPN_MINUTE_RE.fullmatch(display.strip()) if isinstance(display, str) else None
    return None if match is None else (int(match.group(1)), int(match.group(2) or 0))


def _espn_team_statistic(competitor: dict[object, object], name: str) -> int | None:
    statistics = competitor.get("statistics")
    for statistic in statistics if isinstance(statistics, list) else []:
        if isinstance(statistic, dict) and statistic.get("name") == name:
            return _espn_int(statistic.get("displayValue"))
    return None


def _espn_statistics(
    fixture: dict[object, object],
    home: dict[object, object],
    away: dict[object, object],
    home_score: int,
    away_score: int,
) -> dict[str, object]:
    sides: dict[object, EspnSide] = {home["team"].get("id"): "home", away["team"].get("id"): "away"}
    details = fixture.get("details")
    goals: list[tuple[EspnSide | None, tuple[int, int] | None]] = []
    cards: dict[EspnSide, int] = {"home": 0, "away": 0}
    has_card_events = False
    for detail in details if isinstance(details, list) else []:
        if not isinstance(detail, dict):
            continue
        team = detail.get("team")
        side = sides.get(team.get("id")) if isinstance(team, dict) else None
        if detail.get("scoringPlay") is True and detail.get("shootout") is not True:
            # ESPN credits an own goal to the team whose score it raised.
            goals.append((side, _espn_minute(detail)))
        elif detail.get("yellowCard") is True or detail.get("redCard") is True:
            # A second yellow arrives as a yellow card event plus a red card event.
            has_card_events = True
            if side is not None:
                cards[side] += 1
    scorers = [side for side, _ in goals]
    goals_add_up = (
        len(goals) == home_score + away_score
        and scorers.count("home") == home_score
        and scorers.count("away") == away_score
    )
    timed = [(minute, side) for side, minute in goals if minute is not None and side is not None]
    goals_timed = goals_add_up and len(timed) == len(goals)
    first_half = {
        side: sum(1 for minute, scorer in timed if scorer == side and minute[0] <= 45)
        for side in ("home", "away")
    }
    first_goal = min(timed) if goals_timed and timed else None
    first_team = None if first_goal is None else (home if first_goal[1] == "home" else away)
    # Without card events, zero cards is only credible when the events cover every goal.
    cards_known = has_card_events or goals_add_up
    return {
        "home_goals": home_score,
        "away_goals": away_score,
        "home_goals_first_half": first_half["home"] if goals_timed else None,
        "away_goals_first_half": first_half["away"] if goals_timed else None,
        "home_goals_second_half": home_score - first_half["home"] if goals_timed else None,
        "away_goals_second_half": away_score - first_half["away"] if goals_timed else None,
        "home_cards": cards["home"] if cards_known else None,
        "away_cards": cards["away"] if cards_known else None,
        "home_fouls": _espn_team_statistic(home, "foulsCommitted"),
        "away_fouls": _espn_team_statistic(away, "foulsCommitted"),
        "home_corners": _espn_team_statistic(home, "wonCorners"),
        "away_corners": _espn_team_statistic(away, "wonCorners"),
        "first_team_to_score": None if first_team is None else first_team["team"]["displayName"],
        "first_goal_minute": None if first_goal is None else _espn_minute_label(first_goal[0]),
    }


def _espn_minute_label(minute: tuple[int, int]) -> str:
    base, added = minute
    return f"{base}+{added}" if added else str(base)


def parse_espn_current_season(payload: dict[str, object], competition: Competition) -> str | None:
    """Return the season an ESPN scoreboard reports as current, in the competition's format."""
    leagues = payload.get("leagues")
    league = leagues[0] if isinstance(leagues, list) and leagues else None
    season = league.get("season") if isinstance(league, dict) else None
    year = season.get("year") if isinstance(season, dict) else None
    if not isinstance(year, int) or isinstance(year, bool):
        return None
    return str(year) if competition.season_format == "calendar" else f"{year}-{year + 1}"


EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
URL_SCHEME_RE = re.compile(r"\b[a-z][a-z0-9+.-]*://", re.IGNORECASE)


def espn_request_headers(user_agent: str) -> dict[str, str]:
    """ESPN's CDN rejects (403) User-Agents containing an email address or a URL scheme.

    The email goes in the `From` header instead; URLs keep their host and path without the scheme.
    """
    user_agent = URL_SCHEME_RE.sub("", user_agent)
    emails = EMAIL_RE.findall(user_agent)
    if not emails:
        return {"User-Agent": user_agent}
    return {"User-Agent": EMAIL_RE.sub("see From header", user_agent), "From": emails[0]}


class EspnScraper:
    """ESPN's public, undocumented scoreboard JSON (see docs/adr/0001)."""

    name = "espn"
    capabilities = ProviderCapabilities(
        statistics=DERIVED_GOAL_STATISTICS
        | {"home_cards", "away_cards", "home_fouls", "away_fouls", "home_corners", "away_corners"},
        season_discovery=True,
    )

    def __init__(self, timeout: float, user_agent: str, min_interval_seconds: float) -> None:
        self.timeout = timeout
        self.user_agent = user_agent
        self.min_interval_seconds = min_interval_seconds
        self._lock = asyncio.Lock()
        self._last_request_at = 0.0

    async def _get_json(self, url: str) -> dict[str, object]:
        async with self._lock:
            delay = self.min_interval_seconds - (time.monotonic() - self._last_request_at)
            if delay > 0:
                await asyncio.sleep(delay)
            async with httpx.AsyncClient(
                timeout=self.timeout,
                headers=espn_request_headers(self.user_agent),
                follow_redirects=False,
            ) as client:
                response = await client.get(url)
            self._last_request_at = time.monotonic()
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise TypeError("ESPN response is not a JSON object")
        return payload

    @staticmethod
    def _scoreboard_url(league: str) -> str:
        return f"https://{ESPN_HOST}/apis/site/v2/sports/soccer/{league}/scoreboard"

    async def scrape(self, competition: Competition, source: SeasonSource) -> list[ScrapedMatch]:
        league = provider_competition_code(source)
        if source.provider != self.name or league is None:
            raise ValueError(f"not an ESPN scoreboard source: {source.source_url}")
        payloads: list[dict[str, object]] = []
        # ESPN ignores ?season=, so a split season needs one request per calendar year.
        for year in sorted(set(season_years(source.season))):
            payload = await self._get_json(
                f"{self._scoreboard_url(league)}?dates={year}&limit={ESPN_SCOREBOARD_LIMIT}"
            )
            events = payload.get("events")
            if isinstance(events, list) and len(events) >= ESPN_SCOREBOARD_LIMIT:
                raise ValueError(f"ESPN {league} {year} returned a truncated list of events")
            payloads.append(payload)
        return parse_espn_matches(payloads, competition, source)

    async def discover_seasons(self, competition: Competition) -> list[SeasonSource]:
        leagues = {
            league
            for source in competition.seasons.values()
            if source.provider == self.name
            and (league := provider_competition_code(source)) is not None
        }
        if len(leagues) != 1:
            raise ValueError(f"cannot determine the ESPN league for {competition.slug}")
        league = leagues.pop()
        payload = await self._get_json(self._scoreboard_url(league))
        season = parse_espn_current_season(payload, competition)
        if season is None:
            return []
        return [
            SeasonSource(season=season, source_url=espn_source_url(league, season), provider="espn")
        ]


THESPORTSDB_API = f"https://{THESPORTSDB_HOST}/api/v1/json"
THESPORTSDB_FREE_API_KEY = "123"
THESPORTSDB_WINDOW_DAYS_BACK = 7
THESPORTSDB_WINDOW_DAYS_AHEAD = 14
# Free plan: 30 requests per minute; 3 s keeps a margin for other clients on the same IP.
THESPORTSDB_MIN_REQUEST_INTERVAL_SECONDS = 3.0
# Soccer event status codes from https://www.thesportsdb.com/docs_api_data.
THESPORTSDB_FINISHED_STATUSES = frozenset({"FT", "AET", "PEN", "AWD", "WO"})
THESPORTSDB_SCHEDULED_STATUSES = frozenset({"TBD", "NS"})
THESPORTSDB_LIVE_STATUSES = frozenset({"1H", "HT", "2H", "ET", "P", "BT", "INT"})
THESPORTSDB_INACTIVE_STATUSES = frozenset({"PST", "CANC", "ABD", "SUSP"})
# Special intRound values from https://www.thesportsdb.com/docs_api_data.
THESPORTSDB_SPECIAL_ROUNDS = {
    125: "Quarter-Final",
    150: "Semi-Final",
    160: "Playoff",
    170: "Playoff Semi-Final",
    180: "Playoff Final",
    200: "Final",
    400: "Qualifier",
    500: "Pre-Season",
}


THESPORTSDB_KEY_RE = re.compile(re.escape(THESPORTSDB_API) + r"/[^/?#\s]+/")


class _RedactTheSportsDbKey(logging.Filter):
    """Hide the API key in httpx's request log lines (the key is part of the URL path)."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if THESPORTSDB_API in message:
            record.msg = THESPORTSDB_KEY_RE.sub(f"{THESPORTSDB_API}/***/", message)
            record.args = ()
        return True


logging.getLogger("httpx").addFilter(_RedactTheSportsDbKey())


def thesportsdb_window(today: date, days_back: int, days_ahead: int) -> list[date]:
    """Every day from ``days_back`` days before ``today`` to ``days_ahead`` days after it."""
    if days_back < 0 or days_ahead < 0:
        raise ValueError("TheSportsDB window days must not be negative")
    return [today + timedelta(days=offset) for offset in range(-days_back, days_ahead + 1)]


def _thesportsdb_status(event: dict[object, object], has_score: bool) -> str:
    raw_status = event.get("strStatus")
    status = raw_status.strip().upper() if isinstance(raw_status, str) else ""
    if status in THESPORTSDB_FINISHED_STATUSES:
        # A finished match without its score yet is still waiting for a result.
        return "finished" if has_score else "scheduled"
    postponed = event.get("strPostponed")
    if status in THESPORTSDB_INACTIVE_STATUSES or (
        isinstance(postponed, str) and postponed.strip().lower() == "yes"
    ):
        return "inactive"
    if status in THESPORTSDB_SCHEDULED_STATUSES or status in THESPORTSDB_LIVE_STATUSES:
        return "scheduled"
    # Inactive is never polled aggressively, so it is the safe choice for an unknown status.
    logger.warning(
        "unknown TheSportsDB status %r for event %s; treating it as inactive",
        raw_status,
        event.get("idEvent"),
    )
    return "inactive"


def _thesportsdb_score(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _thesportsdb_kickoff(event: dict[object, object]) -> datetime | None:
    """Kickoff from ``strTimestamp`` (UTC), else from ``dateEvent`` and ``strTime``."""
    raw = event.get("strTimestamp")
    if not isinstance(raw, str) or not raw.strip():
        day, time_of_day = event.get("dateEvent"), event.get("strTime")
        if not isinstance(day, str) or not day:
            return None
        raw = f"{day}T{time_of_day if isinstance(time_of_day, str) and time_of_day else '00:00'}"
    try:
        kickoff = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    return kickoff.replace(tzinfo=UTC) if kickoff.tzinfo is None else kickoff


def _thesportsdb_round(
    event: dict[object, object], competition: Competition
) -> tuple[str, int | None]:
    raw_round = event.get("intRound")
    number = _thesportsdb_score(raw_round)
    if number in THESPORTSDB_SPECIAL_ROUNDS:
        return THESPORTSDB_SPECIAL_ROUNDS[number], None
    return competition.name, number if number is not None and 0 < number < 100 else None


def parse_thesportsdb_events(
    payloads: list[dict[str, object]],
    competition: Competition,
    source: SeasonSource,
) -> list[ScrapedMatch]:
    """Map ``eventsday.php`` responses (one per day) to the fixtures of one season.

    ``"events": null`` is a day without events. Events of other seasons or leagues are dropped,
    and an event listed on several days is returned once.
    """
    league = provider_competition_code(source)
    matches: dict[str, ScrapedMatch] = {}
    for payload in payloads:
        if not isinstance(payload, dict) or "events" not in payload:
            raise TypeError("TheSportsDB response does not contain events")
        events = payload["events"]
        if events is None:
            continue
        if not isinstance(events, list):
            raise TypeError("TheSportsDB events is not a list")
        for event in events:
            match = _parse_thesportsdb_event(event, competition, source, league)
            if match is not None and match.provider_match_id is not None:
                matches[match.provider_match_id] = match
    return sorted(matches.values(), key=lambda item: (item.played_at, item.provider_match_id))


def _parse_thesportsdb_event(
    event: object, competition: Competition, source: SeasonSource, league: str | None
) -> ScrapedMatch | None:
    if not isinstance(event, dict) or event.get("strSeason") != source.season:
        return None
    if league is not None and str(event.get("idLeague")) != league:
        return None
    event_id = event.get("idEvent")
    home_team, away_team = event.get("strHomeTeam"), event.get("strAwayTeam")
    kickoff = _thesportsdb_kickoff(event)
    if (
        not isinstance(event_id, str)
        or not event_id.isdigit()
        or not isinstance(home_team, str)
        or not home_team.strip()
        or not isinstance(away_team, str)
        or not away_team.strip()
        or kickoff is None
    ):
        logger.warning("skipping incomplete TheSportsDB event %r", event_id)
        return None
    home_score = _thesportsdb_score(event.get("intHomeScore"))
    away_score = _thesportsdb_score(event.get("intAwayScore"))
    status = _thesportsdb_status(event, home_score is not None and away_score is not None)
    finished = status == "finished"
    stage, round_number = _thesportsdb_round(event, competition)
    return ScrapedMatch(
        competition=competition.slug,
        season=source.season,
        stage=stage,
        round=round_number,
        home_team=home_team.strip(),
        away_team=away_team.strip(),
        status=status,
        home_score=home_score if finished else None,
        away_score=away_score if finished else None,
        home_goals=home_score if finished else None,
        away_goals=away_score if finished else None,
        played_at=kickoff,
        source_url=f"https://{THESPORTSDB_HOST}/event/{event_id}",
        provider_match_id=event_id,
    )


def parse_thesportsdb_seasons(
    payload: dict[str, object], competition: Competition, league: str
) -> list[SeasonSource]:
    """Map a ``search_all_seasons.php`` response to season sources in the competition's format."""
    raw_seasons = payload.get("seasons") if isinstance(payload, dict) else None
    if raw_seasons is None:
        return []
    if not isinstance(raw_seasons, list):
        raise TypeError("TheSportsDB response does not contain a seasons list")
    sources: dict[str, SeasonSource] = {}
    for item in raw_seasons:
        season = item.get("strSeason") if isinstance(item, dict) else None
        if not isinstance(season, str):
            continue
        try:
            validate_season(season, competition.season_format)
        except ValueError:
            continue
        sources[season] = SeasonSource(
            season=season,
            source_url=thesportsdb_source_url(league, season),
            provider="thesportsdb",
        )
    return [sources[season] for season in sorted(sources, reverse=True)]


class TheSportsDbScraper:
    """TheSportsDB's documented v1 API as a windowed fallback source (see docs/adr/0003).

    The API key is part of every request path, so it is never stored in a source URL or logged.
    """

    name = "thesportsdb"
    capabilities = ProviderCapabilities(
        statistics=frozenset({"home_goals", "away_goals"}),
        season_discovery=True,
        windowed=True,
    )

    def __init__(
        self,
        timeout: float,
        user_agent: str,
        api_key: str = THESPORTSDB_FREE_API_KEY,
        min_interval_seconds: float = THESPORTSDB_MIN_REQUEST_INTERVAL_SECONDS,
        window_days_back: int = THESPORTSDB_WINDOW_DAYS_BACK,
        window_days_ahead: int = THESPORTSDB_WINDOW_DAYS_AHEAD,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if window_days_back < 0 or window_days_ahead < 0:
            raise ValueError("TheSportsDB window days must not be negative")
        self.timeout = timeout
        self.user_agent = user_agent
        self._api_key = api_key.strip() or THESPORTSDB_FREE_API_KEY
        self.min_interval_seconds = min_interval_seconds
        self.window_days_back = window_days_back
        self.window_days_ahead = window_days_ahead
        self.clock = clock
        self._transport = transport
        self._lock = asyncio.Lock()
        self._last_request_at = 0.0

    def window(self) -> list[date]:
        return thesportsdb_window(
            self.clock().astimezone(UTC).date(), self.window_days_back, self.window_days_ahead
        )

    def _url(self, endpoint: str) -> str:
        return f"{THESPORTSDB_API}/{self._api_key}/{endpoint}"

    async def _get_json(self, endpoint: str, params: dict[str, str]) -> dict[str, object]:
        async with self._lock:
            delay = self.min_interval_seconds - (time.monotonic() - self._last_request_at)
            if delay > 0:
                await asyncio.sleep(delay)
            try:
                async with httpx.AsyncClient(
                    timeout=self.timeout,
                    headers={"User-Agent": self.user_agent},
                    follow_redirects=False,
                    transport=self._transport,
                ) as client:
                    response = await client.get(self._url(endpoint), params=params)
                response.raise_for_status()
            except httpx.HTTPStatusError as error:
                # The default message contains the URL, and with it the API key.
                raise RuntimeError(
                    f"TheSportsDB {endpoint} returned HTTP {error.response.status_code}"
                ) from None
            except httpx.HTTPError as error:
                raise RuntimeError(
                    f"TheSportsDB {endpoint} request failed: {type(error).__name__}"
                ) from None
            finally:
                self._last_request_at = time.monotonic()
        payload = response.json()
        if not isinstance(payload, dict):
            raise TypeError("TheSportsDB response is not a JSON object")
        return payload

    def _league(self, source: SeasonSource) -> str:
        league = provider_competition_code(source)
        if source.provider != self.name or league is None:
            raise ValueError(f"not a TheSportsDB source: {source.source_url}")
        return league

    async def scrape(self, competition: Competition, source: SeasonSource) -> list[ScrapedMatch]:
        league = self._league(source)
        payloads = [
            await self._get_json("eventsday.php", {"d": day.isoformat(), "l": league})
            for day in self.window()
        ]
        return parse_thesportsdb_events(payloads, competition, source)

    async def discover_seasons(self, competition: Competition) -> list[SeasonSource]:
        leagues = {
            league
            for source in competition.seasons.values()
            if source.provider == self.name
            and (league := provider_competition_code(source)) is not None
        }
        if len(leagues) != 1:
            raise ValueError(f"cannot determine the TheSportsDB league for {competition.slug}")
        league = leagues.pop()
        payload = await self._get_json("search_all_seasons.php", {"id": league})
        return parse_thesportsdb_seasons(payload, competition, league)


OPENLIGADB_API = f"https://{OPENLIGADB_HOST}"
OPENLIGADB_MIN_REQUEST_INTERVAL_SECONDS = 2.0
OPENLIGADB_POSTPONED_AFTER_HOURS = 24.0
OPENLIGADB_FULL_TIME = 2
OPENLIGADB_HALF_TIME = 1


def _openligadb_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _openligadb_result(results: object, type_id: int) -> tuple[int, int] | None:
    """The score of one result type; never chosen by array position."""
    for result in results if isinstance(results, list) else []:
        if not isinstance(result, dict) or result.get("resultTypeID") != type_id:
            continue
        home = _openligadb_int(result.get("pointsTeam1"))
        away = _openligadb_int(result.get("pointsTeam2"))
        return None if home is None or away is None else (home, away)
    return None


def _openligadb_team(raw_match: dict[object, object], key: str) -> str:
    team = raw_match.get(key)
    name = team.get("teamName") if isinstance(team, dict) else None
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"OpenLigaDB match {raw_match.get('matchID')} has no {key} name")
    return name.strip()


def _openligadb_first_goal(goals: object, full_time: tuple[int, int]) -> tuple[int, str | None]:
    """Side (1 = team1, 2 = team2) and minute of the first goal.

    The side comes from which running score the goal raised, so an own goal counts for the team
    whose score it raised. Raises ``ValueError`` (or ``TypeError`` for malformed goals) when the
    goals do not add up to ``full_time``.
    """
    if not isinstance(goals, list) or not goals:
        raise ValueError("no goals")
    running: list[tuple[int, int, object]] = []
    for goal in goals:
        if not isinstance(goal, dict):
            raise TypeError("malformed goal")
        home = _openligadb_int(goal.get("scoreTeam1"))
        away = _openligadb_int(goal.get("scoreTeam2"))
        if home is None or away is None:
            raise ValueError("goal without a running score")
        running.append((home, away, goal.get("matchMinute")))
    running.sort(key=lambda item: item[0] + item[1])
    previous = (0, 0)
    sides: list[int] = []
    for home, away, _ in running:
        if (home, away) == (previous[0] + 1, previous[1]):
            sides.append(1)
        elif (home, away) == (previous[0], previous[1] + 1):
            sides.append(2)
        else:
            raise ValueError("goals do not add up")
        previous = (home, away)
    if previous != full_time:
        raise ValueError("goals do not add up to the full-time score")
    minute = _openligadb_int(running[0][2])
    return sides[0], None if minute is None else str(minute)


def _openligadb_statistics(
    raw_match: dict[object, object],
    full_time: tuple[int, int],
    home_team: str,
    away_team: str,
) -> dict[str, object]:
    home_goals, away_goals = full_time
    statistics: dict[str, object] = {"home_goals": home_goals, "away_goals": away_goals}
    half_time = _openligadb_result(raw_match.get("matchResults"), OPENLIGADB_HALF_TIME)
    if half_time is not None and half_time[0] <= home_goals and half_time[1] <= away_goals:
        statistics |= {
            "home_goals_first_half": half_time[0],
            "away_goals_first_half": half_time[1],
            "home_goals_second_half": home_goals - half_time[0],
            "away_goals_second_half": away_goals - half_time[1],
        }
    if home_goals + away_goals > 0:
        try:
            side, minute = _openligadb_first_goal(raw_match.get("goals"), full_time)
        except (TypeError, ValueError):
            pass
        else:
            statistics["first_team_to_score"] = home_team if side == 1 else away_team
            statistics["first_goal_minute"] = minute
    return statistics


def parse_openligadb_matches(
    payload: object,
    competition: Competition,
    source: SeasonSource,
    now: datetime,
    postponed_after: timedelta = timedelta(hours=OPENLIGADB_POSTPONED_AFTER_HOURS),
) -> list[ScrapedMatch]:
    """Map a ``getmatchdata/<shortcut>/<year>`` response (a whole season) to fixtures.

    OpenLigaDB has no postponed status, so an unfinished match more than ``postponed_after`` past
    kickoff is ``inactive`` (ADR 0004). Cards, corners, and fouls are not supplied.
    """
    if not isinstance(payload, list):
        raise TypeError("OpenLigaDB response is not a JSON list of matches")
    matches: list[ScrapedMatch] = []
    for raw_match in payload:
        if not isinstance(raw_match, dict):
            raise TypeError("OpenLigaDB match is not a JSON object")
        match_id = _openligadb_int(raw_match.get("matchID"))
        raw_kickoff = raw_match.get("matchDateTimeUTC")
        group = raw_match.get("group")
        round_number = group.get("groupOrderID") if isinstance(group, dict) else None
        if match_id is None or not isinstance(raw_kickoff, str):
            raise ValueError("OpenLigaDB match has no matchID or matchDateTimeUTC")
        try:
            played_at = datetime.fromisoformat(raw_kickoff)
        except ValueError as error:
            raise ValueError(f"OpenLigaDB match {match_id} has an invalid kickoff") from error
        if played_at.tzinfo is None:
            raise ValueError(f"OpenLigaDB match {match_id} kickoff has no time zone")
        home_team = _openligadb_team(raw_match, "team1")
        away_team = _openligadb_team(raw_match, "team2")
        full_time = _openligadb_result(raw_match.get("matchResults"), OPENLIGADB_FULL_TIME)
        finished = raw_match.get("matchIsFinished") is True and full_time is not None
        if raw_match.get("matchIsFinished") is True and full_time is None:
            logger.warning(
                "OpenLigaDB match %s is marked finished but has no full-time result", match_id
            )
        if finished:
            status = "finished"
        elif now - played_at > postponed_after:
            status = "inactive"
        else:
            status = "scheduled"
        statistics = (
            _openligadb_statistics(raw_match, full_time, home_team, away_team)
            if finished and full_time is not None
            else {}
        )
        group_name = group.get("groupName") if isinstance(group, dict) else None
        matches.append(
            ScrapedMatch(
                competition=competition.slug,
                season=source.season,
                stage=group_name.strip()
                if isinstance(group_name, str) and group_name.strip()
                else competition.name,
                round=_openligadb_int(round_number) or None,
                home_team=home_team,
                away_team=away_team,
                status=status,
                home_score=full_time[0] if finished and full_time else None,
                away_score=full_time[1] if finished and full_time else None,
                played_at=played_at,
                source_url=source.source_url,
                provider_match_id=str(match_id),
                **statistics,
            )
        )
    return sorted(matches, key=lambda item: item.played_at)


def parse_openligadb_seasons(
    payload: object, competition: Competition, shortcut: str
) -> list[SeasonSource]:
    """Map a ``getavailableleagues`` response to the competition's seasons, newest first."""
    if not isinstance(payload, list):
        raise TypeError("OpenLigaDB getavailableleagues response is not a JSON list")
    years: set[int] = set()
    for league in payload:
        if not isinstance(league, dict):
            continue
        league_shortcut = league.get("leagueShortcut")
        if not isinstance(league_shortcut, str) or league_shortcut.lower() != shortcut:
            continue
        raw_year = league.get("leagueSeason")
        if isinstance(raw_year, str) and raw_year.strip().isdigit():
            raw_year = int(raw_year)
        if isinstance(raw_year, int) and not isinstance(raw_year, bool) and raw_year >= 1900:
            years.add(raw_year)
    sources: list[SeasonSource] = []
    for year in sorted(years, reverse=True):
        season = str(year) if competition.season_format == "calendar" else f"{year}-{year + 1}"
        sources.append(
            SeasonSource(
                season=season,
                source_url=openligadb_source_url(shortcut, season),
                provider="openligadb",
            )
        )
    return sources


class OpenLigaDbScraper:
    """OpenLigaDB's documented, key-free JSON API (see docs/adr/0004). Data is ODbL-licensed."""

    name = "openligadb"
    capabilities = ProviderCapabilities(
        statistics=DERIVED_GOAL_STATISTICS,
        season_discovery=True,
    )

    def __init__(
        self,
        timeout: float,
        user_agent: str,
        min_interval_seconds: float = OPENLIGADB_MIN_REQUEST_INTERVAL_SECONDS,
        postponed_after_hours: float = OPENLIGADB_POSTPONED_AFTER_HOURS,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.timeout = timeout
        self.user_agent = user_agent
        self.min_interval_seconds = min_interval_seconds
        self.postponed_after = timedelta(hours=postponed_after_hours)
        self.clock = clock
        self._transport = transport
        self._lock = asyncio.Lock()
        self._last_request_at = 0.0

    async def _get_json(self, url: str) -> object:
        async with self._lock:
            delay = self.min_interval_seconds - (time.monotonic() - self._last_request_at)
            if delay > 0:
                await asyncio.sleep(delay)
            try:
                async with httpx.AsyncClient(
                    timeout=self.timeout,
                    headers={"User-Agent": self.user_agent, "Accept": "application/json"},
                    follow_redirects=False,
                    transport=self._transport,
                ) as client:
                    response = await client.get(url)
            finally:
                self._last_request_at = time.monotonic()
        response.raise_for_status()
        return response.json()

    def _shortcut(self, source: SeasonSource) -> str:
        shortcut = provider_competition_code(source)
        if source.provider != self.name or shortcut is None:
            raise ValueError(f"not an OpenLigaDB source: {source.source_url}")
        return shortcut

    async def scrape(self, competition: Competition, source: SeasonSource) -> list[ScrapedMatch]:
        self._shortcut(source)
        payload = await self._get_json(source.source_url)
        return parse_openligadb_matches(
            payload, competition, source, self.clock(), self.postponed_after
        )

    async def discover_seasons(self, competition: Competition) -> list[SeasonSource]:
        shortcuts = {
            shortcut
            for source in competition.seasons.values()
            if source.provider == self.name
            and (shortcut := provider_competition_code(source)) is not None
        }
        if len(shortcuts) != 1:
            raise ValueError(
                f"cannot determine the OpenLigaDB league shortcut for {competition.slug}"
            )
        shortcut = shortcuts.pop()
        payload = await self._get_json(f"{OPENLIGADB_API}/getavailableleagues")
        return parse_openligadb_seasons(payload, competition, shortcut)


class ScraperRegistry:
    def __init__(
        self,
        scrapers: dict[str, CompetitionScraper],
        team_aliases: dict[str, dict[str, str]] | None = None,
    ) -> None:
        self.scrapers = scrapers
        # Competition slug -> {provider team name: canonical team name}.
        self.team_aliases = team_aliases or {}

    def provider(self, name: str) -> CompetitionScraper:
        scraper = self.scrapers.get(name)
        if scraper is None:
            raise ValueError(f"Unsupported source provider: {name}")
        return scraper

    def available(self, name: str) -> bool:
        """Whether the provider exists and is usable, e.g. has its API token."""
        scraper = self.scrapers.get(name)
        return scraper is not None and bool(getattr(scraper, "available", True))

    async def scrape(self, competition: Competition, source: SeasonSource) -> list[ScrapedMatch]:
        matches = await self.provider(source.provider).scrape(competition, source)
        return apply_team_aliases(matches, self.team_aliases.get(competition.slug, {}))


def apply_team_aliases(matches: list[ScrapedMatch], aliases: dict[str, str]) -> list[ScrapedMatch]:
    """Rename provider team names to the configured canonical team names."""
    if not aliases:
        return matches

    def canonical(name: str | None) -> str | None:
        return None if name is None else aliases.get(name, name)

    return [
        match.model_copy(
            update={
                "home_team": canonical(match.home_team),
                "away_team": canonical(match.away_team),
                "first_team_to_score": canonical(match.first_team_to_score),
            }
        )
        for match in matches
    ]


def create_scraper_registry(
    timeout: float,
    user_agent: str,
    football_data_api_token: str | None,
    football_data_min_interval_seconds: float,
    ninety_minut_min_interval_seconds: float = 2.0,
    ninety_minut_detail_cache_max_entries: int = 512,
    espn_min_interval_seconds: float = 2.0,
    team_aliases: dict[str, dict[str, str]] | None = None,
    thesportsdb_api_key: str = THESPORTSDB_FREE_API_KEY,
    thesportsdb_min_interval_seconds: float = THESPORTSDB_MIN_REQUEST_INTERVAL_SECONDS,
    thesportsdb_window_days_back: int = THESPORTSDB_WINDOW_DAYS_BACK,
    thesportsdb_window_days_ahead: int = THESPORTSDB_WINDOW_DAYS_AHEAD,
    openligadb_min_interval_seconds: float = OPENLIGADB_MIN_REQUEST_INTERVAL_SECONDS,
    openligadb_postponed_after_hours: float = OPENLIGADB_POSTPONED_AFTER_HOURS,
) -> ScraperRegistry:
    providers: list[CompetitionScraper] = [
        NinetyMinutScraper(
            timeout,
            user_agent,
            ninety_minut_min_interval_seconds,
            ninety_minut_detail_cache_max_entries,
        ),
        FootballDataScraper(
            timeout,
            user_agent,
            football_data_api_token,
            football_data_min_interval_seconds,
        ),
        EspnScraper(timeout, user_agent, espn_min_interval_seconds),
        TheSportsDbScraper(
            timeout,
            user_agent,
            thesportsdb_api_key,
            thesportsdb_min_interval_seconds,
            thesportsdb_window_days_back,
            thesportsdb_window_days_ahead,
        ),
        OpenLigaDbScraper(
            timeout,
            user_agent,
            openligadb_min_interval_seconds,
            openligadb_postponed_after_hours,
        ),
    ]
    return ScraperRegistry({provider.name: provider for provider in providers}, team_aliases)


PROVIDER_CAPABILITIES: dict[str, ProviderCapabilities] = {
    scraper.name: scraper.capabilities
    for scraper in (
        NinetyMinutScraper,
        FootballDataScraper,
        EspnScraper,
        TheSportsDbScraper,
        OpenLigaDbScraper,
    )
}
