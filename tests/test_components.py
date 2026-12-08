"""Tests for section extraction."""

from __future__ import annotations

from stripe_fee_crawler.components import extract_sections, split_section_body_into_entries
from stripe_fee_crawler.extract import extract_pricing_entries


def test_extract_sections_main_pricing(de_pricing_html: str) -> None:
    sections = extract_sections(de_pricing_html, "https://stripe.com/en-de/pricing", page_kind="pricing")
    headings = [s.heading for s in sections if s.heading]
    assert "Payments" in headings
    assert "Terminal" in headings
    assert "Disputes" in headings


def test_extract_sections_local_payment_methods(de_lpm_html: str) -> None:
    sections = extract_sections(
        de_lpm_html, "https://stripe.com/en-de/pricing/local-payment-methods", page_kind="local-payment-methods"
    )
    headings = [s.heading for s in sections if s.heading]
    assert "Domestic card payments" in headings
    assert "Alipay" in headings
    assert "SEPA Direct Debit" in headings
    assert "Klarna" in headings


def test_extract_sections_us(us_pricing_html: str) -> None:
    sections = extract_sections(us_pricing_html, "https://stripe.com/pricing", page_kind="pricing")
    headings = [s.heading for s in sections if s.heading]
    assert "Payments" in headings


def test_split_section_body(de_pricing_html: str) -> None:
    sections = extract_sections(de_pricing_html, "https://stripe.com/en-de/pricing", page_kind="pricing")
    all_entries = [(phrase, tokens) for s in sections for phrase, tokens in split_section_body_into_entries(s)]
    assert any("1,5%" in phrase for phrase, _ in all_entries)


def test_extract_pricing_entries_count(de_pricing_html: str) -> None:
    entries, _ = extract_pricing_entries(de_pricing_html, "https://stripe.com/en-de/pricing", page_kind="pricing")
    assert len(entries) > 0
    assert any("card" in (e.payment_method or "") for e in entries)


def test_extract_pricing_entries_lpm(de_lpm_html: str) -> None:
    entries, _ = extract_pricing_entries(
        de_lpm_html, "https://stripe.com/en-de/pricing/local-payment-methods", page_kind="local-payment-methods"
    )
    methods = {e.payment_method for e in entries if e.payment_method}
    assert "alipay" in methods
    assert "sepa_direct_debit" in methods
    assert "klarna" in methods


def test_extract_sections_modern_local_payment_methods(modern_lpm_html: str) -> None:
    sections = extract_sections(
        modern_lpm_html,
        "https://stripe.com/pricing/local-payment-methods",
        page_kind="local-payment-methods",
    )
    headings = [s.heading for s in sections if s.heading]
    assert "Card payments 2.9% + $0.30 per successful transaction for domestic cards" in headings
    assert "Card payments + 0.5% for manually entered cards" in headings
    assert "Link Cards 2.9% + $0.30 per successful transaction" in headings
    assert "Link Cards + 1.5% for international transactions" in headings
    assert "Link Stablecoins Promotional rate through January 1, 2027; + 0.2% thereafter" in headings
    assert sections[0].section_path[0] == "Cards"
    assert any(s.section_path[0] == "Wallets" for s in sections)


def test_extract_pricing_entries_modern_lpm(modern_lpm_html: str) -> None:
    entries, _ = extract_pricing_entries(
        modern_lpm_html,
        "https://stripe.com/pricing/local-payment-methods",
        page_kind="local-payment-methods",
    )
    assert len(entries) == 6
    methods = {e.payment_method for e in entries if e.payment_method}
    assert "card" in methods
    assert "link" in methods
    assert any(e.source_text == "Card payments + 0.5% for manually entered cards" for e in entries)


def test_extract_pricing_entries_modern_pricing_cards(modern_pricing_html: str) -> None:
    entries, sections = extract_pricing_entries(
        modern_pricing_html,
        "https://stripe.com/pricing",
        page_kind="pricing",
    )
    assert len(sections) == 8
    assert len(entries) == 5
    assert any(s.heading == "Payment methods" and s.level == 2 for s in sections)
    assert any(
        e.product == "Payment methods" and e.source_text == "Bank based payment methods 0.8% for ACH Direct Debit"
        for e in entries
    )
    assert any(e.source_text == "Bank based payment methods $5.00 cap" for e in entries)
    assert any(
        e.product == "Terminal" and e.source_text == "Devices Starting at $59.00 for Stripe Reader M2" for e in entries
    )
    assert any(e.product == "Checkout" and e.source_text == "Included with Payments" for e in entries)


def test_extract_pricing_entries_from_fixture(from_pricing_html: str) -> None:
    entries, _ = extract_pricing_entries(from_pricing_html, "https://stripe.com/pricing", page_kind="pricing")
    assert entries
    assert any("1.5" in e.source_text for e in entries)


def test_section_body_does_not_duplicate_nested_text() -> None:
    html_text = """
    <html><body>
        <h2>Payments</h2>
        <div>
            Parent text
            <p>Child fee 1.5% + €0.25</p>
        </div>
    </body></html>
    """
    sections = extract_sections(html_text, "https://stripe.com/pricing", page_kind="pricing")
    payments = next(s for s in sections if s.heading == "Payments")
    assert payments.body is not None
    # The child fee text should appear exactly once, not once as a child and again
    # via the parent's extract_text.
    assert payments.body.count("Child fee 1.5% + €0.25") == 1
    # Parent text should also appear only once.
    assert payments.body.count("Parent text") == 1
