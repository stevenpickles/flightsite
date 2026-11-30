"""The ``history`` section: ADR-0020's read-statement budget (slice 122)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError

from flightsite.app import create_app
from flightsite.config import HistorySettings, Settings


@pytest.fixture
def client(isolated_data_dir: Path) -> Iterator[TestClient]:
    with TestClient(create_app(isolated_data_dir)) as test_client:
        yield test_client


def test_the_default_budget_is_ten_seconds() -> None:
    assert Settings().history.query_budget_s == 10.0


@pytest.mark.parametrize("value", [1, 1.0, 10.5, 120, 120.0])
def test_a_budget_inside_the_range_is_accepted(value: float) -> None:
    assert HistorySettings(query_budget_s=value).query_budget_s == float(value)


@pytest.mark.parametrize("value", [0, 0.5, 0.999, 120.001, 600, -1, "slow", None])
def test_a_budget_outside_the_range_is_rejected(value: object) -> None:
    with pytest.raises(ValidationError):
        HistorySettings(query_budget_s=value)  # type: ignore[arg-type]


def test_an_unknown_key_in_the_section_is_rejected() -> None:
    with pytest.raises(ValidationError):
        HistorySettings(query_budget=5)  # type: ignore[call-arg]


def test_get_config_publishes_the_section(client: TestClient) -> None:
    body = client.get("/api/internal/config").json()

    assert body["config"]["history"] == {"query_budget_s": 10.0}


def test_put_config_round_trips_the_budget(client: TestClient, isolated_data_dir: Path) -> None:
    response = client.put("/api/internal/config", json={"history": {"query_budget_s": 25}})

    assert response.status_code == 200, response.text
    assert response.json()["config"]["history"] == {"query_budget_s": 25.0}
    assert client.get("/api/internal/config").json()["config"]["history"] == {
        "query_budget_s": 25.0
    }
    on_disk = yaml.safe_load((isolated_data_dir / "config.yaml").read_text(encoding="utf-8"))
    assert on_disk["history"] == {"query_budget_s": 25.0}
    # Applied to the running app at once: no restart.
    assert client.app.state.settings.history.query_budget_s == 25.0  # type: ignore[attr-defined]


@pytest.mark.parametrize("value", [0.5, 121, "fast"])
def test_put_config_rejects_a_budget_out_of_range_and_writes_nothing(
    client: TestClient, isolated_data_dir: Path, value: object
) -> None:
    response = client.put("/api/internal/config", json={"history": {"query_budget_s": value}})

    assert response.status_code == 422
    assert client.get("/api/internal/config").json()["config"]["history"] == {
        "query_budget_s": 10.0
    }
    assert not (isolated_data_dir / "config.yaml").exists() or "history" not in (
        yaml.safe_load((isolated_data_dir / "config.yaml").read_text(encoding="utf-8")) or {}
    )
