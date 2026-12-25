"""The non-admin settings gate is an allow-list (enhancedchannelmanager-phnto).

It used to be a deny-list: a non-admin could change every ``SettingsRequest``
field that ``_ADMIN_ONLY_SETTINGS_FIELDS`` / ``_ADMIN_ONLY_PROTECTED_FIELDS``
did not name, so a new install-wide setting was writable by any user until
someone remembered to list it. Now a non-admin may change only the fields in
``_NON_ADMIN_SETTINGS_FIELDS``, and every field must be classified.

Bead 69z37 emptied the allow-list (every setting is install-wide) and moved
its former members to ``_ADMIN_ONLY_OPERATIONAL_FIELDS``. Classification is
still enforced, so a new field cannot become writable to a non-admin by
omission.

The gate is driven directly, field by field, with a request that echoes the
stored values and changes exactly one field.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from routers import settings as settings_mod

FIELDS = set(settings_mod.SettingsRequest.model_fields)
ALLOWED = set(settings_mod._NON_ADMIN_SETTINGS_FIELDS)
ADMIN = set(settings_mod._ADMIN_ONLY_SETTINGS_FIELDS)
PROTECTED = set(settings_mod._ADMIN_ONLY_PROTECTED_FIELDS)
OPERATIONAL = set(settings_mod._ADMIN_ONLY_OPERATIONAL_FIELDS)
LISTS = {"allow-list": ALLOWED, "admin-only": ADMIN, "protected": PROTECTED, "operational": OPERATIONAL}
CHANGED = "phnto-changed-value"


def _stored(field: str):
    if field == "normalization_settings":
        # Stored as two attributes under other names (see ``_current``).
        return settings_mod.NormalizationSettings(disabledBuiltinTags=[], customTags=[])
    return "stored-" + field


def _changed(field: str):
    if field == "normalization_settings":
        return settings_mod.NormalizationSettings(disabledBuiltinTags=["country:US"])
    return CHANGED


def _current() -> SimpleNamespace:
    attrs = {
        settings_mod._ADMIN_ONLY_SETTINGS_FIELDS.get(f, f): _stored(f)
        for f in FIELDS
        if f != "normalization_settings"
    }
    attrs.update(disabled_builtin_tags=[], custom_normalization_tags=[])
    return SimpleNamespace(**attrs)


def _request(model=settings_mod.SettingsRequest, **changes):
    """Echo every stored value (secrets omitted, as the UI sends them), then apply ``changes``."""
    values = {
        f: ("" if f in PROTECTED else _stored(f)) for f in model.model_fields
    }
    values.update(changes)
    return model.model_construct(**values)


def _gate(request, *, is_admin: bool = False) -> None:
    settings_mod._assert_admin_for_changed_fields(request, _current(), is_admin)


def test_every_field_is_classified_exactly_once():
    """Fails when a SettingsRequest field is added without being classified."""
    unclassified = FIELDS - ALLOWED - ADMIN - PROTECTED - OPERATIONAL
    assert not unclassified, (
        "classify these SettingsRequest fields as non-admin, admin-only, "
        "operational or protected in routers/settings.py: %s" % sorted(unclassified)
    )
    names = sorted(LISTS)
    for i, first in enumerate(names):
        for second in names[i + 1:]:
            overlap = LISTS[first] & LISTS[second]
            assert not overlap, (first, second, sorted(overlap))


def test_no_list_names_a_field_that_does_not_exist():
    named = ALLOWED | ADMIN | PROTECTED | OPERATIONAL
    assert not named - FIELDS, sorted(named - FIELDS)


def test_an_echo_of_the_stored_values_passes():
    _gate(_request())


def test_a_field_added_to_the_allow_list_becomes_writable(monkeypatch):
    """The allow-list is empty today, but the mechanism still works."""
    monkeypatch.setattr(settings_mod, "_NON_ADMIN_SETTINGS_FIELDS", frozenset({"theme"}))
    _gate(_request(theme=CHANGED))


@pytest.mark.parametrize("field", sorted(ADMIN | PROTECTED | OPERATIONAL))
def test_a_non_admin_may_not_change_any_other_field(field):
    with pytest.raises(HTTPException) as info:
        _gate(_request(**{field: _changed(field)}))
    assert info.value.status_code == 403


@pytest.mark.parametrize("field", sorted(ADMIN | PROTECTED | OPERATIONAL))
def test_an_admin_may_change_any_field(field):
    _gate(_request(**{field: _changed(field)}), is_admin=True)


def test_an_unclassified_field_is_refused_to_a_non_admin():
    """Default deny: a field on no list is admin-only until someone decides otherwise."""

    class _WithNewField(settings_mod.SettingsRequest):
        phnto_new_install_wide_knob: str = ""

    with pytest.raises(HTTPException) as info:
        _gate(_request(_WithNewField, phnto_new_install_wide_knob=CHANGED))
    assert info.value.status_code == 403
    # Echoing it unchanged is still fine.
    _gate(_request(_WithNewField, phnto_new_install_wide_knob=None))


def test_removing_a_field_from_the_allow_list_refuses_it(monkeypatch):
    monkeypatch.setattr(settings_mod, "_NON_ADMIN_SETTINGS_FIELDS", frozenset({"theme", "date_format"}))
    _gate(_request(theme=CHANGED))
    monkeypatch.setattr(settings_mod, "_NON_ADMIN_SETTINGS_FIELDS", frozenset({"date_format"}))
    with pytest.raises(HTTPException) as info:
        _gate(_request(theme=CHANGED))
    assert info.value.status_code == 403
