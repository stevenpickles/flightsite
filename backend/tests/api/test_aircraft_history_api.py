"""``GET /api/v1/aircraft`` and ``GET /api/v1/aircraft/{icao}`` — ``docs/API.md`` §3.5.

Pagination/sorting/envelope per §2.4, the documented sort keys and filters,
the SPEC §53 lifetime block, provenance (§2.6), the 404 shape (§2.5) and the
``{icao}`` path validator (§2.9).
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient

from flightsite.api.schemas import AircraftDetail, AircraftHistoryRow
from flightsite.db import engine as db_engine
from flightsite.db.clock import utc_now_ms
from flightsite.metadata.repository import MetadataRepository, TypeCount

from ..live.conftest import make_update
from .aircraft_history_fixtures import SeedAircraft, seed_aircraft, seed_operator_groups
from .conftest import LiveApp
from .sighting_fixtures import SeedSighting, seed_sightings

BASE_MS = 1_756_000_000_000
DAY_MS = 86_400_000
MINUTE_MS = 60_000


def icaos(body: dict[str, Any]) -> list[str]:
    return [item["icao"] for item in body["items"]]


async def seed(
    live_app: LiveApp, *rows: SeedAircraft, groups: list[tuple[str, str]] | None = None
) -> None:
    group_ids = await seed_operator_groups(live_app.app.state.database, groups or [])
    await seed_aircraft(live_app.app.state.database, rows, group_ids=group_ids)


# ------------------------------------------------------------------ envelope


async def test_an_empty_history_is_an_empty_list_not_an_error(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    response = await rest.get("/api/v1/aircraft")

    assert response.status_code == 200
    assert response.json() == {"items": [], "total": 0, "limit": 50, "offset": 0}


async def test_default_sort_is_last_seen_descending(live_app: LiveApp, rest: AsyncClient) -> None:
    await seed(
        live_app,
        SeedAircraft(icao24="aaaaaa", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS),
        SeedAircraft(icao24="bbbbbb", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS + DAY_MS),
        SeedAircraft(icao24="cccccc", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS - DAY_MS),
    )

    body = (await rest.get("/api/v1/aircraft")).json()

    assert icaos(body) == ["bbbbbb", "aaaaaa", "cccccc"]


async def test_limit_and_offset_page_through_the_result(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    await seed(
        live_app,
        *(
            SeedAircraft(icao24=f"{index:06x}", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS)
            for index in range(5)
        ),
    )

    page = (await rest.get("/api/v1/aircraft?sort=icao&order=asc&limit=2&offset=2")).json()

    assert icaos(page) == ["000002", "000003"]
    assert page["total"] == 5
    assert page["limit"] == 2
    assert page["offset"] == 2


@pytest.mark.parametrize("limit", [0, 501])
async def test_limit_out_of_bounds_is_a_validation_error(
    live_app: LiveApp, rest: AsyncClient, limit: int
) -> None:
    response = await rest.get(f"/api/v1/aircraft?limit={limit}")

    assert response.status_code == 422


async def test_negative_offset_is_a_validation_error(live_app: LiveApp, rest: AsyncClient) -> None:
    response = await rest.get("/api/v1/aircraft?offset=-1")

    assert response.status_code == 422


async def test_an_unrecognized_sort_key_is_a_validation_error(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    response = await rest.get("/api/v1/aircraft?sort=altitude_ft")

    assert response.status_code == 422


# ---------------------------------------------------------------------- sort


@pytest.mark.parametrize(
    ("sort", "expected"),
    [
        ("icao", ["111111", "222222", "333333"]),
        ("registration", ["333333", "111111", "222222"]),  # N1, N2, N3
        ("type", ["222222", "333333", "111111"]),  # A320, B738, C172
        ("operator", ["111111", "333333", "222222"]),  # Alpha, Beta, Charlie
        ("first_seen", ["222222", "111111", "333333"]),
        ("sighting_count", ["222222", "111111", "333333"]),
        ("closest_approach_nm", ["222222", "333333", "111111"]),
        ("max_range_nm", ["222222", "333333", "111111"]),
    ],
)
async def test_ascending_sort_orders_by_the_documented_column(
    live_app: LiveApp, rest: AsyncClient, sort: str, expected: list[str]
) -> None:
    await seed(
        live_app,
        SeedAircraft(
            icao24="111111",
            first_seen_ms=BASE_MS + DAY_MS,
            last_seen_ms=BASE_MS,
            sighting_count=5,
            closest_approach_nm=3.0,
            max_range_nm=200.0,
            registration="N2ABC",
            type_code="C172",
            operator_name="Alpha Airlines",
        ),
        SeedAircraft(
            icao24="222222",
            first_seen_ms=BASE_MS,
            last_seen_ms=BASE_MS,
            sighting_count=1,
            closest_approach_nm=1.0,
            max_range_nm=50.0,
            registration="N3XYZ",
            type_code="A320",
            operator_name="Charlie Charters",
        ),
        SeedAircraft(
            icao24="333333",
            first_seen_ms=BASE_MS + 2 * DAY_MS,
            last_seen_ms=BASE_MS,
            sighting_count=9,
            closest_approach_nm=2.0,
            max_range_nm=150.0,
            registration="N1AAA",
            type_code="B738",
            operator_name="Beta Jets",
        ),
    )

    body = (await rest.get(f"/api/v1/aircraft?sort={sort}&order=asc")).json()

    assert icaos(body) == expected


async def test_descending_order_reverses_the_same_key(live_app: LiveApp, rest: AsyncClient) -> None:
    await seed(
        live_app,
        SeedAircraft(
            icao24="111111", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS, sighting_count=1
        ),
        SeedAircraft(
            icao24="222222", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS, sighting_count=9
        ),
    )

    body = (await rest.get("/api/v1/aircraft?sort=sighting_count&order=desc")).json()

    assert icaos(body) == ["222222", "111111"]


async def test_a_classification_sort_places_never_classified_aircraft_together(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    await seed(
        live_app,
        # Neither has any classification claim, so neither gets a row in
        # `aircraft_classification` at all (`_classification_populated`) —
        # the LEFT JOIN reads `mission_category` as SQL NULL for both.
        SeedAircraft(icao24="aaaaaa", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS),
        SeedAircraft(icao24="bbbbbb", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS),
        SeedAircraft(
            icao24="cccccc",
            first_seen_ms=BASE_MS,
            last_seen_ms=BASE_MS,
            military=True,
            mission_category="military",
        ),
    )

    body = (await rest.get("/api/v1/aircraft?sort=classification&order=asc")).json()

    # The one classified row sorts first; both unclassified rows land after
    # it, together, tied and broken by the icao tiebreaker. "Unclassified" is
    # the absence of an answer, not an answer that sorts before "military".
    assert icaos(body) == ["cccccc", "aaaaaa", "bbbbbb"]
    unclassified = {item["icao"]: item["classification"] for item in body["items"][1:]}
    assert unclassified == {"aaaaaa": None, "bbbbbb": None}


# ----------------------------------------------------------------- null sorts


#: Three airframes covering every §3.5 sort key at once: ``aaaaaa`` holds the
#: low end of each, ``bbbbbb`` the high end, and ``cccccc`` has *none* of the
#: nullable values — no metadata row and no classification row at all, so the
#: LEFT JOINs read those columns as SQL NULL — while sitting in the *middle*
#: of every non-nullable one. That middle placement is what makes "last" a
#: real assertion: a row that sorted last on ``first_seen`` by holding the
#: largest value would prove nothing about nulls.
_NULL_SORT_FIXTURE = (
    SeedAircraft(
        icao24="aaaaaa",
        first_seen_ms=BASE_MS,
        last_seen_ms=BASE_MS,
        sighting_count=1,
        closest_approach_nm=1.0,
        max_range_nm=50.0,
        registration="N1AAA",
        type_code="A320",
        operator_name="Alpha Airlines",
        military=True,
        mission_category="military",
    ),
    SeedAircraft(
        icao24="bbbbbb",
        first_seen_ms=BASE_MS + 2 * DAY_MS,
        last_seen_ms=BASE_MS + 2 * DAY_MS,
        sighting_count=9,
        closest_approach_nm=9.0,
        max_range_nm=900.0,
        registration="N9ZZZ",
        type_code="Z999",
        operator_name="Zulu Charters",
        government=True,
        mission_category="government",
    ),
    SeedAircraft(
        icao24="cccccc",
        first_seen_ms=BASE_MS + DAY_MS,
        last_seen_ms=BASE_MS + DAY_MS,
        sighting_count=5,
    ),
)

#: Every §3.5 sort key, in both directions, with the order each one must
#: produce over :data:`_NULL_SORT_FIXTURE`. The six nullable keys end in
#: ``cccccc`` *whichever way they are read*; the four non-nullable ones
#: (``icao``, ``first_seen``, ``last_seen``, ``sighting_count``) keep it in
#: the middle, which is the check that nulls-last did not disturb them.
_SORT_EXPECTATIONS: list[tuple[str, str, list[str]]] = [
    ("icao", "asc", ["aaaaaa", "bbbbbb", "cccccc"]),
    ("icao", "desc", ["cccccc", "bbbbbb", "aaaaaa"]),
    ("registration", "asc", ["aaaaaa", "bbbbbb", "cccccc"]),
    ("registration", "desc", ["bbbbbb", "aaaaaa", "cccccc"]),
    ("type", "asc", ["aaaaaa", "bbbbbb", "cccccc"]),
    ("type", "desc", ["bbbbbb", "aaaaaa", "cccccc"]),
    ("operator", "asc", ["aaaaaa", "bbbbbb", "cccccc"]),
    ("operator", "desc", ["bbbbbb", "aaaaaa", "cccccc"]),
    ("classification", "asc", ["bbbbbb", "aaaaaa", "cccccc"]),
    ("classification", "desc", ["aaaaaa", "bbbbbb", "cccccc"]),
    ("first_seen", "asc", ["aaaaaa", "cccccc", "bbbbbb"]),
    ("first_seen", "desc", ["bbbbbb", "cccccc", "aaaaaa"]),
    ("last_seen", "asc", ["aaaaaa", "cccccc", "bbbbbb"]),
    ("last_seen", "desc", ["bbbbbb", "cccccc", "aaaaaa"]),
    ("sighting_count", "asc", ["aaaaaa", "cccccc", "bbbbbb"]),
    ("sighting_count", "desc", ["bbbbbb", "cccccc", "aaaaaa"]),
    ("closest_approach_nm", "asc", ["aaaaaa", "bbbbbb", "cccccc"]),
    ("closest_approach_nm", "desc", ["bbbbbb", "aaaaaa", "cccccc"]),
    ("max_range_nm", "asc", ["aaaaaa", "bbbbbb", "cccccc"]),
    ("max_range_nm", "desc", ["bbbbbb", "aaaaaa", "cccccc"]),
]


@pytest.mark.parametrize(("sort", "order", "expected"), _SORT_EXPECTATIONS)
async def test_every_sort_key_places_unknown_values_last_in_both_directions(
    live_app: LiveApp, rest: AsyncClient, sort: str, order: str, expected: list[str]
) -> None:
    """§2.7 in the ORDER BY: "Unknown" is no answer, not the smallest one.

    SQLite sorts ``NULL`` first on ``ASC``, which made
    ``?sort=closest_approach_nm&order=asc`` — "which aircraft came closest?"
    — answer with the aircraft that have no closest approach at all, ranking
    the genuinely closest one below them.
    """
    await seed(live_app, *_NULL_SORT_FIXTURE)

    body = (await rest.get(f"/api/v1/aircraft?sort={sort}&order={order}")).json()

    assert icaos(body) == expected


@pytest.mark.parametrize("order", ["asc", "desc"])
async def test_the_first_page_of_a_sort_is_never_spent_on_unknowns(
    live_app: LiveApp, rest: AsyncClient, order: str
) -> None:
    """Paging, not only ordering: the answer has to be *reachable*.

    With nulls first, an install whose metadata import has not run yet fills
    page after page with ``Unknown`` before the first real value — so the
    defect was not only that the ranking was wrong but that the right answer
    sat past the end of the page the user was looking at.
    """
    await seed(
        live_app,
        *(
            SeedAircraft(icao24=f"{index:06x}", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS)
            for index in range(5)
        ),
        SeedAircraft(
            icao24="ffffff",
            first_seen_ms=BASE_MS,
            last_seen_ms=BASE_MS,
            closest_approach_nm=0.8,
        ),
    )

    page = (
        await rest.get(f"/api/v1/aircraft?sort=closest_approach_nm&order={order}&limit=1")
    ).json()

    assert icaos(page) == ["ffffff"]
    assert page["items"][0]["closest_approach_nm"] == 0.8


async def test_ties_break_on_icao_ascending_regardless_of_sort_direction(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    await seed(
        live_app,
        SeedAircraft(
            icao24="cccccc", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS, sighting_count=4
        ),
        SeedAircraft(
            icao24="aaaaaa", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS, sighting_count=4
        ),
        SeedAircraft(
            icao24="bbbbbb", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS, sighting_count=4
        ),
    )

    ascending = (await rest.get("/api/v1/aircraft?sort=sighting_count&order=asc")).json()
    descending = (await rest.get("/api/v1/aircraft?sort=sighting_count&order=desc")).json()

    assert icaos(ascending) == ["aaaaaa", "bbbbbb", "cccccc"]
    assert icaos(descending) == ["aaaaaa", "bbbbbb", "cccccc"]


# ------------------------------------------------------------------- filters


async def test_the_classification_filter_matches_mission_category_exactly(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    await seed(
        live_app,
        SeedAircraft(
            icao24="aaaaaa",
            first_seen_ms=BASE_MS,
            last_seen_ms=BASE_MS,
            military=True,
            mission_category="military",
        ),
        SeedAircraft(
            icao24="bbbbbb",
            first_seen_ms=BASE_MS,
            last_seen_ms=BASE_MS,
            mission_category="cargo",
        ),
    )

    body = (await rest.get("/api/v1/aircraft?classification=military")).json()

    assert icaos(body) == ["aaaaaa"]
    assert body["total"] == 1


async def test_the_operator_group_filter_matches_the_curated_slug(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    await seed(
        live_app,
        SeedAircraft(
            icao24="aaaaaa",
            first_seen_ms=BASE_MS,
            last_seen_ms=BASE_MS,
            operator_name="United States Air Force",
            operator_group_slug="us-military",
        ),
        SeedAircraft(
            icao24="bbbbbb",
            first_seen_ms=BASE_MS,
            last_seen_ms=BASE_MS,
            operator_name="Delta Air Lines",
            operator_group_slug="delta",
        ),
        groups=[("us-military", "US Military"), ("delta", "Delta Air Lines")],
    )

    body = (await rest.get("/api/v1/aircraft?operator_group=us-military")).json()

    assert icaos(body) == ["aaaaaa"]
    assert body["items"][0]["operator_group"] == "US Military"


async def test_the_type_filter_normalizes_to_upper_case(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    await seed(
        live_app,
        SeedAircraft(
            icao24="aaaaaa", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS, type_code="B738"
        ),
        SeedAircraft(
            icao24="bbbbbb", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS, type_code="A320"
        ),
    )

    body = (await rest.get("/api/v1/aircraft?type=b738")).json()

    assert icaos(body) == ["aaaaaa"]


# --------------------------------------------------------------------- shape


async def test_the_row_validates_against_the_published_model(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    await seed(
        live_app,
        SeedAircraft(
            icao24="ae1463",
            first_seen_ms=BASE_MS,
            last_seen_ms=BASE_MS + DAY_MS,
            sighting_count=41,
            closest_approach_nm=2.1,
            max_range_nm=141.8,
            registration="N302DN",
            type_code="B738",
            model="Boeing 737-800",
            operator_name="Delta Air Lines",
            operator_group_slug="delta",
            mission_category="commercial_passenger",
        ),
        groups=[("delta", "Delta Air Lines")],
    )

    body = (await rest.get("/api/v1/aircraft")).json()

    row = AircraftHistoryRow.model_validate(body["items"][0])
    assert row.icao == "ae1463"
    assert row.registration == "N302DN"
    assert row.aircraft_type == "B738"
    assert row.operator_group == "Delta Air Lines"
    assert row.classification is not None
    assert row.classification.mission == "commercial_passenger"
    assert row.provenance["registration"] == "mictronics"
    assert row.provenance["operator_group"] == "derived"
    assert row.provenance["classification"] == "heuristic"


async def test_a_law_enforcement_flag_is_the_primary_claim_over_mission(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    # Mirrors `Classification.primary_claim`'s order (military, law
    # enforcement, government, mission): law enforcement outranks a mission
    # claim on the same row.
    await seed(
        live_app,
        SeedAircraft(
            icao24="aaaaaa",
            first_seen_ms=BASE_MS,
            last_seen_ms=BASE_MS,
            law_enforcement=True,
            mission_category="government",
        ),
    )

    body = (await rest.get("/api/v1/aircraft")).json()

    classification = body["items"][0]["classification"]
    assert classification["law_enforcement"] is True
    assert classification["confidence"] == "medium"
    assert body["items"][0]["provenance"]["classification"] == "heuristic"


async def test_a_government_flag_is_the_primary_claim_over_mission(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    await seed(
        live_app,
        SeedAircraft(
            icao24="aaaaaa",
            first_seen_ms=BASE_MS,
            last_seen_ms=BASE_MS,
            government=True,
            mission_category="government",
        ),
    )

    body = (await rest.get("/api/v1/aircraft")).json()

    classification = body["items"][0]["classification"]
    assert classification["government"] is True
    assert classification["confidence"] == "medium"
    assert body["items"][0]["provenance"]["classification"] == "heuristic"


async def test_an_icon_category_alone_is_a_classification_with_no_confidence(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    # A classification can assert only an icon hint — no flag, no mission —
    # in which case there is no claim to attach a confidence or source to.
    await seed(
        live_app,
        SeedAircraft(
            icao24="aaaaaa", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS, icon_category="helicopter"
        ),
    )

    body = (await rest.get("/api/v1/aircraft")).json()

    classification = body["items"][0]["classification"]
    assert classification == {
        "military": False,
        "government": False,
        "law_enforcement": False,
        "mission": "unknown",
        "icon_category": "helicopter",
        "confidence": None,
    }
    assert "classification" not in body["items"][0]["provenance"]


async def test_an_aircraft_with_no_resolved_metadata_reports_unknown_fields(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    # A freshly-sighted airframe: an `aircraft` row exists, but nothing has
    # ever resolved its metadata or classification (§2.7 — null, not a guess).
    await seed(live_app, SeedAircraft(icao24="ffffff", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS))

    body = (await rest.get("/api/v1/aircraft")).json()

    row = body["items"][0]
    assert row["registration"] is None
    assert row["aircraft_type"] is None
    assert row["operator_group"] is None
    assert row["classification"] is None
    assert row["provenance"] == {}


# ---------------------------------------------------------------------- detail


async def test_detail_reports_the_documented_lifetime_block(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    await seed(
        live_app,
        SeedAircraft(
            icao24="ae1463",
            first_seen_ms=BASE_MS,
            last_seen_ms=BASE_MS + DAY_MS,
            sighting_count=41,
            total_observed_ms=51_840_000,
            closest_approach_nm=2.1,
            max_range_nm=141.8,
            lowest_alt_ft=1250,
            highest_alt_ft=41000,
        ),
    )

    body = (await rest.get("/api/v1/aircraft/ae1463")).json()

    detail = AircraftDetail.model_validate(body)
    assert detail.lifetime.sighting_count == 41
    assert detail.lifetime.cumulative_duration_s == 51_840
    assert detail.lifetime.closest_approach_nm == pytest.approx(2.1)
    assert detail.lifetime.max_range_nm == pytest.approx(141.8)
    assert detail.lifetime.lowest_altitude_ft == 1250
    assert detail.lifetime.highest_altitude_ft == 41000
    assert detail.live is False


async def test_cumulative_observed_time_includes_the_sighting_still_running(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    """R2-02 on the airframe: SPEC §53 asks how long this receiver has watched.

    `aircraft.total_observed_ms` is a sum over *closed* sightings — correct
    for the column, because accruing it on each flush of an open sighting
    would double-count at close. Published raw it told the owner of an
    aircraft overhead right now that their cumulative observed time was
    `0s`. The time spent watching plainly includes the part being spent now.
    """
    started_ms = utc_now_ms() - 16 * MINUTE_MS
    await seed_sightings(
        live_app.app.state.database,
        [
            SeedAircraft(
                icao24="ae1463",
                first_seen_ms=BASE_MS,
                last_seen_ms=started_ms,
                sighting_count=2,
                total_observed_ms=600_000,
            )
        ],
        [SeedSighting(icao24="ae1463", started_ms=started_ms)],
    )

    lifetime = (await rest.get("/api/v1/aircraft/ae1463")).json()["lifetime"]

    open_elapsed_s = lifetime["open_sighting_elapsed_s"]
    assert 16 * 60 <= open_elapsed_s < 16 * 60 + 30
    # The closed 600 s, plus what is still accruing — and the running part
    # published on its own, so a client can say how much of the total is
    # still moving rather than inferring it from a number that changes.
    assert lifetime["cumulative_duration_s"] == 600 + open_elapsed_s


async def test_an_airframe_with_nothing_open_reports_only_its_closed_total(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    """`null`, not `0`: "no sighting is open" is not "an open sighting of
    zero length", and §2.7 keeps those two apart everywhere else too."""
    await seed_sightings(
        live_app.app.state.database,
        [
            SeedAircraft(
                icao24="ae1463",
                first_seen_ms=BASE_MS,
                last_seen_ms=BASE_MS + DAY_MS,
                total_observed_ms=600_000,
            )
        ],
        [
            SeedSighting(
                icao24="ae1463",
                started_ms=BASE_MS,
                ended_ms=BASE_MS + 600_000,
                duration_ms=600_000,
            )
        ],
    )

    lifetime = (await rest.get("/api/v1/aircraft/ae1463")).json()["lifetime"]

    assert lifetime["open_sighting_elapsed_s"] is None
    assert lifetime["cumulative_duration_s"] == 600


async def test_detail_reports_manufacture_year_and_owner_with_provenance(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    await seed(
        live_app,
        SeedAircraft(
            icao24="ae1463",
            first_seen_ms=BASE_MS,
            last_seen_ms=BASE_MS,
            manufacture_year=2018,
            owner="Some Owner LLC",
        ),
    )

    body = (await rest.get("/api/v1/aircraft/ae1463")).json()

    assert body["manufacture_year"] == 2018
    assert body["owner"] == "Some Owner LLC"
    assert body["provenance"]["manufacture_year"] == "faa"
    assert body["provenance"]["owner"] == "faa"


async def test_detail_reports_live_true_for_a_currently_live_aircraft(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    await seed(live_app, SeedAircraft(icao24="ae1463", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS))
    live_app.feed(make_update("ae1463"))

    body = (await rest.get("/api/v1/aircraft/ae1463")).json()

    assert body["live"] is True


async def test_detail_404s_for_an_address_this_receiver_has_never_sighted(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    response = await rest.get("/api/v1/aircraft/aaaaaa")

    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "not_found"
    assert "aaaaaa" in body["error"]["message"]


@pytest.mark.parametrize("icao", ["AE1463", "ae146", "ae1463z", "not-hex"])
async def test_detail_rejects_a_malformed_icao_per_the_29_validator(
    live_app: LiveApp, rest: AsyncClient, icao: str
) -> None:
    response = await rest.get(f"/api/v1/aircraft/{icao}")

    assert response.status_code == 422


async def test_the_reserved_current_segment_never_reaches_the_detail_route(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    # `current` fails the §2.9 icao pattern, so `/aircraft/current` can only
    # ever match the dedicated live-picture route, never the detail one.
    response = await rest.get("/api/v1/aircraft/current")

    assert response.status_code == 200
    assert "error" not in response.json()


# ------------------------------------------------------- emitter category


async def test_the_list_and_detail_carry_the_last_emitter_category(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    """Slice 086: the airframe's last transmitted category (rev 0019)."""
    await seed(
        live_app,
        SeedAircraft(
            icao24="ae1463", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS, emitter_category="A7"
        ),
        SeedAircraft(icao24="bbbbbb", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS - DAY_MS),
    )

    listed = {item["icao"]: item for item in (await rest.get("/api/v1/aircraft")).json()["items"]}
    detail = (await rest.get("/api/v1/aircraft/ae1463")).json()

    assert listed["ae1463"]["emitter_category"] == "A7"
    assert listed["bbbbbb"]["emitter_category"] is None
    assert detail["emitter_category"] == "A7"
    AircraftDetail.model_validate(detail)
    AircraftHistoryRow.model_validate(listed["ae1463"])
    # Decoder-reported, so there is nothing to attribute.
    assert "emitter_category" not in detail["provenance"]


# ---------------------------------------------------------- type count (#380)


async def test_a_type_first_heard_since_the_load_reads_null_then_its_count(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    """Issue #380: the metadata cache loaded its per-type map at start, before
    this airframe (of a type nobody here had heard) was recorded. The detail
    resolves the count when asked: ``null`` (unknown, never a false ``0``)
    until the background re-read the request started lands, then a count
    that includes the airframe. No ``rare_type`` rule exists and the alert
    engine is paused, so the re-read can only have come from the request."""
    cache = live_app.app.state.metadata.cache
    assert cache.type_count("C172") == 0  # the map predates the airframe
    await seed(
        live_app,
        SeedAircraft(
            icao24="ae1463", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS, type_code="C172"
        ),
    )

    first = (await rest.get("/api/v1/aircraft/ae1463")).json()
    assert first["aircraft_type"] == "C172"
    assert first["type_count"] is None
    AircraftDetail.model_validate(first)

    await cache.wait_idle()
    second = (await rest.get("/api/v1/aircraft/ae1463")).json()
    assert second["type_count"] == 1

    await seed(
        live_app,
        SeedAircraft(
            icao24="bbbbbb", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS, type_code="C172"
        ),
    )
    # The first airframe is still covered by the map; the second is not yet.
    assert (await rest.get("/api/v1/aircraft/ae1463")).json()["type_count"] == 1
    assert (await rest.get("/api/v1/aircraft/bbbbbb")).json()["type_count"] is None
    await cache.wait_idle()
    assert (await rest.get("/api/v1/aircraft/bbbbbb")).json()["type_count"] == 2
    assert (await rest.get("/api/v1/aircraft/ae1463")).json()["type_count"] == 2


async def test_an_airframe_with_no_known_type_has_a_null_type_count(
    live_app: LiveApp, rest: AsyncClient
) -> None:
    await seed(live_app, SeedAircraft(icao24="ae1463", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS))

    body = (await rest.get("/api/v1/aircraft/ae1463")).json()

    assert body["aircraft_type"] is None
    assert body["type_count"] is None


async def test_a_re_read_started_by_a_detail_request_runs_without_its_read_bound(
    live_app: LiveApp, rest: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request runs inside ``bounded_read_checkout``; the cache's background
    re-read it starts must not inherit that bound (``db/engine.py``,
    ``api/read_pool.py``), or a saturated pool would fail it with
    ``ReadPoolExhausted`` instead of letting it wait like any background read."""
    seen: list[float | None] = []
    original = MetadataRepository.load_type_count

    async def spy(self: MetadataRepository, type_code: str) -> TypeCount | None:
        seen.append(db_engine._checkout_timeout_s.get())
        return await original(self, type_code)

    monkeypatch.setattr(MetadataRepository, "load_type_count", spy)
    await seed(
        live_app,
        SeedAircraft(
            icao24="ae1463", first_seen_ms=BASE_MS, last_seen_ms=BASE_MS, type_code="C172"
        ),
    )

    assert (await rest.get("/api/v1/aircraft/ae1463")).json()["type_count"] is None
    await live_app.app.state.metadata.cache.wait_idle()

    assert seen == [None]
    assert (await rest.get("/api/v1/aircraft/ae1463")).json()["type_count"] == 1
