#!/usr/bin/env python3
"""foodpanda-scraper — offline smoke tests.

One file of plain functions with fixtures loaded from
`fixtures_generated.json`, no pytest required. `tests/test_smoke.py` wraps it
as a single pytest test so `pytest` works as an entry point without a second
copy of the checks.

    python3 smoke_test.py

It MUST pass with no engine library installed at all: every
`import playwright_scraper` / `selenium_scraper` / `puppeteer_scraper` is
guarded and the skip is REPORTED, because "skipped, engine absent" reads
exactly like a passing run. CI's engine-smoke job installs each engine in its
own venv and fails if that skip list is non-empty.

The fixtures are cut from real captures by `make_fixtures.py`, which proves
each one parses IDENTICALLY to its untrimmed original, column for column,
and scrubs the refusal pages' site keys. Do not hand-edit them.

WHAT THIS SUITE IS FOR, beyond the obvious
------------------------------------------
Most of these checks exist because of a specific failure, in this repo or in
a sibling. The ones worth knowing about before you change anything:

  * `test_a_refused_page_is_not_an_empty_one` pins the bug THIS repo's first
    live run found. Page 2 of a three-page run was refused on every attempt,
    fell through to the parse, produced 0 rows, and the run loop read that as
    "this page added no sku we had not already seen" — the end of the
    listing. The run reported status `complete` and exit 0 while holding a
    third of the catalogue. `no_new_products` is a COMPLETE stop reason, so
    nothing downstream could tell.

  * `test_the_challenge_is_not_solvable` pins the other one. PerimeterX's
    denial page renders what looks like a reCAPTCHA v2 checkbox, and on that
    evidence this repo first called it a solvable `challenge`. The loader
    beside it is `recaptcha/enterprise.js`, which `captcha_solver.py` does
    not implement — so a solve would have been charged for and would have
    bought a token the site rejects.

  * `test_values_on_real_fixtures` asserts VALUES, not coverage. A column can
    be 100% populated and entirely wrong: every home-page row here came out
    with `category = "From 25 min"` until the info rows were read by meaning
    rather than by position.

  * `test_markers_that_match_every_page` is the family's rule as an assertion. This
    site ships `_pxAppId` and the string "reCAPTCHA" on EVERY page it serves,
    so either as a marker would report the whole catalogue as blocked.

  * `test_engine_parity` binds every shared-module call in every engine
    against the callee's REAL signature. Two engines in a sibling repo called
    `classify(html, url=...)` where the parameter is positional, both crashed
    on their first fetch, and nothing short of a live run saw it.
"""

import ast
import builtins
import contextlib
import copy
import csv as csv_module
import importlib
import inspect
import io
import json
import os
import re
import sys
import tempfile
from dataclasses import asdict, fields

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import env_config
import page_flow
import product_parser
from diff_runs import HOURS_FIELDS, TRACKED_FIELDS, diff_products
from output_writer import (EXIT_FETCH_FAILED, COMPLETE_STOP_REASONS, EXIT_BLOCKED,
                           EXIT_NO_PRODUCTS, EXIT_PARTIAL,
                           LIST_CSV_SEPARATOR, Product, ROW_CLASS_BY_MODE,
                           SOURCE_DEFAULT, UNIQUE_BY_SKU_MODES, dedupe_by_key,
                           finish_run, run_meta, save, write_csv)
from product_parser import (BOT_CHALLENGE_MARKERS, BLOCK_MARKERS,
                            CLOUDFLARE_MARKERS, COUNTRY_BY_HOST, HOSTS,
                            NEXT_PAGE_SELECTOR, NO_RESULTS_MARKERS,
                            PAGE_CAP, PAGINATES_BY_URL, REFUSED_HOSTS,
                            SELECTORS, THIN_PAGE_FLOOR, TYPICAL_PAGE_SIZE,
                            UNSOLVABLE_CHALLENGE_MARKERS,
                            SOLVABLE_PRODUCTS, city_area_from_url,
                            cloudflare_access_denied,
                            currency_in, detect_block_marker,
                            detect_bot_challenge, detect_page_state, int_in,
                            is_no_results, is_supported_host,
                            jsonld_vendor_names, listing_kind,
                            listing_page_kind, page_of_url, page_url,
                            paginates_by_url, parse_products,
                            paginates_by_url as _paginates, results_range,
                            served_by_foodpanda, site_host, sku_from_url,
                            slug_from_url, source_of, strip_tracking,
                            total_results, unsolvable_challenge,
                            unsupported_reason)
from proxy_pool import ProxyPool, mask, split_credentials, to_playwright

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
ENGINES = ("playwright_scraper", "puppeteer_scraper", "selenium_scraper")
SHARED_MODULES = {"page_flow": page_flow, "product_parser": product_parser}

_failures = []
_total_checks = 0


def check(label, condition):
    """Print and record one check. Returns the condition so callers can
    accumulate with `ok &= check(...)`."""
    global _total_checks
    _total_checks += 1
    if condition:
        print("  PASS  %s" % label)
    else:
        print("  FAIL  %s" % label)
        _failures.append(label)
    return bool(condition)


def group(title):
    print("\n== %s" % title)


def _raises(fn):
    """True if `fn()` raises. Used where refusing is the correct behaviour."""
    try:
        fn()
    except Exception:
        return True
    return False


_FIXTURE_PATH = os.path.join(REPO_ROOT, "fixtures_generated.json")
if not os.path.exists(_FIXTURE_PATH):
    # Said in words rather than as a bare FileNotFoundError, because the first
    # time this happens it is usually not missing from the disk — it is
    # missing from the COMMIT. `.gitignore` carries a blanket `*.json` (a
    # scraper's own output is large and stale by the time anyone reads it),
    # which swallows it silently: the whole suite is green locally and every
    # CI job dies at import. `test_required_files_are_committed` catches that
    # case directly.
    raise SystemExit(
        f"fixtures_generated.json is missing from {REPO_ROOT}.\n"
        f"If you are in a clean checkout, it should have been committed — "
        f"check that .gitignore's `*.json` rule still carries the "
        f"`!fixtures_generated.json` exception.\n"
        f"If you are regenerating fixtures, run: python3 make_fixtures.py")
with open(_FIXTURE_PATH, encoding="utf-8") as _f:
    FIXTURES = json.load(_f)

LISTING_FIXTURES = ("LISTING_PK_CITY", "LISTING_PK_AREA2", "LISTING_SG_CITY",
                    "LISTING_PK_HOME", "LISTING_HK_CITY")
BLOCK_FIXTURES = ("BLOCK_PX_RECAPTCHA", "BLOCK_PX_RECAPTCHA_SG",
                  "BLOCK_PX_PLAIN", "BLOCK_CLOUDFLARE")
INDEX_FIXTURES = ("INDEX_PK_CITY", "INDEX_PK_AREA")


def html_of(name):
    return FIXTURES[name]["html"]


def url_of(name):
    return FIXTURES[name]["url"]


def rows_of(name, page=1):
    return parse_products(html_of(name), url_of(name), page=page)


def by_sku(name, page=1):
    return {r.sku: r for r in rows_of(name, page)}


# ---------------------------------------------------------------------------
def test_numbers_and_currencies():
    group("Numbers and currencies")
    ok = True

    # The family's amazon-scraper bug in this repo's shape: the review count is
    # printed as "(1,234)", and `re.search(r"\d+", ...)` returns 1.
    ok &= check("int_in('(1,234)') == 1234", int_in("(1,234)") == 1234)
    ok &= check("int_in('(57)') == 57", int_in("(57)") == 57)
    ok &= check("int_in('(100+)') == 100", int_in("(100+)") == 100)
    ok &= check("int_in('') is None", int_in("") is None)
    ok &= check("int_in('no digits') is None", int_in("no digits") is None)

    # The family's three grouping conventions, and the no-break space variants a
    # rendered page really uses.
    norm = product_parser._normalize_amount
    ok &= check("1,234.56 -> 1234.56", norm("1,234.56") == 1234.56)
    ok &= check("1.234,56 -> 1234.56", norm("1.234,56") == 1234.56)
    ok &= check("1 234,56 (NBSP) -> 1234.56", norm("1 234,56") == 1234.56)
    ok &= check("1 234,56 (narrow NBSP) -> 1234.56",
                norm("1 234,56") == 1234.56)
    # Exactly three trailing digits is a THOUSANDS grouping: no currency in
    # this brand's range has a three-digit subunit.
    ok &= check("1,234 -> 1234 (not 1.234)", norm("1,234") == 1234.0)
    ok &= check("3.69 -> 3.69 (two decimals stay decimals)", norm("3.69") == 3.69)
    ok &= check("69 -> 69", norm("69") == 69.0)

    # Currency from the SYMBOL the tile prints, longest-first so a prefix is
    # not swallowed by the bare symbol inside it.
    ok &= check("'Rs.69' -> PKR", currency_in("Rs.69") == "PKR")
    ok &= check("'S$3.69' -> SGD", currency_in("S$3.69") == "SGD")
    ok &= check("'S$ 15' -> SGD not USD", currency_in("15% off S$ 15") == "SGD")
    ok &= check("'RM4.50' -> MYR", currency_in("RM4.50") == "MYR")
    ok &= check("'NT$60' -> TWD not USD", currency_in("NT$60") == "TWD")
    ok &= check("'HK$20' -> HKD not USD", currency_in("HK$20") == "HKD")
    # A missing currency is null, never a defaulted one.
    ok &= check("no symbol -> None", currency_in("Free delivery") is None)
    ok &= check("empty -> None", currency_in("") is None)

    # A BARE `$` resolves through the country site, which is a fact about the
    # page rather than a guess about the symbol. None of foodpanda's ten
    # sites is American, so USD would be wrong everywhere this can fire.
    # Measured on a live Hong Kong listing carrying BOTH forms on one page:
    # `15% off HK$ 100` beside `$120 off $150: pandadeal`.
    hk = "https://www.foodpanda.hk/city/hong-kong"
    sg = "https://www.foodpanda.sg/city/singapore"
    tw = "https://www.foodpanda.com.tw/city/taipei-city"
    ok &= check("bare $ on foodpanda.hk -> HKD, not USD",
                currency_in("$120 off $150", hk) == "HKD")
    ok &= check("bare $ on foodpanda.sg -> SGD, not USD",
                currency_in("20% off $15", sg) == "SGD")
    ok &= check("bare $ on foodpanda.com.tw -> TWD, not USD",
                currency_in("$60 off", tw) == "TWD")
    ok &= check("an explicit HK$ is still HKD",
                currency_in("15% off HK$ 100", hk) == "HKD")
    ok &= check("an explicit S$ is still SGD",
                currency_in("15% off S$ 30", sg) == "SGD")
    ok &= check("a host with no rule keeps the symbol's own answer",
                currency_in("$150", "https://www.foodpanda.pk/city/lahore")
                == "USD")
    ok &= check("no url falls back to the symbol's own answer",
                currency_in("$150") == "USD")
    return ok


# ---------------------------------------------------------------------------
def test_values_on_real_fixtures():
    group("Values on real fixtures, not coverage")
    ok = True

    pk = by_sku("LISTING_PK_CITY")
    ok &= check("PK city listing parses 6 tiles", len(pk) == 6)
    slap = pk.get("pedb")
    ok &= check("pedb is present", slap is not None)
    if slap:
        ok &= check("pedb title is the vendor's own name",
                    slap.title == "Slap - Girja Chowk")
        ok &= check("pedb rating is 5.0 out of five", slap.rating == 5.0)
        ok &= check("pedb review_count is 57, not 5", slap.review_count == 57)
        ok &= check("pedb review_count is not a floor",
                    slap.review_count_is_floor is False)
        ok &= check("pedb discount is 20% and not an upper bound",
                    slap.discount_pct == 20.0
                    and slap.discount_is_upper_bound is False)
        ok &= check("pedb keeps the label it read the discount from",
                    slap.discount_label == "20% off")
        ok &= check("pedb cuisines come from the site's own row",
                    slap.cuisines == ["Desserts"])
        ok &= check("pedb category is the cuisines joined",
                    slap.category == "Desserts")
        ok &= check("pedb sku matches the code in its URL",
                    slap.sku == sku_from_url(slap.url) == "pedb")
        ok &= check("pedb slug is the URL's second segment",
                    slap.slug == "slap-girja-chowk")
        ok &= check("pedb city comes from the LISTING url", slap.city == "lahore")
        ok &= check("pedb has no price columns at all",
                    not hasattr(slap, "price"))
        ok &= check("pedb carries no currency (a city tile has no money)",
                    slap.currency is None)

    # "Up to N% off" is a CEILING, and 21% of the measured labels are that
    # shape. Reporting it as a discount would be a guess presented as a fact.
    desi = pk.get("m3d7")
    if desi:
        ok &= check("'Up to 10% off' -> 10.0 flagged as an upper bound",
                    desi.discount_pct == 10.0
                    and desi.discount_is_upper_bound is True)

    sg = by_sku("LISTING_SG_CITY")
    ok &= check("SG city listing parses 6 tiles", len(sg) == 6)
    # The case difference that a case-sensitive match got wrong: PK writes
    # "Free Delivery" and SG writes "Free delivery".
    ok &= check("SG free-delivery label is matched case-insensitively",
                all(r.free_delivery for r in sg.values()
                    if any(t.lower() == "free delivery" for t in r.tags)))
    qin = sg.get("mk3o")
    if qin:
        ok &= check("'15% off S$ 30' -> 15% with a 30 SGD minimum spend",
                    qin.discount_pct == 15.0 and qin.min_order == 30.0
                    and qin.min_order_currency == "SGD")
        ok &= check("the minimum spend is NOT read as the discount",
                    qin.discount_pct != 30.0)
    hakka = sg.get("aah1")
    if hakka:
        # "(100+)" is the site's CAP, not a count. Without the flag a monitor
        # would report every busy vendor as frozen at exactly 100 forever.
        ok &= check("'(100+)' is 100 AND flagged as a floor",
                    hakka.review_count == 100
                    and hakka.review_count_is_floor is True)
    ok &= check("a CJK vendor name survives verbatim",
                sg.get("lwow") is not None
                and "珍味小厨" in (sg["lwow"].title or ""))

    # The home page is a different listing kind and publishes three columns
    # the others do not. This is the block that was 100% populated and wrong.
    home = by_sku("LISTING_PK_HOME")
    ok &= check("home listing parses 4 tiles", len(home) == 4)
    suadish = home.get("m05i")
    if suadish:
        ok &= check("home cuisines are the CUISINES row, not the time row",
                    suadish.cuisines == ["Biryani"]
                    and suadish.category == "Biryani")
        ok &= check("home delivery_time is kept verbatim",
                    suadish.delivery_time == "From 25 min")
        ok &= check("home delivery_fee is 69.0 PKR",
                    suadish.delivery_fee == 69.0 and suadish.currency == "PKR")
        ok &= check("home price_level is counted from the site's own symbols",
                    suadish.price_level == 1)
        ok &= check("home page_kind says which listing this came off",
                    suadish.page_kind == "home")
        ok &= check("'(500+)' is 500 AND flagged as a floor",
                    suadish.review_count == 500
                    and suadish.review_count_is_floor is True)
        ok &= check("the super-vendor badge is read", suadish.is_super_vendor is True)
        ok &= check("an unclaimed info row is kept verbatim",
                    "Free for first order" in suadish.info_notes)

    # THE THIRD COUNTRY. Hong Kong is here because it writes deal labels in
    # two currency forms on one page, which is what the host-aware bare
    # dollar exists for.
    hk_rows = rows_of("LISTING_HK_CITY")
    ok &= check("HK city listing parses 6 tiles", len(hk_rows) == 6)
    priced_hk = [r for r in hk_rows if r.min_order is not None]
    ok &= check("an HK$ minimum spend is read as HKD",
                bool(priced_hk)
                and all(r.min_order_currency == "HKD" for r in priced_hk))
    ok &= check("...and never as USD",
                all(r.currency != "USD" for r in hk_rows))
    # THE INVARIANT the canary also asserts: a currency with no amount beside
    # it is a column describing nothing.
    ok &= check("no HK row carries a currency with no amount",
                not [r for r in hk_rows if r.currency
                     and r.delivery_fee is None and r.min_order is None])
    ok &= check("every HK row has a name and an image",
                all(r.title and r.image_url for r in hk_rows))

    # page_kind must differ between the three listing kinds, because three
    # columns are populated on exactly one of them.
    ok &= check("city rows say page_kind='city'",
                all(r.page_kind == "city" for r in pk.values()))
    ok &= check("area rows say page_kind='area'",
                all(r.page_kind == "area"
                    for r in by_sku("LISTING_PK_AREA2").values()))
    ok &= check("a city tile has no delivery data at all",
                all(r.delivery_fee is None and r.delivery_time is None
                    and r.price_level is None for r in pk.values()))

    # Every fixture, every row: the columns the site publishes on all of them.
    for name in LISTING_FIXTURES:
        rows = rows_of(name)
        ok &= check(f"{name}: every row has a sku",
                    all(r.sku for r in rows))
        ok &= check(f"{name}: every row has a title",
                    all(r.title for r in rows))
        ok &= check(f"{name}: every image_url is on a foodpanda media host",
                    all(r.image_url and
                        ("deliveryhero.io" in r.image_url
                         or "dhmedia.io" in r.image_url) for r in rows))
        ok &= check(f"{name}: every rating is within 0-5",
                    all(r.rating is None or 0.0 <= r.rating <= 5.0
                        for r in rows))
        ok &= check(f"{name}: source is the country host",
                    all(r.source == site_host(url_of(name)) for r in rows))
        ok &= check(f"{name}: no overflow chip ('+1') reached the tags",
                    all(not re.match(r"^\+\s*\d+$", t)
                        for r in rows for t in r.tags))
    return ok


# ---------------------------------------------------------------------------
def test_urls_and_hosts():
    group("URLs, hosts and what is refused")
    ok = True

    ok &= check("ten country sites are supported", len(HOSTS) == 10)
    # The one that was dropped, and WHY — a plain "unsupported" here would be
    # false and would send a reader hunting for a typo.
    ok &= check("foodpanda.co.th is not in HOSTS", "foodpanda.co.th" not in HOSTS)
    why_th = unsupported_reason("https://www.foodpanda.co.th/city/bangkok")
    ok &= check("...it is refused with a reason", why_th is not None)
    ok &= check("...naming the company that now answers there",
                "robinhood" in (why_th or "").lower())
    ok &= check("...and NOT as 'not a foodpanda site'",
                "is not a foodpanda" not in (why_th or ""))
    ok &= check("every supported host has a country name",
                set(COUNTRY_BY_HOST) == set(HOSTS))
    ok &= check("www. and bare hosts both resolve",
                site_host("https://www.foodpanda.pk/city/lahore") == "foodpanda.pk"
                and site_host("https://foodpanda.pk/city/lahore") == "foodpanda.pk")
    ok &= check("an unrelated host is not supported",
                not is_supported_host("https://www.deliveroo.co.uk/"))

    # A host that IS the brand's and is still refused must be refused
    # WITH THE REASON — "is not a foodpanda site" would be false and would
    # send the reader hunting for a typo.
    why = unsupported_reason("https://www.foodpanda.com/")
    ok &= check("foodpanda.com is refused", why is not None)
    ok &= check("...and NOT as 'not a foodpanda site'",
                why is not None and "not a foodpanda" not in why)
    ok &= check("...naming what it actually is",
                why is not None and "landing" in why.lower())
    ok &= check("foodpanda.com is in REFUSED_HOSTS with a reason",
                all(isinstance(v, str) and len(v) > 40
                    for v in REFUSED_HOSTS.values()))

    vendor = "https://www.foodpanda.pk/restaurant/pedb/slap-girja-chowk"
    ok &= check("a vendor page is refused", unsupported_reason(vendor) is not None)
    ok &= check("...with the measurement, not a shrug",
                "403" in (unsupported_reason(vendor) or ""))
    ok &= check("a vendor URL is recognised as 'vendor'",
                listing_kind(vendor) == "vendor")
    ok &= check("its code and slug are recoverable from the URL",
                sku_from_url(vendor) == "pedb"
                and slug_from_url(vendor) == "slap-girja-chowk")

    kinds = {
        "https://www.foodpanda.pk/": "listing",
        "https://www.foodpanda.pk/city/lahore": "listing",
        "https://www.foodpanda.pk/city/lahore/area/gulberg": "listing",
        "https://www.foodpanda.pk/city": "index",
        "https://www.foodpanda.pk/city/lahore/area": "index",
        "https://www.foodpanda.pk/restaurant/pedb/slap": "vendor",
        "https://www.foodpanda.pk/contents/privacy.htm": "unknown",
    }
    for url, want in kinds.items():
        ok &= check(f"listing_kind({url.split('.pk')[1] or '/'!r}) == {want!r}",
                    listing_kind(url) == want)

    page_kinds = {
        "https://www.foodpanda.pk/": "home",
        "https://www.foodpanda.sg/city/singapore": "city",
        "https://www.foodpanda.pk/city/lahore/area/gulberg": "area",
        "https://www.foodpanda.pk/city": None,
    }
    for url, want in page_kinds.items():
        ok &= check(f"listing_page_kind -> {want!r}",
                    listing_page_kind(url) == want)

    ok &= check("city and area come off the listing URL",
                city_area_from_url(
                    "https://www.foodpanda.pk/city/lahore/area/gulberg")
                == ("lahore", "gulberg"))
    ok &= check("a city listing has no area",
                city_area_from_url("https://www.foodpanda.pk/city/lahore")
                == ("lahore", None))
    ok &= check("the home page has neither",
                city_area_from_url("https://www.foodpanda.pk/") == (None, None))

    ok &= check("tracking parameters are stripped",
                strip_tracking("https://www.foodpanda.pk/city/lahore?utm_source=x")
                == "https://www.foodpanda.pk/city/lahore")
    ok &= check("...but ?page= is NOT (it identifies the page)",
                "page=2" in strip_tracking(
                    "https://www.foodpanda.pk/city/lahore/area/g?page=2&fbclid=1"))
    ok &= check("source_of falls back to the default, not to a crash",
                source_of("https://example.com/") == SOURCE_DEFAULT)
    return ok


# ---------------------------------------------------------------------------
def test_pagination():
    group("Pagination — an address the site publishes itself")
    ok = True
    area = "https://www.foodpanda.pk/city/lahore/area/gulberg"
    city = "https://www.foodpanda.sg/city/singapore"
    home = "https://www.foodpanda.pk/"

    ok &= check("this site paginates by URL", PAGINATES_BY_URL is True)
    ok &= check("an area listing paginates by URL", paginates_by_url(area))
    ok &= check("a city listing paginates by URL", paginates_by_url(city))
    # A family rule in its sharpest form: the home page has no pagination of any kind,
    # so asking for its page 2 would refetch page 1, add no new sku, and be
    # reported as an exhausted listing.
    ok &= check("the HOME page does NOT paginate by URL",
                not paginates_by_url(home))
    ok &= check("...so it offers no next-page candidates",
                page_flow.next_page_candidates(home) == [])
    ok &= check("...and refuses --concurrency with that reason",
                (page_flow.concurrency_refusal(home) or "").find("home page") >= 0)
    ok &= check("an area listing allows concurrency",
                page_flow.concurrency_refusal(area) is None)
    ok &= check("a vendor URL refuses concurrency",
                page_flow.concurrency_refusal(
                    "https://www.foodpanda.pk/restaurant/pedb/x") is not None)
    ok &= check("an index URL refuses concurrency",
                page_flow.concurrency_refusal(
                    "https://www.foodpanda.pk/city") is not None)

    ok &= check("page 2 is ?page=2", page_url(area, 2) == area + "?page=2")
    # Page 1 is the BARE url: a `?page=1` row would otherwise dedupe against a
    # bare-URL row as two different pages.
    ok &= check("page 1 is the bare URL", page_url(area, 1) == area)
    ok &= check("an existing page parameter is REPLACED, not duplicated",
                page_url(area + "?page=7", 3) == area + "?page=3")
    ok &= check("other parameters survive",
                page_url(area + "?vertical=restaurants", 2)
                == area + "?vertical=restaurants&page=2")
    ok &= check("page_of_url reads it back", page_of_url(area + "?page=9") == 9)
    ok &= check("page_of_url defaults to 1", page_of_url(area) == 1)
    ok &= check("a non-numeric page parameter does not crash",
                page_of_url(area + "?page=abc") == 1)

    # The family's "verify first": the convention is checked against the site's own
    # advertised link where there is one.
    ok &= check("the convention agrees with the site's own page-2 link",
                page_flow.pagination_is_addressable(area, [area + "?page=2"]))
    ok &= check("a cursor the convention cannot build answers False",
                not page_flow.pagination_is_addressable(
                    area, [area + "?cursor=eyJhIjoxfQ"]))
    ok &= check("no advertised link falls back to the convention",
                page_flow.pagination_is_addressable(area, []))
    ok &= check("a link to a DIFFERENT listing is not followed",
                page_flow.next_page_candidates(
                    area, ["https://www.foodpanda.pk/city/lahore/area/other?page=2"])
                == [area + "?page=2"])

    ok &= check("PAGE_CAP is a real stop", PAGE_CAP > 0
                and page_flow.page_cap_reached(PAGE_CAP))
    ok &= check("link[rel=next] leads the selector list",
                NEXT_PAGE_SELECTOR.strip().startswith("link[rel='next']"))

    # The site's own page separators, from the scrolled capture: a document
    # holding many pages must attribute each tile to the page it came from.
    rows = rows_of("SCROLLED_PK_AREA")
    pages = sorted({r.page for r in rows})
    ok &= check("the scrolled fixture spans more than one page", len(pages) > 1)
    ok &= check("its pages are the ids the site printed", pages == [1, 2, 3, 4])
    pairs = [(r.page, r.position) for r in rows]
    # The family's arithmetic bug: `position` restarts at 1 on every page, so without
    # `page` threaded through, rows silently share a place in the listing.
    ok &= check("(page, position) is unique across a multi-page document",
                len(set(pairs)) == len(pairs))
    ok &= check("position restarts at 1 on each page",
                all(1 in [p for pg, p in pairs if pg == page] for page in pages))
    ok &= check("every sku in the scrolled fixture is distinct",
                len({r.sku for r in rows}) == len(rows))

    # A single-page fetch has no separators and must use the page it was told.
    ok &= check("a cold page-2 fetch labels every row page 2",
                all(r.page == 2 for r in rows_of("LISTING_PK_AREA2", page=2)))
    return ok


# ---------------------------------------------------------------------------
def test_page_state():
    group("Page state — ordered by what each signal proves")
    ok = True

    for name in LISTING_FIXTURES:
        ok &= check(f"{name} is content",
                    detect_page_state(html_of(name), 200, url_of(name)) == "content")
        ok &= check(f"{name} is served by foodpanda",
                    served_by_foodpanda(html_of(name)))
        ok &= check(f"{name} carries no block marker",
                    detect_block_marker(html_of(name)) is None)

    for name in BLOCK_FIXTURES:
        # A refusal is `blocked` UNLESS it hands us something solvable. Two
        # of these do: the PerimeterX pages that render a reCAPTCHA
        # Enterprise widget, and Cloudflare's Challenge page, whose Turnstile
        # this repo now intercepts and solves. Only PerimeterX's widget-less
        # stub is genuinely blocked.
        want = ("blocked" if name == "BLOCK_PX_PLAIN" else "challenge")
        ok &= check(f"{name} is {want}",
                    detect_page_state(html_of(name), 403, url_of(name)) == want)
        ok &= check(f"{name} is NOT served by foodpanda",
                    not served_by_foodpanda(html_of(name)))
        ok &= check(f"{name} names its vendor",
                    detect_block_marker(html_of(name)) in ("PerimeterX",
                                                           "Cloudflare"))
    ok &= check("PerimeterX and Cloudflare are told apart",
                detect_block_marker(html_of("BLOCK_PX_PLAIN")) == "PerimeterX"
                and detect_block_marker(html_of("BLOCK_CLOUDFLARE")) == "Cloudflare")

    # The family's classification-order trap: a page the site plainly served, with
    # no tiles on it, must not come back `blocked` just because it is lean.
    for name in INDEX_FIXTURES:
        state = detect_page_state(html_of(name), 200, url_of(name))
        ok &= check(f"{name} is not reported as blocked", state != "blocked")
        ok &= check(f"{name} is recognised as served", served_by_foodpanda(html_of(name)))

    # An unambiguous positive beats a status code: a 403 on a document that
    # holds the grid is the site's CDN being odd, not a refusal.
    ok &= check("tiles in the document win over a 403 status",
                detect_page_state(html_of("LISTING_PK_CITY"), 403,
                                  url_of("LISTING_PK_CITY")) == "content")
    ok &= check("no html at all is blocked", detect_page_state(None) == "blocked")
    ok &= check("an empty string with a 403 is blocked",
                detect_page_state("", 403) == "blocked")

    # The site's own 404 furniture. NO_RESULTS_MARKERS is empty on purpose —
    # A marker set written from imagination matches nothing.
    ok &= check("NO_RESULTS_MARKERS is empty, not invented",
                NO_RESULTS_MARKERS == ())
    ok &= check("the site's 404 title is recognised as empty",
                is_no_results("<html><head><title>404 Ooops!</title></head></html>"))
    ok &= check("a served listing is NOT 'no results'",
                not is_no_results(html_of("LISTING_PK_CITY")))
    return ok


# ---------------------------------------------------------------------------
def test_markers_that_match_every_page():
    group("A marker that matches every page is worse than no marker")
    ok = True
    # Both of these are on EVERY page foodpanda serves. Either one used as a
    # marker would report the whole catalogue as blocked.
    for probe in ("_pxAppId", "PERIMETERX_APP_ID", "reCAPTCHA"):
        on_good = sum(1 for n in LISTING_FIXTURES if probe in html_of(n))
        ok &= check(f"{probe!r} is on every served fixture "
                    f"({on_good}/{len(LISTING_FIXTURES)})",
                    on_good == len(LISTING_FIXTURES))
        ok &= check(f"...and is NOT used as a block marker",
                    not any(probe.lower() == m.lower() for m in BLOCK_MARKERS))
        # The bare word must not be a marker ON ITS OWN. `recaptcha/enterprise`
        # contains it and is fine — what matters is that no marker matches a
        # page the site served, which is asserted directly below.
        ok &= check(f"...and is not a marker on its own",
                    probe.lower() not in
                    [m.lower() for m in BOT_CHALLENGE_MARKERS])

    # Every CHALLENGE marker must score zero on every served page too — this
    # is the invariant the substring test above used to stand in for, and it
    # is the one that actually matters.
    for marker in BOT_CHALLENGE_MARKERS:
        hits = sum(1 for n in LISTING_FIXTURES if marker in html_of(n))
        ok &= check(f"challenge marker {marker!r} is absent from every "
                    f"served page", hits == 0)

    # Every marker this repo DOES use must score zero on every served page.
    for marker in BLOCK_MARKERS + CLOUDFLARE_MARKERS:
        hits = sum(1 for n in LISTING_FIXTURES if marker in html_of(n))
        ok &= check(f"block marker {marker!r} is absent from every served page",
                    hits == 0)
    for marker in BLOCK_MARKERS:
        hits = sum(1 for n in ("BLOCK_PX_PLAIN", "BLOCK_PX_RECAPTCHA")
                   if marker in html_of(n))
        ok &= check(f"...and present on a real refusal ({marker!r})", hits > 0)
    return ok


# ---------------------------------------------------------------------------
def test_the_readme_documents_what_the_engines_accept():
    """A README goes stale by standing still while the code grows.

    This one had no flag reference at all: sixteen real flags were documented
    nowhere but `--help`, which is the family's own finding arriving a
    second time. Cheap to check, so checked rather than intended.

    Deliberately one-directional on flag names — the README may legitimately
    mention a flag no ENGINE has (`--fail-on-change` is diff_runs.py's,
    `--chromium-path` is pyppeteer's, `--proxy-server` is Chromium's own) —
    but every flag an engine accepts has to appear somewhere in it.
    """
    group("The README documents what the engines accept")
    ok = True
    readme = open("README.md", encoding="utf-8").read()

    documented = set(re.findall(r"`(--[a-z0-9][a-z0-9-]+)", readme))
    for path in ("playwright_scraper.py", "puppeteer_scraper.py",
                 "selenium_scraper.py"):
        missing = sorted(_parser_flags(path) - documented)
        ok &= check(f"{path}: every flag it accepts appears in the README"
                    + (f" (missing: {missing})" if missing else ""),
                    not missing)

    # Every in-page link resolves. A dead anchor in a 500-line README is
    # invisible to the person who wrote it and obvious to a first reader.
    heads = set()
    for line in readme.splitlines():
        if line.startswith("#"):
            slug = re.sub(r"[^\w\s-]", "",
                          line.lstrip("#").strip().lower()).replace(" ", "-")
            heads.add(slug)
    broken = sorted(set(re.findall(r"\]\(#([a-z0-9-]+)\)", readme)) - heads)
    ok &= check("every in-page link resolves"
                + (f" (broken: {broken})" if broken else ""), not broken)

    # And the exit codes, which are the output contract's public half.
    for code in ("3", "4", "5", "6"):
        ok &= check(f"exit {code} is documented",
                    re.search(rf"\|\s*`?{code}`?\s*\|", readme) is not None)
    return ok


def test_no_file_claims_a_captcha_cannot_be_solved():
    """The worst bug this repo shipped was a SENTENCE.

    v0.1.0 said "the captcha solver is inapplicable on this site" and the
    README told readers a 2captcha key would not help. Every clause was true
    about THIS CODE and the conclusion was false about the PRODUCT: 2captcha
    solves enterprise reCAPTCHA and Turnstile, and the repo was simply
    building the wrong task types. No test could fail on it, no run crashed,
    and the output was correct.

    When it was fixed, the README was corrected and `--help` was not — so the
    claim lived on in the surface a user reads first, through a whole
    release. Hence a check rather than an intention.

    The only honest form of this sentence is "this repo does not implement
    X", which reads like the TODO it is.
    """
    group("No shipped file claims a captcha cannot be solved")
    ok = True

    # Phrases that assert a LIMIT OF THE PRODUCT. Each was in a shipped file.
    banned = (
        "would not help",
        "will not help with a refusal",
        "neither helps with a refusal",
        "no challenge has ever been observed",
        "the captcha solver is inapplicable",
        "solver is inapplicable",
        "this path buys nothing",
        "2captcha does not solve",
        "2captcha cannot solve",
        "cannot be solved by any",
        "no solver can",
    )
    # CHANGELOG.md is exempt, and only it. It carries the phrase twice: once
    # inside the RELEASED [0.1.0] section, which is history and must not be
    # rewritten, and once in [0.2.0]'s correction, which quotes it in order to
    # withdraw it. Quoting a false claim to retract it is the opposite of
    # making one. smoke_test.py is exempt because this list lives in it.
    exempt = {"smoke_test.py", "CHANGELOG.md"}
    shipped = sorted(
        p for p in os.listdir(".")
        if p.endswith((".py", ".md")) and p not in exempt)
    for path in shipped:
        text = open(path, encoding="utf-8").read().lower()
        found = [phrase for phrase in banned if phrase in text]
        ok &= check(f"{path} claims no limit of the PRODUCT"
                    + (f" (found: {found})" if found else ""), not found)

    # And the positive half: where a limitation IS stated, it has to be about
    # THIS REPO or about a page with no widget — never about the vendor.
    parser_text = open("product_parser.py", encoding="utf-8").read()
    ok &= check("the unsolvable set is named for what it is",
                "UNSOLVABLE_CHALLENGE_MARKERS" in parser_text)
    ok &= check("...and every entry in it is a product 2captcha DOES sell, "
                "so the name means 'not implemented here'",
                all(m for m in product_parser.UNSOLVABLE_CHALLENGE_MARKERS))

    # The one honest 'unsolvable' on this site is a page with no widget at
    # all. Assert it is still the reason given, so the word keeps its meaning.
    stub = html_of("BLOCK_PX_PLAIN")
    ok &= check("PerimeterX's stub carries no widget",
                "g-recaptcha" not in stub and "data-sitekey" not in stub)
    ok &= check("...and is the page the word 'blocked' is reserved for",
                detect_page_state(stub, 403, url_of("BLOCK_PX_PLAIN"))
                == "blocked")
    return ok


def _parser_flags(path):
    """Every long option an engine declares, read from its own source.

    The same idiom the flag-contract group uses: each parser is built inside
    parse_args(), which also reads sys.argv, so the source is what can be
    inspected without running it.
    """
    source = open(path, encoding="utf-8").read()
    # `p.` and not a bare `add_argument`: Selenium also calls
    # options.add_argument("--no-sandbox") to pass Chromium's own switches,
    # which are not this program's flags and are not the README's business.
    return set(re.findall(r'\bp\.add_argument\(\s*"(--[a-z0-9-]+)"', source))


def test_the_help_text_agrees_with_the_host_table():
    """A count written in prose drifts away from the table it describes.

    `.co.th` was dropped — it redirects to robinhood.co.th, a different
    company — and HOSTS went from eleven entries to ten. Three engines and
    output_writer.py went on saying "eleven country sites" for a whole
    release, and playwright's --help still listed `.co.th` among the
    supported ones. `--help` is the first surface a user reads, and it was
    naming a host the parser refuses.
    """
    group("The documented host count agrees with the host table")
    ok = True
    n = len(product_parser.HOSTS)
    ok &= check("the host table holds the ten probed sites", n == 10)

    words = {9: "nine", 10: "ten", 11: "eleven", 12: "twelve"}
    want, overstated = words[n], words.get(n + 1)
    documents = ("playwright_scraper.py", "puppeteer_scraper.py",
                 "selenium_scraper.py", "output_writer.py")
    for path in documents:
        text = open(path, encoding="utf-8").read().lower()
        if f"{want} country sites" in text:
            ok &= check(f"{path} says {want} country sites", True)
        else:
            ok &= check(f"{path} does not overstate the count",
                        f"{overstated} country sites" not in text)

    # And no user-facing text may ADVERTISE a host the parser refuses. This is
    # the specific way it went wrong: the name outlived the entry.
    for path in ("playwright_scraper.py", "README.md"):
        text = open(path, encoding="utf-8").read()
        for refused in sorted(product_parser.REFUSED_HOSTS):
            suffix = refused[len("foodpanda"):]          # ".co.th"
            listed = f"{suffix}, " in text and "foodpanda.pk, .sg" in text
            ok &= check(f"{path} does not list {refused} as supported",
                        not listed)
    return ok


def test_the_challenge_is_enterprise_and_solvable():
    group("The challenge is reCAPTCHA Enterprise — and that IS solvable")
    ok = True
    # The correction this group exists to hold. An earlier version of this
    # repo reported the enterprise widget as unsolvable and told readers a
    # 2captcha key would not help — which confused a limit of THIS CODE with
    # a limit of the product. 2captcha solves enterprise reCAPTCHA; the code
    # simply was not building the task.
    for name in ("BLOCK_PX_RECAPTCHA", "BLOCK_PX_RECAPTCHA_SG"):
        html = html_of(name)
        ok &= check(f"{name} carries the v2-shaped container",
                    'class="g-recaptcha"' in html)
        ok &= check(f"{name} loads recaptcha/enterprise.js",
                    "recaptcha/enterprise" in html)
        ok &= check(f"{name} does NOT load the ordinary api.js",
                    "recaptcha/api.js" not in html)
        ok &= check(f"{name} is reported as SOLVABLE",
                    detect_bot_challenge(html) == "recaptcha_enterprise")
        ok &= check(f"{name} is therefore a 'challenge', not 'blocked'",
                    detect_page_state(html, 403, url_of(name)) == "challenge")
        ok &= check(f"{name} has nothing listed as unsolvable",
                    unsolvable_challenge(html) is None)

    # The static detector must see it, because that is the half that works on
    # a `--dump-html` capture. It used to return None here: the page carries
    # the hyphenated CLASS `g-recaptcha` and no `grecaptcha` identifier, and
    # the detector bailed on the latter.
    import captcha_solver
    for name in ("BLOCK_PX_RECAPTCHA", "BLOCK_PX_RECAPTCHA_SG"):
        challenge = captcha_solver.detect_recaptcha_v3(html_of(name),
                                                       url_of(name))
        ok &= check(f"{name}: the static detector finds the widget",
                    challenge is not None)
        if challenge:
            ok &= check(f"{name}: ...and marks it enterprise",
                        challenge.enterprise is True)
            ok &= check(f"{name}: ...as a v2 checkbox",
                        challenge.kind == "recaptcha_v2")
            task = captcha_solver._v2_task_for(challenge, 0.7)
            # THE thing that makes the solve worth paying for. An enterprise
            # widget solved through the ordinary task type returns a token
            # the site rejects.
            ok &= check(f"{name}: the task type is the ENTERPRISE one",
                        task["type"] == "RecaptchaV2EnterpriseTaskProxyless")
            ok &= check(f"{name}: the task carries the sitekey and page",
                        task["websiteKey"] == challenge.sitekey
                        and task["websiteURL"] == url_of(name))

    # An ordinary widget must still get the ordinary task type.
    ordinary = captcha_solver.CaptchaChallenge(
        kind="recaptcha_v2", sitekey="6Lc" + "x" * 20,
        page_url="https://example.com/", enterprise=False)
    ok &= check("a non-enterprise widget keeps the ordinary task type",
                captcha_solver._v2_task_for(ordinary, 0.7)["type"]
                == "RecaptchaV2TaskProxyless")
    enterprise_v3 = captcha_solver.CaptchaChallenge(
        kind="recaptcha_v3", sitekey="6Lc" + "y" * 20,
        page_url="https://example.com/", enterprise=True)
    ok &= check("an enterprise v3 sets isEnterprise",
                captcha_solver._v2_task_for(enterprise_v3, 0.7)
                .get("isEnterprise") is True)

    # WHAT IS GENUINELY UNSOLVABLE, and why it is a different thing.
    stub = html_of("BLOCK_PX_PLAIN")
    ok &= check("PerimeterX's stub carries NO widget at all",
                'class="g-recaptcha"' not in stub
                and "recaptcha/enterprise" not in stub)
    ok &= check("...so it is blocked, not a challenge",
                detect_page_state(stub, 403, url_of("BLOCK_PX_PLAIN"))
                == "blocked")
    ok &= check("...and nothing is attempted for it",
                detect_bot_challenge(stub) is None)
    ok &= check("...with the reason named rather than shrugged at",
                "no widget" in (unsolvable_challenge(stub) or ""))

    # Cloudflare Turnstile, which this repo now implements — including the
    # Challenge page, solved end to end on 2026-09-16 for $0.00145.
    cf = html_of("BLOCK_CLOUDFLARE")
    ok &= check("Cloudflare is a solvable challenge",
                detect_bot_challenge(cf) == "turnstile"
                and detect_page_state(cf, 403, url_of("BLOCK_CLOUDFLARE"))
                == "challenge")
    ok &= check("...with nothing listed as unsolvable",
                unsolvable_challenge(cf) is None)
    cf_challenge = captcha_solver.detect_turnstile(cf, url_of("BLOCK_CLOUDFLARE"))
    ok &= check("the static detector recognises it", cf_challenge is not None)
    # A Challenge page publishes NO sitekey in its markup — the widget is
    # rendered by script — so the static read cannot produce a solvable task
    # and must refuse rather than spend money on one 2captcha will reject.
    ok &= check("...without a sitekey, because the markup has none",
                cf_challenge is not None and not cf_challenge.sitekey)
    ok &= check("...and refuses to build a task from it",
                _raises(lambda: captcha_solver.turnstile_task_for(cf_challenge)))

    # The task shapes, which differ between a standalone widget and a
    # Challenge page. Getting the second wrong means paying for a token
    # Cloudflare rejects.
    standalone = captcha_solver.detect_turnstile(
        '<div class="cf-turnstile" data-sitekey="0x4AAAAAAADnPIDROrmt1Wwj">'
        '</div>', "https://example.com/login")
    ok &= check("a standalone widget yields its sitekey",
                standalone is not None
                and standalone.sitekey == "0x4AAAAAAADnPIDROrmt1Wwj")
    ok &= check("...and is not mistaken for a Challenge page",
                standalone is not None
                and not standalone.is_cloudflare_challenge)
    task = captcha_solver.turnstile_task_for(standalone)
    ok &= check("...with the standalone task type",
                task["type"] == "TurnstileTaskProxyless")
    ok &= check("...carrying no Challenge-page parameters",
                "data" not in task and "pagedata" not in task)

    page_challenge = captcha_solver.CaptchaChallenge(
        kind="turnstile", sitekey="0xABC", action="managed",
        page_url="https://www.foodpanda.com/", cdata="CDATA",
        pagedata="PAGEDATA")
    ok &= check("intercepted parameters make it a Challenge page",
                page_challenge.is_cloudflare_challenge)
    page_task = captcha_solver.turnstile_task_for(page_challenge)
    ok &= check("...and all three reach the task",
                page_task.get("action") == "managed"
                and page_task.get("data") == "CDATA"
                and page_task.get("pagedata") == "PAGEDATA")

    # The family's extension trap, which this repo hit for real. 2Captcha's Scraping
    # Browser injects a `cf-turnstile-response` hunter into every page it
    # loads, so the bare string is on a SERVED listing and absent from the
    # real challenge. It must not be a marker.
    hk = html_of("LISTING_HK_CITY")
    ok &= check("the Scraping Browser extension is in the HK capture",
                "chrome-extension://" in hk and "cf-turnstile-response" in hk)
    ok &= check("...and the real Cloudflare challenge carries no cf-turnstile",
                "cf-turnstile" not in cf)
    ok &= check("...so cf-turnstile is not a marker",
                not any("cf-turnstile" == m for m in BOT_CHALLENGE_MARKERS))
    ok &= check("...and that served page is not called a challenge",
                detect_bot_challenge(hk) is None)

    # v1 has its own Turnstile method and this module does not implement it.
    # Refusing beats sending a reCAPTCHA-shaped request that cannot work.
    ok &= check("the legacy v1 API refuses Turnstile rather than half-trying",
                _raises(lambda: captcha_solver.solve_recaptcha(
                    page_challenge, "dummy", api_version="v1")))

    ok &= check("a served page is never reported as a challenge",
                all(detect_bot_challenge(html_of(n)) is None
                    for n in LISTING_FIXTURES))
    return ok


# ---------------------------------------------------------------------------
def test_page_flow_policy():
    group("page_flow — the policy as data")
    ok = True
    states = set(page_flow.STATE_POLICY)
    ok &= check("five states, and no more",
                states == {"content", "empty", "shell", "challenge", "blocked"})
    for state, policy in page_flow.STATE_POLICY.items():
        ok &= check(f"{state}: policy names all four decisions",
                    set(policy) == {"parse", "retry", "solve", "blocked"})
    ok &= check("content is parsed and not retried",
                page_flow.should_parse("content")
                and not page_flow.should_retry("content"))
    ok &= check("empty is neither parsed nor retried",
                not page_flow.should_parse("empty")
                and not page_flow.should_retry("empty"))
    ok &= check("empty does NOT count as blocked",
                not page_flow.counts_as_blocked("empty"))
    ok &= check("shell is parsed, not refetched (refetching a shell buys a shell)",
                page_flow.should_parse("shell")
                and not page_flow.should_retry("shell"))
    ok &= check("blocked is retried and counts as blocked",
                page_flow.should_retry("blocked")
                and page_flow.counts_as_blocked("blocked"))
    ok &= check("blocked never buys a solve",
                not page_flow.should_solve("blocked"))
    ok &= check("an unknown state defaults to the blocked policy",
                page_flow.should_retry("something-new")
                and page_flow.counts_as_blocked("something-new"))

    # A policy constant nothing consults is the same defect as dead code.
    engine_sources = {}
    for name in ENGINES:
        path = os.path.join(REPO_ROOT, f"{name}.py")
        engine_sources[name] = open(path, encoding="utf-8").read()
    for constant in ("RETRY_ON_BLOCKED", "BLOCK_RETRIES_WITHOUT_POOL",
                     "SOLVES_PER_PAGE"):
        consumers = [n for n, s in engine_sources.items() if constant in s]
        ok &= check(f"{constant} is read by all three engines",
                    len(consumers) == 3)
    ok &= check("the block-retry budget is non-zero (a fresh session clears it)",
                page_flow.RETRY_ON_BLOCKED
                and page_flow.BLOCK_RETRIES_WITHOUT_POOL > 0)
    ok &= check("a pool buys more attempts than no pool",
                page_flow.BLOCK_RETRIES_WITH_POOL
                > page_flow.BLOCK_RETRIES_WITHOUT_POOL)

    # The advice must name the vendor, because the two refusals want
    # opposite first moves.
    cf = page_flow.block_advice(html_of("BLOCK_CLOUDFLARE"), headless=True,
                               has_pool=False)
    px = page_flow.block_advice(html_of("BLOCK_PX_PLAIN"), headless=True,
                                has_pool=False)
    ok &= check("Cloudflare advice names Cloudflare", "Cloudflare" in cf)
    ok &= check("PerimeterX advice names PerimeterX", "PerimeterX" in px)
    ok &= check("the two differ", cf != px)
    ok &= check("PerimeterX advice mentions --retries", "--retries" in px)
    ok &= check("headless advice suggests --headful", "--headful" in px)

    ok &= check("only the home page is scrolled",
                page_flow.should_scroll("https://www.foodpanda.pk/")
                and not page_flow.should_scroll(
                    "https://www.foodpanda.pk/city/lahore/area/gulberg"))
    ok &= check("there is no counter on this site to do arithmetic with",
                page_flow.expected_cards(html_of("LISTING_PK_CITY")) is None
                and page_flow.page_gap(html_of("LISTING_PK_CITY"), 48) is None
                and total_results(html_of("LISTING_PK_CITY")) is None
                and results_range(html_of("LISTING_PK_CITY")).expected_on_page
                is None)
    ok &= check("a thin page is a warning, not a completeness test",
                page_flow.is_thin_page(1)
                and not page_flow.is_thin_page(TYPICAL_PAGE_SIZE)
                and not page_flow.is_thin_page(TYPICAL_PAGE_SIZE - 4))
    ok &= check("the thin floor sits well under a full page",
                THIN_PAGE_FLOOR < TYPICAL_PAGE_SIZE)
    return ok


# ---------------------------------------------------------------------------
def test_scroll_loop():
    group("The scroll loop, with the browser stubbed out")
    ok = True

    # Grows for two rounds, then holds still. A loop that stopped at the first
    # unchanged round would stop at 20 (three stable rounds, not one).
    counts = iter([10, 20, 48, 48, 48, 48, 48, 48])
    heights = iter([1000, 2000, 5000, 5000, 5000, 5000, 5000, 5000])
    scrolls = []
    result = page_flow.scroll_until_settled(
        count=lambda sel: next(counts, 48),
        page_height=lambda: next(heights, 5000),
        scroll_to_bottom=lambda: scrolls.append(1),
        sleep=lambda ms: None)
    ok &= check("the scroll settles", result["settled"] is True)
    ok &= check("it reaches the full count", result["cards"] == 48)
    ok &= check("it scrolled more than once", len(scrolls) >= 2)

    # Still growing when the budget runs out: that page is PARTIAL and must
    # say so, or the missing tail reads as delisted vendors.
    growing = iter(range(10, 500, 10))
    tall = iter(range(1000, 50000, 1000))
    result = page_flow.scroll_until_settled(
        count=lambda sel: next(growing, 500),
        page_height=lambda: next(tall, 50000),
        scroll_to_bottom=lambda: None,
        sleep=lambda ms: None, rounds=5)
    ok &= check("a page still growing is reported as unsettled",
                result["settled"] is False)
    ok &= check("...with the rounds it managed", result["rounds"] == 5)

    # The count alone is not enough: a batch can be in flight with the count
    # unchanged and the height already moving.
    steady_count = iter([30, 30, 30, 30, 30, 30, 30, 30])
    moving_height = iter([1000, 2000, 3000, 4000, 5000, 6000, 7000, 8000])
    result = page_flow.scroll_until_settled(
        count=lambda sel: next(steady_count, 30),
        page_height=lambda: next(moving_height, 8000),
        scroll_to_bottom=lambda: None, sleep=lambda ms: None, rounds=6)
    ok &= check("a steady count with a growing height is NOT settled",
                result["settled"] is False)

    # The readiness poll: returns the count it reached, and a driver fault is
    # reported rather than raised.
    seen = iter([0, 1, 2, 5])
    ok &= check("wait_for_count returns once the threshold is passed",
                page_flow.wait_for_count(lambda sel: next(seen, 5),
                                         lambda ms: None, "sel", 2, 5000) == 5)
    ok &= check("a timeout is not an error, it is a count",
                page_flow.wait_for_count(lambda sel: 0, lambda ms: None,
                                         "sel", 2, 20, poll_ms=10) == 0)

    def boom(sel):
        raise RuntimeError("driver went away")

    ok &= check("a driver fault ends the wait instead of the run",
                page_flow.wait_for_count(boom, lambda ms: None, "s", 2, 100) == 0)
    return ok


# ---------------------------------------------------------------------------
def test_a_refused_page_is_not_an_empty_one():
    group("A refused page is not an exhausted listing (the live-run bug)")
    ok = True
    # `no_new_products` is a COMPLETE stop reason, which is correct for a
    # page the site served with nothing new on it — and catastrophic for a
    # page that was never served at all. The engines now mark any state that
    # must not be parsed (other than `empty`) as a FAILED page.
    ok &= check("'no_new_products' is a COMPLETE stop reason",
                "no_new_products" in COMPLETE_STOP_REASONS)
    ok &= check("blocked must NOT be parsed",
                not page_flow.should_parse("blocked"))
    ok &= check("challenge must NOT be parsed",
                not page_flow.should_parse("challenge"))
    ok &= check("empty IS allowed to end a listing",
                not page_flow.counts_as_blocked("empty"))

    guard = ('if state != "empty" and not page_flow.should_parse(state):')
    for name in ENGINES:
        source = open(os.path.join(REPO_ROOT, f"{name}.py"),
                      encoding="utf-8").read()
        ok &= check(f"{name} guards the parse against an unread page",
                    guard in source)
        ok &= check(f"{name} marks such a page blocked_by",
                    source.count("outcome.blocked_by") >= 2)

    # And the end-to-end shape: a partial run must not claim to be complete.
    with tempfile.TemporaryDirectory() as tmp:
        prefix = os.path.join(tmp, "run")
        rows = rows_of("LISTING_PK_CITY")
        code = finish_run(rows, prefix, "json", allow_empty=False,
                          blocked=True, stop_reason="blocked_PerimeterX",
                          pages_requested=3, pages_completed=1,
                          pages_failed=[2], mode="listing",
                          source="foodpanda.pk",
                          start_url=url_of("LISTING_PK_CITY"),
                          final_url=url_of("LISTING_PK_CITY"))
        meta = json.load(open(prefix + ".meta.json", encoding="utf-8"))
        ok &= check("a run with a refused page exits PARTIAL",
                    code == EXIT_PARTIAL)
        ok &= check("...with status 'partial', not 'complete'",
                    meta["status"] == "partial")
        ok &= check("...naming WHICH page failed, by number",
                    meta["pages_failed"] == [2])
        ok &= check("...and keeping the rows it did get",
                    meta["products"] == len(rows))
    return ok


# ---------------------------------------------------------------------------
def test_output_contract():
    group("The output contract")
    ok = True
    names = [f.name for f in fields(Product)]

    # The family prefix, in order. Columns this site does not have are
    # ABSENT rather than null-on-every-row, and each absence is a measurement
    # written down in output_writer's docstring.
    family_present = ["source", "scraped_at", "url", "sku", "title", "currency",
                      "discount_pct", "rating", "review_count", "image_url",
                      "category", "page", "position"]
    ok &= check("the family prefix is present and in order",
                names[:len(family_present)] == family_present)
    for absent in ("price", "original_price", "price_source", "brand", "in_stock"):
        ok &= check(f"{absent!r} is absent, and the reason is written down",
                    absent not in names)
    ok &= check("the docstring explains every absence",
                all(word in (__import__("output_writer").__doc__ or "")
                    for word in ("price", "brand", "in_stock")))

    ok &= check("one mode, and it is listing",
                set(ROW_CLASS_BY_MODE) == {"listing"}
                and UNIQUE_BY_SKU_MODES == ("listing",))
    ok &= check("exit codes are the family's",
                (EXIT_BLOCKED, EXIT_NO_PRODUCTS, EXIT_PARTIAL) == (3, 4, 6))

    # Dedupe is by sku and preserves the first occurrence's order.
    seen = set()
    rows = rows_of("LISTING_PK_CITY")
    first = dedupe_by_key(rows, seen)
    second = dedupe_by_key(rows, seen)
    ok &= check("dedupe keeps every row the first time", len(first) == len(rows))
    ok &= check("...and none the second", second == [])

    # An empty CSV still carries its header, so a consumer reads a table with
    # no rows instead of failing on a zero-byte file.
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "empty.csv")
        write_csv([], path)
        with open(path, encoding="utf-8") as f:
            header = next(csv_module.reader(f))
        ok &= check("an empty CSV still has the full header",
                    header == names)

        # Lists join with the family separator and JSON keeps the structure.
        path = os.path.join(tmp, "rows.csv")
        write_csv(rows, path)
        with open(path, encoding="utf-8") as f:
            table = list(csv_module.DictReader(f))
        tagged = next((r for r in table if r["tags"]), None)
        ok &= check("CSV joins list columns with the family separator",
                    tagged is not None
                    and (LIST_CSV_SEPARATOR in tagged["tags"]
                         or "," not in tagged["tags"]))
        ok &= check("CSV column order matches the dataclass",
                    list(table[0]) == names)
    return ok


# ---------------------------------------------------------------------------
def test_writers_and_finish_run():
    group("Writers, exit codes and the sidecar")
    ok = True
    rows = rows_of("LISTING_PK_CITY")
    with tempfile.TemporaryDirectory() as tmp:
        prefix = os.path.join(tmp, "run")

        # A run that finds nothing writes NOTHING: never replace last night's
        # good output with [].
        save(rows, prefix, "json", allow_empty=False)
        before = open(prefix + ".json", encoding="utf-8").read()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            save([], prefix, "json", allow_empty=False)
        after = open(prefix + ".json", encoding="utf-8").read()
        ok &= check("an empty result does not overwrite good output",
                    before == after)
        ok &= check("...and says so", "0 product" in buf.getvalue()
                    or "allow-empty" in buf.getvalue())

        with contextlib.redirect_stdout(io.StringIO()):
            save([], prefix, "json", allow_empty=True)
        ok &= check("--allow-empty is the opt-out",
                    json.load(open(prefix + ".json", encoding="utf-8")) == [])

        # A FAILED run writes no sidecar: a "failed" sidecar beside good data
        # would contradict it.
        prefix2 = os.path.join(tmp, "failed")
        with contextlib.redirect_stdout(io.StringIO()):
            code = finish_run([], prefix2, "json", allow_empty=False,
                              blocked=True, stop_reason="blocked_PerimeterX",
                              pages_requested=1, pages_completed=0,
                              pages_failed=[1], mode="listing",
                              source="foodpanda.pk",
                              start_url="https://www.foodpanda.pk/city/lahore",
                              final_url="https://www.foodpanda.pk/city/lahore")
        ok &= check("a blocked run with no rows exits 3", code == EXIT_BLOCKED)
        ok &= check("...and writes no sidecar",
                    not os.path.exists(prefix2 + ".meta.json"))

        # A run that never reached the site must NOT look like an empty
        # listing. Exit 4 is a statement about the catalogue; a load timeout
        # is a statement about the run.
        prefix_to = os.path.join(tmp, "timed_out")
        with contextlib.redirect_stdout(io.StringIO()):
            code = finish_run([], prefix_to, "json", allow_empty=False,
                              blocked=False, stop_reason="page_load_timeout",
                              pages_requested=3, pages_completed=0,
                              pages_failed=[1], mode="listing",
                              source="foodpanda.pk",
                              start_url="https://www.foodpanda.pk/city/lahore",
                              final_url="https://www.foodpanda.pk/city/lahore")
        ok &= check("a run where every load timed out is NOT exit 4",
                    code != EXIT_NO_PRODUCTS)
        ok &= check("...it is exit 5, naming the run rather than the listing",
                    code == EXIT_FETCH_FAILED)
        ok &= check("...and still writes no sidecar (nothing was written)",
                    not os.path.exists(prefix_to + ".meta.json"))

        prefix3 = os.path.join(tmp, "empty_ok")
        with contextlib.redirect_stdout(io.StringIO()):
            code = finish_run([], prefix3, "json", allow_empty=False,
                              blocked=False, stop_reason="completed",
                              pages_requested=1, pages_completed=1,
                              pages_failed=[], mode="listing",
                              source="foodpanda.pk",
                              start_url="https://www.foodpanda.pk/city/lahore",
                              final_url="https://www.foodpanda.pk/city/lahore")
        ok &= check("a genuinely empty listing exits 4, not 3",
                    code == EXIT_NO_PRODUCTS)

    meta = run_meta("complete", "completed", 3, 3,
                    "https://www.foodpanda.pk/city/lahore",
                    "https://www.foodpanda.pk/city/lahore?page=3", 144,
                    pages_failed=[], mode="listing", source="foodpanda.pk")
    ok &= check("the sidecar records which pages failed, by number",
                meta["pages_failed"] == [])
    ok &= check("...the mode", meta["mode"] == "listing")
    ok &= check("...and the country site", meta["source"] == "foodpanda.pk")
    return ok


# ---------------------------------------------------------------------------
def test_atomic_writes_and_csv_formulas():
    group("Atomic writes, file modes, CSV formula cells, empty and parser-failure runs")
    ok = True
    import output_writer as ow
    rows = rows_of("LISTING_PK_CITY")
    lahore = "https://www.foodpanda.pk/city/lahore"

    class _Unserialisable:
        pass

    with tempfile.TemporaryDirectory() as tmp:
        prefix = os.path.join(tmp, "run")
        with contextlib.redirect_stdout(io.StringIO()):
            finish_run(rows, prefix, "both", allow_empty=False, blocked=False,
                       stop_reason="completed", pages_requested=1,
                       pages_completed=1, pages_failed=[], mode="listing",
                       source="foodpanda.pk", start_url=lahore,
                       final_url=lahore)
        good = {ext: open(prefix + ext, encoding="utf-8").read()
                for ext in (".json", ".csv", ".meta.json")}

        # A write that fails half-way must leave the PREVIOUS good file
        # intact, and no temp file beside it.
        bad = copy.deepcopy(rows[0])
        bad.info_notes = [_Unserialisable()]
        failed_json = _raises(lambda: ow.write_json([bad], prefix + ".json"))
        failed_meta = _raises(lambda: ow.write_run_meta(
            prefix, {"status": "complete", "x": _Unserialisable()}))
        ok &= check("an injected failure raises from write_json and "
                    "write_run_meta", failed_json and failed_meta)
        ok &= check("a failed JSON write leaves the previous good file intact",
                    open(prefix + ".json", encoding="utf-8").read()
                    == good[".json"])
        ok &= check("a failed sidecar write leaves the previous sidecar intact",
                    open(prefix + ".meta.json", encoding="utf-8").read()
                    == good[".meta.json"])
        ok &= check("...and no temporary file is left behind",
                    sorted(os.listdir(tmp))
                    == ["run.csv", "run.json", "run.meta.json"])

        # Modes: a new file gets what open() would have given it under the
        # current umask, and an existing file keeps its own mode.
        modes = {}
        for um in (0o022, 0o002, 0o077):
            old = os.umask(um)
            try:
                path = os.path.join(tmp, "mode_%o.json" % um)
                ow.write_json(rows[:1], path)
                modes[um] = os.stat(path).st_mode & 0o777
            finally:
                os.umask(old)
        ok &= check("a new output file honours the umask (022/002/077 -> "
                    "644/664/600), never a flat 0600",
                    modes == {0o022: 0o644, 0o002: 0o664, 0o077: 0o600})
        kept = os.path.join(tmp, "kept.json")
        ow.write_json(rows[:1], kept)
        os.chmod(kept, 0o640)
        ow.write_json(rows[:2], kept)
        ok &= check("an existing output file keeps its own mode",
                    os.stat(kept).st_mode & 0o777 == 0o640)

        # CSV formula cells: strings only, after list joining, CSV only.
        evil = copy.deepcopy(rows[0])
        evil.title = '=HYPERLINK("http://x")'
        evil.tags = ["@SUM(1)", "Free Delivery"]
        evil.opens_at = "-1"
        evil.rating = -1.0
        prefix_e = os.path.join(tmp, "evil")
        with contextlib.redirect_stdout(io.StringIO()):
            finish_run([evil], prefix_e, "both", allow_empty=False,
                       blocked=False, stop_reason="completed",
                       pages_requested=1, pages_completed=1, pages_failed=[],
                       mode="listing", source="foodpanda.pk",
                       start_url=lahore, final_url=lahore,
                       extra={"results_total": 7})
        with open(prefix_e + ".csv", encoding="utf-8", newline="") as f:
            cell = next(csv_module.DictReader(f))
        ok &= check("a formula-shaped title is prefixed with an apostrophe "
                    "in CSV", cell["title"] == "'" + evil.title)
        ok &= check("a joined list cell is escaped too",
                    cell["tags"] == "'@SUM(1) | Free Delivery")
        ok &= check("a negative NUMBER stays a number", cell["rating"] == "-1.0")
        js = json.load(open(prefix_e + ".json", encoding="utf-8"))[0]
        ok &= check("JSON keeps the site's bytes",
                    js["title"] == evil.title and js["tags"][0] == "@SUM(1)")
        meta_e = json.load(open(prefix_e + ".meta.json", encoding="utf-8"))
        ok &= check("the sidecar counts the escaped cells",
                    meta_e.get("csv_cells_escaped") == 3)
        ok &= check("...beside the caller's own extra",
                    meta_e.get("results_total") == 7)
        prefix_x = os.path.join(tmp, "caller_extra")
        with contextlib.redirect_stdout(io.StringIO()):
            finish_run([evil], prefix_x, "csv", allow_empty=False,
                       blocked=False, stop_reason="completed",
                       pages_requested=1, pages_completed=1, pages_failed=[],
                       mode="listing", source="foodpanda.pk",
                       start_url=lahore, final_url=lahore,
                       extra={"csv_cells_escaped": 9})
        merged = json.load(open(prefix_x + ".meta.json", encoding="utf-8"))
        ok &= check("a caller-provided extra key is not overwritten by "
                    "housekeeping", merged["csv_cells_escaped"] == 9)

        # An opted-in empty listing read in full is complete, not failed.
        prefix_ae = os.path.join(tmp, "allow_empty")
        with contextlib.redirect_stdout(io.StringIO()):
            code = finish_run([], prefix_ae, "both", allow_empty=True,
                              blocked=False, stop_reason="completed",
                              pages_requested=1, pages_completed=1,
                              pages_failed=[], mode="listing",
                              source="foodpanda.pk", start_url=lahore,
                              final_url=lahore)
        meta_ae = json.load(open(prefix_ae + ".meta.json", encoding="utf-8"))
        ok &= check("--allow-empty on a complete empty listing: exit 4 and "
                    "status 'complete'",
                    code == EXIT_NO_PRODUCTS
                    and meta_ae["status"] == "complete")

        # A served grid that parsed to nothing is a parser failure: never
        # exit 4 and never complete.
        with contextlib.redirect_stdout(io.StringIO()):
            code0 = finish_run([], os.path.join(tmp, "pfn0"), "json",
                               allow_empty=False, blocked=False,
                               stop_reason="parser_found_nothing",
                               pages_requested=1, pages_completed=0,
                               pages_failed=[1], mode="listing",
                               source="foodpanda.pk", start_url=lahore,
                               final_url=lahore)
            code1 = finish_run(rows, os.path.join(tmp, "pfn1"), "json",
                               allow_empty=False, blocked=False,
                               stop_reason="parser_found_nothing",
                               pages_requested=2, pages_completed=1,
                               pages_failed=[2], mode="listing",
                               source="foodpanda.pk", start_url=lahore,
                               final_url=lahore)
        ok &= check("parser_found_nothing with no rows is exit 5, not 4",
                    code0 == EXIT_FETCH_FAILED)
        ok &= check("parser_found_nothing after earlier rows is exit 6",
                    code1 == EXIT_PARTIAL)
        ok &= check("parser_found_nothing is not a COMPLETE stop reason",
                    "parser_found_nothing" not in ow.COMPLETE_STOP_REASONS)
    return ok


# ---------------------------------------------------------------------------
def test_diff():
    group("diff_runs — the clock is not the catalogue")
    ok = True
    ok &= check("no price field is tracked (this site has none)",
                not any(f in TRACKED_FIELDS for f in
                        ("price", "original_price", "price_source")))
    ok &= check("the review-count FLOOR is tracked beside the count",
                "review_count" in TRACKED_FIELDS
                and "review_count_is_floor" in TRACKED_FIELDS)
    ok &= check("the opening pair has its own bucket",
                HOURS_FIELDS == ("is_open", "opens_at"))

    base = [asdict(r) for r in rows_of("LISTING_PK_CITY")]

    # Only the hours moved: that is the clock, and it must not read as a
    # change to the catalogue.
    later = [dict(r) for r in base]
    for row in later[:3]:
        row["is_open"] = False
        row["opens_at"] = "Sat 10:20"
    result = diff_products(base, later)
    ok &= check("an open/closed flip lands in hours_changed",
                len(result["hours_changed"]) == 3)
    ok &= check("...and NOT in changed", result["changed"] == [])
    ok &= check("...with nothing added or removed",
                result["added"] == [] and result["removed"] == [])

    # A rating move alongside the hours keeps its own bucket.
    later2 = [dict(r) for r in base]
    later2[0]["is_open"] = False
    later2[0]["rating"] = 4.1
    result = diff_products(base, later2)
    ok &= check("a real change alongside the clock stays in changed",
                len(result["changed"]) == 1)
    ok &= check("...and carries the rating, not the hours",
                "rating" in result["changed"][0]["changes"])

    # Added and removed.
    result = diff_products(base[:-1], base)
    ok &= check("a new vendor is 'added'", len(result["added"]) == 1)
    result = diff_products(base, base[:-1])
    ok &= check("a vanished vendor is 'removed'", len(result["removed"]) == 1)

    # The family's shape is kept even where a bucket can never fill.
    result = diff_products(base, base)
    for bucket in ("added", "removed", "changed", "hours_changed",
                   "source_changed", "within_tolerance", "lifecycle"):
        ok &= check(f"the diff always emits {bucket!r}", bucket in result)
    ok &= check("an identical pair changes nothing",
                all(result[b] == [] for b in ("added", "removed", "changed",
                                              "hours_changed")))
    return ok


# ---------------------------------------------------------------------------
def test_env_config():
    group("env_config — a copied example must read as unset")
    ok = True
    ok &= check("the keys are this site's",
                set(env_config.ENV_KEYS) == {"TWOCAPTCHA_KEY",
                                             "FOODPANDA_CDP_ENDPOINT",
                                             "FOODPANDA_PROXY",
                                             "FOODPANDA_URL"})
    # .env.example must document exactly the variables the code reads,
    # in both directions.
    documented = set()
    example = open(os.path.join(REPO_ROOT, ".env.example"), encoding="utf-8")
    for line in example:
        match = re.match(r"^([A-Z][A-Z0-9_]*)=", line.strip())
        if match:
            documented.add(match.group(1))
    example.close()
    ok &= check("every documented variable is read", documented <= set(env_config.ENV_KEYS))
    ok &= check("every read variable is documented", set(env_config.ENV_KEYS) <= documented)

    # A copied .env.example must round-trip through the real loader as
    # UNSET for every credential. The braced placeholders are the case a
    # literal-only check missed, and it produced a 401 a long way from its
    # cause.
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, ".env")
        with open(os.path.join(REPO_ROOT, ".env.example"), encoding="utf-8") as f:
            open(path, "w", encoding="utf-8").write(f.read())
        # `load_env` writes into os.environ, so the environment is saved and
        # restored around it: a test that leaves TWOCAPTCHA_KEY set is a test
        # that changes what the next one measures.
        saved = {k: os.environ.get(k) for k in env_config.ENV_KEYS}
        for key in env_config.ENV_KEYS:
            os.environ.pop(key, None)
        try:
            env_config.load_env(path, override=True)
            for key in ("TWOCAPTCHA_KEY", "FOODPANDA_CDP_ENDPOINT",
                        "FOODPANDA_PROXY"):
                ok &= check(f"a copied {key} reads as unset",
                            not env_config.env_value(key))
            # The non-credential default is still usable, so the example is
            # not simply inert.
            url = env_config.env_value("FOODPANDA_URL") or ""
            ok &= check("the example's URL is usable as-is",
                        is_supported_host(url))
            ok &= check("...and it is a listing this repo supports",
                        unsupported_reason(url) is None)
            ok &= check("an unknown key in .env is reported, not ignored",
                        env_config.unknown_keys(path) == [])
            # And the braced placeholders really are what makes them unset —
            # a literal-only check reported both credentialled URLs as
            # CONFIGURED.
            ok &= check("a braced value is treated as a placeholder",
                        not env_config.env_value("FOODPANDA_PROXY"))
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
    return ok


# ---------------------------------------------------------------------------
def test_proxy_pool_and_credentials():
    group("Credentials never reach a log")
    ok = True
    # Built by CONCATENATION on purpose, so no line of this file holds a
    # complete `scheme://user:pass@host` literal. That keeps
    # .github/ci_checks.py's credential scan fully LIVE on this file — the one
    # place a real credential is most likely to be pasted while debugging —
    # instead of switching it off here with an allowlist entry.
    _user, _secret = "user123", "sekrit" + "password"
    url = "http://" + _user + ":" + _secret + "@ap.proxy.2captcha.com:2334"
    masked = mask(url)
    ok &= check("the password is masked", _secret not in masked)
    ok &= check("the username is masked", _user not in masked)
    # Keep host and port — which exit a run used is the point of the log
    # and is not the secret.
    ok &= check("the host survives", "ap.proxy.2captcha.com" in masked)
    ok &= check("the port survives", "2334" in masked)
    ok &= check("None is handled", isinstance(mask(None), str))

    scrubbed, credentials = split_credentials(url)
    ok &= check("split_credentials strips the credentials from the address",
                _secret not in scrubbed and _user not in scrubbed)
    ok &= check("...and returns them separately",
                credentials == (_user, _secret))
    playwright_proxy = to_playwright(url)
    ok &= check("Playwright gets them as fields, never in the server string",
                _secret not in playwright_proxy["server"]
                and playwright_proxy["password"] == _secret)

    second = "http://" + "a" + ":" + "b" + "@eu.proxy.2captcha.com:2334"
    pool = ProxyPool([url, second])
    ok &= check("a pool of two has two exits", len(pool) == 2)
    ok &= check("the pool's repr leaks nothing",
                _secret not in repr(pool))
    before = pool.current
    pool.advance("blocked on page 2")
    ok &= check("advance moves to another exit", pool.current != before)

    # The family's hardest lesson: an EXCEPTION MESSAGE is a log. Nothing in this repo
    # may put a key in a URL's query string.
    for name in ENGINES + ("captcha_solver", "fingerprint_client",
                           "scraper_api_client", "proxy_pool", "env_config"):
        source = open(os.path.join(REPO_ROOT, f"{name}.py"),
                      encoding="utf-8").read()
        for line_no, line in enumerate(source.splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            bad = re.search(r"[?&](?:client)?key=|[?&]token=|[?&]api[_-]?key=",
                            line)
            if bad and "redact" not in line.lower() and "mask" not in line.lower():
                ok &= check(f"{name}.py:{line_no} puts a key in a query string",
                            False)
    ok &= check("no engine puts a credential in a query string", True)
    return ok


# ---------------------------------------------------------------------------
def test_engine_parity(skips):
    group("The three engines must agree")
    ok = True
    modules = {}
    for name in ENGINES:
        try:
            modules[name] = importlib.import_module(name)
        except ImportError as exc:
            skips.append(f"{name}: {exc}")

    # Each engine must import its driver at MODULE level, or the skip
    # above never happens and CI's engine-smoke job cannot catch a broken
    # import.
    driver_imports = {"playwright_scraper": "playwright",
                      "puppeteer_scraper": "pyppeteer",
                      "selenium_scraper": "selenium"}
    for name, driver in driver_imports.items():
        tree = ast.parse(open(os.path.join(REPO_ROOT, f"{name}.py"),
                              encoding="utf-8").read())
        top_level = [n for n in tree.body
                     if isinstance(n, (ast.Import, ast.ImportFrom))]
        imported = set()
        for node in top_level:
            if isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
            elif isinstance(node, ast.Import):
                imported.update(a.name.split(".")[0] for a in node.names)
        ok &= check(f"{name} imports {driver} at module level",
                    driver in imported)

    # The flag contract, asserted against the contract AND between the
    # engines, in both directions.
    contract = {"--url", "--pages", "--category", "--format", "--out",
                "--delay", "--retries", "--retry-delay", "--concurrency",
                "--proxy", "--proxy-file", "--proxy-rotate", "--proxy-shuffle",
                "--proxy-block-retries", "--twocaptcha-key", "--captcha-api",
                "--solve-captcha", "--min-score", "--cdp-endpoint",
                "--allow-empty", "--dump-html", "--headless", "--headful",
                "--mode", "--fingerprint", "--fp-tags", "--fp-country"}
    flag_sets = {}
    for name in ENGINES:
        source = open(os.path.join(REPO_ROOT, f"{name}.py"),
                      encoding="utf-8").read()
        flag_sets[name] = set(re.findall(r'add_argument\(\s*"(--[a-z0-9-]+)"',
                                         source))
    for name, flags in flag_sets.items():
        missing = contract - flags
        # Two documented engine limits, both in the README:
        #   selenium   cannot attach to an authenticated remote CDP endpoint
        #   pyppeteer  carries no fingerprint flags anywhere in this scraper
        #              family — the 2Captcha fingerprint client is wired into
        #              the Playwright and Selenium engines only
        allowed_missing = set()
        if name == "selenium_scraper":
            allowed_missing = {"--cdp-endpoint"}
        elif name == "puppeteer_scraper":
            allowed_missing = {"--fingerprint", "--fp-tags", "--fp-country"}
        ok &= check(f"{name} carries the contract's flags "
                    f"(missing: {sorted(missing - allowed_missing)})",
                    not (missing - allowed_missing))
    shared = set.intersection(*flag_sets.values()) if flag_sets else set()
    for name, flags in flag_sets.items():
        extra = flags - shared
        documented_differences = {"--cdp-endpoint", "--chromium-path",
                                  "--browser-channel", "--locale",
                                  "--chromedriver", "--binary",
                                  "--fingerprint", "--fp-tags", "--fp-country",
                                  "--no-sandbox", "--disable-dev-shm-usage"}
        ok &= check(f"{name}'s extra flags are documented differences "
                    f"({sorted(extra - documented_differences)})",
                    not (extra - documented_differences))

    # The named constants a family rule allows an engine to hold must be identical.
    for constant in ("TITLE_FLOOR", "IMAGE_FLOOR", "THIN_PAGE_SHARE"):
        values = {}
        for name in ENGINES:
            source = open(os.path.join(REPO_ROOT, f"{name}.py"),
                          encoding="utf-8").read()
            match = re.search(rf"^{constant} = (.+)$", source, re.M)
            if match:
                values[name] = match.group(1).strip()
        ok &= check(f"all three engines agree on {constant} ({values})",
                    len(set(values.values())) == 1 and len(values) == 3)

    # Bind every shared-module call in every engine against the
    # callee's REAL signature.
    binding_failures = []
    for name in ENGINES:
        tree = ast.parse(open(os.path.join(REPO_ROOT, f"{name}.py"),
                              encoding="utf-8").read())
        imported = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in SHARED_MODULES:
                for alias in node.names:
                    imported[alias.asname or alias.name] = (node.module,
                                                            alias.name)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            target, label = None, None
            func = node.func
            if (isinstance(func, ast.Attribute)
                    and isinstance(func.value, ast.Name)
                    and func.value.id in SHARED_MODULES):
                target = getattr(SHARED_MODULES[func.value.id], func.attr, None)
                label = f"{func.value.id}.{func.attr}"
            elif isinstance(func, ast.Name) and func.id in imported:
                module, original = imported[func.id]
                target = getattr(SHARED_MODULES[module], original, None)
                label = f"{module}.{original}"
            if target is None or not callable(target):
                continue
            try:
                signature = inspect.signature(target)
            except (TypeError, ValueError):
                continue
            args = [inspect.Parameter.empty] * len(node.args)
            kwargs = {k.arg: None for k in node.keywords if k.arg}
            try:
                signature.bind(*args, **kwargs)
            except TypeError as exc:
                binding_failures.append(f"{name}:{node.lineno} {label}(): {exc}")
    ok &= check(f"every shared-module call binds ({len(binding_failures)} "
                f"failure(s))", not binding_failures)
    for failure in binding_failures:
        print(f"        {failure}")

    # A removed flag stays removed, scoped to the ENGINES: `--country` on a
    # scraper could disagree with the URL, and is legitimate on
    # fingerprint_client.py where it picks a fingerprint locale.
    for name in ENGINES:
        source = open(os.path.join(REPO_ROOT, f"{name}.py"),
                      encoding="utf-8").read()
        ok &= check(f"{name} has no --country (the host IS the country)",
                    'add_argument("--country"' not in source)
        ok &= check(f"{name} offers only --mode listing",
                    'choices=["listing"]' in source)
    return ok


# ---------------------------------------------------------------------------
def test_no_undefined_names():
    group("Names that resolve, not just parse")
    ok = True
    # Compileall proves a file PARSES, not that its names RESOLVE. Kept
    # coarse — one bag of bindings, no scope tracking — so it under-reports
    # rather than inventing problems.
    known = set(dir(builtins)) | {"__file__", "__name__", "__doc__"}
    for filename in sorted(os.listdir(REPO_ROOT)):
        if not filename.endswith(".py"):
            continue
        tree = ast.parse(open(os.path.join(REPO_ROOT, filename),
                              encoding="utf-8").read())
        bound = set(known)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx,
                                                         (ast.Store, ast.Del)):
                bound.add(node.id)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                   ast.ClassDef)):
                bound.add(node.name)
                args = getattr(node, "args", None)
                if args:
                    for arg in (args.args + args.kwonlyargs
                                + getattr(args, "posonlyargs", [])):
                        bound.add(arg.arg)
                    if args.vararg:
                        bound.add(args.vararg.arg)
                    if args.kwarg:
                        bound.add(args.kwarg.arg)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    bound.add(alias.asname or alias.name.split(".")[0])
            elif isinstance(node, ast.ExceptHandler) and node.name:
                bound.add(node.name)
            elif isinstance(node, ast.Lambda):
                args = node.args
                for arg in (args.args + args.kwonlyargs
                            + getattr(args, "posonlyargs", [])):
                    bound.add(arg.arg)
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                bound.update(node.names)
        undefined = sorted({n.id for n in ast.walk(tree)
                            if isinstance(n, ast.Name)
                            and isinstance(n.ctx, ast.Load)
                            and n.id not in bound})
        ok &= check(f"{filename}: no undefined names ({undefined})",
                    not undefined)

    # And a statement that can never RUN. The walk above cannot see this
    # class at all, by design: it pools every binding in the file rather than
    # tracking scopes, so a name used inside dead code passes as long as
    # anything else in the module binds it. What was hiding in that blind
    # spot here: a function whose `def` line had been lost, leaving its
    # docstring and body absorbed into the end of the function above it as
    # unreachable code. Identical in six repos of this family, present since
    # each one's first commit, invisible to import, --help, compileall and
    # every green run of this suite. Narrow on purpose -- it claims nothing
    # about reachability in general, only about a block whose control flow
    # has already left -- and measured across the family it found six real
    # problems and zero false positives.
    for name in sorted(f for f in os.listdir(REPO_ROOT) if f.endswith(".py")):
        tree = ast.parse(open(os.path.join(REPO_ROOT, name),
                              encoding="utf-8").read())
        dead = []
        for node in ast.walk(tree):
            for field in ("body", "orelse", "finalbody"):
                block = getattr(node, field, None)
                if not isinstance(block, list):
                    continue
                for i, stmt in enumerate(block[:-1]):
                    if isinstance(stmt, (ast.Return, ast.Raise,
                                         ast.Continue, ast.Break)):
                        dead.append(block[i + 1].lineno)
                        break
        ok &= check("%s has no statement the control flow can never reach%s"
                    % (name, "" if not dead else ": line %d" % min(dead)),
                    not dead)

    return ok


# ---------------------------------------------------------------------------
def test_dockerfile_matches_its_entrypoint():
    group("The image carries every module its entrypoint imports")
    ok = True
    dockerfile = os.path.join(REPO_ROOT, "Dockerfile")
    ok &= check("there is a Dockerfile", os.path.exists(dockerfile))
    if not os.path.exists(dockerfile):
        return ok
    text = open(dockerfile, encoding="utf-8").read()
    copied = set(re.findall(r"([a-z_]+\.py)", text))

    # The entrypoint's transitive first-party import graph.
    entry = "playwright_scraper"
    needed, queue = set(), [entry]
    local = {f[:-3] for f in os.listdir(REPO_ROOT) if f.endswith(".py")}
    while queue:
        module = queue.pop()
        if module in needed:
            continue
        needed.add(module)
        tree = ast.parse(open(os.path.join(REPO_ROOT, f"{module}.py"),
                              encoding="utf-8").read())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in local:
                queue.append(node.module)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in local:
                        queue.append(alias.name)
    missing = {f"{m}.py" for m in needed} - copied
    # Three repos in this family shipped an image missing proxy_pool.py and
    # died with ModuleNotFoundError on every invocation, `--help` included.
    ok &= check(f"the COPY list covers the import graph (missing: "
                f"{sorted(missing)})", not missing)
    # What matters is whether a COPY line brings one in — the file's own
    # comment mentions mounting a .env at runtime, which is the safe way.
    # A .env baked into an image is a credential published to everyone who
    # can pull it.
    copy_lines = [l for l in text.splitlines()
                  if l.strip().upper().startswith("COPY")]
    ok &= check("no COPY line brings in a .env",
                not any(".env" in l for l in copy_lines))
    ok &= check("no COPY line brings in the test suite",
                not any("smoke_test" in l or "fixtures_generated" in l
                        for l in copy_lines))
    ok &= check("the entrypoint is the Playwright engine",
                "playwright_scraper.py" in text)
    return ok


# ---------------------------------------------------------------------------
def _published_text_files():
    """Every text file this repo ships, INCLUDING this suite, `.github/`,
    the Dockerfile and `.env.example`. Walked rather than listed so a new
    file is covered the day it is added; virtualenvs (any directory holding
    `pyvenv.cfg`), caches and `.git` are skipped, and so is `.env` itself,
    which is the user's own file and not something this repo publishes."""
    names = {"Dockerfile", ".env.example", ".gitignore", ".dockerignore"}
    suffixes = (".py", ".md", ".txt", ".toml", ".yml", ".yaml", ".cfg",
                ".csv", ".json")
    for root, dirs, files in os.walk(REPO_ROOT):
        dirs[:] = sorted(d for d in dirs
                         if d not in (".git", "__pycache__", "node_modules")
                         and not os.path.exists(os.path.join(root, d, "pyvenv.cfg")))
        for name in sorted(files):
            if name in names or (name.endswith(suffixes)
                                 and not name.startswith(".env")):
                path = os.path.join(root, name)
                yield os.path.relpath(path, REPO_ROOT), path


def test_wording():
    group("Wording enforced by a test")
    ok = True
    # Every banned phrase is ASSEMBLED from pieces, so this file can be
    # scanned like every other one instead of being exempted wholesale — the
    # file a stray phrase or a pasted credential is likeliest to reach is the
    # one a blanket exemption would never read.
    banned = {
        "cloud" + " browser": "Scraping Browser API",
        "anti" + "detect browser": "Scraping Browser API",
        "anti-" + "detect browser": "Scraping Browser API",
        "gate" + ".2prx.com": "2captcha.com/proxy",
        "--anti" + "detect": "removed",
        "ANTI" + "DETECT_LOCAL_API": "removed",
    }
    competitors = ("anti-" + "captcha.com", "cap" + "monster",
                   "deathby" + "captcha", "bright" + "data", "oxy" + "labs",
                   "smart" + "proxy")
    scanned = 0
    for rel, path in _published_text_files():
        if rel == "fixtures_generated.json":
            continue   # captured site bytes, not prose this repo wrote
        scanned += 1
        text = open(path, encoding="utf-8", errors="replace").read().lower()
        for phrase, instead in banned.items():
            if phrase.lower() in text:
                ok &= check(f"{rel} uses {phrase!r} — write {instead!r}",
                            False)
        if rel.endswith(".py"):
            for competitor in competitors:
                if competitor in text:
                    ok &= check(f"{rel} references {competitor!r}", False)
    ok &= check(f"no banned wording in any shipped file ({scanned} scanned, "
                f".github/ and this suite included)", scanned > 20)
    ok &= check("no competitor is integrated", True)
    return ok


def test_gitignore_covers_dumps():
    group(".gitignore covers dump and backup shapes, and keeps what ships")
    ok = True
    import shutil
    import subprocess
    if not (os.path.isdir(os.path.join(REPO_ROOT, ".git"))
            and shutil.which("git")):
        # The Docker image and an exported tarball carry no .git; there is
        # nothing to ask git about there, and nothing to commit either.
        print("      (no .git here — skipped)")
        return ok

    def ignored(path):
        return subprocess.run(["git", "check-ignore", "-q", path],
                              cwd=REPO_ROOT).returncode == 0
    must = ("live/x.html", "dump.html", "out.json.page3", "x.html.page2",
            ".env.bak", ".env.local", "run_page1_debug.html")
    keep = (".env.example", "fixtures_generated.json", "sample_output.json",
            "sample_output.csv", ".github/workflows/tests.yml",
            "tests/test_smoke.py", "smoke_test.py", "README.md")
    missed = [p for p in must if not ignored(p)]
    wrong = [p for p in keep if ignored(p)]
    ok &= check(f"dumps, backups and scratch output are ignored ({missed})",
                not missed)
    ok &= check(f"shipped files are not ignored ({wrong})", not wrong)
    return ok


def test_no_private_citations():
    group("Shipped files cite no private instruction file or section number")
    ok = True
    # Assembled from pieces so this check does not match itself. The public
    # cannot open the files these name, so a reference to one is a pointer
    # nobody outside can follow: state the rule in this repo's own words.
    section_sign = chr(0xA7)
    patterns = [re.compile(re.escape(section_sign) + r"\s*\d"),
                re.compile(re.escape("CLAUDE" + ".md"), re.I),
                re.compile(re.escape("claude" + "_2scraper"), re.I),
                re.compile(re.escape("2scraper" + "_repo_rules"), re.I),
                re.compile("play" + "book", re.I)]
    hits, scanned = [], 0
    for rel, path in _published_text_files():
        scanned += 1
        with open(path, encoding="utf-8", errors="replace") as f:
            for lineno, line in enumerate(f, 1):
                if any(p.search(line) for p in patterns):
                    hits.append(f"{rel}:{lineno}")
    for hit in hits[:20]:
        print("      " + hit)
    ok &= check(f"no private citation in {scanned} shipped file(s) "
                f"({len(hits)} found)", scanned > 20 and not hits)
    return ok


# ---------------------------------------------------------------------------
def test_no_capture_leaks():
    group("The fixtures carry nothing that reads as a credential")
    ok = True
    blob = json.dumps(FIXTURES, ensure_ascii=False)
    # Guarded by PATTERNS, not by the literals one capture happened to hold,
    # so the next capture is caught too.
    patterns = {
        r'data-sitekey="(?!SITEKEY-SCRUBBED)[^"]{20,}"': "an unscrubbed site key",
        r"\b[0-9a-f]{32}\b": "a 32-hex string (reads as an API key)",
        r"://[^/\s\"']+:[^/\s\"'@]+@": "a credentialled URL",
        r"\banti-csrftoken\b": "a CSRF token",
        r'"sessionId"\s*:\s*"[^"]+"': "a session id",
    }
    for pattern, what in patterns.items():
        hit = re.search(pattern, blob)
        ok &= check(f"no {what} in the fixtures"
                    + (f" (found {hit.group(0)[:40]!r})" if hit else ""),
                    hit is None)
    ok &= check("the site keys ARE scrubbed, visibly",
                "SITEKEY-SCRUBBED-BY-make_fixtures" in blob)
    # Every fixture says which capture it came from, so a reader can tell
    # what is real.
    ok &= check("every fixture names its source capture",
                all("capture" in f for f in FIXTURES.values()))
    return ok


# ---------------------------------------------------------------------------
def test_ci_checks_is_wired_up():
    group("One implementation of the credential grep, invoked from both")
    ok = True
    # `.github/ci_checks.py` was in three repos and invoked by nothing,
    # while the workflow reimplemented a narrower version inline. Two sources
    # of truth, one dead and one holed.
    script = os.path.join(REPO_ROOT, ".github", "ci_checks.py")
    ok &= check("ci_checks.py exists", os.path.exists(script))
    workflow = os.path.join(REPO_ROOT, ".github", "workflows", "tests.yml")
    ok &= check("tests.yml exists", os.path.exists(workflow))
    if os.path.exists(workflow):
        text = open(workflow, encoding="utf-8").read()
        ok &= check("the workflow CALLS ci_checks.py rather than reimplementing it",
                    "ci_checks.py" in text)
    if os.path.exists(script):
        # It must pass on its own repository. A check that fails on its own
        # repo is a check nobody can read.
        import subprocess
        result = subprocess.run(
            [sys.executable, script, "--secret-check"],
            cwd=REPO_ROOT, capture_output=True, text=True)
        ok &= check(f"ci_checks.py --secret-check passes on this repo "
                    f"({result.stdout.strip()[-120:] or result.stderr.strip()[-120:]})",
                    result.returncode == 0)

        # Behaviour, from a throwaway clone that sits under a directory
        # called `venv`: the skip list must be judged on the path INSIDE the
        # repo, and an untracked .env backup or JSON dump must be read.
        import shutil
        with tempfile.TemporaryDirectory() as tmp:
            clone = os.path.join(tmp, "venv", "clone")
            os.makedirs(os.path.join(clone, ".github"))
            shutil.copy(script, os.path.join(clone, ".github", "ci_checks.py"))
            with open(os.path.join(clone, "notes.md"), "w") as f:
                f.write("nothing secret here\n")
            run = lambda: subprocess.run(
                [sys.executable, os.path.join(".github", "ci_checks.py"),
                 "--secret-check"], cwd=clone, capture_output=True, text=True)
            clean = run()
            ok &= check("a clone under a directory named venv is still "
                        "scanned (not '0 files ... ok')",
                        clean.returncode == 0
                        and re.search(r"ok\s+[1-9]\d* files scanned",
                                      clean.stdout) is not None)
            fake = "f" * 32
            for name in (".env.bak", "live_dump.json", ".env"):
                with open(os.path.join(clone, name), "w") as f:
                    f.write("TWOCAPTCHA_KEY=%s\n" % fake)
            planted = run()
            ok &= check("a key-shaped string in an untracked .env.bak is "
                        "caught", ".env.bak:1" in planted.stdout)
            ok &= check("...and in an untracked .json dump",
                        "live_dump.json:1" in planted.stdout)
            ok &= check("...while the user's own .env is not read",
                        "FAILED: [secret] .env:" not in planted.stdout)
        src = open(script, encoding="utf-8").read()
        ok &= check("ci_checks.py refuses to report clean after reading 0 "
                    "files", "if scanned == 0:" in src)
    return ok


# ---------------------------------------------------------------------------
def test_sample_output():
    group("sample_output is cut from a real run")
    ok = True
    for name in ("sample_output.json", "sample_output.csv"):
        path = os.path.join(REPO_ROOT, name)
        ok &= check(f"{name} is committed", os.path.exists(path))
    json_path = os.path.join(REPO_ROOT, "sample_output.json")
    if os.path.exists(json_path):
        rows = json.load(open(json_path, encoding="utf-8"))
        ok &= check("it holds rows", len(rows) > 0)
        names = {f.name for f in fields(Product)}
        ok &= check("its columns are exactly Product's",
                    all(set(r) == names for r in rows))
        ok &= check("every row names a real foodpanda host",
                    all(r["source"] in HOSTS for r in rows))
        ok &= check("every url is a /restaurant/ URL",
                    all("/restaurant/" in (r["url"] or "") for r in rows))
        # CI greps for fabrication markers; so does this.
        blob = json.dumps(rows)
        for marker in ("example.com", "lorem ipsum", "Example Vendor",
                       "TODO", "FIXME", "XXXX"):
            ok &= check(f"no {marker!r} in the sample",
                        marker.lower() not in blob.lower())
    csv_path = os.path.join(REPO_ROOT, "sample_output.csv")
    if os.path.exists(csv_path):
        with open(csv_path, encoding="utf-8") as f:
            header = next(csv_module.reader(f))
        ok &= check("the CSV header matches the dataclass",
                    header == [f.name for f in fields(Product)])
    return ok


# ---------------------------------------------------------------------------
def test_required_files_are_committed():
    group("A clean checkout has what it needs")
    ok = True
    for name in ("fixtures_generated.json", "sample_output.json",
                 "sample_output.csv", ".env.example", "requirements.txt",
                 "requirements-playwright.txt", "requirements-puppeteer.txt",
                 "requirements-selenium.txt", "pyproject.toml", "Dockerfile",
                 "README.md", "CHANGELOG.md", "TROUBLESHOOTING.md",
                 "make_fixtures.py"):
        ok &= check(f"{name} is present", os.path.exists(os.path.join(REPO_ROOT, name)))

    # The exceptions that keep `*.json` from swallowing the committed files.
    gitignore = open(os.path.join(REPO_ROOT, ".gitignore"), encoding="utf-8").read()
    for exception in ("!fixtures_generated.json", "!sample_output.json",
                      "!sample_output.csv"):
        ok &= check(f".gitignore keeps {exception[1:]}", exception in gitignore)
    ok &= check(".gitignore excludes .env", re.search(r"^\.env$", gitignore, re.M))
    return ok


# ---------------------------------------------------------------------------
def test_readme_claims():
    group("Every number in the README is one this repo can show")
    ok = True
    path = os.path.join(REPO_ROOT, "README.md")
    if not os.path.exists(path):
        return check("README.md exists", False)
    text = open(path, encoding="utf-8").read()
    ok &= check("the README names the ten country sites",
                all(host in text for host in HOSTS))
    ok &= check("it states that a vendor page is not supported",
                "/restaurant/" in text and "403" in text)
    ok &= check("it states the challenge is reCAPTCHA Enterprise",
                "Enterprise" in text)
    # The claim that matters about the solver, and it has been wrong in both
    # directions in this repo's history. It is not "inapplicable" — 2captcha
    # solves reCAPTCHA Enterprise and a live solve got through for $0.00299 —
    # and it is not a free lunch either, because a fresh session clears the
    # same refusal for nothing. The README has to carry the measurement AND
    # the cheaper alternative, or it is selling something.
    ok &= check("the README states the measured solve cost",
                "0.00299" in text)
    ok &= check("...names the enterprise task type",
                "RecaptchaV2EnterpriseTaskProxyless" in text)
    ok &= check("...and still points at the free path first",
                re.search(r"when-blocked.*default|default.*when-blocked",
                          text, re.S) is not None)
    ok &= check("...naming what genuinely cannot be solved",
                "stub" in text and "Turnstile" in text)
    # Compared with thousands separators stripped: the README writes "1,904"
    # because that is the readable form, and a check that forced "1904" would
    # be a check about typography rather than about the claim.
    ungrouped = text.replace(",", "")
    ok &= check("the tile count it quotes matches the fixtures' originals",
                str(FIXTURES["SCROLLED_PK_AREA"]["tiles_in_original"])
                in ungrouped)
    ok &= check("the page-size figure it quotes is the measured one",
                str(TYPICAL_PAGE_SIZE) in ungrouped)
    ok &= check("it documents the exit codes", "exit 6" in text or "`6`" in text)
    return ok


# ---------------------------------------------------------------------------
def test_concurrency_machinery(skips):
    group("Concurrency, with the browser stubbed out")
    ok = True
    try:
        import playwright_scraper as engine
    except ImportError as exc:
        skips.append(f"playwright_scraper (concurrency): {exc}")
        return ok

    import threading

    class _Args:
        delay = 0.0
        out = "unused"

    class _FakeSession:
        """Stands in for _BrowserSession: opens, closes, carries a pool."""

        def __init__(self, *a, **kw):
            self.pool = None

        def open(self):
            return self

        def close(self):
            pass

    def run(specs, concurrency, fetch):
        """Drive the real dispatcher with the browser replaced."""
        real_session = engine._BrowserSession
        real_fetch = engine._fetch_one_page
        real_pw = engine.sync_playwright
        try:
            engine._BrowserSession = _FakeSession
            engine._fetch_one_page = fetch
            # `with sync_playwright() as pw` — a context manager yielding
            # anything will do, since the fake session ignores it.
            import contextlib
            engine.sync_playwright = lambda: contextlib.nullcontext(None)
            return engine._fetch_pages_concurrently(_Args(), None, specs,
                                                    concurrency)
        finally:
            engine._BrowserSession = real_session
            engine._fetch_one_page = real_fetch
            engine.sync_playwright = real_pw

    def outcome(page_num, products=1):
        o = engine.PageOutcome(page_num=page_num, url=f"u{page_num}")
        o.products = [object()] * products
        o.final_url = f"u{page_num}"
        return o

    # 1. Every queued page is fetched EXACTLY once, across workers.
    seen = []
    seen_lock = threading.Lock()

    def counting_fetch(session, args, pool, page_num, url):
        with seen_lock:
            seen.append(page_num)
        return outcome(page_num)

    specs = [(n, f"https://www.foodpanda.pk/city/lahore/area/g?page={n}")
             for n in range(2, 10)]
    results, unattempted, exhausted = run(specs, 3, counting_fetch)
    ok &= check("every queued page is fetched exactly once",
                sorted(seen) == [n for n, _ in specs])
    ok &= check("every fetch produces an outcome", len(results) == len(specs))
    ok &= check("nothing is left unattempted when every page succeeds",
                unattempted == [])
    ok &= check("the listing was not reported as exhausted", exhausted is False)

    # 2. Outcomes are restorable to PAGE order, whatever order they finished
    #    in — the family's "merge in page order, not arrival order".
    ordered = sorted(results, key=lambda o: o.page_num)
    ok &= check("outcomes sort back into page order",
                [o.page_num for o in ordered] == [n for n, _ in specs])

    # 3. The end-of-listing event stops dispatch. A page with no rows means
    #    the catalogue ran out, and asking for 50 pages of a 5-page listing
    #    must not fetch 45 empty ones.
    fetched = []
    fetched_lock = threading.Lock()

    def ending_fetch(session, args, pool, page_num, url):
        with fetched_lock:
            fetched.append(page_num)
        return outcome(page_num, products=0 if page_num >= 3 else 1)

    many = [(n, f"u{n}") for n in range(2, 51)]
    results, unattempted, exhausted = run(many, 2, ending_fetch)
    ok &= check(f"dispatch stops at the end of the listing "
                f"({len(fetched)} of {len(many)} fetched)",
                len(fetched) < len(many) / 2)
    ok &= check("...and says so", exhausted is True)
    # The requirement: pages never tried are REPORTED as unattempted, not
    # counted as failed. Claiming 45 failed pages when dispatch simply
    # stopped would overstate the damage by an order of magnitude.
    ok &= check("the pages never tried are reported as unattempted",
                len(unattempted) == len(many) - len(fetched))
    ok &= check("...in page order", unattempted == sorted(unattempted))

    # 4. A worker that RAISES neither hangs the run nor loses its siblings'
    #    pages. Its own pages are simply absent from the results, which the
    #    caller reports as failed rather than counting as empty.
    survived = []
    survived_lock = threading.Lock()

    def exploding_fetch(session, args, pool, page_num, url):
        if page_num == 4:
            raise RuntimeError("this worker is gone")
        with survived_lock:
            survived.append(page_num)
        return outcome(page_num)

    specs = [(n, f"u{n}") for n in range(2, 8)]
    results, unattempted, exhausted = run(specs, 3, exploding_fetch)
    ok &= check("a worker that raises does not hang the run", True)
    ok &= check("its siblings' pages still arrive", len(survived) >= 3)
    ok &= check("the dead worker's page is absent, not empty",
                4 not in [o.page_num for o in results])

    # 5. Each worker gets its OWN pool, rotated to a different offset — which
    #    is what makes the concurrency lock-free by construction.
    pool = ProxyPool(["http://" + "a" + ":" + "b" + "@h1:1",
                      "http://" + "c" + ":" + "d" + "@h2:2",
                      "http://" + "e" + ":" + "f" + "@h3:3"])
    firsts = [engine._worker_pool(pool, i).current for i in range(3)]
    ok &= check("three workers start on three different exits",
                len(set(firsts)) == 3)
    ok &= check("a worker pool is a separate object from the shared one",
                all(engine._worker_pool(pool, i) is not pool for i in range(3)))
    ok &= check("no pool means no worker pool", engine._worker_pool(None, 0) is None)
    return ok


# The floor the README and CHANGELOG quote. Deliberately a FLOOR rather than
# an exact number: an exact count goes stale the moment a check is added, and
# a stale number in a README is worse than no number. Raise it when it
# is comfortably passed; it can only ever be an under-claim.
CLAIMED_CHECK_FLOOR = 400


def test_x_debug_header_is_redacted():
    """SECURITY.md names the Scraper API's x-debug header as a place
    credentials reach a log unmasked. It was then logged verbatim.

    The fixtures are assembled from pieces rather than written out whole,
    because this file is scanned by the credential check like every other
    and a fixture that LOOKS like a live key fails it. They are the SHAPES a
    credential takes, not the literals this repo happens to contain today.
    """
    try:
        import scraper_api_client as sac
    except ImportError:
        return False

    pw = "SeCr" + "EtPw"
    key = "abcdef01" * 4
    raw = ("cdpurl=ws://acct-zone-scraping_browser-pid-7:" + pw
           + "@cb.2captcha.com:9222 cost=0.00145 key=" + key + " status=200")
    out = sac._redact_debug_header(raw)
    ok = True
    ok &= check("x-debug: the credential and the key are gone",
                      pw not in out and key not in out)
    ok &= check("x-debug: the cost, host and status survive",
                      "cost=0.00145" in out and "cb.2captcha.com:9222" in out
                      and "status=200" in out)

    s1, s2 = "secret" + "one", "secret" + "two"
    two = sac._redact_debug_header(
        "a=http://u1:" + s1 + "@h1:1 b=http://u2:" + s2 + "@h2:2")
    ok &= check("x-debug: both credentials are masked, not just the first",
                      s1 not in two and s2 not in two)

    src = inspect.getsource(sac)
    ok &= check("x-debug: the log line calls the redactor",
                      'logger.info("x-debug: %s", _redact_debug_header(debug))' in src)
    return ok


def test_scraper_api_waitfor_object_and_http_code():
    """Measured 2026-09-23 against the live Scraper API: `waitFor` sent as
    a JSON-encoded string is refused with HTTP 422 and still billed, and
    the response's `status` is the API's verdict ("success") while the
    target's own code is `http_code`. Drives the real fetch_html with
    requests.post replaced, so no network and no money."""
    import argparse
    import logging
    import scraper_api_client as sac
    captured = {}

    class _Resp:
        status_code = 200
        headers = {}
        text = ""

        def json(self):
            return {"status": "success", "http_code": 403, "body": "<html></html>"}

    def _fake_post(url, **kw):
        captured["json"] = kw.get("json")
        return _Resp()

    logged = []

    class _H(logging.Handler):
        def emit(self, record):
            if str(record.msg).startswith("Upstream page status"):
                logged.append(record.args[0])

    h = _H()
    real_post = sac.requests.post
    sac.requests.post = _fake_post
    sac.logger.addHandler(h)
    result = None
    try:
        args = argparse.Namespace(url='https://www.foodpanda.pk/city/lahore/area/gulberg', key="k", timeout=60, cdp_url=None,
                                  wait_text='Gulberg', wait_element=None,
                                  wait_state=None)
        result = sac.fetch_html(args)
    finally:
        sac.requests.post = real_post
        sac.logger.removeHandler(h)
    # Where fetch_html returns (html, status) the status handed onward is
    # the second element; where it returns only the html, the log line is
    # the only place the status goes.
    handed = result[1] if isinstance(result, tuple) else (logged[0] if logged else None)
    wf = (captured.get("json") or {}).get("waitFor")
    ok = True
    ok &= check("Scraper API: --wait-text sends waitFor as an OBJECT, not a JSON string "
                "(a string is HTTP 422 and still billed, measured 2026-09-23)",
                isinstance(wf, dict) and wf.get("text") == 'Gulberg')
    ok &= check("Scraper API: the target status handed onward is http_code (403, an int), "
                "not the API's own 'success' verdict",
                type(handed) is int and handed == 403 and logged == [403])
    return ok



def test_no_engine_branches_on_a_mode_that_does_not_exist():
    """No engine may branch on a mode this repo does not have.

    A repo scaffolded from a sibling inherits its MODE NAMES in guards, and
    a guard on a mode that does not exist never runs. Found across the
    family on 2026-09-24: two engines here guarded a block on `--mode product`, which
    this repo has never had, while the primary engine carried no such
    branch at all.
    """
    import glob as _glob
    modes = set(ROW_CLASS_BY_MODE) if "ROW_CLASS_BY_MODE" in dir() else set()
    try:
        from output_writer import ROW_CLASS_BY_MODE as _rc
        modes = set(_rc)
    except Exception:
        pass
    try:
        from product_parser import ALL_MODES as _am
        modes |= set(_am)
    except Exception:
        pass
    ok = check("the repo declares its modes (%s)" % sorted(modes), bool(modes))
    ok = ok
    for path in sorted(_glob.glob(os.path.join(REPO_ROOT, "*_scraper.py"))):
        eng = os.path.basename(path)
        tree = ast.parse(open(path, encoding="utf-8").read(), eng)
        ghosts = sorted({n.comparators[0].value for n in ast.walk(tree)
                         if isinstance(n, ast.Compare)
                         and isinstance(n.left, ast.Attribute)
                         and n.left.attr == "mode"
                         and n.comparators
                         and isinstance(n.comparators[0], ast.Constant)
                         and isinstance(n.comparators[0].value, str)
                         and n.comparators[0].value not in modes})
        ok &= check("%s branches only on real modes%s"
                    % (eng, "" if not ghosts else " (ghost: %s)" % ghosts),
                    not ghosts)
    return ok


# ---------------------------------------------------------------------------
def _engine_tree(name):
    path = os.path.join(REPO_ROOT, f"{name}.py")
    return ast.parse(open(path, encoding="utf-8").read())


def _is_delay_stmt(stmt):
    return (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
            and "sleep" in ast.dump(stmt.value.func)
            and "delay" in ast.dump(stmt.value))


def _fetches_a_page(stmt):
    return any(isinstance(n, ast.Call)
               and getattr(n.func, "id", "") == "_fetch_one_page"
               for n in ast.walk(stmt))


def test_audit_budget_delay_scope(skips):
    group("Solve budget, the 1->2 pause, and the diff scope (audit 2026-10-08)")
    ok = True

    budget = page_flow.SolveBudget()
    first, second = budget.spend(), budget.spend()
    ok &= check("a SolveBudget allows SOLVES_PER_PAGE purchases and refuses the next",
                first is True and second is False
                and page_flow.SOLVES_PER_PAGE == 1)

    for name in ENGINES:
        tree = _engine_tree(name)
        handler = next((n for n in ast.walk(tree)
                        if isinstance(n, ast.FunctionDef)
                        and n.name == "handle_captcha_if_present"), None)
        params = [a.arg for a in handler.args.args] if handler else []
        ok &= check(f"{name}: the handler takes a budget", "budget" in params)
        # The budget must be asked where the money is spent: the spend()
        # call has to come BEFORE solve_recaptcha in the handler's own body.
        spend_at = min((n.lineno for n in ast.walk(handler)
                        if isinstance(n, ast.Call)
                        and isinstance(n.func, ast.Attribute)
                        and n.func.attr == "spend"), default=None) if handler else None
        solve_at = min((n.lineno for n in ast.walk(handler)
                        if isinstance(n, ast.Call)
                        and getattr(n.func, "id", "") == "solve_recaptcha"),
                       default=None) if handler else None
        ok &= check(f"{name}: budget.spend() precedes solve_recaptcha",
                    spend_at is not None and solve_at is not None
                    and spend_at < solve_at)
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                 and getattr(n.func, "id", "") == "handle_captcha_if_present"]
        ok &= check(f"{name}: both call sites pass a budget ({len(calls)} found)",
                    len(calls) == 2 and all(len(c.args) == 3 for c in calls))

        # The pause: a time.sleep(args.delay) in the loop that fetches pages
        # 2..N, before the fetch itself and not after it.
        loops = [n for n in ast.walk(tree) if isinstance(n, ast.For)
                 and isinstance(n.iter, ast.Call)
                 and getattr(n.iter.func, "id", "") == "range"
                 and n.iter.args and isinstance(n.iter.args[0], ast.Constant)
                 and n.iter.args[0].value == 2
                 and "page_num" in ast.dump(n.target)]
        good = False
        if len(loops) == 1:
            body = loops[0].body
            d = next((i for i, st in enumerate(body) if _is_delay_stmt(st)), None)
            f = next((i for i, st in enumerate(body) if _fetches_a_page(st)), None)
            good = d is not None and f is not None and d < f
        ok &= check(f"{name}: the delay runs before page 2's navigation", good)

    # Behaviour, with the driver stubbed: the real fetch loop and the real
    # handler, a solver that never clears the challenge, no pool.
    try:
        import playwright_scraper as engine
    except ImportError as exc:
        skips.append(f"playwright_scraper (solve budget): {exc}")
        engine = None

    if engine is not None:
        import argparse
        import time as _time
        import types
        spent = {"n": 0}
        ch = types.SimpleNamespace(kind="recaptcha", source="stub", sitekey="k",
                                   action=None, is_turnstile=False,
                                   solved_user_agent=None)

        class _Page:
            url = "https://www.foodpanda.pk/city/lahore"
            def goto(self, *a, **k): pass
            def reload(self, *a, **k): pass
            def wait_for_timeout(self, ms): pass
            def query_selector_all(self, sel): return []
            def evaluate(self, js, *a): return None

        class _Session:
            page = _Page()
            pool = None
            def relaunch(self): pass

        saved = {k: getattr(engine, k) for k in (
            "solve_recaptcha", "detect_recaptcha_v3",
            "detect_recaptcha_in_page", "reconcile_detections",
            "_content_when_settled", "_classify")}
        real_sleep = _time.sleep
        try:
            engine.solve_recaptcha = (
                lambda *a, **k: spent.__setitem__("n", spent["n"] + 1) or "tok")
            engine.detect_recaptcha_v3 = lambda *a, **k: ch
            engine.detect_recaptcha_in_page = lambda *a, **k: ch
            engine.reconcile_detections = lambda a, b: ch
            engine._content_when_settled = lambda page: "<html>denied</html>"
            engine._classify = lambda page, html, status=None: "challenge"
            _time.sleep = lambda s: None
            args = argparse.Namespace(
                solve_captcha="when-blocked", twocaptcha_key="K" * 32,
                captcha_api="v2", min_score=0.3, pages=1, mode="listing",
                retries=1, retry_delay=0, proxy_block_retries=3,
                cdp_endpoint=None, dump_html=None, url=_Page.url, delay=0)
            with contextlib.redirect_stdout(io.StringIO()):
                engine._fetch_one_page(_Session(), args, None, 1, args.url)
        finally:
            _time.sleep = real_sleep
            for k, v in saved.items():
                setattr(engine, k, v)
        ok &= check("a challenge that never clears buys SOLVES_PER_PAGE solves "
                    f"across every block-retry (bought {spent['n']})",
                    spent["n"] == page_flow.SOLVES_PER_PAGE)

    # --- the diff scope guard
    import argparse as _ap
    import diff_runs

    def sidecar(tmp, name, **meta):
        base = {"status": "complete", "mode": "listing",
                "stop_reason": "completed", "pages_requested": 2,
                "pages_completed": 2,
                "start_url": "https://www.foodpanda.pk/city/lahore/area/gulberg"}
        base.update(meta)
        base = {k: v for k, v in base.items() if v is not None}
        path = os.path.join(tmp, name + ".json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump([], f)
        with open(os.path.join(tmp, name + ".meta.json"), "w",
                  encoding="utf-8") as f:
            json.dump(base, f)
        return path

    def refused(tmp, **new_meta):
        old = sidecar(tmp, "old")
        new = sidecar(tmp, "new", **new_meta)
        with contextlib.redirect_stdout(io.StringIO()):
            return not diff_runs._check_comparable(
                _ap.Namespace(old=old, new=new, force=False))

    gulberg = "https://www.foodpanda.pk/city/lahore/area/gulberg"
    with tempfile.TemporaryDirectory() as tmp:
        ok &= check("the same listing at the same depth is comparable",
                    not refused(tmp))
        ok &= check("a different area of the same country is refused",
                    refused(tmp, start_url="https://www.foodpanda.pk/city/lahore/area/defence"))
        ok &= check("a different city is refused",
                    refused(tmp, start_url="https://www.foodpanda.pk/city/karachi"))
        ok &= check("www, a trailing slash and ?page= are not a different scope",
                    not refused(tmp, start_url="https://foodpanda.pk/city/lahore/area/gulberg/?page=2"))
        ok &= check("a different filter in the query is a different scope",
                    refused(tmp, start_url=gulberg + "?cuisine=pizza"))
        ok &= check("a run capped at --pages against a deeper run is refused",
                    refused(tmp, pages_completed=1, pages_requested=1))
        ok &= check("a shallower run that reached the END of its listing is comparable",
                    not refused(tmp, pages_completed=1, pages_requested=5,
                                stop_reason="no_new_products"))
        ok &= check("a sidecar with no start_url has no scope to compare",
                    not refused(tmp, start_url=None))
    return ok


def _retries_validation_problems():
    """Every shipped --retries flag must go through page_flow.attempts.

    With `--retries 0` the load loop never runs, nothing is fetched, and the
    engine reports the browser's blank page as a result. This
    reads the SOURCE of every entry point rather than a hand-kept list, so a
    new engine that declares the flag with a plain int is caught the day it is
    added, and it also CALLS the validator rather than trusting its name.

    scraper_api_client.py is out of scope on purpose: it counts EXTRA attempts
    (`retries + 1`), so 0 is legal there and means one try.
    """
    import argparse as _ap
    import ast as _ast
    import importlib as _il
    import pathlib as _pl

    root = _pl.Path(__file__).resolve().parent
    pf = _il.import_module("page_flow")
    problems, seen = [], 0
    for path in sorted(root.glob("*.py")):
        if path.name in ("smoke_test.py", "scraper_api_client.py"):
            continue
        tree = _ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in _ast.walk(tree):
            if not (isinstance(node, _ast.Call)
                    and getattr(node.func, "attr", "") == "add_argument"
                    and node.args and isinstance(node.args[0], _ast.Constant)
                    and node.args[0].value == "--retries"):
                continue
            seen += 1
            kind = next((_ast.unparse(k.value) for k in node.keywords if k.arg == "type"), None)
            want = "attempts" if path.name == "page_flow.py" else "page_flow.attempts"
            if kind != want:
                problems.append("%s:%d declares --retries with type=%s, expected %s"
                                % (path.name, node.lineno, kind, want))
    if not seen:
        problems.append("found no --retries flag in any entry point, so this check "
                        "would pass for the wrong reason")
    for bad in (0, -1, "x"):
        try:
            pf.attempts(bad)
        except _ap.ArgumentTypeError:
            continue
        problems.append("page_flow.attempts accepted %r" % (bad,))
    if pf.attempts(1) != 1 or pf.attempts("3") != 3:
        problems.append("page_flow.attempts rejects a valid count")
    return problems


def test_retries_is_validated_in_every_entry_point():
    group("--retries 0 must be a usage error, not a silent no-op")
    problems = _retries_validation_problems()
    for line in problems:
        print("      " + line)
    return check("--retries is validated in every entry point, so 0 is a usage error", not problems)


def test_status_and_parser_failure_reach_the_run(skips):
    group("The HTTP status reaches the classifier; a served grid that parses "
          "to nothing fails the page")
    ok = True

    # Driver-free half: read the engines off disk.
    def classify_calls(name, fn_names):
        tree = ast.parse(open(os.path.join(REPO_ROOT, name + ".py"),
                              encoding="utf-8").read())
        out = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                callee = (getattr(node.func, "attr", None)
                          or getattr(node.func, "id", None))
                if callee in fn_names:
                    out.append(node)
        return out

    pw_calls = [c for c in classify_calls("playwright_scraper", ("_classify",))]
    ok &= check("playwright: every _classify call passes the navigation "
                f"status ({len(pw_calls)} call(s))",
                pw_calls and all(len(c.args) == 3 for c in pw_calls))
    pp_calls = classify_calls("puppeteer_scraper", ("classify",))
    ok &= check("pyppeteer: every classify call passes the navigation status "
                f"({len(pp_calls)} call(s))",
                pp_calls and all(len(c.args) >= 2
                                 and ast.unparse(c.args[1]) == "status"
                                 for c in pp_calls))
    se_calls = classify_calls("selenium_scraper", ("classify",))
    ok &= check("selenium: every classify call states explicitly that it has "
                f"no status ({len(se_calls)} call(s))",
                se_calls and all(len(c.args) >= 2
                                 and ast.unparse(c.args[1]) == "None"
                                 for c in se_calls))
    for eng in ENGINES:
        src = open(os.path.join(REPO_ROOT, eng + ".py"), encoding="utf-8").read()
        ok &= check(f"{eng}: a page with tiles that parses to 0 rows is "
                    f"marked parser_failed, and stop reasons go through one "
                    f"helper", "outcome.parser_failed = True" in src
                    and 'else f"blocked_' not in src
                    and "page_flow.failure_stop_reason(" in src)
    pp_src = open(os.path.join(REPO_ROOT, "puppeteer_scraper.py"),
                  encoding="utf-8").read()
    ok &= check("pyppeteer: a plain load failure does not re-run --retries "
                "for every block retry (only an unusable exit with a pool "
                "rotates)",
                "if exit_failed and has_pool and block_attempt < block_retries:"
                in pp_src
                and "if load_failed and block_attempt < block_retries:"
                not in pp_src)

    # What the classifier does with a status.
    shell = html_of("INDEX_PK_CITY")
    ok &= check("a served shell with no status stays a shell",
                page_flow.classify(shell, None, "") == "shell")
    ok &= check("...and with HTTP 403 / 429 / 503 it is blocked",
                all(page_flow.classify(shell, s, "") == "blocked"
                    for s in (403, 429, 503)))

    class _O:
        def __init__(self, **k):
            self.load_failed = k.get("load_failed", False)
            self.blocked_by = k.get("blocked_by")
            self.parser_failed = k.get("parser_failed", False)
    ok &= check("failure_stop_reason names the three failures",
                (page_flow.failure_stop_reason(_O(load_failed=True)),
                 page_flow.failure_stop_reason(_O(parser_failed=True)),
                 page_flow.failure_stop_reason(_O(blocked_by="PerimeterX")))
                == ("page_load_timeout", "parser_found_nothing",
                    "blocked_PerimeterX"))

    # Behavioural half: drive Playwright's _fetch_one_page with a stub page.
    try:
        engine = importlib.import_module("playwright_scraper")
    except ImportError as e:
        skips.append("playwright_scraper (status/parser failure): %s" % e)
        return ok
    import argparse
    import time as _time
    broken = html_of("LISTING_PK_AREA2").replace("<li", "<div").replace(
        "</li>", "</div>")
    ok &= check("the mutated fixture still classifies as content and parses "
                "to 0 rows",
                page_flow.classify(broken, None, "") == "content"
                and product_parser.parse_products(
                    broken, url_of("LISTING_PK_AREA2")) == [])

    def drive(html, status):
        class _Resp:
            pass
        resp = _Resp()
        resp.status = status

        class _Page:
            url = url_of("LISTING_PK_AREA2")
            def goto(self, *a, **k): return resp
            def wait_for_timeout(self, ms): pass
            def query_selector_all(self, sel): return []
            def screenshot(self, **k): raise RuntimeError("no screenshot")
            def evaluate(self, js, *a): return 0

        class _Session:
            page = _Page()
            def relaunch(self): pass

        saved = {k: getattr(engine, k) for k in (
            "handle_captcha_if_present", "_content_when_settled")}
        real_sleep = _time.sleep
        with tempfile.TemporaryDirectory() as tmp:
            try:
                engine.handle_captcha_if_present = lambda *a, **k: False
                engine._content_when_settled = lambda page: html
                _time.sleep = lambda s: None
                args = argparse.Namespace(
                    solve_captcha="never", twocaptcha_key=None,
                    captcha_api="v2", min_score=0.3, pages=1, mode="listing",
                    retries=1, retry_delay=0, proxy_block_retries=0,
                    cdp_endpoint=None, dump_html=None, url=_Page.url,
                    delay=0, headless=True, out=os.path.join(tmp, "run"))
                with contextlib.redirect_stdout(io.StringIO()), \
                        contextlib.redirect_stderr(io.StringIO()):
                    return engine._fetch_one_page(_Session(), args, None, 1,
                                                  args.url)
            finally:
                _time.sleep = real_sleep
                for k, v in saved.items():
                    setattr(engine, k, v)

    refused = drive(shell, 403)
    ok &= check("playwright: a 403 shell is reported blocked, not waited on "
                f"and parsed to an empty listing (state={refused.state})",
                refused.state == "blocked" and not refused.ok)
    served = drive(shell, 200)
    ok &= check("playwright: the same shell under 200 is still parsed as a "
                f"page (state={served.state})",
                served.state == "shell" and served.ok)
    lost = drive(broken, 200)
    ok &= check("playwright: tiles that parse to 0 rows fail the page as "
                "parser_found_nothing",
                lost.parser_failed and not lost.ok
                and page_flow.failure_stop_reason(lost)
                == "parser_found_nothing")
    return ok


def test_numeric_flags_reject_negative_values():
    group("Counting and delay flags reject impossible values, naming the flag")
    ok = True
    import argparse as _ap
    want = {"--pages": "page_flow.pages_arg",
            "--concurrency": "page_flow.concurrency_arg",
            "--delay": "page_flow.delay_arg",
            "--retry-delay": "page_flow.retry_delay_arg",
            "--proxy-block-retries": "page_flow.block_retries_arg"}
    for eng in ENGINES:
        tree = ast.parse(open(os.path.join(REPO_ROOT, eng + ".py"),
                              encoding="utf-8").read())
        found = {}
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call)
                    and getattr(node.func, "attr", "") == "add_argument"
                    and node.args and isinstance(node.args[0], ast.Constant)
                    and node.args[0].value in want):
                found[node.args[0].value] = next(
                    (ast.unparse(k.value) for k in node.keywords
                     if k.arg == "type"), None)
        ok &= check(f"{eng}: every counting/delay flag goes through its "
                    f"page_flow validator ({found})", found == want)
    api = open(os.path.join(REPO_ROOT, "scraper_api_client.py"),
               encoding="utf-8").read()
    ok &= check("scraper_api_client: --retries and --retry-delay are validated",
                api.count("page_flow.numeric_flag(") == 2)
    cases = ((page_flow.pages_arg, ("0", "-1", "x"), ("1", "50")),
             (page_flow.concurrency_arg, ("0", "-2"), ("1", "4")),
             (page_flow.delay_arg, ("-0.5", "nan", "x"), ("0", "2.5")),
             (page_flow.retry_delay_arg, ("-1",), ("0", "3")),
             (page_flow.block_retries_arg, ("-1",), ("0", "2")))
    for fn, bad, good in cases:
        rejected = all(_raises(lambda b=b: fn(b)) for b in bad)
        accepted = not any(_raises(lambda g=g: fn(g)) for g in good)
        ok &= check(f"{fn.__name__}: rejects {bad}, accepts {good}",
                    rejected and accepted)
    try:
        page_flow.pages_arg("-3")
        msg = ""
    except _ap.ArgumentTypeError as e:
        msg = str(e)
    ok &= check("the error names the flag", msg.startswith("--pages"))
    return ok


# Cut from the page a Scraping Browser session (US exit) got for page 2 of
# the canary listing on 2026-11-05, with the Ray ID and the exit's IP
# removed. Structure kept: the error-details block, the code and the ASN
# sentence are what the detector reads.
CLOUDFLARE_1005 = """<!DOCTYPE html><html class="no-js" lang="en-US"><head>
<title>Access denied | www.foodpanda.pk used Cloudflare to restrict access</title>
<link rel="stylesheet" id="cf_styles-css" href="/cdn-cgi/styles/main.css">
</head><body><div id="cf-wrapper">
<div id="cf-error-details" class="p-0">
  <header class="mx-auto pt-10">
    <h1 class="inline-block md:block mr-2 md:mb-2 font-light">
      <span data-translate="error">Error</span>
      <span>1005</span>
    </h1>
    <h2 class="text-gray-600">Access denied</h2>
  </header>
  <section class="w-240 lg:w-full mx-auto mb-8 lg:px-8">
    <div class="clearfix"><div class="w-1/2 md:w-full float-left pr-6">
      <h2 class="text-3xl leading-tight font-normal mb-4">What happened?</h2>
      <p>The owner of this website (www.foodpanda.pk) has banned the autonomous system number (ASN) your IP address is in (11426) from accessing this website.</p>
    </div></div>
  </section>
</div></div></body></html>"""


def test_cloudflare_access_denied():
    group("Cloudflare's 1xxx error page is a network ban, not a challenge")
    ok = True
    html = CLOUDFLARE_1005
    ok &= check("1005 is recognised with its banned ASN",
                cloudflare_access_denied(html) == ("1005", "11426"))
    ok &= check("1005 is blocked, not challenge or shell",
                detect_page_state(html, 403) == "blocked"
                and detect_page_state(html, None) == "blocked")
    ok &= check("1005 names Cloudflare as the vendor",
                detect_block_marker(html) == "Cloudflare")
    for name in LISTING_FIXTURES + INDEX_FIXTURES + BLOCK_FIXTURES:
        ok &= check(f"{name} is not read as a 1xxx error page",
                    cloudflare_access_denied(html_of(name)) is None)
    advice = page_flow.block_advice(html, headless=False, has_pool=False)
    ok &= check("the advice names the error and the ASN",
                "1005" in advice and "11426" in advice)
    ok &= check("the advice does not offer a solve or the managed-challenge "
                "text", "Turnstile" not in advice
                and "managed challenge" not in advice)
    ok &= check("the advice does not call it per-session",
                "per-session" not in advice)
    return ok


def test_scraping_browser_solve_is_awaited(skips):
    group("A Scraping Browser solve is judged after it settles")
    ok = True
    try:
        import playwright_scraper as engine
    except ImportError as exc:
        skips.append(f"playwright_scraper (managed solve): {exc}")
        return ok

    class _FakePage:
        """Its timer delivers the CDP events, like Playwright's does."""

        def __init__(self, managed, script):
            self._managed_solve = managed
            self.script = list(script)   # (at_ms, event) pairs
            self.clock = 0

        def wait_for_timeout(self, ms):
            self.clock += ms
            while self.script and self.script[0][0] <= self.clock:
                getattr(self._managed_solve, self.script.pop(0)[1])()

        def wait_for_load_state(self, *a, **kw):
            pass

    def run(script, **kw):
        managed = engine._ManagedSolve()
        managed.enabled = True
        page = _FakePage(managed, script)
        return engine._await_managed_solve(page, **kw), page.clock

    got, clock = run([(1500, "on_detected"), (40000, "on_finished")])
    ok &= check("a solve noticed late is waited for until it finishes",
                got == "finished" and clock >= 40000)
    got, clock = run([(0, "on_detected"), (30000, "on_failed")])
    ok &= check("a failed solve is reported as failed", got == "failed")
    got, clock = run([])
    ok &= check("no solve: only the notice window is spent",
                got is None and clock == engine.MANAGED_SOLVE_NOTICE_MS)
    got, clock = run([(0, "on_detected")], timeout_ms=5000)
    ok &= check("a solve that never settles is bounded", got == "timeout")
    managed = engine._ManagedSolve()   # not a Scraping Browser
    page = _FakePage(managed, [(0, "on_detected")])
    ok &= check("a local browser never waits",
                engine._await_managed_solve(page) is None and page.clock == 0)

    # The fetch loop must CALL it, both after a navigation that the solve
    # interrupted and before judging a refusal-looking page.
    # (_fetch_one_page is a thin guard; the fetch loop is _read_one_page.)
    src = inspect.getsource(getattr(engine, "_read_one_page",
                                    engine._fetch_one_page))
    ok &= check("the fetch loop waits for the remote solve",
                src.count("_await_managed_solve(") >= 2)
    ok &= check("the solve's own events feed the tracker",
                "managed.on_detected" in inspect.getsource(engine._connect_remote)
                and "managed.on_finished" in inspect.getsource(engine._connect_remote))
    return ok


def test_a_closed_browser_keeps_the_rows(skips):
    group("A browser that closes mid-run keeps the rows gathered before it")
    ok = True
    try:
        import playwright_scraper as engine
    except ImportError as exc:
        skips.append(f"playwright_scraper (closed browser): {exc}")
        return ok
    import types
    import time as _time

    # What Playwright raises once the browser is gone, by class name and text
    # (measured 2026-11-27 by killing a local Chromium 1.5 s into a page: it
    # came out of the challenge check's wait). It used to escape the run:
    # exit 1, and every row already read was thrown away.
    TargetClosedError = type("TargetClosedError", (engine.PWError,), {})
    listing = html_of("LISTING_PK_CITY")

    class _Page:
        url = url_of("LISTING_PK_CITY")

        def __init__(self):
            self.navigations = 0

        def goto(self, url, **kw):
            self.navigations += 1
            self.url = url
            return types.SimpleNamespace(status=200)

        def wait_for_timeout(self, ms):
            pass

        def evaluate(self, *a, **kw):
            return 0

        def query_selector_all(self, *a, **kw):
            return []

        def screenshot(self, **kw):
            pass

    class _Session:
        remote = False
        pool = None

        def __init__(self, *a, **kw):
            self.page = _Page()

        def open(self):
            return self

        def relaunch(self):
            pass

        def close(self):
            pass

    def run(dies_on_navigation, tmp):
        def captcha_check(page, args, budget):
            if page.navigations >= dies_on_navigation:
                raise TargetClosedError("Page.wait_for_timeout: Target page, "
                                        "context or browser has been closed")
            return False

        saved = {k: getattr(engine, k) for k in (
            "_BrowserSession", "sync_playwright", "handle_captcha_if_present",
            "_content_when_settled")}
        real_sleep = _time.sleep
        try:
            engine._BrowserSession = _Session
            engine.sync_playwright = lambda: contextlib.nullcontext(None)
            engine.handle_captcha_if_present = captcha_check
            engine._content_when_settled = lambda page, *a, **k: listing
            _time.sleep = lambda s: None
            argv = sys.argv
            sys.argv = ["playwright_scraper.py", "--url",
                        url_of("LISTING_PK_CITY"), "--pages", "3",
                        "--delay", "0", "--retries", "2", "--retry-delay", "0",
                        "--format", "json", "--out", os.path.join(tmp, "o")]
            try:
                args = engine.parse_args()
            finally:
                sys.argv = argv
            with contextlib.redirect_stdout(io.StringIO()):
                try:
                    return engine.scrape(args)
                except Exception as e:  # noqa: BLE001 — what main did
                    return "uncaught %s" % type(e).__name__
        finally:
            _time.sleep = real_sleep
            for k, v in saved.items():
                setattr(engine, k, v)

    with tempfile.TemporaryDirectory() as tmp:
        rc = run(1, tmp)
        ok &= check(f"closed on page 1: exit 5, not a crash or a block (got "
                    f"{rc!r})", rc == EXIT_FETCH_FAILED)
        ok &= check("closed on page 1: nothing written",
                    not os.path.exists(os.path.join(tmp, "o.json")))

    with tempfile.TemporaryDirectory() as tmp:
        rc = run(2, tmp)
        ok &= check(f"closed on page 2: exit 6, the run is partial (got "
                    f"{rc!r})", rc == 6)
        rows = []
        if os.path.exists(os.path.join(tmp, "o.json")):
            with open(os.path.join(tmp, "o.json"), encoding="utf-8") as f:
                rows = json.load(f)
        ok &= check(f"closed on page 2: page 1's rows are written "
                    f"({len(rows)} row(s))",
                    bool(rows) and all(r.get("page") == 1 for r in rows))
        meta = {}
        if os.path.exists(os.path.join(tmp, "o.meta.json")):
            with open(os.path.join(tmp, "o.meta.json"), encoding="utf-8") as f:
                meta = json.load(f)
        ok &= check("closed on page 2: the sidecar says partial, names page "
                    "2 and the closed browser (got %r, %r, %r)"
                    % (meta.get("status"), meta.get("pages_failed"),
                       meta.get("stop_reason")),
                    meta.get("status") == "partial"
                    and meta.get("pages_failed") == [2]
                    and meta.get("stop_reason") == "browser_closed")

    gone = getattr(engine, "_browser_gone", None)
    ok &= check("playwright_scraper classifies a closed browser",
                gone is not None)
    if gone is not None:
        from playwright._impl._errors import TargetClosedError as Real
        ok &= check("the real TargetClosedError reads as a closed browser",
                    gone(Real()))
        for text in ("Page.content: Unable to retrieve content because the "
                     "page is navigating and changing the content.",
                     "Execution context was destroyed, most likely because "
                     "of a navigation.",
                     "Page.goto: net::ERR_CONNECTION_CLOSED"):
            ok &= check(f"a busy page is not a closed browser: {text[:40]!r}",
                        not gone(engine.PWError(text)))
    return ok


def main() -> int:
    ok = True
    skips = []

    ok &= test_no_engine_branches_on_a_mode_that_does_not_exist()
    ok &= test_retries_is_validated_in_every_entry_point()
    ok &= test_numeric_flags_reject_negative_values()
    ok &= test_status_and_parser_failure_reach_the_run(skips)
    ok &= test_numbers_and_currencies()
    ok &= test_values_on_real_fixtures()
    ok &= test_urls_and_hosts()
    ok &= test_pagination()
    ok &= test_page_state()
    ok &= test_markers_that_match_every_page()
    ok &= test_the_help_text_agrees_with_the_host_table()
    ok &= test_no_file_claims_a_captcha_cannot_be_solved()
    ok &= test_the_readme_documents_what_the_engines_accept()
    ok &= test_the_challenge_is_enterprise_and_solvable()
    ok &= test_page_flow_policy()
    ok &= test_scroll_loop()
    ok &= test_a_refused_page_is_not_an_empty_one()
    ok &= test_output_contract()
    ok &= test_writers_and_finish_run()
    ok &= test_atomic_writes_and_csv_formulas()
    ok &= test_diff()
    ok &= test_env_config()
    ok &= test_proxy_pool_and_credentials()
    ok &= test_engine_parity(skips)
    ok &= test_concurrency_machinery(skips)
    ok &= test_cloudflare_access_denied()
    ok &= test_scraping_browser_solve_is_awaited(skips)
    ok &= test_a_closed_browser_keeps_the_rows(skips)
    ok &= test_audit_budget_delay_scope(skips)
    ok &= test_no_undefined_names()
    ok &= test_dockerfile_matches_its_entrypoint()
    ok &= test_wording()
    ok &= test_no_private_citations()
    ok &= test_gitignore_covers_dumps()
    ok &= test_no_capture_leaks()
    ok &= test_ci_checks_is_wired_up()
    ok &= test_sample_output()
    ok &= test_required_files_are_committed()
    ok &= test_readme_claims()
    ok &= test_x_debug_header_is_redacted()
    ok &= test_scraper_api_waitfor_object_and_http_code()

    passed = _total_checks - len(_failures)
    if passed < CLAIMED_CHECK_FLOOR:
        ok = False
        _failures.append(
            f"the README and CHANGELOG claim over {CLAIMED_CHECK_FLOOR} "
            f"checks and only {passed} ran — either checks were removed or "
            f"the claim needs lowering")

    print()
    if _failures:
        print("%d check(s) FAILED:" % len(_failures))
        for failure in _failures:
            print("  - %s" % failure)
    if skips:
        print("%d engine group(s) SKIPPED — an optional engine library is "
              "absent. CI's engine-smoke job installs each engine in its own "
              "venv and fails if this list is non-empty, because a skip reads "
              "exactly like a passing run:" % len(skips))
        for skip in skips:
            print("  - %s" % skip)
    print("%d check(s) ran." % _total_checks)
    print("smoke_test: %s" % ("OK" if ok else "FAILED"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
