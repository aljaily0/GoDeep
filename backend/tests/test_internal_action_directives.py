from app.api import _parse_action_directive


def test_explicit_create_directive_is_parsed():
    parsed = _parse_action_directive("ACTION: create_customer\nNAME: Example\nEMAIL: a@example.com")
    assert parsed == {"ACTION": "create_customer", "NAME": "Example", "EMAIL": "a@example.com"}


def test_duplicate_action_fields_are_rejected_as_ambiguous():
    assert _parse_action_directive("ACTION: create_customer\nACTION: create_product\nNAME: Example") is None


def test_unsupported_or_missing_action_is_rejected():
    assert _parse_action_directive("NAME: Example") is None
    assert _parse_action_directive("ACTION: delete_customer\nNAME: Example") is None


def test_field_names_are_case_insensitive_but_values_are_preserved():
    parsed = _parse_action_directive("action: create_project\nname: My Project")
    assert parsed == {"ACTION": "create_project", "NAME": "My Project"}


def test_oversized_directive_payload_is_rejected():
    assert _parse_action_directive("ACTION: create_customer\nNAME: " + "x" * 201) is None
    assert _parse_action_directive("x" * 16001) is None


def test_oversized_description_is_rejected_before_execution():
    directive = "ACTION: create_project\nNAME: Example\nDESCRIPTION: " + "x" * 4001
    assert _parse_action_directive(directive) is None
