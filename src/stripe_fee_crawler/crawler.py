"""Crawler orchestration: discovery, extraction, classification, and output."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any
from urllib.parse import urldefrag, urlparse

from ._git import _crawler_revision
from .classify import derive_market_fees
from .discovery import (
    MarketDiscoveryError,
    UnsupportedMarketError,
    _payment_methods_url_for,
    _pricing_url_for,
    build_market_from_code,
    discover_fee_pages,
    discover_markets,
    get_bootstrap_markets,
)
from .exceptions import (
    AccessChallengeError,
    FeePageError,
    NetworkError,
    ParserError,
)
from .extract import extract_page_source, extract_pricing_entries
from .http import HttpClient, HttpResponse
from .models import (
    ChangeReport,
    CoverageSummary,
    CrawlConfiguration,
    CrawlReport,
    Market,
    MarketOutput,
    ParserWarning,
    Source,
    UnsupportedMarket,
)
from .output import OutputPublisher
from .regression import check_regression

logger = logging.getLogger(__name__)


def _load_fixture(path: str | None) -> str | None:
    if path is None:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except Exception:
        return None


def _payments_pricing_detail_url(sections: list[Any]) -> str | None:
    """Return the linked card/payments pricing-detail page, if present."""
    for section in sections:
        for link in section.links:
            url, _fragment = urldefrag(link.uri)
            path = urlparse(url).path.rstrip("/")
            if path.endswith("/payments/pricing"):
                return url
    return None


class StripeCrawler:
    """High-level crawler for Stripe public pricing pages."""

    def __init__(self, config: CrawlConfiguration | None = None) -> None:
        self.config = config or CrawlConfiguration()
        self.http_client = HttpClient(config=self.config)
        self.warnings: list[ParserWarning] = []
        self.aliases: dict[str, str] = {}
        self.fee_page_urls: dict[str, list[str]] = {}
        self.discovered_markets: list[Market] | None = None

    async def discover(self) -> list[Market]:
        """Discover Stripe markets dynamically or from the bootstrap list."""
        if self.config.markets:
            self.aliases = {}
            return [build_market_from_code(code, status="supported") for code in self.config.markets]
        try:
            markets, aliases = await discover_markets(self.http_client, self.config)
            self.aliases = aliases
        except MarketDiscoveryError as exc:
            logger.warning("Dynamic market discovery failed: %s; using bootstrap list", exc)
            markets = get_bootstrap_markets()
            self.aliases = {}
        return markets

    async def crawl_market(self, market: Market) -> MarketOutput:
        """Crawl a single market and return normalized output."""
        sources: list[Source] = []
        entries: list[Any] = []
        sections: list[Any] = []
        warnings: list[ParserWarning] = []
        transient = False

        # Determine URLs.
        if market.status == "pricing_page_unavailable":
            return MarketOutput(
                market=market,
                sources=[],
                derivation_status="unclassified",
                transient_failure=False,
                unsupported_reason="pricing_page_unavailable",
                requested_urls=[],
            )

        try:
            pricing_url, payment_methods_url = await discover_fee_pages(self.http_client, market, self.config)
            self.fee_page_urls[market.stripe_market_code] = [u for u in [pricing_url, payment_methods_url] if u]
        except UnsupportedMarketError as exc:
            return MarketOutput(
                market=market,
                sources=[],
                derivation_status="unclassified",
                transient_failure=False,
                unsupported_reason=exc.args[0] if exc.args else "unsupported",
                requested_urls=exc.requested_urls,
            )
        except (FeePageError, NetworkError, AccessChallengeError) as exc:
            transient = True
            warnings.append(
                ParserWarning(
                    code="transient_failure",
                    message=f"Transient failure crawling {market.account_country}: {exc}",
                )
            )
            return MarketOutput(
                market=market,
                sources=[],
                derivation_status="failed",
                transient_failure=True,
                warnings=warnings,
            )

        # Crawl main pricing page.
        page_entries, page_sections, main_source = await self._crawl_page(
            pricing_url,
            market,
            page_kind="pricing",
            page_name="main pricing page",
            warning_code="pricing_page_extraction_failure",
            warnings=warnings,
        )
        if main_source is not None:
            sources.append(main_source)
            entries.extend(page_entries)
            sections.extend(page_sections)

        # Stripe's redesigned pricing overview links detailed card fees out to
        # a separate payments pricing page. Follow that first-party detail page
        # so the overview can remain a summary without losing fee coverage.
        payments_detail_url = _payments_pricing_detail_url(page_sections)
        if payments_detail_url and urlparse(payments_detail_url).path.rstrip("/") == "/payments/pricing":
            # Stripe may geo-redirect the unlocalized detail URL. Request the
            # market-localized equivalent instead; it canonicalizes safely.
            pricing_base = pricing_url[: -len("/pricing")] if pricing_url.endswith("/pricing") else market.url_prefix
            payments_detail_url = f"{pricing_base}/payments/pricing"
        if payments_detail_url and payments_detail_url not in {pricing_url, payment_methods_url}:
            detail_entries, detail_sections, detail_source = await self._crawl_page(
                payments_detail_url,
                market,
                page_kind="pricing",
                page_name="payments pricing detail page",
                warning_code="payments_pricing_extraction_failure",
                warnings=warnings,
            )
            if detail_source is not None:
                sources.append(detail_source)
                entries.extend(detail_entries)
                sections.extend(detail_sections)

        # Crawl local payment methods page when available.
        if payment_methods_url and payment_methods_url != pricing_url:
            page_entries, page_sections, lpm_source = await self._crawl_page(
                payment_methods_url,
                market,
                page_kind="local-payment-methods",
                page_name="payment methods page",
                warning_code="payment_methods_extraction_failure",
                warnings=warnings,
            )
            if lpm_source is not None:
                sources.append(lpm_source)
                entries.extend(page_entries)
                sections.extend(page_sections)

        # Renumber entries with a globally stable, page-aware source order so that
        # main pricing and LPM pages do not reuse the same source_order values.
        source_order_by_url = {src.canonical_url or src.requested_url: idx for idx, src in enumerate(sources)}
        ordered_entries = sorted(
            entries,
            key=lambda e: (source_order_by_url.get(e.source_url, 0), e.source_order, e.entry_id),
        )
        entries = [entry.model_copy(update={"source_order": idx}) for idx, entry in enumerate(ordered_entries)]

        rules, unclassified, derivation_status, coverage_summary, calculator_coverage_status = await asyncio.to_thread(
            derive_market_fees, entries, market=market
        )
        timestamp = self.config.timestamp or self.config.source_timestamp_override

        return MarketOutput(
            schema_version=1,
            generated_at=timestamp,
            market=market,
            sources=sources,
            sections=sections,
            entries=entries,
            derived_rules=rules,
            unclassified_entries=unclassified,
            warnings=warnings,
            derivation_status=derivation_status,
            calculator_coverage_status=calculator_coverage_status,
            coverage_summary=coverage_summary,
            transient_failure=transient,
        )

    async def _fetch_page(self, url: str, market: Market) -> tuple[str | None, Source | None]:
        if self.config.offline_fixtures and url in self.config.offline_fixtures:
            fixture_path = self.config.offline_fixtures[url]
            html_text = _load_fixture(fixture_path)
            if html_text is None:
                raise ParserError(f"Offline fixture not found: {fixture_path}")
            response = HttpResponse(
                url=url,
                requested_url=url,
                status_code=200,
                content=html_text.encode("utf-8"),
                text=html_text,
                headers={"content-type": "text/html"},
            )
        else:
            response = await self.http_client.get(url, market=market.account_country, locale=market.locale)

        source = extract_page_source(response)
        if source.detected_market and source.detected_market.upper() != market.account_country.upper():
            raise FeePageError(
                f"Requested {market.account_country} but page served {source.detected_market} "
                f"(effective_url={source.effective_url}, requested_url={source.requested_url})"
            )
        return response.text, source

    async def _crawl_page(
        self,
        url: str,
        market: Market,
        *,
        page_kind: str,
        page_name: str,
        warning_code: str,
        warnings: list[ParserWarning],
    ) -> tuple[list[Any], list[Any], Source | None]:
        """Fetch and extract entries for a single page, recording warnings on failure."""
        try:
            html, source = await self._fetch_page(url, market)
        except Exception as exc:
            warnings.append(
                ParserWarning(
                    code=warning_code,
                    message=f"Failed to extract {page_name} for {market.account_country}: {exc}",
                )
            )
            return [], [], None
        if html is None or source is None:
            return [], [], None
        page_entries, page_sections = await asyncio.to_thread(
            extract_pricing_entries,
            html,
            source.canonical_url or url,
            page_kind,
        )
        return page_entries, page_sections, source

    async def crawl_all(
        self, markets: list[Market] | None = None
    ) -> tuple[list[MarketOutput], list[UnsupportedMarket]]:
        """Crawl all markets concurrently and return outputs plus unsupported list."""
        if markets is None:
            markets = await self.discover()

        self.discovered_markets = list(markets)
        checked_at = self.config.timestamp or self.config.source_timestamp_override
        unsupported: list[UnsupportedMarket] = []
        outputs: list[MarketOutput] = []
        semaphore = asyncio.Semaphore(self.config.max_workers)

        def _unsupported_record(
            market: Market, reason: str, status: str, requested_urls: list[str] | None = None
        ) -> None:
            unsupported.append(
                UnsupportedMarket(
                    stripe_market_code=market.stripe_market_code,
                    account_country=market.account_country,
                    country_name=market.country_name,
                    requested_urls=requested_urls or [],
                    reason=reason,
                    status=status,
                    checked_at=checked_at,
                )
            )

        async def _crawl_one(market: Market) -> MarketOutput | None:
            async with semaphore:
                if market.status in {"unsupported", "pricing_page_unavailable"}:
                    requested_urls = [u for u in (_pricing_url_for(market), _payment_methods_url_for(market)) if u]
                    _unsupported_record(market, market.status, market.status, requested_urls)
                    return None
                try:
                    output = await self.crawl_market(market)
                except Exception as exc:
                    logger.warning("Unexpected failure for %s: %s", market.account_country, exc)
                    return MarketOutput(
                        market=market,
                        sources=[],
                        derivation_status="failed",
                        transient_failure=True,
                        warnings=[
                            ParserWarning(
                                code="unexpected_failure",
                                message=f"Unexpected failure for {market.account_country}: {exc}",
                            )
                        ],
                    )
                if output.unsupported_reason:
                    if output.unsupported_reason in {"unsupported", "pricing_page_unavailable", "explicitly_excluded"}:
                        _unsupported_record(
                            market, output.unsupported_reason, output.unsupported_reason, output.requested_urls
                        )
                    else:
                        _unsupported_record(market, output.unsupported_reason, "unsupported", output.requested_urls)
                    return None
                return output

        tasks = [asyncio.create_task(_crawl_one(m)) for m in markets]
        results = await asyncio.gather(*tasks)
        outputs = [r for r in results if r is not None]
        return outputs, unsupported

    async def publish(
        self,
        outputs: list[MarketOutput],
        unsupported: list[UnsupportedMarket],
        output_dir: str | Path,
        atomic: bool = True,
        fail_on_regression: bool = False,
    ) -> CrawlReport:
        """Publish outputs to the data repository."""
        publisher = OutputPublisher(output_dir, timestamp=self.config.timestamp)
        staging: Path | None = None
        try:
            discovered_markets = getattr(self, "discovered_markets", None) or [o.market for o in outputs]
            transient_failures = [
                UnsupportedMarket(
                    stripe_market_code=o.market.stripe_market_code,
                    account_country=o.market.account_country,
                    country_name=o.market.country_name,
                    status="transient_failure",
                    reason="transient failure during crawl",
                )
                for o in outputs
                if o.transient_failure
            ]

            crawler_dir = Path(output_dir) / "crawler"
            source_dir = Path(__file__).resolve().parents[3]
            crawler_revision = _crawler_revision(crawler_dir, source_dir)
            _, staging = publisher.publish(
                outputs,
                discovered_markets,
                unsupported,
                transient_failures,
                aliases=self.aliases,
                fee_page_urls=self.fee_page_urls,
                crawler_revision=crawler_revision,
            )

            # Regression check against previous published data if it exists.
            # If the previous change report already marked a regression, the old
            # dataset is stale and should be overwritten with a clean report.
            old_dir = Path(output_dir)
            old_change_report_path = old_dir / "change-report.json"
            stale_baseline = False
            if old_change_report_path.exists():
                try:
                    with open(old_change_report_path, encoding="utf-8") as fh:
                        stale_baseline = json.load(fh).get("has_regression", False)
                except Exception:
                    stale_baseline = False

            if stale_baseline:
                change_report = ChangeReport()
            elif (old_dir / "json" / "index.json").exists():
                change_report = check_regression(old_dir, staging)
            else:
                change_report = ChangeReport()
            publisher.publish_change_report(staging, change_report)

            if fail_on_regression and change_report.has_regression:
                from .exceptions import RegressionError

                raise RegressionError("Regression detected; publication aborted")

            publisher.generate_readme(staging)

            coverage_summary = _aggregate_coverage(outputs)
            changed, _ = publisher.commit(staging, validate=True)

            report = CrawlReport(
                exit_code=0,
                changed=changed,
                markets_processed=len(outputs),
                markets_failed=[
                    o.market.account_country for o in outputs if o.transient_failure or o.derivation_status == "failed"
                ],
                markets_unsupported=[u.account_country for u in unsupported if u.account_country],
                warnings=self.warnings,
                change_report_path=str(Path(output_dir) / "change-report.json"),
                cache_stats=self.http_client.cache_stats,
                coverage_summary=coverage_summary,
            )
            publisher.write_crawl_report(Path(output_dir), report)

            return report
        except Exception:
            if staging is not None:
                publisher.rollback(staging)
            raise

    async def close(self) -> None:
        await self.http_client.close()

    async def __aenter__(self) -> StripeCrawler:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.close()


def _aggregate_coverage(outputs: list[MarketOutput]) -> CoverageSummary:
    """Sum per-market coverage summaries into a crawl-level summary."""
    totals: dict[str, int] = {}
    for output in outputs:
        for field, value in output.coverage_summary.model_dump().items():
            totals[field] = totals.get(field, 0) + int(value)
    return CoverageSummary(**totals)
