"""Diagnostic projection must not mistake syntactically safe text for safe data."""
import pytest

from lib.gap_notifications.delivery_diagnostics import (
    ERROR_CODES, VALIDATION_FIELDS, validation_details,
)


def test_validation_details_are_allowlisted_sorted_and_deduplicated():
    assert validation_details(
        ['summary', 'components', 'components', 'customfield_999', 'SECRET_FIELD'],
        ['BAD_INPUT', 'SECRET_TOKEN', 'VALIDATION_ERROR', 'response body'],
    ) == (('components', 'summary'), ('BAD_INPUT', 'VALIDATION_ERROR'))


def test_validation_details_are_bounded():
    fields, codes = validation_details(sorted(VALIDATION_FIELDS), sorted(ERROR_CODES))
    assert len(fields) == len(codes) == 8
    assert validation_details(['SECRET'] * 100 + ['components'], []) == ((), ())


@pytest.mark.parametrize('value', [None, 'components', {'components': 'SECRET'}, 400, [None, {}, []]])
def test_validation_details_reject_malformed_values(value):
    assert validation_details(value, value) == ((), ())
