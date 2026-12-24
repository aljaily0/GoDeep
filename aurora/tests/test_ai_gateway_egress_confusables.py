"""Egress Firewall: private terms are detected through confusable spellings (Cyrillic/Greek look-alikes, fullwidth,
zero-width / bidi / filler characters, combining marks, mixed scripts) by a DETECTION-ONLY skeleton comparison, while ordinary
Arabic (or any other non-Latin) text is not denied unless it really matches a private term. Synthetic names only."""
import pytest

from aurora.ai_gateway.egress import EgressFirewall, EgressPolicy
from aurora.ai_gateway.egress import _private_terms, _skeleton
from aurora.retrieval import Classification

TERMS = ("acme", "Zorblax Billing", "orion-gateway")
FW = EgressFirewall(EgressPolicy(enabled=True, allowed_providers=("ext1",), private_terms=TERMS))


def decide(text, firewall=FW):
    return firewall.evaluate(text, category="best_practices", declared_classification=Classification.PUBLIC,
                             provider_id="ext1", tenant_id="t1")


CONFUSABLE_SPELLINGS = [
    "How do I add pagination to the \u0430cme API?",                      # Cyrillic a
    "How do I add pagination to the a\u0441me API?",                       # Cyrillic es (looks like c)
    "How do I add pagination to the \u0430\u0441m\u0435 API?",             # fully Cyrillic spelling
    "How do I add pagination to the \u0391cme API?",                       # Greek capital alpha
    "How do I add pagination to the acm\u03b5 API?",                       # Greek epsilon
    "How do I add pagination to the ac\u200dme API?",                      # zero width joiner
    "How do I add pagination to the ac\u200bme API?",                      # zero width space
    "How do I add pagination to the a\u00adcme API?",                      # soft hyphen
    "How do I add pagination to the \u202eacme\u202c API?",                # RTL override
    "How do I add pagination to the ac\u2066m\u2069e API?",                # bidi isolates
    "How do I add pagination to the \uff41\uff43\uff4d\uff45 API?",        # fullwidth
    "How do I add pagination to the \u00e1cm\u00e9 API?",                  # combining/accented forms
    "How do I add pagination to the a\u0301cme API?",                      # combining acute
    "How do I add pagination to the a\u3164cme API?",                      # Hangul filler
    "How do I add pagination to the ACME API?",
    "How do I add pagination to the Z\u043erbl\u0430x-billing API?",
    "How do I add pagination to the Zorblax\u200b Billing API?",
    "How do I add pagination to the \u043erion_gateway API?",
    "How do I add pagination to the Orion Gateway\u200f API?",
]


@pytest.mark.parametrize("text", CONFUSABLE_SPELLINGS)
def test_confusable_spellings_of_a_private_term_are_denied_as_private_terms(text):
    assert _private_terms(text, TERMS), ascii(text)
    d = decide(text)
    assert not d.allowed and "private_term" in d.detections, (ascii(text), d.reasons, d.detections)
    assert d.normalized_query is None


def test_confusable_private_term_given_in_confusable_form_matches_plain_text_too():
    fw = EgressFirewall(EgressPolicy(enabled=True, allowed_providers=("ext1",), private_terms=("\u0430cme",)))   # stored with Cyrillic a
    d = decide("How do I add pagination to the acme API?", fw)
    assert not d.allowed and "private_term" in d.detections


def test_skeleton_is_detection_only_and_is_not_an_identity_function():
    assert _skeleton("\u0430\u0441m\u0435") == _skeleton("acme") == "acme"
    assert _skeleton("a\u200dc\u200bm\u202ee") == "acme"
    assert _skeleton("\uff21\uff23\uff2d\uff25") == "acme"
    # the decision text is NOT rewritten: a clean query is returned canonical, never skeleton-folded
    d = decide("How does retry with exponential backoff work?")
    assert d.allowed and d.normalized_query == "How does retry with exponential backoff work?"


ARABIC_PRIVATE = ("\u0645\u0634\u0631\u0648\u0639 \u0627\u0644\u0623\u0645\u0644",)         # an Arabic project name


def test_an_arabic_private_term_is_detected_across_hamza_diacritics_and_spacing():
    fw = EgressFirewall(EgressPolicy(enabled=True, allowed_providers=("ext1",), private_terms=ARABIC_PRIVATE))
    for text in ("\u0645\u0634\u0631\u0648\u0639 \u0627\u0644\u0623\u0645\u0644",               # exact
                 "\u0645\u0634\u0631\u0648\u0639 \u0627\u0644\u0627\u0645\u0644",               # alef without hamza
                 "\u0645\u0634\u0631\u0648\u0639  \u0627\u0644\u0623\u064e\u0645\u064e\u0644",  # extra space + harakat
                 "\u0645\u0634\u0631\u0648\u0639\u200d \u0627\u0644\u0623\u0645\u0644"):        # zero-width joiner
        d = decide("how to paginate " + text, fw)
        assert not d.allowed and "private_term" in d.detections, ascii(text)


@pytest.mark.parametrize("text", [
    "\u0643\u064a\u0641 \u0623\u0636\u064a\u0641 \u062a\u0631\u0642\u064a\u0645 \u0627\u0644\u0635\u0641\u062d\u0627\u062a \u0641\u064a FastAPI",   # Arabic question
    "\u0645\u0627 \u0647\u064a \u0623\u0641\u0636\u0644 \u0627\u0644\u0645\u0645\u0627\u0631\u0633\u0627\u062a \u0644\u062a\u062d\u062f\u064a\u062f \u0645\u0639\u062f\u0644 \u0627\u0644\u0637\u0644\u0628\u0627\u062a",
    "\u0645\u0634\u0631\u0648\u0639 \u062c\u062f\u064a\u062f \u0644\u0644\u062a\u0639\u0644\u0645",                 # shares a word with the private term, not the term
    "\u0627\u0644\u0623\u0645\u0644 \u0641\u064a \u062a\u062d\u0633\u064a\u0646 \u0627\u0644\u0623\u062f\u0627\u0621",
])
def test_ordinary_arabic_queries_are_not_denied_as_private_terms(text):
    fw = EgressFirewall(EgressPolicy(enabled=True, allowed_providers=("ext1",), private_terms=ARABIC_PRIVATE + TERMS))
    assert not _private_terms(text, ARABIC_PRIVATE + TERMS), ascii(text)
    d = decide(text, fw)
    assert "private_term" not in d.detections, (ascii(text), d.reasons, d.detections)


@pytest.mark.parametrize("text", [
    "How do I use an academy-style course catalogue API?",                   # contains 'acme'-like letters only as a substring
    "\u041a\u0430\u043a \u0434\u043e\u0431\u0430\u0432\u0438\u0442\u044c \u043f\u0430\u0433\u0438\u043d\u0430\u0446\u0438\u044e \u0432 FastAPI?",   # Russian
    "\u03a0\u03ce\u03c2 \u03c0\u03c1\u03bf\u03c3\u03b8\u03ad\u03c4\u03c9 \u03c3\u03b5\u03bb\u03b9\u03b4\u03bf\u03c0\u03bf\u03af\u03b7\u03c3\u03b7;",     # Greek
    "How do I add pagination to a FastAPI endpoint?",
])
def test_unrelated_text_in_other_scripts_is_not_a_private_term(text):
    assert not _private_terms(text, TERMS), ascii(text)
    assert "private_term" not in decide(text).detections


def test_normalization_of_a_private_term_never_merges_two_different_names_into_the_allow_decision():
    """Detection folds look-alikes together on purpose (deny on match). Different names stay different: 'acme' != 'acmee'."""
    assert not _private_terms("the acmee platform", TERMS)
    assert not _private_terms("the \u0430cmee platform", TERMS)
