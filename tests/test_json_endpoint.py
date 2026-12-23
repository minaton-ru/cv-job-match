import pytest
from pydantic import ValidationError

from cv_job_match.adapters.json_endpoint import (
    JsonEndpointAdapter,
    JsonListOptions,
    fill_vacancy_id_in_json,
)
from cv_job_match.sources import SourceConfig
from tests.fakes import FakeHttpClient, build_json_response

LIST_URL = "https://alpha.example/jobs"


@pytest.mark.parametrize("value", ["true", 1, None])
def test_list_retry_option_requires_boolean(value: object) -> None:
    with pytest.raises(ValidationError, match="retry_connect_errors"):
        JsonListOptions.model_validate(
            {"url": LIST_URL, "items_path": "", "id_field": "id", "retry_connect_errors": value}
        )


async def test_list_retries_apply_only_to_pages_of_configured_source() -> None:
    source = {
        "company": "Alpha",
        "technique": "json_endpoint",
        "detail": {"url": LIST_URL + "/{id}", "description_fields": ["text"]},
    }
    options = {"url": LIST_URL, "items_path": "", "id_field": "id"}
    paginated = {
        **options,
        "pagination": {"style": "page", "param": "page"},
        "retry_connect_errors": True,
    }
    enabled = SourceConfig.model_validate({**source, "id": "first", "list": paginated})
    default = SourceConfig.model_validate({**source, "id": "second", "list": options})
    http = FakeHttpClient(
        {
            LIST_URL: [
                build_json_response([{"id": "1"}]),
                build_json_response([]),
                build_json_response([]),
            ],
            LIST_URL + "/1": build_json_response({"text": "Role"}),
        }
    )
    adapter = JsonEndpointAdapter(http)

    vacancies = await adapter.fetch_listed_vacancies(enabled)
    await adapter.fetch_vacancy_description(enabled, vacancies[0])
    await adapter.fetch_listed_vacancies(default)

    assert [(r.url, r.params, r.retry_connect_errors) for r in http.requests] == [
        (LIST_URL, {"page": "1"}, True),
        (LIST_URL, {"page": "2"}, True),
        (LIST_URL + "/1", {}, False),
        (LIST_URL, {}, False),
    ]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (
            {"job": {"ref": "{id}"}, "ids": ["{id}", "x-{id}"]},
            {"job": {"ref": "41"}, "ids": ["41", "x-41"]},
        ),
        ({"page": 1, "flag": True, "none": None}, {"page": 1, "flag": True, "none": None}),
        ({}, {}),
        ("no placeholder", "no placeholder"),
        ("", ""),
    ],
    ids=["nested", "non-text-untouched", "empty-dict", "plain-text", "empty-text"],
)
def test_fill_vacancy_id_in_json(value: object, expected: object) -> None:
    assert fill_vacancy_id_in_json(value, "41") == expected
