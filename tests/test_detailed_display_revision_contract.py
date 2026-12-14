"""The detailed plan and the investor display owner share one strict revision set."""
from pydantic import TypeAdapter, ValidationError
import pytest

from app.services.detailed_stock_message_v2 import DetailedStockMessagePlanV2
from app.services.investor_display import (
    INVESTOR_DISPLAY_REVISIONS, METHOD_REVIEW_DISPLAY_REVISION,
)


@pytest.mark.parametrize("revision", [None, *INVESTOR_DISPLAY_REVISIONS])
def test_detailed_display_revision_admits_every_owner_revision(revision):
    field = DetailedStockMessagePlanV2.model_fields["display_revision"]
    assert TypeAdapter(field.annotation).validate_python(revision) == revision


@pytest.mark.parametrize("revision", ["unknown-display-revision", "", METHOD_REVIEW_DISPLAY_REVISION + "-typo", 1])
def test_detailed_display_revision_stays_strict(revision):
    field = DetailedStockMessagePlanV2.model_fields["display_revision"]
    with pytest.raises(ValidationError):
        TypeAdapter(field.annotation).validate_python(revision)


def test_detailed_display_revision_schema_matches_owner():
    field = DetailedStockMessagePlanV2.model_fields["display_revision"]
    schema = TypeAdapter(field.annotation).json_schema()
    assert any(tuple(option.get("enum", ())) == INVESTOR_DISPLAY_REVISIONS
               for option in schema["anyOf"])
    assert field.default is None
