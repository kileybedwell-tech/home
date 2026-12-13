"""Command line interface: ``python -m ebay <command>``."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from . import browse
from .auth import (
    AuthError,
    TokenStore,
    authorization_url,
    exchange_code,
    parse_authorization_code,
)
from .client import EbayClient
from .config import (
    DEFAULT_SCOPES,
    PRODUCTION,
    READONLY_SCOPES,
    SANDBOX,
    Config,
    ConfigError,
    check_credentials,
    load_dotenv,
    write_env_file,
)
from .http import EbayError
from . import airdrop, archive, shipping_guard, trading
from .inventory import STATUSES, InventoryError, InventoryItem, InventoryStore
from .mercari import (
    MAX_TITLE as MERCARI_MAX_TITLE,
    MercariError,
    from_listing as mercari_from_listing,
    normalise_condition as mercari_condition,
    photos_for,
    render as render_mercari,
)
from .policies import create_missing, inventory_location
from .listing import (
    CONDITIONS,
    MAX_TITLE,
    ListingDraft,
    ListingError,
    create_listing,
    upload_photos,
)
from .auction import (
    CONDITION_NAME_TO_ID as AUCTION_CONDITIONS,
    DURATIONS,
    AuctionDraft,
    AuctionError,
    create_auction,
)
from .trading import PhotoArchiveError, TradingError
from . import trading


# ---- presentation -------------------------------------------------------


def _table(rows: Sequence[Sequence[str]], headers: Sequence[str]) -> str:
    if not rows:
        return "(none)"
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)).rstrip()
    rule = "  ".join("-" * widths[i] for i in range(len(headers)))
    body = [
        "  ".join(str(cell).ljust(widths[i]) for i, cell in enumerate(row)).rstrip()
        for row in rows
    ]
    return "\n".join([line, rule, *body])


def _truncate(value: str, width: int) -> str:
    return value if len(value) <= width else value[: width - 1] + "…"


def _emit(payload: Any) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def _money(price: dict[str, Any] | None) -> str:
    if not price:
        return "-"
    return f"{price.get('value', '?')} {price.get('currency', '')}".strip()


def _listing_url(listing_id: str) -> str:
    return f"https://www.ebay.com/itm/{listing_id}"


#: Parallel getOffers lookups. eBay has no call that lists offers without a
#: SKU (asking for one is rejected with error 25707), so checking which SKUs
#: have an unpublished offer is one round trip per SKU. At the ~0.5-1s each
#: takes in production, 200 SKUs done one after another is close to three
#: minutes of silence; a small pool brings that down to seconds without
#: leaning on eBay's rate limits.
OFFER_LOOKUP_WORKERS = 8


def _offers_by_sku(
    client: EbayClient, skus: Sequence[str]
) -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """Yield ``(sku, offers)`` in the given order, fetching several at once.

    Results are handed back in input order so output stays deterministic
    whichever lookup finishes first. The first error stops the scan and
    cancels the lookups still queued, rather than leaving them to run.
    """
    if not skus:
        return
    executor = ThreadPoolExecutor(max_workers=min(OFFER_LOOKUP_WORKERS, len(skus)))
    try:
        futures = [executor.submit(client.offers_for_sku, sku) for sku in skus]
        for sku, future in zip(skus, futures):
            yield sku, future.result()
    finally:
        executor.shutdown(wait=True, cancel_futures=True)


# ---- context ------------------------------------------------------------


def _build(args: argparse.Namespace) -> tuple[Config, TokenStore]:
    load_dotenv(args.env_file)
    environment = SANDBOX if args.sandbox else None
    config = Config.from_env(environment)
    if args.marketplace:
        config = Config(
            client_id=config.client_id,
            client_secret=config.client_secret,
            redirect_uri=config.redirect_uri,
            environment=config.environment,
            marketplace_id=args.marketplace,
            content_language=config.content_language,
            scopes=config.scopes,
        )
    return config, TokenStore(config)


def _client(args: argparse.Namespace) -> EbayClient:
    config, store = _build(args)
    return EbayClient(config, store)


# ---- commands -----------------------------------------------------------


def _ask(prompt: str, *, default: str = "", secret: bool = False) -> str:
    """Prompt once, showing any default, and never echo a secret."""
    label = f"  {prompt}" + (f" [{default}]" if default else "") + ": "
    try:
        value = (getpass.getpass(label) if secret else input(label)).strip()
    except (EOFError, KeyboardInterrupt):
        raise ValueError("setup cancelled") from None
    return value or default


def cmd_setup(args: argparse.Namespace) -> int:
    target = args.env_file
    if os.path.exists(target) and not args.force:
        print(f"{target} already exists. Re-run with --force to replace it.", file=sys.stderr)
        return 2

    print("eBay credentials\n")
    print("  Get these from https://developer.ebay.com/my/keys")
    print("  Pick the Production keyset, or the Sandbox one for a trial run.\n")

    client_id = _ask("App ID (Client ID)")
    client_secret = _ask("Cert ID (Client Secret)", secret=True)
    print("\n  The RuName is on the User Tokens tab of that same page, under")
    print("  'Get a Token from eBay via Your Application'. It is a name, not a URL.\n")
    redirect = _ask("RuName")

    print()
    environment = _ask("Environment (production/sandbox)", default=SANDBOX if args.sandbox else PRODUCTION)
    marketplace = _ask("Marketplace", default="EBAY_US")
    language = _ask("Content language", default="en-US")

    missing = [
        label
        for label, value in (
            ("App ID", client_id),
            ("Cert ID", client_secret),
            ("RuName", redirect),
        )
        if not value
    ]
    if missing:
        raise ValueError(f"{', '.join(missing)} cannot be blank")
    if environment not in (PRODUCTION, SANDBOX):
        raise ValueError(f"environment must be {PRODUCTION} or {SANDBOX}, got {environment!r}")

    values = {
        "EBAY_CLIENT_ID": client_id,
        "EBAY_CLIENT_SECRET": client_secret,
        "EBAY_REDIRECT_URI": redirect,
        "EBAY_ENVIRONMENT": environment,
        "EBAY_MARKETPLACE_ID": marketplace,
        "EBAY_CONTENT_LANGUAGE": language,
    }
    warnings = check_credentials(values)
    written = write_env_file(target, values)

    print(f"\nWrote {written} (mode 0600). It is gitignored — keep it that way.")
    for warning in warnings:
        print(f"\nheads up: {warning}")
    print("\nNext: python -m ebay login")
    return 0


def cmd_login(args: argparse.Namespace) -> int:
    config, store = _build(args)
    scopes = READONLY_SCOPES if args.readonly else DEFAULT_SCOPES
    state = secrets.token_urlsafe(16)
    url = authorization_url(config, scopes=scopes, state=state, prompt_login=args.force)

    code = args.code
    if not code:
        print(f"Connecting to eBay ({config.environment}).\n")
        print("1. Open this URL and sign in as the seller account:\n")
        print(f"   {url}\n")
        print("2. Approve the requested permissions.")
        print("3. eBay redirects to your RuName's URL. Copy that whole URL from")
        print("   the address bar (it contains ?code=...) and paste it below.\n")
        try:
            code = input("Redirect URL (or bare code): ")
        except (EOFError, KeyboardInterrupt):
            print("\nAborted.", file=sys.stderr)
            return 1

    tokens = exchange_code(config, parse_authorization_code(code))
    store.save(tokens)
    hours = (tokens.access_expires_at - time.time()) / 3600
    days = (tokens.refresh_expires_at - time.time()) / 86400
    print(f"\nConnected. Tokens saved to {store.path} (mode 0600).")
    print(f"  access token valid for  ~{hours:.1f} hours (auto-refreshed)")
    print(f"  refresh token valid for ~{days:.0f} days")
    print(f"  scopes: {len(tokens.scopes)} granted")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    config, store = _build(args)
    print(f"environment: {config.environment}")
    print(f"marketplace: {config.marketplace_id}")
    print(f"token file:  {store.path}")
    tokens = store.load()
    if tokens is None:
        print("state:       not connected — run `python -m ebay login`")
        return 1
    if tokens.refresh_expired:
        print("state:       refresh token expired — run `python -m ebay login` again")
        return 1
    print(
        "state:       connected "
        f"(access {'expired, will refresh' if tokens.access_expired else 'valid'}, "
        f"refresh valid {(tokens.refresh_expires_at - time.time()) / 86400:.0f} more days)"
    )
    privileges = EbayClient(config, store).privileges()
    limit = privileges.get("sellingLimit", {})
    print(f"payments:    registered={privileges.get('sellerRegistrationCompleted')}")
    if limit:
        print(f"selling cap: {limit.get('quantity')} items / {_money(limit.get('amount'))}")
    return 0


def cmd_logout(args: argparse.Namespace) -> int:
    _, store = _build(args)
    print(f"Removed {store.path}." if store.clear() else "No saved tokens to remove.")
    return 0


def cmd_listings(args: argparse.Namespace) -> int:
    client = _client(args)
    items = list(client.inventory_items(max_items=args.limit))
    skus = [item.get("sku", "") for item in items]
    offers_by_sku: dict[str, list[dict[str, Any]]] = {}
    if args.with_offers:
        offers_by_sku = dict(_offers_by_sku(client, skus))
    if args.json:
        if args.with_offers:
            for item, sku in zip(items, skus):
                item["offers"] = offers_by_sku.get(sku, [])
        _emit(items)
        return 0

    rows = []
    for item in items:
        sku = item.get("sku", "")
        title = item.get("product", {}).get("title", "")
        quantity = (
            item.get("availability", {})
            .get("shipToLocationAvailability", {})
            .get("quantity")
        )
        price, status = "-", "-"
        if args.with_offers:
            offers = offers_by_sku.get(sku, [])
            if offers:
                price = _money(offers[0].get("pricingSummary", {}).get("price"))
                status = offers[0].get("status", "-")
        rows.append([sku, _truncate(title, 48), str(quantity if quantity is not None else "-"), price, status])
    headers = ["SKU", "TITLE", "QTY", "PRICE", "STATUS"]
    print(_table(rows, headers))
    print(f"\n{len(rows)} inventory item(s).")
    if not args.with_offers and rows:
        print("Pass --with-offers for price and live/unpublished status.")
    return 0


def cmd_find(args: argparse.Namespace) -> int:
    """Search every active listing on the account for a possible duplicate.

    `listings` only sees SKUs created through the Sell Inventory API. Most
    accounts also carry listings made on eBay's website, through Seller Hub
    bulk tools, File Exchange, or third-party crosslisting tools - those are
    invisible to `listings` but do show up here, since this reads the same
    feed My eBay's Active tab does. Run this before drafting anything new.

    If eBay refuses that feed for exceeding the app's Trading quota, this
    falls back to the Browse API so the check still answers - see
    `ebay/browse.py` for what that narrower view can and cannot see.
    """
    client = _client(args)
    words = [w.lower() for w in args.query.split() if w]

    def matching(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        found = []
        for item in items:
            title = item.get("title", "").lower()
            if all(word in title for word in words):
                found.append(item)
                if len(found) >= args.limit:
                    break
        return found

    source = "trading"
    try:
        matches = matching(client.active_listings())
    except TradingError as exc:
        if not exc.is_usage_limit:
            raise
        source = "browse"
        seller = browse.seller_username(client.config, client)
        matches = matching(
            browse.seller_listings(
                client.config, seller, query=" ".join(words)
            )
        )

    if source == "browse" and not args.json:
        print(
            "note: the Trading API feed is over its call quota, so this "
            "searched eBay's public Browse index for your listings "
            "instead. It sees only publicly indexed listings, so treat "
            "'no match' as likely rather than certain.\n",
            file=sys.stderr,
        )

    if args.json:
        _emit(matches)
        return 0

    if not matches:
        print(f"No active listing matches {args.query!r}.")
        return 0
    rows = [
        [
            item.get("itemId", ""),
            item.get("sku", "") or "-",
            _truncate(item.get("title", ""), 48),
            _money({"value": item.get("price", ""), "currency": item.get("currency", "")}),
        ]
        for item in matches
    ]
    print(_table(rows, ["ITEM ID", "SKU", "TITLE", "PRICE"]))
    print(f"\n{len(matches)} possible match(es) for {args.query!r}.")
    if len(matches) >= args.limit:
        print(f"(stopped at --limit {args.limit}; there may be more)")
    return 0


def _normalize_title(title: str) -> str:
    """Fold case/punctuation/whitespace so near-identical titles group together."""
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def cmd_duplicates(args: argparse.Namespace) -> int:
    """Group active listings by near-identical title to surface likely dupes.

    Scans every active listing on the account (however it was made - see
    `find`), not just this tool's own SKUs. Grouping is deliberately strict
    (case/punctuation-insensitive exact match) rather than fuzzy, so it flags
    real accidental re-listings without drowning them in similar-but-
    different cards.

    Falls back to the Browse API when the Trading feed is over its quota,
    the same way `find` does - see `ebay/browse.py`.
    """
    client = _client(args)

    def grouped(items: Iterable[dict[str, Any]]) -> tuple[dict, int]:
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        seen = 0
        for item in items:
            seen += 1
            groups[_normalize_title(item.get("title", ""))].append(item)
        return groups, seen

    source = "trading"
    try:
        groups, total = grouped(client.active_listings(max_items=args.limit))
    except TradingError as exc:
        if not exc.is_usage_limit:
            raise
        source = "browse"
        seller = browse.seller_username(client.config, client)
        groups, total = grouped(
            browse.all_seller_listings(
                client.config, seller, max_items=args.limit
            )
        )
    dupes = {key: items for key, items in groups.items() if len(items) > 1}

    if source == "browse" and not args.json:
        print(
            "note: the Trading API feed is over its call quota, so this "
            "swept eBay's public Browse index for your listings instead. "
            "It sees only publicly indexed listings, so a listing missing "
            "from it will not be flagged.\n",
            file=sys.stderr,
        )

    if args.json:
        _emit(list(dupes.values()))
        return 0

    if not dupes:
        print(f"No duplicate titles found among {total} active listing(s).")
        return 0

    for items in dupes.values():
        print(items[0].get("title", ""))
        rows = [
            [
                item.get("itemId", ""),
                item.get("sku", "") or "-",
                _money({"value": item.get("price", ""), "currency": item.get("currency", "")}),
                item.get("viewItemUrl", ""),
            ]
            for item in items
        ]
        print(_table(rows, ["ITEM ID", "SKU", "PRICE", "URL"]))
        print()
    print(f"{len(dupes)} duplicate title group(s) among {total} active listing(s).")
    return 0


# ---- backlog: physical items not yet (or not only) tracked by eBay ------


def cmd_backlog_add(args: argparse.Namespace) -> int:
    store = InventoryStore(args.file)
    item = store.add(
        args.description, category=args.category or "", notes=args.notes or "",
        mercari_url=args.mercari_url or "",
    )
    if args.json:
        _emit(item.to_dict())
        return 0
    print(f"Added #{item.id}: {item.description} [{item.status}]")
    return 0


def cmd_backlog_list(args: argparse.Namespace) -> int:
    store = InventoryStore(args.file)
    items = store.all()
    if args.status:
        items = [i for i in items if i.status == args.status]
    if args.mercari:
        items = [i for i in items if i.mercari == args.mercari]
    if args.json:
        _emit([i.to_dict() for i in items])
        return 0
    if not items:
        scope = ""
        if args.status:
            scope += f" with eBay status {args.status!r}"
        if args.mercari:
            scope += f" with Mercari status {args.mercari!r}"
        print(f"No backlog items{scope}.")
        return 0
    rows = [
        [i.id, _truncate(i.description, 40), i.status, i.mercari, i.category or "-",
         i.sku or "-", i.ebay_item_id or "-"]
        for i in items
    ]
    print(_table(rows, ["ID", "DESCRIPTION", "EBAY", "MERCARI", "CATEGORY", "SKU", "ITEM ID"]))
    print(f"\n{len(items)} item(s).")
    reminders = [f"#{i.id}: {note}" for i in items for note in _cross_site_reminders(i)]
    if reminders:
        print()
        for note in reminders:
            print(f"reminder: {note}")
    return 0


def _cross_site_reminders(item: InventoryItem) -> list[str]:
    """An item sold on one site but still up on the other needs ending."""
    notes = []
    if item.mercari == "sold" and item.status == "listed":
        where = f" ({_listing_url(item.ebay_item_id)})" if item.ebay_item_id else ""
        notes.append(f"sold on Mercari but still listed on eBay{where} - end the eBay listing")
    if item.status == "sold" and item.mercari == "listed":
        where = f" ({item.mercari_url})" if item.mercari_url else ""
        notes.append(f"sold on eBay but still listed on Mercari{where} - delist it in the Mercari app")
    return notes


def cmd_backlog_update(args: argparse.Namespace) -> int:
    store = InventoryStore(args.file)
    try:
        item = store.update(
            args.id, status=args.status, sku=args.sku,
            ebay_item_id=args.item_id, notes=args.notes,
            mercari=args.mercari, mercari_url=args.mercari_url,
        )
    except InventoryError as exc:
        raise ValueError(str(exc)) from exc
    if args.json:
        _emit(item.to_dict())
        return 0
    print(f"#{item.id}: {item.description} [{item.status}]")
    if item.mercari != "unlisted" or item.mercari_url:
        print(f"  Mercari: {item.mercari} {item.mercari_url}".rstrip())
    for note in _cross_site_reminders(item):
        print(f"reminder: {note}")
    return 0


# ---- mercari: no API, so the deliverable is text to paste ----------------


def cmd_mercari_draft(args: argparse.Namespace) -> int:
    path = Path(args.draft)
    if not path.is_file():
        raise ValueError(f"no such draft file: {args.draft}")
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)

    overrides = {
        "title": args.title,
        "description": args.description,
        "condition": args.condition,
        "price": args.price,
        "brand": args.brand,
        "category": args.category,
        "hashtags": list(args.hashtag or []),
    }
    photos = list(args.photo or [])
    if args.photos_dir or not photos:
        photos += photos_for(path, args.photos_dir)

    draft = mercari_from_listing(data, photos=photos, overrides=overrides)

    marked = None
    if args.backlog:
        store = InventoryStore(args.backlog_file)
        try:
            marked = store.get(args.backlog)
            if marked.mercari == "unlisted":
                marked = store.update(args.backlog, mercari="drafted")
        except InventoryError as exc:
            raise ValueError(str(exc)) from exc

    if args.json:
        _emit(draft.to_dict())
        return 0
    print(render_mercari(draft, source=str(path)))
    if marked is not None:
        print(f"\nBacklog #{marked.id} ({_truncate(marked.description, 40)}): Mercari {marked.mercari}.")
        print("Once it is up, link it: python -m ebay backlog-update "
              f"{marked.id} --mercari-url <listing url or m-id>")
    return 0


def cmd_backlog_remove(args: argparse.Namespace) -> int:
    store = InventoryStore(args.file)
    try:
        store.remove(args.id)
    except InventoryError as exc:
        raise ValueError(str(exc)) from exc
    print(f"Removed #{args.id}.")
    return 0


# ---- crosslisting: AirDrop intake and keeping both sites in step --------


def _stage_airdrops(args: argparse.Namespace) -> list[InventoryItem]:
    staged = airdrop.scan(Path(args.watch_dir).expanduser())
    store = InventoryStore(args.file)
    added = []
    for item in staged:
        added.append(store.add(
            f"{item.folder.name} - {len(item.photos)} photo(s), needs a draft",
            notes=f"photos: {item.folder}",
        ))
        print(f"#{added[-1].id}: {len(item.photos)} photo(s) -> {item.folder}")
    return added


def cmd_airdrop_scan(args: argparse.Namespace) -> int:
    if not _stage_airdrops(args):
        print("No new photos (or a send is still arriving; try again in a few seconds).")
    return 0


def cmd_airdrop_watch(args: argparse.Namespace) -> int:
    print(f"Watching {args.watch_dir} for AirDropped photos -> {airdrop.photo_root()}  (Ctrl-C to stop)")
    try:
        while True:
            for item in _stage_airdrops(args):
                airdrop.notify("eBay Photos", f"New item #{item.id} ready to draft")
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


def sales_to_record(
    orders: Iterable[dict[str, Any]], items: Sequence[InventoryItem]
) -> list[tuple[InventoryItem, dict[str, Any]]]:
    """Backlog items that an eBay order shows as sold but the backlog doesn't yet.

    Matches on the listing's item id (legacyItemId), falling back to SKU for
    listings this tool created. Cancelled orders don't count.
    """
    by_item = {i.ebay_item_id: i for i in items if i.ebay_item_id}
    by_sku = {i.sku: i for i in items if i.sku}
    found: dict[str, tuple[InventoryItem, dict[str, Any]]] = {}
    for order in orders:
        if order.get("cancelStatus", {}).get("cancelState") == "CANCELED":
            continue
        for line in order.get("lineItems", []):
            item = by_item.get(str(line.get("legacyItemId", ""))) or by_sku.get(line.get("sku") or "")
            if item and item.status != "sold" and item.id not in found:
                found[item.id] = (item, order)
    return list(found.values())


def cmd_sold_sync(args: argparse.Namespace) -> int:
    client = _client(args)
    since = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - args.days * 86400))
    orders = list(client.orders(order_filter=f"creationdate:[{since}..]"))
    store = InventoryStore(args.file)
    for item, order in sales_to_record(orders, store.all()):
        note = f"Sold on eBay {order.get('creationDate', '')[:10]}, order {order.get('orderId')}."
        store.update(item.id, status="sold", notes=f"{item.notes} {note}".strip())
        print(f"sold on eBay: #{item.id} {_truncate(item.description, 50)}")
    print(f"Checked {len(orders)} eBay order(s) from the last {args.days} day(s).")

    reminders = [(i, note) for i in store.all() for note in _cross_site_reminders(i)]
    if reminders:
        print("\nTake these down on the other site:")
        for item, note in reminders:
            print(f"  #{item.id} {_truncate(item.description, 40)}: {note}")
    else:
        print("Nothing is live on one site after selling on the other.")
    return 0


def cmd_end_listing(args: argparse.Namespace) -> int:
    ended = _client(args).end_item(args.item_id, args.reason)
    print(f"Ended {_listing_url(args.item_id)} at {ended or 'now'}.")
    if args.backlog:
        store = InventoryStore(args.file)
        try:
            item = store.update(args.backlog, status="ended")
        except InventoryError as exc:
            raise ValueError(str(exc)) from exc
        print(f"Backlog #{item.id}: eBay ended.")
    return 0


def cmd_item(args: argparse.Namespace) -> int:
    client = _client(args)
    payload = client.get_inventory_item(args.sku)
    payload["offers"] = client.offers_for_sku(args.sku)
    _emit(payload)
    return 0


def cmd_orders(args: argparse.Namespace) -> int:
    client = _client(args)
    filters = []
    if args.unshipped:
        filters.append("orderfulfillmentstatus:{NOT_STARTED|IN_PROGRESS}")
    if args.since:
        filters.append(f"creationdate:[{args.since}..]")
    order_filter = ",".join(filters) or None

    orders = list(client.orders(order_filter=order_filter, max_items=args.limit))
    if args.json:
        _emit(orders)
        return 0

    rows = []
    for order in orders:
        titles = ", ".join(
            line.get("title", "") for line in order.get("lineItems", [])[:2]
        )
        rows.append(
            [
                order.get("orderId", ""),
                (order.get("creationDate", "") or "")[:10],
                _truncate(order.get("buyer", {}).get("username", ""), 18),
                _money(order.get("pricingSummary", {}).get("total")),
                order.get("orderFulfillmentStatus", ""),
                _truncate(titles, 36),
            ]
        )
    print(_table(rows, ["ORDER", "DATE", "BUYER", "TOTAL", "FULFILMENT", "ITEMS"]))
    print(f"\n{len(rows)} order(s).")
    return 0


def cmd_order(args: argparse.Namespace) -> int:
    _emit(_client(args).get_order(args.order_id))
    return 0


#: Programs a seller needs before the Sell APIs will do anything useful.
REQUIRED_PROGRAMS = ("SELLING_POLICY_MANAGEMENT",)


def cmd_programs(args: argparse.Namespace) -> int:
    """Show program enrolment, and enrol with --opt-in."""
    client = _client(args)
    enrolled = client.opted_in_programs()

    if args.opt_in:
        for program in REQUIRED_PROGRAMS:
            if program in enrolled:
                print(f"{program}: already enrolled")
                continue
            client.opt_in(program)
            print(f"{program}: enrolled")
        enrolled = client.opted_in_programs()

    if args.json:
        _emit(enrolled)
        return 0

    print(_table([[p] for p in enrolled], ["ENROLLED PROGRAM"]))
    missing = [p for p in REQUIRED_PROGRAMS if p not in enrolled]
    if missing:
        print(f"\nMissing: {', '.join(missing)}")
        print("Enrol with: python -m ebay programs --opt-in")
        return 1
    print("\nAll required programs enrolled.")
    return 0


def cmd_policies(args: argparse.Namespace) -> int:
    client = _client(args)

    if args.create:
        options = {
            "fulfillment": {
                "handling_days": args.handling_days,
                "cost": args.ship_cost,
                "free_shipping": args.free_shipping,
                **({"service": args.shipping_service} if args.shipping_service else {}),
            },
            "return": {"days": args.return_days},
        }
        result = create_missing(client, builder_options=options, on_event=print)
        if result["failed"]:
            print(
                "\nSome policies were rejected. The message above is eBay's own "
                "wording — usually a shipping service code it does not accept.\n"
                "Try another with --shipping-service, e.g. USPSPriority or "
                "USPSFirstClass.",
                file=sys.stderr,
            )
            return 3
        print()

    groups = (
        ("fulfillment", client.fulfillment_policies(), "fulfillmentPolicyId"),
        ("payment", client.payment_policies(), "paymentPolicyId"),
        ("return", client.return_policies(), "returnPolicyId"),
    )
    if args.json:
        _emit({name: policies for name, policies, _ in groups})
        return 0
    for name, policies, id_key in groups:
        print(f"\n{name} policies")
        print(
            _table(
                [[p.get(id_key, ""), _truncate(p.get("name", ""), 40)] for p in policies],
                ["ID", "NAME"],
            )
        )
    print("\nThese IDs are what an offer's listingPolicies must reference.")
    return 0


def cmd_price(args: argparse.Namespace) -> int:
    client = _client(args)
    client.update_price_quantity(args.sku, price=args.price, quantity=args.quantity)
    changes = []
    if args.price:
        changes.append(f"price={args.price}")
    if args.quantity is not None:
        changes.append(f"quantity={args.quantity}")
    print(f"Updated {args.sku}: {', '.join(changes)}")
    return 0


def _offer_price_warning(client, offer_id: str, *, skip: bool) -> bool:
    """Price-check an existing offer before it goes live.

    `create --draft` deliberately skips the check because a draft cannot
    sell - which leaves `publish` as the moment the price first matters.
    Reads the offer and its inventory item to recover the title, since the
    offer carries the price but not the name.
    """
    if skip:
        return False
    try:
        offer = client.get_offer(offer_id)
        price = ((offer.get("pricingSummary") or {}).get("price") or {}).get("value")
        sku = offer.get("sku", "")
        title = ""
        if sku:
            product = (client.get_inventory_item(sku) or {}).get("product") or {}
            title = product.get("title", "")
        if not price or not title:
            return False
        verdict = browse.price_sanity(
            client.config, title, str(price), category_id=offer.get("categoryId", "")
        )
    except Exception as exc:  # never let a price check hard-fail a publish
        print(f"note: price check unavailable ({str(exc)[:60]})", file=sys.stderr)
        return False

    if not verdict.get("checked"):
        return False
    if not (verdict["below_lowest"] or verdict["far_below_median"]):
        return False
    print(
        f"\n  *** {offer_id}: PRICE LOOKS TOO LOW ***\n"
        f"  {verdict['count']} comparable listings: ${verdict['low']:.2f} low / "
        f"${verdict['median']:.2f} median. Yours: ${verdict['asking']:.2f}",
        file=sys.stderr,
    )
    for comp in verdict["comps"][:3]:
        print(f"    ${comp['price']:>9.2f}  {comp['title'][:58]}", file=sys.stderr)
    print("  Re-run with --yes-price to publish anyway.\n", file=sys.stderr)
    return True


def cmd_publish(args: argparse.Namespace) -> int:
    """Publish one or many offers, reporting each independently.

    A failure on one offer must not strand the rest of an approved batch, so
    every id is attempted and the failures are summarised at the end.
    """
    client = _client(args)

    # Check every offer before publishing any of them, so a batch does not
    # go half-live before the problem surfaces.
    too_cheap = [
        offer_id
        for offer_id in args.offer_id
        if _offer_price_warning(client, offer_id, skip=args.yes_price)
    ]
    if too_cheap:
        raise ValueError(
            f"refusing to publish {', '.join(too_cheap)} at that price; "
            "pass --yes-price to override"
        )

    published: list[tuple[str, str]] = []
    failed: list[tuple[str, str]] = []
    free_ids = shipping_guard.free_policy_ids(client)
    envelope_ids = shipping_guard.envelope_policy_ids(client)
    for offer_id in args.offer_id:
        try:
            # Never let a listing go live without buyer-paid shipping and a package.
            wrong = shipping_guard.check_offer(
                client, client.get_offer(offer_id), free_ids, envelope_ids)
            if wrong:
                failed.append((offer_id, "; ".join(wrong)))
                print(f"{offer_id}  ->  REFUSED: {'; '.join(wrong)}", file=sys.stderr)
                continue
            result = client.publish_offer(offer_id)
            listing_id = result.get("listingId", "")
            published.append((offer_id, listing_id))
            if listing_id:
                print(f"{offer_id}  ->  listing {listing_id}\n  {_listing_url(listing_id)}")
            else:
                print(f"{offer_id}  ->  listing (no id returned)")
        except EbayError as exc:
            failed.append((offer_id, str(exc)))
            print(f"{offer_id}  ->  FAILED: {exc}", file=sys.stderr)

    if len(args.offer_id) > 1:
        print(f"\n{len(published)} published, {len(failed)} failed.")
    if failed:
        print("Retry the failures once fixed:", file=sys.stderr)
        print(
            "  python -m ebay publish " + " ".join(o for o, _ in failed), file=sys.stderr
        )
        return 3
    return 0


def cmd_shipping_audit(args: argparse.Namespace) -> int:
    """Find (and with --fix, repair) listings that break the shipping rule.

    Reads every active listing through the Trading API, so listings made in
    Seller Hub or by any other tool are covered, not just this tool's SKUs.
    Tool-made listings are repaired through the Inventory API (eBay refuses
    Trading revisions on those); the rest through ReviseItem.
    """
    client = _client(args)
    free_ids = shipping_guard.free_policy_ids(client)
    envelope_ids = shipping_guard.envelope_policy_ids(client)
    listings = list(client.active_listings())
    if args.recent:
        listings = sorted(listings, key=lambda i: int(i["itemId"]), reverse=True)[: args.recent]
    print(f"Checking {len(listings)} active listing(s)...", file=sys.stderr)
    bad = []
    unreadable: list[str] = []
    for n, entry in enumerate(listings, 1):
        item = None
        for attempt in range(3):
            try:
                item = trading.get_item(client.config, client.tokens, entry["itemId"])
                break
            except trading.TradingError as exc:  # removed/ended listing: nothing to fix
                print(f"  {entry['itemId']}  could not read: {exc}", file=sys.stderr)
                break
            except RuntimeError as exc:  # network hiccup: one timeout must not end a 2,000-listing sweep
                if attempt == 2:
                    unreadable.append(entry["itemId"])
                    print(f"  {entry['itemId']}  unreachable after 3 tries: {exc}", file=sys.stderr)
                else:
                    time.sleep(2 * (attempt + 1))
        if item is None:
            continue
        graded = shipping_guard.is_graded(item["categoryId"], item.get("conditionId", ""))
        wrong = shipping_guard.problems(
            item["categoryId"], item["shippingPolicyId"], item["package"], free_ids,
            graded=graded, envelope_ids=envelope_ids,
            allow_free=shipping_guard.approved_free(item.get("sku") or "", entry["itemId"]),
        )
        if wrong:
            bad.append((entry, item, wrong))
            print(f"  {entry['itemId']}  {_truncate(entry.get('title', ''), 50)}: {'; '.join(wrong)}")
        if n % 100 == 0:
            print(f"  ...{n} checked", file=sys.stderr)
    print(f"\n{len(bad)} listing(s) break the shipping rule.")
    if unreadable:
        print(f"{len(unreadable)} could not be checked (network): {' '.join(unreadable)}")
    if not args.fix or not bad:
        return 1 if bad else 0
    fixed = 0
    for entry, item, _ in bad:
        sku = item.get("sku") or ""
        try:
            try:
                client.get_inventory_item(sku) if sku else None
                inventory = bool(sku) and bool(client.offers_for_sku(sku))
            except EbayError:
                inventory = False
            if inventory:
                shipping_guard.repair_inventory_listing(client, sku, item["categoryId"], True)
            else:
                # Keep a listing's own package when it has one: only magazines
                # and comics share a standard size, and a doll or a CD lot
                # given the fallback box would mis-rate the label.
                graded = shipping_guard.is_graded(item["categoryId"], item.get("conditionId", ""))
                package = (
                    shipping_guard.repair_package(item["categoryId"], graded=True)
                    if graded
                    else item["package"]
                    if shipping_guard.package_ok(item["package"])
                    and str(item["categoryId"]) not in shipping_guard.REPAIR_PACKAGES
                    else shipping_guard.repair_package(item["categoryId"])
                )
                trading.revise_shipping(
                    client.config, client.tokens, entry["itemId"],
                    shipping_guard.BUYER_PAID_POLICY, package,
                )
            fixed += 1
            print(f"  fixed {entry['itemId']}")
        except Exception as exc:  # noqa: BLE001 - report and keep going
            print(f"  FAILED {entry['itemId']}: {exc}", file=sys.stderr)
    print(f"{fixed} of {len(bad)} repaired.")
    return 0 if fixed == len(bad) else 3


def cmd_pending(args: argparse.Namespace) -> int:
    """Everything created but not yet live — the approval queue.

    An unpublished offer that carries a listing id has been live before and
    was ended, withdrawn or sold out since. Publishing it again recreates
    something that was deliberately taken down - a lot that was split into
    singles, an issue withdrawn under a policy hold, a sold-out card with no
    second copy - so those are listed separately and left out of the
    suggested publish command, which is otherwise a paste-and-regret.
    """
    client = _client(args)
    ready, held, ready_ids = [], [], []
    for item in client.inventory_items(max_items=args.limit):
        sku = item.get("sku", "")
        for offer in client.offers_for_sku(sku):
            if offer.get("status") == "PUBLISHED":
                continue
            offer_id = offer.get("offerId", "")
            listing = offer.get("listing") or {}
            was_live = listing.get("listingId", "")
            row = [
                offer_id,
                _truncate(sku, 20),
                _truncate(item.get("product", {}).get("title", ""), 40),
                _money(offer.get("pricingSummary", {}).get("price")),
            ]
            if was_live:
                held.append(row + [listing.get("listingStatus") or "WAS LIVE", was_live])
            else:
                ready.append(row + [offer.get("status", "UNPUBLISHED")])
                ready_ids.append(offer_id)

    if args.json:
        _emit({"ready": ready, "previously_live": held})
        return 0

    headers = ["OFFER", "SKU", "TITLE", "PRICE", "STATUS"]
    print(_table(ready, headers))
    if not ready:
        print("\nNothing new awaiting approval.")

    if held:
        print(
            f"\n{len(held)} offer(s) below were live once and are NOT included in the "
            "publish command;\npublishing one puts back something that was taken down "
            "on purpose:\n"
        )
        print(_table(held, headers + ["WAS LISTING"]))
        print(
            "\nTo put one back anyway, publish it by id after checking why it ended:\n"
            "  python -m ebay publish <offer-id>"
        )

    if ready_ids:
        print(f"\n{len(ready_ids)} awaiting approval. To publish them all:\n")
        print("  python -m ebay publish " + " ".join(ready_ids))
    return 0


def cmd_withdraw(args: argparse.Namespace) -> int:
    _client(args).withdraw_offer(args.offer_id)
    print(f"Withdrew offer {args.offer_id}; the offer is kept and can be re-published.")
    return 0


def cmd_archive(args: argparse.Namespace) -> int:
    """Save a local record of every listing on the account (see archive.py)."""
    client = _client(args)
    if not args.photos_only:
        stats = archive.archive_listings(client, args.dir, args.days_back)
        print(f"Archived {stats['seen']} listing(s) to {args.dir}/: {stats['new']} new, "
              f"{stats['changed']} changed. {stats['total']} on file in all.")
    if args.photos or args.photos_only:
        result = archive.archive_photos(args.dir, args.photos_root)
        print(f"Photos: {result['saved']} downloaded, {result['skipped']} already on disk.")
        if "error" in result:
            print(f"Stopped at {result['stoppedAt']}: {result['error']}", file=sys.stderr)
            print("eBay's image host is unreachable from here - rerun with --photos-only "
                  "on a machine with normal network access (e.g. the Mac).", file=sys.stderr)
            return 3
    return 0


def cmd_import_photos(args: argparse.Namespace) -> int:
    """Pull an old listing's photos onto THIS machine's local disk.

    Read-only: GetItem plus a set of plain HTTPS downloads, nothing that
    touches the listing itself. Meant to be run from a machine with normal
    network access to eBay's image host - a hosted environment that has it
    blocked will fail here the same way `end --relist` does, which is the
    point of separating this from that command: run it wherever it works,
    well before any decision to split/relist/end anything.
    """
    client = _client(args)
    try:
        manifest = trading.import_item_photos(
            client.config, client.tokens, args.item_id, args.photos_root
        )
    except PhotoArchiveError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3
    print(f"Title: {manifest['title']}")
    print(f"SKU:   {manifest['sku'] or '(none)'}")
    print(f"Saved {len(manifest['images'])} photo(s) to {manifest['localDir']}:")
    for img in manifest["images"]:
        path = f"{manifest['localDir']}/{img['filename']}"
        size = os.path.getsize(path)
        print(f"  {img['order']}. {path}  ({size} bytes)  <- {img['url']}")
    print(f"Manifest: {manifest['manifestPath']}")
    print(f"\nUse these with: python -m ebay create SKU --photo {manifest['localDir']}/01{'.jpg'} ...")
    return 0


def cmd_end(args: argparse.Namespace) -> int:
    """End a listing by ItemID, for any listing regardless of how it was made.

    Ending is irreversible - a new listing must be built from scratch after.
    That's fine for a listing that is really done. It is NOT fine for one
    about to be split, merged, or otherwise recreated, since most listings
    on this account have no local copy of their photos to fall back on -
    ending one first destroys the only usable copy before the replacement
    exists. So --relist is mandatory intent: it forces photos to be
    downloaded and verified on disk BEFORE the EndItem call is ever made,
    and if that archive fails for any reason, this aborts without ending
    anything. --no-relist skips that and ends immediately, for a listing
    that truly is not coming back.
    """
    client = _client(args)
    if not args.relist and not args.no_relist:
        print(
            "Say what happens to this listing's content: pass --relist "
            "--preserve-photos-to DIR (photos are archived and verified before "
            "anything ends) if you plan to recreate it, or --no-relist if it is "
            "really done.",
            file=sys.stderr,
        )
        return 2
    if args.relist:
        if not args.preserve_photos_to:
            print("--relist requires --preserve-photos-to DIR", file=sys.stderr)
            return 2
        try:
            saved = trading.archive_item_photos(
                client.config, client.tokens, args.item_id, args.preserve_photos_to
            )
        except PhotoArchiveError as exc:
            print(
                f"NOT ending {args.item_id}: could not secure its photos first -- {exc}",
                file=sys.stderr,
            )
            return 3
        print(f"Archived {len(saved)} photo(s) to {args.preserve_photos_to}:")
        for path in saved:
            print(f"  {path}")
    end_time = trading.end_item(client.config, client.tokens, args.item_id)
    print(f"Ended {args.item_id} at {end_time}")
    return 0


def cmd_ship(args: argparse.Namespace) -> int:
    client = _client(args)
    fulfillment: dict[str, Any] = {}
    if args.tracking:
        fulfillment["trackingNumber"] = args.tracking
    if args.carrier:
        fulfillment["shippingCarrierCode"] = args.carrier
    if args.line_item:
        order = client.get_order(args.order_id)
        wanted = set(args.line_item)
        fulfillment["lineItems"] = [
            {"lineItemId": line["lineItemId"], "quantity": line.get("quantity", 1)}
            for line in order.get("lineItems", [])
            if line.get("lineItemId") in wanted
        ]
    result = client.create_shipping_fulfillment(args.order_id, fulfillment)
    print(f"Marked {args.order_id} shipped.")
    if result:
        _emit(result)
    return 0


def _parse_aspects(pairs: Iterable[str] | None) -> dict[str, list[str]]:
    """Turn repeated --aspect Brand=Canon flags into eBay's {name: [values]}."""
    aspects: dict[str, list[str]] = {}
    for pair in pairs or ():
        name, sep, value = pair.partition("=")
        if not sep or not name.strip() or not value.strip():
            raise ValueError(f"--aspect expects NAME=VALUE, got {pair!r}")
        aspects.setdefault(name.strip(), []).append(value.strip())
    return aspects


def _package_flags(args: argparse.Namespace) -> dict[str, float]:
    """--weight-oz and --dimensions LxWxH as a draft "package" block."""
    package: dict[str, float] = {}
    if args.weight_oz:
        package["weight_oz"] = args.weight_oz
    elif getattr(args, "weight_lb", None):
        package["weight_oz"] = args.weight_lb * 16
    for flag in ("length", "width", "height"):
        if getattr(args, flag, None):
            package[f"{flag}_in"] = getattr(args, flag)
    if args.dimensions:
        parts = args.dimensions.lower().replace(" ", "").split("x")
        try:
            length, width, height = (float(p) for p in parts)
        except ValueError:
            raise ValueError(f"--dimensions expects LxWxH in inches, got {args.dimensions!r}") from None
        package.update(length_in=length, width_in=width, height_in=height)
    return package


def _price_warning(config, draft, *, skip: bool) -> bool:
    """Print how ``draft`` is priced against comparable active listings.

    eBay exposes no sold-price data without Marketplace Insights approval,
    so the check compares against what similar items are currently asking.
    Returns True when the price looks too low to publish unreviewed.
    """
    if skip:
        return False
    try:
        verdict = browse.price_sanity(
            config, draft.title, draft.price, category_id=draft.category_id
        )
    except Exception as exc:  # a price check must never block a listing
        print(f"note: price check unavailable ({str(exc)[:60]})", file=sys.stderr)
        return False

    if not verdict.get("checked"):
        print(f"note: no price check - {verdict.get('reason', 'unknown')}", file=sys.stderr)
        return False

    print(
        f"price check: {verdict['count']} comparable listings, "
        f"${verdict['low']:.2f} low / ${verdict['median']:.2f} median / "
        f"${verdict['high']:.2f} high. Yours: ${verdict['asking']:.2f}",
        file=sys.stderr,
    )
    if not (verdict["below_lowest"] or verdict["far_below_median"]):
        return False
    print("", file=sys.stderr)
    print("  *** THIS PRICE LOOKS TOO LOW ***", file=sys.stderr)
    for comp in verdict["comps"]:
        print(f"    ${comp['price']:>9.2f}  {comp['title'][:60]}", file=sys.stderr)
    print(
        "  Re-run with --yes-price to publish anyway, or --draft to hold it.",
        file=sys.stderr,
    )
    return True


def cmd_price_check(args: argparse.Namespace) -> int:
    """What are comparable items asking? The closest thing to a sold comp."""
    config, _ = _build(args)
    verdict = browse.price_sanity(
        config, args.title, args.price, category_id=args.category or ""
    )
    if args.json:
        _emit(verdict)
        return 0
    if not verdict.get("checked"):
        print(f"No price check possible: {verdict.get('reason')}")
        for comp in verdict.get("comps", []):
            print(f"  ${comp['price']:>9.2f}  {comp['title'][:64]}")
        return 0
    print(
        f"{verdict['count']} comparable active listings\n"
        f"  low    ${verdict['low']:.2f}\n"
        f"  median ${verdict['median']:.2f}\n"
        f"  high   ${verdict['high']:.2f}\n"
        f"  yours  ${verdict['asking']:.2f}"
    )
    if verdict["below_lowest"]:
        print("\nYour price is BELOW every comparable listing found.")
    elif verdict["far_below_median"]:
        print("\nYour price is less than a third of the median asking price.")
    print("\nCheapest comparable listings:")
    for comp in verdict["comps"]:
        print(f"  ${comp['price']:>9.2f}  {comp['title'][:64]}")
    print(
        "\nThese are ASKING prices, not sold prices - eBay does not expose sold "
        "data without Marketplace Insights approval. Treat this as a sanity "
        "check against a missing digit, not a valuation."
    )
    return 0


def cmd_create(args: argparse.Namespace) -> int:
    client = _client(args)

    if args.from_file:
        with open(args.from_file, encoding="utf-8") as handle:
            data = json.load(handle)
        # A draft's optional "mercari" block is for `mercari-draft`, not eBay.
        data.pop("mercari", None)
        known = {f for f in ListingDraft.__dataclass_fields__}
        unknown = set(data) - known
        if unknown:
            raise ValueError(
                f"unknown field(s) in {args.from_file}: {', '.join(sorted(unknown))}"
            )
        draft = ListingDraft(**data)
        # Flags override the file, so a value the file cannot know - a category
        # id looked up against the live account - does not require editing it.
        for attribute, value in (
            ("title", args.title),
            ("price", args.price),
            ("category_id", args.category),
            ("description", args.description),
            ("condition_description", args.condition_description),
        ):
            if value:
                setattr(draft, attribute, value)
        if args.quantity != 1:
            draft.quantity = args.quantity
        if args.image:
            draft.image_urls = list(draft.image_urls) + list(args.image)
    else:
        missing = [
            flag
            for flag, value in (
                ("--title", args.title),
                ("--price", args.price),
                ("--category", args.category),
            )
            if not value
        ]
        if missing:
            raise ValueError(
                f"{', '.join(missing)} required (or use --from-file). "
                "Run `python -m ebay categories \'your item\'` to find a category id."
            )
        draft = ListingDraft(
            sku=args.sku,
            title=args.title,
            price=args.price,
            category_id=args.category,
            description=args.description or "",
            quantity=args.quantity,
            condition=args.condition,
            condition_description=args.condition_description or "",
            image_urls=list(args.image or []),
            aspects=_parse_aspects(args.aspect),
            currency=args.currency,
        )
    draft.package = {**draft.package, **_package_flags(args)}

    # A mispriced listing can sell before anyone notices, so check before
    # publishing rather than after. Drafts and dry runs are already safe.
    if not args.draft and not args.dry_run:
        if _price_warning(client.config, draft, skip=args.yes_price):
            raise ValueError(
                "refusing to publish at this price; pass --yes-price to override "
                "or --draft to create it unpublished"
            )

    overrides = {
        key: value
        for key, value in (
            ("fulfillmentPolicyId", args.fulfillment_policy),
            ("paymentPolicyId", args.payment_policy),
            ("returnPolicyId", args.return_policy),
        )
        if value
    }
    result = create_listing(
        client,
        draft,
        policy_overrides=overrides or None,
        location=args.location,
        photos=list(args.photo or []),
        publish=not args.draft,
        dry_run=args.dry_run,
    )

    if args.json or args.dry_run:
        _emit(result)
        return 0
    verb = "Updated" if result["offerReused"] else "Created"
    print(f"{verb} offer {result['offerId']} for SKU {draft.sku}.")
    if result["published"]:
        print(f"Published as listing {result['listingId']}.")
        print(_listing_url(result["listingId"]))
    else:
        print(f"Left unpublished. Run `python -m ebay publish {result['offerId']}` when ready.")
    return 0


def cmd_create_auction(args: argparse.Namespace) -> int:
    client = _client(args)

    missing = [
        flag
        for flag, value in (
            ("--title", args.title),
            ("--starting-bid", args.starting_bid),
            ("--category", args.category),
        )
        if not value
    ]
    if missing:
        raise ValueError(
            f"{', '.join(missing)} required. "
            "Run `python -m ebay categories \'your item\'` to find a category id."
        )
    draft = AuctionDraft(
        sku=args.sku,
        title=args.title,
        starting_bid=args.starting_bid,
        category_id=args.category,
        description=args.description or "",
        quantity=args.quantity,
        condition=args.condition,
        condition_description=args.condition_description or "",
        duration=args.duration,
        currency=args.currency,
        image_urls=list(args.image or []),
        aspects=_parse_aspects(args.aspect),
        weight_oz=args.weight_oz or ((args.weight_lb or 0) * 16),
        length_in=args.length or 0,
        width_in=args.width or 0,
        height_in=args.height or 0,
    )

    overrides = {
        key: value
        for key, value in (
            ("fulfillmentPolicyId", args.fulfillment_policy),
            ("paymentPolicyId", args.payment_policy),
            ("returnPolicyId", args.return_policy),
        )
        if value
    }
    result = create_auction(
        client,
        draft,
        policy_overrides=overrides or None,
        location=args.location,
        photos=list(args.photo or []),
        dry_run=args.dry_run,
    )

    if args.json or args.dry_run:
        _emit(result)
        return 0
    print(f"Listed auction {result['itemId']} for SKU {draft.sku}.")
    print(_listing_url(result["itemId"]))
    if result.get("fees"):
        total = sum(float(f["amount"]) for f in result["fees"] if f["amount"])
        print(f"Listing fees charged: {total:.2f} {draft.currency}")
    return 0


def cmd_images(args: argparse.Namespace) -> int:
    client = _client(args)
    urls = upload_photos(client, list(args.photo))
    if args.json:
        _emit(urls)
        return 0
    for path, url in zip(args.photo, urls):
        print(f"{path}\n  -> {url}")
    print(f"\n{len(urls)} image(s) hosted on eBay Picture Services.")
    print("Unused EPS images are deleted after 30 days.")
    return 0


def _lot_photo_columns(count: int) -> int:
    """Grid width that keeps a lot photo close to square."""
    if count <= 4:
        return 2
    if count <= 9:
        return 3
    return 4


def _lot_photo_command(source: str) -> list[str]:
    """How to run the compositor, compiling it once and keeping the binary.

    ``swift file.swift`` recompiles on every run - about half a minute for
    this file. Caching the compiled binary next to the temp directory, keyed
    by the source's modification time, makes repeat runs immediate and
    rebuilds by itself whenever the Swift is edited.
    """
    if not shutil.which("swift"):
        raise ValueError(
            "`swift` was not found. The lot photo compositor needs Swift, "
            "which comes with macOS and the Xcode command line tools."
        )

    swiftc = shutil.which("swiftc")
    if swiftc:
        stamp = int(os.path.getmtime(source))
        cached = os.path.join(
            tempfile.gettempdir(), f"ebay-lot-photo-{stamp}-{os.getuid()}"
        )
        if os.path.exists(cached):
            return [cached]
        build = subprocess.run(
            [swiftc, "-O", source, "-o", cached], capture_output=True, text=True
        )
        if build.returncode == 0:
            return [cached]
        # Compiling is only an optimisation; fall through to interpreting.

    return [shutil.which("swift") or "swift", source]


def cmd_lot_photo(args: argparse.Namespace) -> int:
    """Compose one lot photo from the individual item photos.

    A multi-item lot listing wants its first image to show everything in the
    lot at once - a single item's cover makes a five-CD lot read as one CD in
    search results. This crops each source photo to the item it contains and
    lays them out on white, so the lot photo can be built from the per-item
    photos already taken rather than staged and shot again.

    Uses Swift/CoreGraphics, which ships with macOS, since the project has no
    third-party image dependencies.
    """
    missing = [p for p in args.photo if not os.path.isfile(p)]
    if missing:
        raise ValueError(f"no such photo(s): {', '.join(missing)}")
    if len(args.photo) < 2:
        raise ValueError("a lot photo needs at least two item photos")

    source = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lot_photo.swift")
    command = _lot_photo_command(source)

    cols = args.columns or _lot_photo_columns(len(args.photo))
    result = subprocess.run(
        [*command, args.output, str(cols), str(args.max_size), *args.photo],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise ValueError(
            f"composing the lot photo failed: {result.stderr.strip() or 'no detail'}"
        )
    print(result.stdout.strip())
    print(f"\n{len(args.photo)} item photo(s), {cols} per row.")
    print("Use it as the FIRST --photo when creating the lot listing.")
    return 0


def cmd_categories(args: argparse.Namespace) -> int:
    client = _client(args)
    suggestions = client.suggest_categories(args.query)
    if args.json:
        _emit(suggestions)
        return 0
    rows = []
    for suggestion in suggestions[: args.limit]:
        category = suggestion.get("category", {})
        ancestors = suggestion.get("categoryTreeNodeAncestors", []) or []
        path = " > ".join(
            a.get("categoryName", "")
            for a in reversed(ancestors)
            if a.get("categoryName")
        )
        rows.append(
            [
                category.get("categoryId", ""),
                _truncate(category.get("categoryName", ""), 30),
                _truncate(path, 52),
            ]
        )
    print(_table(rows, ["CATEGORY ID", "NAME", "PATH"]))
    print("\nPass the id to `create --category`.")
    return 0


def cmd_condition_policy(args: argparse.Namespace) -> int:
    client = _client(args)
    policies = client.item_condition_policies(args.category)
    if args.json:
        _emit(policies)
        return 0
    if not policies:
        print(f"No condition policy found for category {args.category}.")
        return 0
    for policy in policies:
        if not policy.get("itemConditionRequired", True):
            print("condition is optional for this category.")
        for condition in policy.get("itemConditions", []):
            print(f"\n{condition['conditionId']}  {condition.get('conditionDescription', '')}")
            help_text = condition.get("conditionHelpText")
            if help_text:
                print(f"  {help_text}")
            for descriptor in condition.get("conditionDescriptors", []):
                constraint = descriptor.get("conditionDescriptorConstraint", {})
                usage = constraint.get("usage", "")
                print(
                    f"  descriptor {descriptor['conditionDescriptorId']} "
                    f"{descriptor.get('conditionDescriptorName', '')} ({usage})"
                )
                for value in descriptor.get("conditionDescriptorValues", []):
                    print(
                        f"    {value['conditionDescriptorValueId']}  "
                        f"{value.get('conditionDescriptorValueName', '')}"
                    )
    print(
        "\nIn a --from-file draft, set condition_id and condition_descriptors "
        '(e.g. "condition_id": "4000", "condition_descriptors": {"40001": "400010"}).'
    )
    return 0


def cmd_locations(args: argparse.Namespace) -> int:
    client = _client(args)

    if args.create:
        if not args.postal_code:
            raise ValueError("--postal-code is required with --create")
        existing = {loc.get("merchantLocationKey") for loc in client.inventory_locations()}
        if args.key in existing:
            print(f"{args.key}: already exists")
        else:
            client.create_location(
                args.key,
                inventory_location(
                    name=args.name,
                    postal_code=args.postal_code,
                    country=args.country,
                    address_line1=args.address or "",
                    city=args.city or "",
                    state=args.state or "",
                ),
            )
            print(f"{args.key}: created\n")

    locations = client.inventory_locations()
    if args.json:
        _emit(locations)
        return 0
    rows = [
        [
            loc.get("merchantLocationKey", ""),
            _truncate(loc.get("name", ""), 28),
            loc.get("merchantLocationStatus", ""),
            _truncate(
                loc.get("location", {}).get("address", {}).get("postalCode", ""), 12
            ),
        ]
        for loc in locations
    ]
    print(_table(rows, ["KEY", "NAME", "STATUS", "POSTCODE"]))
    if not rows:
        print("\nNo locations. An offer cannot publish until one exists.")
    return 0


# ---- wiring -------------------------------------------------------------


#: Flags that apply to every command, and their defaults when unspecified.
GLOBAL_DEFAULTS = {"sandbox": False, "env_file": ".env", "marketplace": None}


def _add_global_flags(parser: argparse.ArgumentParser) -> None:
    """Attach the global flags, leaving them unset unless actually passed.

    SUPPRESS matters: the same flags are attached to the top-level parser and
    to every subparser so that either order works, and without it whichever
    parser ran last would clobber a value the other had set.
    """
    parser.add_argument(
        "--sandbox", action="store_true", default=argparse.SUPPRESS,
        help="use the eBay sandbox",
    )
    parser.add_argument(
        "--env-file", default=argparse.SUPPRESS,
        help="dotenv file to load (default: .env)",
    )
    parser.add_argument(
        "--marketplace", default=argparse.SUPPRESS,
        help="override EBAY_MARKETPLACE_ID, e.g. EBAY_GB",
    )


def _mercari_condition_arg(value: str) -> str:
    try:
        return mercari_condition(value)
    except MercariError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ebay", description="Connect to and manage your eBay seller listings."
    )
    _add_global_flags(parser)

    # Accepted on subcommands too, so `ebay --sandbox setup` and
    # `ebay setup --sandbox` both work rather than one being a confusing error.
    common = argparse.ArgumentParser(add_help=False)
    _add_global_flags(common)

    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("setup", parents=[common], help="prompt for your keys and write .env")
    p.add_argument("--force", action="store_true", help="replace an existing .env")
    p.set_defaults(func=cmd_setup)

    p = sub.add_parser("login", parents=[common], help="authorize this app against your eBay account")
    p.add_argument("--code", help="authorization code or redirect URL (skips the prompt)")
    p.add_argument("--readonly", action="store_true", help="request read-only scopes only")
    p.add_argument("--force", action="store_true", help="force a fresh eBay sign-in")
    p.set_defaults(func=cmd_login)

    p = sub.add_parser("status", parents=[common], help="show connection state and selling privileges")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("logout", parents=[common], help="delete the saved tokens")
    p.set_defaults(func=cmd_logout)

    p = sub.add_parser("listings", parents=[common], help="list your inventory items")
    p.add_argument("--limit", type=int, default=25, help="max items (default: 25)")
    p.add_argument("--with-offers", action="store_true", help="also fetch price/status per SKU")
    p.add_argument("--json", action="store_true", help="raw JSON output")
    p.set_defaults(func=cmd_listings)

    p = sub.add_parser(
        "find", parents=[common],
        help="search ALL active listings (however they were made) for a possible duplicate",
    )
    p.add_argument("query", help="keywords to match against listing titles, e.g. 'chatot perap'")
    p.add_argument("--limit", type=int, default=20, help="max matches (default: 20)")
    p.add_argument("--json", action="store_true", help="raw JSON output")
    p.set_defaults(func=cmd_find)

    p = sub.add_parser(
        "duplicates", parents=[common],
        help="scan ALL active listings for likely accidental re-listings",
    )
    p.add_argument("--limit", type=int, help="max listings to scan (default: all)")
    p.add_argument("--json", action="store_true", help="raw JSON output")
    p.set_defaults(func=cmd_duplicates)

    backlog_file = argparse.ArgumentParser(add_help=False)
    backlog_file.add_argument(
        "--file", default="inventory.json",
        help="backlog JSON file (default: inventory.json)",
    )

    p = sub.add_parser(
        "backlog-add", parents=[backlog_file],
        help="log a physical item you haven't listed yet",
    )
    p.add_argument("description", help="what the item is, e.g. 'box of vintage postcards'")
    p.add_argument("--category", help="free-text grouping, e.g. 'stamps'")
    p.add_argument("--notes", help="anything else worth remembering")
    p.add_argument("--mercari-url", dest="mercari_url", help="Mercari listing URL or m-id, if it is already up there")
    p.add_argument("--json", action="store_true", help="raw JSON output")
    p.set_defaults(func=cmd_backlog_add)

    p = sub.add_parser(
        "backlog-list", parents=[backlog_file],
        help="see your backlog, optionally filtered by status",
    )
    p.add_argument("--status", choices=STATUSES, help="only items with this eBay status")
    p.add_argument(
        "--mercari", choices=STATUSES, metavar="STATUS",
        help="only items with this Mercari status; `--mercari unlisted` is what still needs Mercari",
    )
    p.add_argument("--json", action="store_true", help="raw JSON output")
    p.set_defaults(func=cmd_backlog_list)

    p = sub.add_parser(
        "backlog-update", parents=[backlog_file],
        help="update a backlog item's status or link it to a listing",
    )
    p.add_argument("id", help="backlog item id, from `backlog-list`")
    p.add_argument("--status", choices=STATUSES, help="new eBay status")
    p.add_argument("--sku", help="SKU once drafted/created through this tool")
    p.add_argument("--item-id", dest="item_id", help="eBay listing/item id once live")
    p.add_argument("--notes", help="replace the notes field")
    p.add_argument("--mercari", choices=STATUSES, metavar="STATUS", help="new Mercari status (unlisted, drafted, listed, sold, ended)")
    p.add_argument(
        "--mercari-url", dest="mercari_url",
        help="Mercari listing URL or m-id once live (also marks Mercari listed unless --mercari says otherwise)",
    )
    p.add_argument("--json", action="store_true", help="raw JSON output")
    p.set_defaults(func=cmd_backlog_update)

    p = sub.add_parser(
        "backlog-remove", parents=[backlog_file],
        help="remove a backlog item (e.g. added by mistake)",
    )
    p.add_argument("id", help="backlog item id, from `backlog-list`")
    p.set_defaults(func=cmd_backlog_remove)

    p = sub.add_parser(
        "mercari-draft",
        help="turn a listing draft JSON into a paste-ready Mercari listing (Mercari has no API)",
    )
    p.add_argument("draft", help="listing JSON file, the same one `create --from-file` takes")
    p.add_argument("--photo", action="append", help="photo file, in order (repeatable)")
    p.add_argument("--photos-dir", help="folder of photos (default: photos/NAME/ for drafts/NAME.json)")
    p.add_argument("--title", help=f"override the title (max {MERCARI_MAX_TITLE} characters)")
    p.add_argument("--description", help="override the description")
    p.add_argument(
        "--condition", type=_mercari_condition_arg, metavar="CONDITION",
        help="override the condition: New, 'Like New', Good, Fair or Poor",
    )
    p.add_argument("--price", help="override the price")
    p.add_argument("--brand", help="Mercari's brand field")
    p.add_argument("--category", help="Mercari category, as worded in the app")
    p.add_argument("--hashtag", action="append", help="hashtag to add to the description (repeatable)")
    p.add_argument("--backlog", metavar="ID", help="mark this backlog item as drafted for Mercari")
    p.add_argument("--backlog-file", default="inventory.json", help="backlog JSON file (default: inventory.json)")
    p.add_argument("--json", action="store_true", help="raw JSON output")
    p.set_defaults(func=cmd_mercari_draft)

    p = sub.add_parser("create", parents=[common], help="create a listing: inventory item, offer, publish")
    p.add_argument("sku")
    p.add_argument("--title", help=f"listing title, max {MAX_TITLE} characters")
    p.add_argument("--price", help="e.g. 189.00")
    p.add_argument("--category", help="leaf category id; see `ebay categories`")
    p.add_argument("--description", help="listing description (defaults to the title)")
    p.add_argument("--quantity", type=int, default=1, help="stock available (default: 1)")
    p.add_argument(
        "--condition", default="NEW", choices=CONDITIONS, metavar="CONDITION",
        help="item condition (default: NEW); NEW, USED_GOOD, FOR_PARTS_OR_NOT_WORKING, ...",
    )
    p.add_argument("--condition-description", help="free text about wear or defects")
    p.add_argument("--photo", action="append", help="local image file to upload (repeatable)")
    p.add_argument("--image", action="append", help="already-hosted https image URL (repeatable)")
    p.add_argument("--aspect", action="append", help="item specific, NAME=VALUE (repeatable)")
    p.add_argument("--dimensions", help="package size in inches, LxWxH, e.g. 10x8x4")
    p.add_argument("--currency", default="USD", help="price currency (default: USD)")
    weight_group = p.add_mutually_exclusive_group()
    weight_group.add_argument("--weight-oz", type=float, help="package weight in ounces")
    weight_group.add_argument("--weight-lb", type=float, help="package weight in pounds")
    p.add_argument("--length", type=float, help="package length, inches")
    p.add_argument("--width", type=float, help="package width, inches")
    p.add_argument("--height", type=float, help="package height, inches")
    p.add_argument("--location", help="merchantLocationKey to ship from")
    p.add_argument("--fulfillment-policy", help="fulfillmentPolicyId override")
    p.add_argument("--payment-policy", help="paymentPolicyId override")
    p.add_argument("--return-policy", help="returnPolicyId override")
    p.add_argument("--from-file", help="JSON file of ListingDraft fields instead of flags")
    p.add_argument("--draft", action="store_true", help="create the offer but do not publish")
    p.add_argument(
        "--yes-price",
        action="store_true",
        help="publish even if the price is below every comparable listing",
    )
    p.add_argument("--dry-run", action="store_true", help="print the payloads, call nothing")
    p.add_argument("--json", action="store_true", help="raw JSON output")
    p.set_defaults(func=cmd_create)

    p = sub.add_parser(
        "create-auction", parents=[common],
        help="list an AUCTION (classic Trading API AddItem) -- goes live immediately, no draft step",
    )
    p.add_argument("sku")
    p.add_argument("--title", help=f"listing title, max {MAX_TITLE} characters")
    p.add_argument("--starting-bid", help="e.g. 9.00")
    p.add_argument("--category", help="leaf category id; see `ebay categories`")
    p.add_argument("--description", help="listing description (defaults to the title)")
    p.add_argument("--quantity", type=int, default=1, help="stock available (default: 1)")
    p.add_argument(
        "--condition", default="USED_GOOD", choices=sorted(AUCTION_CONDITIONS), metavar="CONDITION",
        help="item condition (default: USED_GOOD); NEW, USED_GOOD, FOR_PARTS_OR_NOT_WORKING, ...",
    )
    p.add_argument("--condition-description", help="free text about wear or defects")
    p.add_argument("--duration", default="Days_7", choices=DURATIONS, help="auction length (default: Days_7)")
    p.add_argument("--photo", action="append", help="local image file to upload (repeatable)")
    p.add_argument("--image", action="append", help="already-hosted https image URL (repeatable)")
    p.add_argument("--aspect", action="append", help="item specific, NAME=VALUE (repeatable)")
    p.add_argument("--currency", default="USD", help="price currency (default: USD)")
    auction_weight_group = p.add_mutually_exclusive_group()
    auction_weight_group.add_argument("--weight-oz", type=float, help="package weight in ounces")
    auction_weight_group.add_argument("--weight-lb", type=float, help="package weight in pounds")
    p.add_argument("--length", type=float, help="package length, inches")
    p.add_argument("--width", type=float, help="package width, inches")
    p.add_argument("--height", type=float, help="package height, inches")
    p.add_argument("--location", help="merchantLocationKey to ship from")
    p.add_argument("--fulfillment-policy", help="fulfillmentPolicyId (used as ShippingProfileID)")
    p.add_argument("--payment-policy", help="paymentPolicyId (used as PaymentProfileID)")
    p.add_argument("--return-policy", help="returnPolicyId (used as ReturnProfileID)")
    p.add_argument(
        "--dry-run", action="store_true",
        help="print the AddItem XML, call nothing -- there is no --draft for auctions, always try this first",
    )
    p.add_argument("--json", action="store_true", help="raw JSON output")
    p.set_defaults(func=cmd_create_auction)

    p = sub.add_parser("images", parents=[common], help="upload local photos, print their eBay URLs")
    p.add_argument("photo", nargs="+", help="local image file(s)")
    p.add_argument("--json", action="store_true", help="raw JSON output")
    p.set_defaults(func=cmd_images)

    p = sub.add_parser(
        "lot-photo",
        parents=[common],
        help="compose one lot photo from the individual item photos",
    )
    p.add_argument("output", help="where to write the composed photo, e.g. lot.jpg")
    p.add_argument("photo", nargs="+", help="one photo per item, in the order to lay them out")
    p.add_argument("--columns", type=int, help="items per row (default: keeps it near square)")
    p.add_argument("--max-size", type=int, default=1600, help="longest side in pixels (default: 1600)")
    p.set_defaults(func=cmd_lot_photo)

    p = sub.add_parser(
        "price-check",
        parents=[common],
        help="compare a price against comparable active listings",
    )
    p.add_argument("title", help="the item's title, as you would list it")
    p.add_argument("price", help="the price you intend to ask, e.g. 24.99")
    p.add_argument("--category", help="leaf category id, to narrow the comparison")
    p.add_argument("--json", action="store_true", help="raw JSON output")
    p.set_defaults(func=cmd_price_check)

    p = sub.add_parser("categories", parents=[common], help="find a leaf category id for an item")
    p.add_argument("query", help="describe the item, e.g. '35mm film camera'")
    p.add_argument("--limit", type=int, default=10, help="max suggestions (default: 10)")
    p.add_argument("--json", action="store_true", help="raw JSON output")
    p.set_defaults(func=cmd_categories)

    p = sub.add_parser(
        "condition-policy", parents=[common],
        help="show valid condition ids/descriptors for a category (trading cards, coins, ...)",
    )
    p.add_argument("category", help="leaf category id; see `ebay categories`")
    p.add_argument("--json", action="store_true", help="raw JSON output")
    p.set_defaults(func=cmd_condition_policy)

    p = sub.add_parser("locations", parents=[common], help="list or create inventory locations")
    p.add_argument("--create", action="store_true", help="create a location")
    p.add_argument("--key", default="home", help="merchantLocationKey (default: home)")
    p.add_argument("--name", default="Home", help="display name (default: Home)")
    p.add_argument("--postal-code", help="postal code you ship from (required with --create)")
    p.add_argument("--country", default="US", help="ISO country code (default: US)")
    p.add_argument("--address", help="street address (optional)")
    p.add_argument("--city", help="city (optional)")
    p.add_argument("--state", help="state or province (optional)")
    p.add_argument("--json", action="store_true", help="raw JSON output")
    p.set_defaults(func=cmd_locations)

    p = sub.add_parser("item", parents=[common], help="show one SKU with its offers")
    p.add_argument("sku")
    p.set_defaults(func=cmd_item)

    p = sub.add_parser("orders", parents=[common], help="list recent orders")
    p.add_argument("--limit", type=int, default=25, help="max orders (default: 25)")
    p.add_argument("--unshipped", action="store_true", help="only orders awaiting fulfilment")
    p.add_argument("--since", help="ISO-8601 instant, e.g. 2026-01-01T00:00:00.000Z")
    p.add_argument("--json", action="store_true", help="raw JSON output")
    p.set_defaults(func=cmd_orders)

    p = sub.add_parser("order", parents=[common], help="show one order in full")
    p.add_argument("order_id")
    p.set_defaults(func=cmd_order)

    p = sub.add_parser("programs", parents=[common], help="show or join eBay seller programs")
    p.add_argument("--opt-in", action="store_true", help="enrol in the required programs")
    p.add_argument("--json", action="store_true", help="raw JSON output")
    p.set_defaults(func=cmd_programs)

    p = sub.add_parser("policies", parents=[common], help="list or create business policies")
    p.add_argument("--create", action="store_true", help="create any of the three that are missing")
    p.add_argument("--handling-days", type=int, default=1, help="handling time (default: 1)")
    p.add_argument("--ship-cost", default="5.00", help="flat domestic shipping cost (default: 5.00)")
    p.add_argument("--free-shipping", action="store_true", help="offer free domestic shipping")
    p.add_argument("--return-days", type=int, default=30, help="return window (default: 30)")
    p.add_argument(
        "--shipping-service", default=None,
        help="pin one eBay shipping service code instead of trying the known-good list",
    )
    p.add_argument("--json", action="store_true", help="raw JSON output")
    p.set_defaults(func=cmd_policies)

    p = sub.add_parser("price", parents=[common], help="change price and/or quantity for a SKU")
    p.add_argument("sku")
    p.add_argument("--price", help="new price, e.g. 24.99")
    p.add_argument("--quantity", type=int, help="new available quantity")
    p.set_defaults(func=cmd_price)

    p = sub.add_parser(
        "archive", parents=[common],
        help="save every listing on the account (any origin) to listings/, optionally with photos",
    )
    p.add_argument("--dir", default="listings", help="where to write one JSON per listing")
    p.add_argument("--days-back", type=int, default=119, help="also keep listings that ended this many days ago (max 119)")
    p.add_argument("--photos", action="store_true", help="also download photos not yet on disk")
    p.add_argument("--photos-only", action="store_true", help="skip the listing refresh, just fetch photos")
    p.add_argument("--photos-root", default="photos", help="where photos go (default: photos)")
    p.set_defaults(func=cmd_archive)

    p = sub.add_parser(
        "shipping-audit", parents=[common],
        help="find/fix ANY active listing without buyer-paid shipping and a package",
    )
    p.add_argument("--fix", action="store_true", help="repair what it finds")
    p.add_argument("--recent", type=int, default=0, help="only the N newest listings")
    p.set_defaults(func=cmd_shipping_audit)

    p = sub.add_parser("publish", parents=[common], help="push one or more offers live")
    p.add_argument("offer_id", nargs="+", help="offer id(s) to publish")
    p.add_argument(
        "--yes-price",
        action="store_true",
        help="publish even if a price is below every comparable listing",
    )
    p.set_defaults(func=cmd_publish)

    p = sub.add_parser("pending", parents=[common], help="offers created but not yet live (approval queue)")
    p.add_argument(
        "--limit", type=int, default=0, help="check only the first N SKUs (default: all)"
    )
    p.add_argument("--json", action="store_true", help="raw JSON output")
    p.set_defaults(func=cmd_pending)

    p = sub.add_parser("withdraw", parents=[common], help="end a live listing, keeping the offer")
    p.add_argument("offer_id")
    p.set_defaults(func=cmd_withdraw)

    watch_dir = argparse.ArgumentParser(add_help=False, parents=[backlog_file])
    watch_dir.add_argument(
        "--watch-dir", default=str(airdrop.DEFAULT_WATCH_DIR),
        help="where AirDrop saves photos (default: ~/Downloads)",
    )

    p = sub.add_parser(
        "airdrop-scan", parents=[watch_dir],
        help="stage newly AirDropped photos as item folders + backlog entries",
    )
    p.set_defaults(func=cmd_airdrop_scan)

    p = sub.add_parser("airdrop-watch", parents=[watch_dir], help="keep running airdrop-scan")
    p.add_argument("--interval", type=float, default=5, help="seconds between scans (default: 5)")
    p.set_defaults(func=cmd_airdrop_watch)

    p = sub.add_parser(
        "sold-sync", parents=[common, backlog_file],
        help="mark backlog items sold from eBay orders; list what to take down elsewhere",
    )
    p.add_argument("--days", type=int, default=3, help="look back this many days (default: 3)")
    p.set_defaults(func=cmd_sold_sync)

    p = sub.add_parser(
        "end-listing", parents=[common, backlog_file],
        help="end any active eBay listing by item id (e.g. it sold on Mercari)",
    )
    p.add_argument("item_id", help="eBay item id, the number in ebay.com/itm/<id>")
    p.add_argument("--reason", default="NotAvailable", choices=trading.END_REASONS)
    p.add_argument("--backlog", metavar="ID", help="also mark this backlog item's eBay side ended")
    p.set_defaults(func=cmd_end_listing)

    p = sub.add_parser(
        "import-photos",
        parents=[common],
        help="download an old listing's photos to a local folder (run where eBay's "
        "image host is actually reachable) -- read-only, touches nothing on eBay",
    )
    p.add_argument("item_id")
    p.add_argument(
        "--photos-root",
        default="photos",
        metavar="DIR",
        help="parent folder to save into, as photos-root/<sku-or-item-id>/ (default: photos)",
    )
    p.set_defaults(func=cmd_import_photos)

    p = sub.add_parser(
        "end",
        parents=[common],
        help="end a listing by ItemID (any listing, however it was made) -- "
        "requires --relist --preserve-photos-to DIR or --no-relist",
    )
    p.add_argument("item_id")
    p.add_argument(
        "--relist",
        action="store_true",
        help="its content will be recreated -- archive and verify photos before ending",
    )
    p.add_argument("--preserve-photos-to", metavar="DIR", help="folder to save photos into (with --relist)")
    p.add_argument("--no-relist", action="store_true", help="this listing is really done, end it now")
    p.set_defaults(func=cmd_end)

    p = sub.add_parser("ship", parents=[common], help="mark an order shipped")
    p.add_argument("order_id")
    p.add_argument("--tracking", help="tracking number")
    p.add_argument("--carrier", help="eBay carrier code, e.g. USPS, FEDEX, UPS")
    p.add_argument("--line-item", action="append", help="limit to this lineItemId (repeatable)")
    p.set_defaults(func=cmd_ship)

    return parser


def main(argv: Iterable[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    for name, default in GLOBAL_DEFAULTS.items():
        if not hasattr(args, name):
            setattr(args, name, default)
    try:
        return args.func(args)
    except (ConfigError, AuthError, ListingError, AuctionError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except TradingError as exc:
        print(f"eBay API error: {exc}", file=sys.stderr)
        return 3
    except PhotoArchiveError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3
    except EbayError as exc:
        print(f"eBay API error: {exc}", file=sys.stderr)
        if any(str(e.get("errorId")) == "20403" for e in exc.errors):
            print(
                "hint: this account is not opted in to eBay Business Policies, "
                "which offers need to publish. Fix it with:\n"
                "  python -m ebay programs --opt-in",
                file=sys.stderr,
            )
        elif exc.status in (401, 403):
            print(
                "hint: the token may lack the required scope — "
                "re-run `python -m ebay login` without --readonly.",
                file=sys.stderr,
            )
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
