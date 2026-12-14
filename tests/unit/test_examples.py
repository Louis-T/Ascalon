"""The examples of the API documentation must be there, and be accepted."""

from typing import get_type_hints

import pytest
from fastapi.routing import APIRoute
from pydantic import TypeAdapter

from ascalon.api import router

WITH_BODY = [
    route for route in router.routes if isinstance(route, APIRoute) and route.body_field is not None
]


@pytest.mark.parametrize("route", WITH_BODY, ids=lambda route: route.name)
def test_every_body_has_valid_examples(route):
    examples = route.body_field.field_info.openapi_examples
    assert examples
    body = TypeAdapter(get_type_hints(route.endpoint)["body"])
    for example in examples.values():
        assert example["summary"]
        body.validate_python(example["value"])
