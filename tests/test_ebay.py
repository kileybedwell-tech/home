"""Unit tests. No network: the transport is stubbed at the seam."""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import zlib
import time
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ebay import auth, client as client_mod, config as config_mod, http, photo  # noqa: E402
from ebay.auth import AuthError, TokenStore, Tokens  # noqa: E402
from ebay.client import EbayClient  # noqa: E402
from ebay.config import PRODUCTION, SANDBOX, Config, ConfigError  # noqa: E402
from ebay.http import EbayError  # noqa: E402


def make_config(**overrides):
    base = dict(
        client_id="APP-ID-123",
        client_secret="SECRET-456",
        redirect_uri="Kiley-RuName-abc",
        environment=PRODUCTION,
    )
    base.update(overrides)
    return Config(**base)


class ConfigTests(unittest.TestCase):
    def test_hosts_differ_per_environment(self):
        self.assertEqual(make_config().token_url, "https://api.ebay.com/identity/v1/oauth2/token")
        sandbox = make_config(environment=SANDBOX)
        self.assertEqual(sandbox.api_host, "https://api.sandbox.ebay.com")
        self.assertEqual(sandbox.authorize_url, "https://auth.sandbox.ebay.com/oauth2/authorize")

    def test_scopes_always_use_the_production_scope_root(self):
        # A sandbox app still requests api.ebay.com scope identifiers.
        for scope in make_config(environment=SANDBOX).scopes:
            self.assertTrue(scope.startswith("https://api.ebay.com/oauth/api_scope"))

    def test_unknown_environment_rejected(self):
        with self.assertRaises(ConfigError):
            make_config(environment="staging")

    def test_from_env_reports_every_missing_variable(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ConfigError) as ctx:
                Config.from_env()
        self.assertIn("EBAY_CLIENT_ID", str(ctx.exception))
        self.assertIn("EBAY_CLIENT_SECRET", str(ctx.exception))

    def test_from_env_reads_overrides(self):
        env = {
            "EBAY_CLIENT_ID": "id",
            "EBAY_CLIENT_SECRET": "secret",
            "EBAY_MARKETPLACE_ID": "EBAY_GB",
            "EBAY_ENVIRONMENT": SANDBOX,
        }
        with mock.patch.dict(os.environ, env, clear=True):
            config = Config.from_env()
        self.assertEqual(config.marketplace_id, "EBAY_GB")
        self.assertEqual(config.environment, SANDBOX)

    def test_load_dotenv_does_not_clobber_real_env(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text('EBAY_CLIENT_ID="from-file"\n# comment\nEBAY_MARKETPLACE_ID=EBAY_AU\n')
            with mock.patch.dict(os.environ, {"EBAY_CLIENT_ID": "from-shell"}, clear=True):
                config_mod.load_dotenv(path)
                self.assertEqual(os.environ["EBAY_CLIENT_ID"], "from-shell")
                self.assertEqual(os.environ["EBAY_MARKETPLACE_ID"], "EBAY_AU")


class AuthorizationUrlTests(unittest.TestCase):
    def test_contains_client_id_redirect_and_scopes(self):
        url = auth.authorization_url(make_config(), state="xyz")
        self.assertTrue(url.startswith("https://auth.ebay.com/oauth2/authorize?"))
        self.assertIn("client_id=APP-ID-123", url)
        self.assertIn("redirect_uri=Kiley-RuName-abc", url)
        self.assertIn("response_type=code", url)
        self.assertIn("state=xyz", url)

    def test_missing_runame_is_a_clear_error(self):
        with self.assertRaises(AuthError) as ctx:
            auth.authorization_url(make_config(redirect_uri=""))
        self.assertIn("RuName", str(ctx.exception))

    def test_parse_code_from_full_redirect_url(self):
        code = auth.parse_authorization_code(
            "https://example.com/cb?code=v%5E1.1%23abc%3D%3D&expires_in=299"
        )
        self.assertEqual(code, "v^1.1#abc==")

    def test_parse_code_from_bare_value(self):
        self.assertEqual(auth.parse_authorization_code(" v%5E1.1 "), "v^1.1")

    def test_declined_authorization_surfaces_ebay_error(self):
        with self.assertRaises(AuthError) as ctx:
            auth.parse_authorization_code(
                "https://example.com/cb?error=access_denied&error_description=nope"
            )
        self.assertIn("access_denied", str(ctx.exception))


class TokenTests(unittest.TestCase):
    def test_exchange_code_uses_basic_auth_and_authorization_code_grant(self):
        captured = {}

        def fake_request(method, url, *, headers=None, form_body=None, **kwargs):
            captured.update(method=method, url=url, headers=headers, form=form_body)
            return {
                "access_token": "AT",
                "refresh_token": "RT",
                "expires_in": 7200,
                "refresh_token_expires_in": 47304000,
            }

        with mock.patch.object(auth, "request", fake_request):
            tokens = auth.exchange_code(make_config(), "the-code")

        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["url"], "https://api.ebay.com/identity/v1/oauth2/token")
        # base64("APP-ID-123:SECRET-456")
        self.assertEqual(captured["headers"]["Authorization"], "Basic QVBQLUlELTEyMzpTRUNSRVQtNDU2")
        self.assertEqual(captured["form"]["grant_type"], "authorization_code")
        self.assertEqual(captured["form"]["code"], "the-code")
        self.assertEqual(captured["form"]["redirect_uri"], "Kiley-RuName-abc")
        self.assertEqual(tokens.access_token, "AT")
        self.assertGreater(tokens.refresh_expires_at, tokens.access_expires_at)

    def test_refresh_response_carries_the_old_refresh_token_forward(self):
        now = time.time()
        old = Tokens("old-at", "RT", now - 10, now + 1000, scopes=("s1",))
        with mock.patch.object(
            auth, "request", lambda *a, **k: {"access_token": "new-at", "expires_in": 7200}
        ):
            fresh = auth.refresh_tokens(make_config(), old)
        self.assertEqual(fresh.access_token, "new-at")
        self.assertEqual(fresh.refresh_token, "RT")
        self.assertEqual(fresh.refresh_expires_at, old.refresh_expires_at)
        self.assertEqual(fresh.scopes, ("s1",))

    def test_refresh_scope_defaults_to_the_originally_granted_scopes(self):
        captured = {}
        now = time.time()
        old = Tokens("at", "RT", now - 10, now + 1000, scopes=("scope-a", "scope-b"))

        def fake_request(method, url, *, headers=None, form_body=None, **kwargs):
            captured.update(form_body)
            return {"access_token": "new", "expires_in": 7200}

        with mock.patch.object(auth, "request", fake_request):
            auth.refresh_tokens(make_config(), old)
        self.assertEqual(captured["scope"], "scope-a scope-b")

    def test_expired_refresh_token_refuses_to_call_ebay(self):
        stale = Tokens("at", "RT", 0, time.time() - 1)
        with mock.patch.object(auth, "request", mock.Mock(side_effect=AssertionError)):
            with self.assertRaises(AuthError):
                auth.refresh_tokens(make_config(), stale)

    def test_malformed_token_response_is_rejected(self):
        with mock.patch.object(auth, "request", lambda *a, **k: {"error": "invalid_grant"}):
            with self.assertRaises(AuthError):
                auth.exchange_code(make_config(), "bad")


class TokenStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.path = Path(self._tmp.name) / "tokens.json"
        self.addCleanup(self._tmp.cleanup)
        # Isolate from a real EBAY_REFRESH_TOKEN in the ambient environment
        # (e.g. this container's own eBay connection), which would otherwise
        # make "no tokens on disk" tests seed real credentials and hit the
        # live API instead of exercising the no-tokens-yet path.
        env_patch = mock.patch.dict(os.environ, {}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop("EBAY_REFRESH_TOKEN", None)

    def test_round_trip_is_private_to_the_owner(self):
        store = TokenStore(make_config(), self.path)
        now = time.time()
        store.save(Tokens("AT", "RT", now + 7200, now + 100000, scopes=("s",)))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        reloaded = TokenStore(make_config(), self.path).load()
        self.assertEqual(reloaded.access_token, "AT")
        self.assertEqual(reloaded.scopes, ("s",))

    def test_access_token_refreshes_and_persists_when_stale(self):
        store = TokenStore(make_config(), self.path)
        now = time.time()
        store.save(Tokens("stale", "RT", now + 60, now + 100000))  # inside the skew
        with mock.patch.object(
            auth, "request", lambda *a, **k: {"access_token": "fresh", "expires_in": 7200}
        ):
            self.assertEqual(store.access_token(), "fresh")
        on_disk = json.loads(self.path.read_text())
        self.assertEqual(on_disk["access_token"], "fresh")

    def test_valid_token_is_reused_without_a_network_call(self):
        store = TokenStore(make_config(), self.path)
        now = time.time()
        store.save(Tokens("good", "RT", now + 7200, now + 100000))
        with mock.patch.object(auth, "request", mock.Mock(side_effect=AssertionError)):
            self.assertEqual(store.access_token(), "good")

    def test_concurrent_callers_refresh_a_stale_token_exactly_once(self):
        # `pending` looks SKUs up on several threads that share one store; a
        # token expiring mid-scan must not trigger a refresh per thread, nor
        # racing writes to the token file.
        store = TokenStore(make_config(), self.path)
        now = time.time()
        store.save(Tokens("stale", "RT", now + 60, now + 100000))  # inside the skew
        refreshes = []

        def slow_refresh(*args, **kwargs):
            refreshes.append(threading.get_ident())
            time.sleep(0.05)
            return {"access_token": "fresh", "expires_in": 7200}

        with mock.patch.object(auth, "request", slow_refresh):
            with ThreadPoolExecutor(max_workers=4) as pool:
                seen = list(pool.map(lambda _: store.access_token(), range(4)))
        self.assertEqual(seen, ["fresh"] * 4)
        self.assertEqual(len(refreshes), 1)
        self.assertEqual(json.loads(self.path.read_text())["access_token"], "fresh")

    def test_missing_file_tells_the_user_to_log_in(self):
        with self.assertRaises(AuthError) as ctx:
            TokenStore(make_config(), self.path).access_token()
        self.assertIn("login", str(ctx.exception))

    def test_token_path_honours_xdg_and_environment(self):
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": "/cfg"}, clear=True):
            self.assertEqual(
                auth.default_token_path(SANDBOX), Path("/cfg/ebay-connect/sandbox.json")
            )


class FakeTokens:
    path = Path("/dev/null")

    def access_token(self):
        return "TOKEN"


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.responses = []
        self.client = EbayClient(make_config(marketplace_id="EBAY_GB"), FakeTokens())

        def fake_request(method, url, *, headers=None, json_body=None, **kwargs):
            self.calls.append({"method": method, "url": url, "headers": headers, "body": json_body})
            return self.responses.pop(0) if self.responses else {}

        patcher = mock.patch.object(client_mod, "request", fake_request)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_every_call_carries_bearer_token_and_marketplace(self):
        self.client.privileges()
        headers = self.calls[0]["headers"]
        self.assertEqual(headers["Authorization"], "Bearer TOKEN")
        self.assertEqual(headers["X-EBAY-C-MARKETPLACE-ID"], "EBAY_GB")
        self.assertNotIn("Content-Language", headers)  # only on writes

    def test_writes_add_content_language(self):
        self.client.upsert_inventory_item("SKU1", {"product": {"title": "t"}})
        self.assertEqual(self.calls[0]["headers"]["Content-Language"], "en-US")
        self.assertEqual(self.calls[0]["method"], "PUT")

    def test_sku_is_url_encoded_in_the_path(self):
        self.client.get_inventory_item("A/B C")
        self.assertTrue(self.calls[0]["url"].endswith("/inventory_item/A%2FB%20C"))

    def test_item_condition_policies_hits_metadata_api_for_the_category(self):
        self.responses = [{"itemConditionPolicies": [{"categoryId": "183454"}]}]
        policies = self.client.item_condition_policies("183454")
        self.assertEqual(policies, [{"categoryId": "183454"}])
        url = self.calls[0]["url"]
        self.assertIn("/sell/metadata/v1/marketplace/EBAY_GB/get_item_condition_policies", url)
        self.assertIn("categoryIds%3A%7B183454%7D", url)

    def test_item_condition_policies_is_empty_list_when_absent(self):
        self.responses = [{}]
        self.assertEqual(self.client.item_condition_policies("183454"), [])

    def test_pagination_walks_pages_and_stops_on_total(self):
        self.responses = [
            {"inventoryItems": [{"sku": "a"}, {"sku": "b"}], "total": 3},
            {"inventoryItems": [{"sku": "c"}], "total": 3},
        ]
        skus = [i["sku"] for i in self.client.inventory_items()]
        self.assertEqual(skus, ["a", "b", "c"])
        self.assertIn("offset=0", self.calls[0]["url"])
        self.assertIn("offset=2", self.calls[1]["url"])

    def test_pagination_stops_on_an_empty_page_without_a_total(self):
        self.responses = [{"inventoryItems": [{"sku": "a"}]}, {"inventoryItems": []}]
        self.assertEqual(len(list(self.client.inventory_items())), 1)
        self.assertEqual(len(self.calls), 2)

    def test_pagination_walks_the_live_inventory_shape_to_the_short_last_page(self):
        # What production returns for a 207-SKU account: `total` on every
        # page, `next`/`prev` links the walker does not need, and a short
        # last page. Three calls, then stop - never a fourth, never a repeat.
        def page(start, stop):
            return {
                "inventoryItems": [{"sku": f"s{i}"} for i in range(start, stop)],
                "total": 207,
                "size": stop - start,
                "limit": 100,
                "next": f"/sell/inventory/v1/inventory_item?offset={stop}&limit=100",
            }

        self.responses = [page(0, 100), page(100, 200), page(200, 207)]
        skus = [i["sku"] for i in self.client.inventory_items()]
        self.assertEqual(len(skus), 207)
        self.assertEqual(len(set(skus)), 207)
        self.assertEqual(len(self.calls), 3)
        self.assertIn("offset=0", self.calls[0]["url"])
        self.assertIn("offset=100", self.calls[1]["url"])
        self.assertIn("offset=200", self.calls[2]["url"])

    def test_max_items_caps_both_results_and_page_size(self):
        self.responses = [{"inventoryItems": [{"sku": "a"}, {"sku": "b"}], "total": 99}]
        self.assertEqual(len(list(self.client.inventory_items(max_items=2))), 2)
        self.assertEqual(len(self.calls), 1)
        self.assertIn("limit=2", self.calls[0]["url"])

    def test_order_filter_is_passed_through(self):
        self.responses = [{"orders": [], "total": 0}]
        list(self.client.orders(order_filter="orderfulfillmentstatus:{NOT_STARTED}"))
        self.assertIn("filter=", self.calls[0]["url"])

    def test_none_params_are_dropped_from_the_query(self):
        self.responses = [{"orders": [], "total": 0}]
        list(self.client.orders(order_filter=None))
        self.assertNotIn("filter", self.calls[0]["url"])

    def test_quantity_update_also_sets_the_live_offer_count(self):
        # A published offer keeps its own availableQuantity; updating only the
        # inventory item left the live listing showing the old count.
        self.responses = [{"offers": [{"offerId": "OF1"}]}, {}]
        self.client.update_price_quantity("SKU1", quantity=4)
        request_body = self.calls[-1]["body"]["requests"][0]
        self.assertEqual(request_body["shipToLocationAvailability"], {"quantity": 4})
        self.assertEqual(request_body["offers"], [{"offerId": "OF1", "availableQuantity": 4}])

    def test_quantity_update_without_an_offer_still_sets_stock(self):
        self.responses = [{"offers": []}, {}]
        self.client.update_price_quantity("SKU1", quantity=4)
        request_body = self.calls[-1]["body"]["requests"][0]
        self.assertEqual(request_body["shipToLocationAvailability"], {"quantity": 4})
        self.assertNotIn("offers", request_body)

    def test_price_update_reuses_the_offer_currency(self):
        self.responses = [
            {"offers": [{"offerId": "OF1", "pricingSummary": {"price": {"currency": "GBP"}}}]},
            {},
        ]
        self.client.update_price_quantity("SKU1", price="24.99")
        offers = self.calls[-1]["body"]["requests"][0]["offers"]
        self.assertEqual(offers, [{"offerId": "OF1", "price": {"value": "24.99", "currency": "GBP"}}])

    def test_price_update_without_an_offer_is_a_clear_error(self):
        self.responses = [{"offers": []}]
        with self.assertRaises(ValueError):
            self.client.update_price_quantity("SKU1", price="9.99")

    def test_empty_update_is_rejected_before_any_call(self):
        with self.assertRaises(ValueError):
            self.client.update_price_quantity("SKU1")
        self.assertEqual(self.calls, [])


class HttpErrorTests(unittest.TestCase):
    def test_error_message_uses_ebays_error_array(self):
        payload = {
            "errors": [
                {
                    "errorId": 25002,
                    "longMessage": "A user error has occurred. Duplicate SKU.",
                    "parameters": [{"name": "sku", "value": "SKU1"}],
                }
            ]
        }
        error = EbayError(400, "https://api.ebay.com/x", payload, json.dumps(payload))
        text = str(error)
        self.assertIn("25002", text)
        self.assertIn("Duplicate SKU", text)
        self.assertIn("sku=SKU1", text)
        self.assertEqual(len(error.errors), 1)

    def test_non_json_error_falls_back_to_the_body(self):
        error = EbayError(502, "https://api.ebay.com/x", "<html>bad gateway</html>", "<html>bad gateway</html>")
        self.assertIn("502", str(error))

    def test_retry_after_is_clamped(self):
        self.assertEqual(http._retry_after("5"), 5.0)
        self.assertEqual(http._retry_after("9999"), 60.0)
        self.assertIsNone(http._retry_after("Wed, 21 Oct 2026 07:28:00 GMT"))
        self.assertIsNone(http._retry_after(None))

    def test_json_and_form_bodies_are_mutually_exclusive(self):
        with self.assertRaises(ValueError):
            http.request("POST", "https://x", json_body={}, form_body={})


if __name__ == "__main__":
    unittest.main(verbosity=2)


# ---- listing creation ---------------------------------------------------

from ebay import listing as listing_mod  # noqa: E402
from ebay.listing import CONDITIONS, ListingDraft, ListingError, create_listing  # noqa: E402


def make_draft(**overrides):
    base = dict(
        sku="CAM-1",
        title="Canon AE-1 35mm Film Camera",
        price="189.00",
        category_id="15230",
        image_urls=["https://img.example.com/a.jpg"],
        package={"weight_oz": 32, "length_in": 10, "width_in": 8, "height_in": 4},
    )
    base.update(overrides)
    return ListingDraft(**base)


class DraftValidationTests(unittest.TestCase):
    def test_a_good_draft_validates(self):
        make_draft().validate()  # must not raise

    def test_every_problem_is_reported_at_once(self):
        draft = make_draft(sku=" ", title="", price="free", quantity=0, condition="MINT",
                           category_id="", image_urls=[])
        with self.assertRaises(ListingError) as ctx:
            draft.validate()
        message = str(ctx.exception)
        for expected in ("sku", "title", "price", "quantity", "condition", "category"):
            self.assertIn(expected, message)

    def test_title_over_the_ebay_limit_is_rejected_with_its_length(self):
        with self.assertRaises(ListingError) as ctx:
            make_draft(title="x" * 81).validate()
        self.assertIn("81 characters", str(ctx.exception))

    def test_title_at_the_limit_is_allowed(self):
        make_draft(title="x" * 80).validate()

    def test_http_image_urls_are_rejected(self):
        with self.assertRaises(ListingError) as ctx:
            make_draft(image_urls=["http://img.example.com/a.jpg"]).validate()
        self.assertIn("https", str(ctx.exception))

    def test_missing_images_is_rejected(self):
        with self.assertRaises(ListingError):
            make_draft(image_urls=[]).validate()

    def test_zero_price_is_rejected(self):
        with self.assertRaises(ListingError):
            make_draft(price="0").validate()

    def test_every_documented_condition_is_accepted(self):
        for condition in CONDITIONS:
            make_draft(condition=condition).validate()

    def test_condition_id_bypasses_the_plain_enum_check(self):
        # Trading cards use a category-specific conditionId instead of the
        # plain enum, so it must not be rejected against CONDITIONS.
        make_draft(condition_id="4000").validate()

    def test_unknown_condition_id_is_rejected(self):
        with self.assertRaises(ListingError) as ctx:
            make_draft(condition_id="9999").validate()
        self.assertIn("9999", str(ctx.exception))

    def test_missing_weight_is_rejected(self):
        # A silently-omitted weight is exactly how a calculated-shipping
        # offer used to default to ~1oz/1x1x1in on eBay's side, letting the
        # buyer pay pennies for shipping that actually cost real money.
        with self.assertRaises(ListingError) as ctx:
            make_draft(package={"length_in": 10, "width_in": 8, "height_in": 4}).validate()
        self.assertIn("weight", str(ctx.exception))

    def test_missing_dimensions_are_rejected(self):
        for field in ("length_in", "width_in", "height_in"):
            package = {"weight_oz": 16, "length_in": 10, "width_in": 8, "height_in": 4}
            del package[field]
            with self.assertRaises(ListingError) as ctx:
                make_draft(package=package).validate()
            self.assertIn(field, str(ctx.exception))


class PayloadTests(unittest.TestCase):
    def test_inventory_item_shape(self):
        item = make_draft(
            description="Fully working.",
            quantity=2,
            condition="USED_EXCELLENT",
            condition_description="Light brassing.",
            aspects={"Brand": ["Canon"]},
        ).inventory_item()
        self.assertEqual(item["condition"], "USED_EXCELLENT")
        self.assertEqual(item["conditionDescription"], "Light brassing.")
        self.assertEqual(item["availability"]["shipToLocationAvailability"]["quantity"], 2)
        self.assertEqual(item["product"]["aspects"], {"Brand": ["Canon"]})
        self.assertEqual(item["product"]["imageUrls"], ["https://img.example.com/a.jpg"])

    def test_optional_product_fields_are_omitted_when_unset(self):
        product = make_draft().inventory_item()["product"]
        self.assertNotIn("description", product)
        self.assertNotIn("aspects", product)

    def test_condition_id_overrides_condition_and_carries_descriptors(self):
        # eBay repurposes LIKE_NEW/USED_VERY_GOOD as Graded/Ungraded for
        # trading cards; the wire value is that enum token, not "4000"
        # itself - sending the raw number fails with "Could not serialize
        # field [condition]".
        item = make_draft(
            condition="NEW",
            condition_id="4000",
            condition_descriptors={"40001": "400010"},
        ).inventory_item()
        self.assertEqual(item["condition"], "USED_VERY_GOOD")
        self.assertEqual(item["conditionDescriptors"], [{"name": "40001", "values": ["400010"]}])

    def test_graded_condition_id_maps_to_its_enum_token(self):
        item = make_draft(condition_id="2750").inventory_item()
        self.assertEqual(item["condition"], "LIKE_NEW")

    def test_condition_descriptors_are_omitted_when_unset(self):
        item = make_draft().inventory_item()
        self.assertNotIn("conditionDescriptors", item)

    def test_package_weight_and_size_reach_the_inventory_item(self):
        item = make_draft(
            package={"weight_oz": 20.0, "length_in": 12.0, "width_in": 10.0, "height_in": 1.0}
        ).inventory_item()
        self.assertEqual(
            item["packageWeightAndSize"],
            {
                "dimensions": {"length": 12.0, "width": 10.0, "height": 1.0, "unit": "INCH"},
                "weight": {"value": 20.0, "unit": "OUNCE"},
                "shippingIrregular": False,
                "packageType": "PACKAGE_THICK_ENVELOPE",
            },
        )

    def test_offer_shape_carries_marketplace_policies_and_location(self):
        config = make_config(marketplace_id="EBAY_GB")
        offer = make_draft(quantity=3, currency="GBP").offer(
            config, {"paymentPolicyId": "P1"}, "warehouse-1"
        )
        self.assertEqual(offer["marketplaceId"], "EBAY_GB")
        self.assertEqual(offer["format"], "FIXED_PRICE")
        self.assertEqual(offer["availableQuantity"], 3)
        self.assertEqual(offer["merchantLocationKey"], "warehouse-1")
        self.assertEqual(offer["listingPolicies"], {"paymentPolicyId": "P1"})
        self.assertEqual(offer["pricingSummary"]["price"],
                         {"value": "189.00", "currency": "GBP"})

    def test_listing_description_falls_back_to_the_title(self):
        offer = make_draft().offer(make_config(), {}, "loc")
        self.assertEqual(offer["listingDescription"], "Canon AE-1 35mm Film Camera")


class FakeClient:
    """Records calls and returns scripted values, without any HTTP."""

    def __init__(self, **scripted):
        self.config = make_config()
        self.calls = []
        self.scripted = {
            "fulfillment_policies": [{"fulfillmentPolicyId": "F1", "name": "Ground"}],
            "payment_policies": [{"paymentPolicyId": "P1", "name": "Immediate"}],
            "return_policies": [{"returnPolicyId": "R1", "name": "30 day"}],
            "inventory_locations": [{"merchantLocationKey": "store-1", "name": "Store"}],
            "offers_for_sku": [],
            "create_offer": {"offerId": "OF-1"},
            "publish_offer": {"listingId": "1102345"},
        }
        self.scripted.update(scripted)

    def _record(self, name, *args):
        self.calls.append((name, *args))
        return self.scripted.get(name)

    def fulfillment_policies(self): return self._record("fulfillment_policies")
    def payment_policies(self): return self._record("payment_policies")
    def return_policies(self): return self._record("return_policies")
    def inventory_locations(self): return self._record("inventory_locations")
    def offers_for_sku(self, sku): return self._record("offers_for_sku", sku)
    def upsert_inventory_item(self, sku, item): return self._record("upsert_inventory_item", sku, item)
    def create_offer(self, offer): return self._record("create_offer", offer)
    def update_offer(self, offer_id, offer): return self._record("update_offer", offer_id, offer)
    def publish_offer(self, offer_id): return self._record("publish_offer", offer_id)

    def names(self):
        return [call[0] for call in self.calls]


class ResolutionTests(unittest.TestCase):
    def test_single_policy_of_each_kind_is_selected_automatically(self):
        resolved = listing_mod.resolve_policies(FakeClient())
        self.assertEqual(
            resolved,
            {"fulfillmentPolicyId": "F1", "paymentPolicyId": "P1", "returnPolicyId": "R1"},
        )

    def test_overrides_short_circuit_the_lookup(self):
        client = FakeClient()
        resolved = listing_mod.resolve_policies(client, {"paymentPolicyId": "MINE"})
        self.assertEqual(resolved["paymentPolicyId"], "MINE")
        self.assertNotIn("payment_policies", client.names())

    def test_several_policies_is_ambiguous_and_lists_the_options(self):
        client = FakeClient(payment_policies=[
            {"paymentPolicyId": "P1", "name": "Immediate"},
            {"paymentPolicyId": "P2", "name": "Invoice"},
        ])
        with self.assertRaises(ListingError) as ctx:
            listing_mod.resolve_policies(client)
        message = str(ctx.exception)
        self.assertIn("--payment-policy", message)
        self.assertIn("P1", message)
        self.assertIn("P2", message)

    def test_no_policy_explains_how_to_create_one(self):
        with self.assertRaises(ListingError) as ctx:
            listing_mod.resolve_policies(FakeClient(return_policies=[]))
        self.assertIn("Business policies", str(ctx.exception))

    def test_disabled_locations_are_ignored_when_an_enabled_one_exists(self):
        client = FakeClient(inventory_locations=[
            {"merchantLocationKey": "old", "merchantLocationStatus": "DISABLED"},
            {"merchantLocationKey": "current", "merchantLocationStatus": "ENABLED"},
        ])
        self.assertEqual(listing_mod.resolve_location(client), "current")

    def test_location_falls_back_when_all_are_disabled(self):
        client = FakeClient(inventory_locations=[
            {"merchantLocationKey": "only", "merchantLocationStatus": "DISABLED"},
        ])
        self.assertEqual(listing_mod.resolve_location(client), "only")

    def test_no_location_is_a_clear_error(self):
        with self.assertRaises(ListingError) as ctx:
            listing_mod.resolve_location(FakeClient(inventory_locations=[]))
        self.assertIn("cannot publish", str(ctx.exception))

    def test_several_locations_is_ambiguous(self):
        client = FakeClient(inventory_locations=[
            {"merchantLocationKey": "a"}, {"merchantLocationKey": "b"},
        ])
        with self.assertRaises(ListingError) as ctx:
            listing_mod.resolve_location(client)
        self.assertIn("--location", str(ctx.exception))


class CreateListingTests(unittest.TestCase):
    def test_happy_path_runs_item_then_offer_then_publish(self):
        client = FakeClient()
        result = create_listing(client, make_draft())
        self.assertEqual(
            client.names()[-4:],
            ["upsert_inventory_item", "offers_for_sku", "create_offer", "publish_offer"],
        )
        self.assertEqual(result["offerId"], "OF-1")
        self.assertEqual(result["listingId"], "1102345")
        self.assertTrue(result["published"])
        self.assertFalse(result["offerReused"])

    def test_draft_mode_stops_before_publishing(self):
        client = FakeClient()
        result = create_listing(client, make_draft(), publish=False)
        self.assertNotIn("publish_offer", client.names())
        self.assertFalse(result["published"])

    def test_existing_offer_is_updated_rather_than_duplicated(self):
        client = FakeClient(offers_for_sku=[{"offerId": "OF-EXISTING"}])
        result = create_listing(client, make_draft())
        self.assertIn("update_offer", client.names())
        self.assertNotIn("create_offer", client.names())
        self.assertEqual(result["offerId"], "OF-EXISTING")
        self.assertTrue(result["offerReused"])

    def test_validation_runs_before_any_network_call(self):
        client = FakeClient()
        with self.assertRaises(ListingError):
            create_listing(client, make_draft(title=""))
        self.assertEqual(client.calls, [])

    def test_dry_run_touches_nothing_and_returns_both_payloads(self):
        client = FakeClient()
        result = create_listing(client, make_draft(), dry_run=True)
        self.assertEqual(client.calls, [])
        self.assertTrue(result["dryRun"])
        self.assertIn("inventoryItem", result)
        self.assertIn("offer", result)

    def test_missing_offer_id_in_the_response_is_an_error(self):
        client = FakeClient(create_offer={})
        with self.assertRaises(ListingError) as ctx:
            create_listing(client, make_draft())
        self.assertIn("offerId", str(ctx.exception))

    def test_resolved_ids_reach_the_offer_payload(self):
        client = FakeClient()
        create_listing(client, make_draft())
        offer = next(c[1] for c in client.calls if c[0] == "create_offer")
        self.assertEqual(offer["listingPolicies"]["fulfillmentPolicyId"], "F1")
        self.assertEqual(offer["merchantLocationKey"], "store-1")


class AspectParsingTests(unittest.TestCase):
    def test_repeated_flags_group_by_name(self):
        from ebay.cli import _parse_aspects
        self.assertEqual(
            _parse_aspects(["Brand=Canon", "Colour=Black", "Colour=Silver"]),
            {"Brand": ["Canon"], "Colour": ["Black", "Silver"]},
        )

    def test_malformed_pairs_are_rejected(self):
        from ebay.cli import _parse_aspects
        for bad in ("Brand", "=Canon", "Brand="):
            with self.assertRaises(ValueError):
                _parse_aspects([bad])

    def test_no_aspects_is_an_empty_dict(self):
        from ebay.cli import _parse_aspects
        self.assertEqual(_parse_aspects(None), {})

    def test_dry_run_names_each_policy_slot_it_would_resolve(self):
        result = create_listing(FakeClient(), make_draft(), dry_run=True)
        policies = result["offer"]["listingPolicies"]
        self.assertEqual(
            sorted(policies),
            ["fulfillmentPolicyId", "paymentPolicyId", "returnPolicyId"],
        )
        self.assertTrue(all("resolved at run time" in v for v in policies.values()))

    def test_dry_run_shows_overrides_it_was_given(self):
        result = create_listing(
            FakeClient(), make_draft(), policy_overrides={"paymentPolicyId": "MINE"},
            dry_run=True,
        )
        self.assertEqual(result["offer"]["listingPolicies"]["paymentPolicyId"], "MINE")


# ---- setup wizard -------------------------------------------------------

from ebay.config import check_credentials, write_env_file  # noqa: E402


class CredentialCheckTests(unittest.TestCase):
    def test_a_sane_set_produces_no_warnings(self):
        self.assertEqual(
            check_credentials(
                {
                    "EBAY_CLIENT_ID": "KileyB-App-PRD-abc-123",
                    "EBAY_REDIRECT_URI": "Kiley_B-KileyB-App-abcdef",
                    "EBAY_ENVIRONMENT": PRODUCTION,
                }
            ),
            [],
        )

    def test_runame_pasted_as_a_url_is_caught(self):
        for url in ("https://example.com/cb", "http://example.com/cb"):
            warnings = check_credentials({"EBAY_REDIRECT_URI": url})
            self.assertTrue(any("RuName" in w for w in warnings), url)

    def test_sandbox_key_on_production_is_caught(self):
        warnings = check_credentials(
            {"EBAY_CLIENT_ID": "KileyB-App-SBX-abc", "EBAY_ENVIRONMENT": PRODUCTION}
        )
        self.assertTrue(any("Sandbox key" in w for w in warnings))

    def test_production_key_on_sandbox_is_caught(self):
        warnings = check_credentials(
            {"EBAY_CLIENT_ID": "KileyB-App-PRD-abc", "EBAY_ENVIRONMENT": SANDBOX}
        )
        self.assertTrue(any("Production key" in w for w in warnings))

    def test_matching_key_and_environment_pass(self):
        self.assertEqual(
            check_credentials(
                {"EBAY_CLIENT_ID": "KileyB-App-SBX-abc", "EBAY_ENVIRONMENT": SANDBOX}
            ),
            [],
        )


class WriteEnvTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.path = Path(self._tmp.name) / ".env"
        self.addCleanup(self._tmp.cleanup)

    def test_written_file_is_private_and_round_trips(self):
        write_env_file(
            self.path,
            {
                "EBAY_CLIENT_ID": "id-1",
                "EBAY_CLIENT_SECRET": "secret-1",
                "EBAY_REDIRECT_URI": "Ru-Name",
                "EBAY_ENVIRONMENT": SANDBOX,
                "EBAY_MARKETPLACE_ID": "EBAY_GB",
                "EBAY_CONTENT_LANGUAGE": "en-GB",
            },
        )
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        with mock.patch.dict(os.environ, {}, clear=True):
            config_mod.load_dotenv(self.path)
            config = Config.from_env()
        self.assertEqual(config.client_id, "id-1")
        self.assertEqual(config.redirect_uri, "Ru-Name")
        self.assertEqual(config.environment, SANDBOX)
        self.assertEqual(config.marketplace_id, "EBAY_GB")

    def test_absent_keys_are_omitted_entirely(self):
        write_env_file(self.path, {"EBAY_CLIENT_ID": "only-this"})
        text = self.path.read_text()
        self.assertIn("EBAY_CLIENT_ID=only-this", text)
        self.assertNotIn("EBAY_CLIENT_SECRET", text)

    def test_no_leftover_temp_file(self):
        write_env_file(self.path, {"EBAY_CLIENT_ID": "x"})
        siblings = [p.name for p in self.path.parent.iterdir()]
        self.assertEqual(siblings, [".env"])


# ---- images -------------------------------------------------------------

from ebay.http import encode_multipart  # noqa: E402
from ebay.listing import upload_photos  # noqa: E402


class MultipartTests(unittest.TestCase):
    def _reparse(self, body, content_type):
        """Parse the encoded body back with the stdlib, as a server would."""
        import email

        message = email.message_from_bytes(
            f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode()
            + body
        )
        self.assertTrue(message.is_multipart())
        return message.get_payload()[0]

    def test_round_trips_through_a_real_mime_parser(self):
        content = b"\xff\xd8\xff\xe0 not really a jpeg \x00\x01"
        body, content_type = encode_multipart("image", "cam.jpg", content, "image/jpeg")
        part = self._reparse(body, content_type)
        self.assertEqual(part.get_payload(decode=True), content)
        self.assertEqual(part.get_content_type(), "image/jpeg")
        self.assertIn('name="image"', part.get("Content-Disposition"))
        self.assertIn('filename="cam.jpg"', part.get("Content-Disposition"))

    def test_boundary_is_declared_in_the_content_type(self):
        body, content_type = encode_multipart("image", "a.png", b"x", "image/png")
        self.assertTrue(content_type.startswith("multipart/form-data; boundary="))
        boundary = content_type.split("boundary=", 1)[1]
        self.assertIn(boundary.encode(), body)

    def test_encoding_is_deterministic_for_the_same_input(self):
        first = encode_multipart("image", "a.jpg", b"abc", "image/jpeg")
        second = encode_multipart("image", "a.jpg", b"abc", "image/jpeg")
        self.assertEqual(first, second)

    def test_boundary_never_collides_with_the_payload(self):
        # Craft content containing the boundary the hash would first pick.
        probe, content_type = encode_multipart("image", "a.jpg", b"seed", "image/jpeg")
        boundary = content_type.split("boundary=", 1)[1]
        body, new_type = encode_multipart(
            "image", "a.jpg", boundary.encode() + b"seed", "image/jpeg"
        )
        new_boundary = new_type.split("boundary=", 1)[1]
        self.assertNotEqual(new_boundary, boundary)
        self.assertEqual(self._reparse(body, new_type).get_payload(decode=True),
                         boundary.encode() + b"seed")

    def test_quotes_in_a_filename_cannot_break_out_of_the_header(self):
        body, content_type = encode_multipart(
            "image", 'evil".jpg', b"x", "image/jpeg"
        )
        part = self._reparse(body, content_type)
        self.assertEqual(part.get_filename(), "evil.jpg")

    def test_raw_body_requires_a_content_type(self):
        with self.assertRaises(ValueError):
            http.request("POST", "https://x", raw_body=b"data")

    def test_only_one_body_kind_is_allowed(self):
        with self.assertRaises(ValueError):
            http.request("POST", "https://x", json_body={}, raw_body=b"d", content_type="text/plain")


class MediaHostTests(unittest.TestCase):
    def test_media_uses_apim_not_the_api_host(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(make_config().media_host, "https://apim.ebay.com")
            self.assertEqual(
                make_config(environment=SANDBOX).media_host, "https://apim.sandbox.ebay.com"
            )

    def test_media_host_is_overridable(self):
        with mock.patch.dict(os.environ, {"EBAY_MEDIA_HOST": "https://media.test"}, clear=True):
            self.assertEqual(make_config().media_host, "https://media.test")


class ImageUploadTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.jpg = self.dir / "cam.jpg"
        self.jpg.write_bytes(b"\xff\xd8\xff\xe0fake jpeg")
        self.addCleanup(self._tmp.cleanup)
        self.calls = []
        self.client = EbayClient(make_config(), FakeTokens())

        def fake_request(method, url, *, headers=None, **kwargs):
            self.calls.append({"method": method, "url": url, "headers": headers, **kwargs})
            if url.endswith("create_image_from_file"):
                return None, {"Location": "https://apim.ebay.com/commerce/media/v1_beta/image/IMG-77"}
            return {"imageUrl": "https://i.ebayimg.com/00/s/IMG-77.jpg"}

        patcher = mock.patch.object(client_mod, "request", fake_request)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_upload_posts_multipart_and_resolves_the_hosted_url(self):
        url = self.client.upload_image(self.jpg)
        self.assertEqual(url, "https://i.ebayimg.com/00/s/IMG-77.jpg")
        post = self.calls[0]
        self.assertEqual(post["method"], "POST")
        self.assertIn("apim.ebay.com/commerce/media/v1_beta", post["url"])
        self.assertTrue(post["content_type"].startswith("multipart/form-data;"))
        self.assertIn(b"fake jpeg", post["raw_body"])
        self.assertEqual(post["headers"]["Authorization"], "Bearer TOKEN")
        self.assertEqual(self.calls[1]["url"].rsplit("/", 1)[-1], "IMG-77")

    def test_image_id_is_taken_from_the_location_header(self):
        self.client.upload_image(self.jpg)
        self.assertTrue(self.calls[1]["url"].endswith("/image/IMG-77"))

    def test_missing_file_is_rejected_before_any_call(self):
        with self.assertRaises(FileNotFoundError):
            self.client.upload_image(self.dir / "nope.jpg")
        self.assertEqual(self.calls, [])

    def test_empty_file_is_rejected(self):
        empty = self.dir / "empty.jpg"
        empty.write_bytes(b"")
        with self.assertRaises(ValueError):
            self.client.upload_image(empty)

    def test_non_image_is_rejected_before_upload(self):
        notes = self.dir / "notes.txt"
        notes.write_text("not a picture")
        with self.assertRaises(ValueError) as ctx:
            self.client.upload_image(notes)
        self.assertIn("does not look like an image", str(ctx.exception))
        self.assertEqual(self.calls, [])

    def test_all_paths_are_checked_before_the_first_upload(self):
        with self.assertRaises(ListingError) as ctx:
            upload_photos(self.client, [str(self.jpg), str(self.dir / "gone.jpg")])
        self.assertIn("gone.jpg", str(ctx.exception))
        self.assertEqual(self.calls, [])


class CreateWithPhotosTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.jpg = Path(self._tmp.name) / "a.jpg"
        self.jpg.write_bytes(b"\xff\xd8fake")
        self.addCleanup(self._tmp.cleanup)

    def test_uploaded_urls_land_in_the_inventory_item(self):
        client = FakeClient()
        client.upload_image = lambda path: "https://i.ebayimg.com/00/s/UP.jpg"
        draft = make_draft(image_urls=[])
        create_listing(client, draft, photos=[str(self.jpg)])
        item = next(c[2] for c in client.calls if c[0] == "upsert_inventory_item")
        self.assertEqual(item["product"]["imageUrls"], ["https://i.ebayimg.com/00/s/UP.jpg"])

    def test_photos_append_to_any_urls_already_given(self):
        client = FakeClient()
        client.upload_image = lambda path: "https://i.ebayimg.com/00/s/UP.jpg"
        draft = make_draft(image_urls=["https://existing.example.com/a.jpg"])
        create_listing(client, draft, photos=[str(self.jpg)])
        self.assertEqual(
            draft.image_urls,
            ["https://existing.example.com/a.jpg", "https://i.ebayimg.com/00/s/UP.jpg"],
        )

    def test_dry_run_shows_photos_without_uploading_them(self):
        client = FakeClient()
        result = create_listing(
            client, make_draft(image_urls=[]), photos=[str(self.jpg)], dry_run=True
        )
        self.assertEqual(client.calls, [])
        self.assertIn("<uploaded from", result["inventoryItem"]["product"]["imageUrls"][0])

    def test_a_draft_with_only_photos_still_validates(self):
        client = FakeClient()
        client.upload_image = lambda path: "https://i.ebayimg.com/00/s/UP.jpg"
        create_listing(client, make_draft(image_urls=[]), photos=[str(self.jpg)])


# ---- approval queue -----------------------------------------------------

from ebay.cli import build_parser, cmd_listings, cmd_pending, cmd_publish  # noqa: E402


class ApprovalQueueClient:
    """Stands in for EbayClient across the create-then-approve loop."""

    def __init__(self, items, offers, publish_errors=()):
        self.config = make_config()
        self._items = items
        self._offers = offers
        self._publish_errors = dict(publish_errors)
        self.published = []

    def inventory_items(self, max_items=None):
        return iter(self._items[:max_items] if max_items else self._items)

    def offers_for_sku(self, sku):
        return self._offers.get(sku, [])

    def fulfillment_policies(self):
        return [
            {"fulfillmentPolicyId": "FREE", "shippingOptions": [
                {"optionType": "DOMESTIC", "shippingServices": [{"freeShipping": True}]}]},
            {"fulfillmentPolicyId": "PAID", "shippingOptions": [
                {"optionType": "DOMESTIC", "costType": "CALCULATED", "shippingServices": [{"freeShipping": False}]}]},
            {"fulfillmentPolicyId": "FLAT5", "shippingOptions": [
                {"optionType": "DOMESTIC", "costType": "FLAT_RATE", "shippingServices": [{"freeShipping": False}]}]},
        ]

    def get_offer(self, offer_id):
        for offers in self._offers.values():
            for offer in offers:
                if offer.get("offerId") == offer_id and "categoryId" in offer:
                    return offer
        return {"offerId": offer_id, "sku": "SKU", "categoryId": "280",
                "listingPolicies": {"fulfillmentPolicyId": "PAID"}}

    def get_inventory_item(self, sku):
        for item in self._items:
            if item.get("sku") == sku and "packageWeightAndSize" in item:
                return item
        return {"sku": sku, "packageWeightAndSize": {
            "weight": {"value": 32, "unit": "OUNCE"},
            "dimensions": {"length": 14, "width": 10, "height": 2, "unit": "INCH"}}}

    def publish_offer(self, offer_id):
        if offer_id in self._publish_errors:
            raise EbayError(400, "u", {"errors": [{"message": self._publish_errors[offer_id]}]}, "")
        self.published.append(offer_id)
        return {"listingId": f"LST-{offer_id}"}


def run_command(func, client, argv):
    """Parse argv for real, swap in a fake client, capture stdout+stderr."""
    import contextlib
    import io

    args = build_parser().parse_args(argv)
    out, err = io.StringIO(), io.StringIO()
    with mock.patch("ebay.cli._client", return_value=client):
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = func(args)
    return code, out.getvalue(), err.getvalue()


class PendingTests(unittest.TestCase):
    def setUp(self):
        self.client = ApprovalQueueClient(
            items=[
                {"sku": "LOT-1", "product": {"title": "Rookie lot A"}},
                {"sku": "LOT-2", "product": {"title": "Rookie lot B"}},
                {"sku": "LIVE-1", "product": {"title": "Already selling"}},
            ],
            offers={
                "LOT-1": [{"offerId": "OF-1", "status": "UNPUBLISHED",
                           "pricingSummary": {"price": {"value": "14.99", "currency": "USD"}}}],
                "LOT-2": [{"offerId": "OF-2", "status": "UNPUBLISHED",
                           "pricingSummary": {"price": {"value": "9.99", "currency": "USD"}}}],
                "LIVE-1": [{"offerId": "OF-3", "status": "PUBLISHED",
                            "pricingSummary": {"price": {"value": "5.00", "currency": "USD"}}}],
            },
        )

    def test_published_offers_are_excluded(self):
        code, out, _ = run_command(cmd_pending, self.client, ["pending"])
        self.assertEqual(code, 0)
        self.assertIn("OF-1", out)
        self.assertIn("OF-2", out)
        self.assertNotIn("OF-3", out)
        self.assertNotIn("Already selling", out)

    def test_prints_a_runnable_publish_command_for_the_whole_queue(self):
        _, out, _ = run_command(cmd_pending, self.client, ["pending"])
        self.assertIn("python -m ebay publish OF-1 OF-2", out)
        self.assertIn("2 awaiting approval", out)

    def test_empty_queue_says_so_without_a_command(self):
        client = ApprovalQueueClient(items=[], offers={})
        _, out, _ = run_command(cmd_pending, client, ["pending"])
        self.assertIn("Nothing new awaiting approval", out)
        self.assertNotIn("python -m ebay publish", out)


class ListingsWithOffersTests(unittest.TestCase):
    def test_with_offers_fills_price_and_status_per_sku(self):
        client = ApprovalQueueClient(
            items=[
                {"sku": "LOT-1", "product": {"title": "Rookie lot A"}},
                {"sku": "NEW-1", "product": {"title": "No offer yet"}},
            ],
            offers={
                "LOT-1": [{"offerId": "OF-1", "status": "UNPUBLISHED",
                           "pricingSummary": {"price": {"value": "14.99", "currency": "USD"}}}],
            },
        )
        code, out, _ = run_command(cmd_listings, client, ["listings", "--with-offers"])
        self.assertEqual(code, 0)
        self.assertIn("14.99 USD", out)
        self.assertIn("UNPUBLISHED", out)
        _, out, _ = run_command(cmd_listings, client, ["listings", "--with-offers", "--json"])
        by_sku = {item["sku"]: item["offers"] for item in json.loads(out)}
        self.assertEqual([o["offerId"] for o in by_sku["LOT-1"]], ["OF-1"])
        self.assertEqual(by_sku["NEW-1"], [])


class PendingPreviouslyLiveTests(unittest.TestCase):
    """An offer that was live once must not be swept into a bulk publish.

    Publishing one puts back something taken down on purpose - a lot split
    into singles, an issue withdrawn under a policy hold, a sold-out card
    with no second copy.
    """

    def _client(self):
        return ApprovalQueueClient(
            items=[
                {"sku": "NEW-1", "product": {"title": "Never listed"}},
                {"sku": "ENDED-1", "product": {"title": "CD lot split into singles"}},
                {"sku": "SOLD-1", "product": {"title": "Card that sold out"}},
            ],
            offers={
                "NEW-1": [{"offerId": "OF-NEW", "status": "UNPUBLISHED",
                           "pricingSummary": {"price": {"value": "4.99", "currency": "USD"}}}],
                "ENDED-1": [{"offerId": "OF-ENDED", "status": "UNPUBLISHED",
                             "listing": {"listingId": "178474144598", "listingStatus": "ENDED"},
                             "pricingSummary": {"price": {"value": "11.99", "currency": "USD"}}}],
                "SOLD-1": [{"offerId": "OF-SOLD", "status": "UNPUBLISHED",
                            "listing": {"listingId": "178477659842", "listingStatus": "OUT_OF_STOCK"},
                            "pricingSummary": {"price": {"value": "4.99", "currency": "USD"}}}],
            },
        )

    def test_the_publish_command_covers_only_never_listed_offers(self):
        _, out, _ = run_command(cmd_pending, self._client(), ["pending"])
        self.assertIn("python -m ebay publish OF-NEW", out)
        publish_line = [ln for ln in out.splitlines() if "python -m ebay publish OF-" in ln][0]
        self.assertNotIn("OF-ENDED", publish_line)
        self.assertNotIn("OF-SOLD", publish_line)

    def test_previously_live_offers_are_still_shown_with_their_reason(self):
        _, out, _ = run_command(cmd_pending, self._client(), ["pending"])
        self.assertIn("OF-ENDED", out)
        self.assertIn("ENDED", out)
        self.assertIn("OF-SOLD", out)
        self.assertIn("OUT_OF_STOCK", out)
        self.assertIn("178474144598", out)
        self.assertIn("NOT included", out)

    def test_a_queue_of_only_previously_live_offers_suggests_nothing(self):
        client = ApprovalQueueClient(
            items=[{"sku": "ENDED-1", "product": {"title": "Withdrawn issue"}}],
            offers={"ENDED-1": [{"offerId": "OF-ENDED", "status": "UNPUBLISHED",
                                 "listing": {"listingId": "1784", "listingStatus": "ENDED"},
                                 "pricingSummary": {"price": {"value": "9.99", "currency": "USD"}}}]},
        )
        _, out, _ = run_command(cmd_pending, client, ["pending"])
        self.assertIn("Nothing new awaiting approval", out)
        self.assertNotIn("python -m ebay publish OF-ENDED", out)
        # The by-hand escape hatch stays, but as a placeholder, not a paste.
        self.assertIn("python -m ebay publish <offer-id>", out)

    def test_json_separates_the_two_groups(self):
        _, out, _ = run_command(cmd_pending, self._client(), ["pending", "--json"])
        payload = json.loads(out)
        self.assertEqual([row[0] for row in payload["ready"]], ["OF-NEW"])
        self.assertEqual(
            sorted(row[0] for row in payload["previously_live"]), ["OF-ENDED", "OF-SOLD"]
        )


class BatchPublishTests(unittest.TestCase):
    def test_parser_accepts_many_offer_ids(self):
        args = build_parser().parse_args(["publish", "OF-1", "OF-2", "OF-3"])
        self.assertEqual(args.offer_id, ["OF-1", "OF-2", "OF-3"])

    def test_publishes_every_offer_and_reports_listing_ids(self):
        client = ApprovalQueueClient([], {})
        code, out, _ = run_command(cmd_publish, client, ["publish", "OF-1", "OF-2"])
        self.assertEqual(code, 0)
        self.assertEqual(client.published, ["OF-1", "OF-2"])
        self.assertIn("LST-OF-1", out)
        self.assertIn("2 published, 0 failed", out)

    def test_publishing_prints_a_link_to_the_live_page(self):
        # So there's always a page to look at without having to ask for one.
        client = ApprovalQueueClient([], {})
        _, out, _ = run_command(cmd_publish, client, ["publish", "OF-1"])
        self.assertIn("https://www.ebay.com/itm/LST-OF-1", out)

    def test_one_failure_does_not_strand_the_rest_of_the_batch(self):
        client = ApprovalQueueClient([], {}, publish_errors={"OF-2": "missing category"})
        code, out, err = run_command(
            client=client, func=cmd_publish, argv=["publish", "OF-1", "OF-2", "OF-3"]
        )
        self.assertEqual(client.published, ["OF-1", "OF-3"])  # OF-2 failed, others still went
        self.assertEqual(code, 3)
        self.assertIn("1 failed", out)
        self.assertIn("missing category", err)

    def test_failures_come_back_as_a_retry_command(self):
        client = ApprovalQueueClient([], {}, publish_errors={"OF-1": "x", "OF-3": "y"})
        _, _, err = run_command(cmd_publish, client, ["publish", "OF-1", "OF-2", "OF-3"])
        self.assertIn("python -m ebay publish OF-1 OF-3", err)

    def test_single_offer_skips_the_batch_summary(self):
        client = ApprovalQueueClient([], {})
        _, out, _ = run_command(cmd_publish, client, ["publish", "OF-9"])
        self.assertNotIn("published,", out)
        self.assertIn("LST-OF-9", out)


# ---- global flag placement ----------------------------------------------

from ebay.cli import GLOBAL_DEFAULTS, main as cli_main  # noqa: E402


def parse_with_defaults(argv):
    args = build_parser().parse_args(argv)
    for name, default in GLOBAL_DEFAULTS.items():
        if not hasattr(args, name):
            setattr(args, name, default)
    return args


class GlobalFlagPlacementTests(unittest.TestCase):
    """`ebay setup --sandbox` used to be an error; both orders must work."""

    def test_sandbox_before_or_after_the_subcommand(self):
        for argv in (["--sandbox", "setup"], ["setup", "--sandbox"]):
            self.assertTrue(parse_with_defaults(argv).sandbox, argv)

    def test_absent_flag_defaults_to_production(self):
        self.assertFalse(parse_with_defaults(["setup"]).sandbox)
        self.assertFalse(parse_with_defaults(["listings"]).sandbox)

    def test_env_file_works_in_either_position(self):
        for argv in (["--env-file", "x.env", "status"], ["status", "--env-file", "x.env"]):
            self.assertEqual(parse_with_defaults(argv).env_file, "x.env", argv)

    def test_marketplace_works_in_either_position(self):
        for argv in (["--marketplace", "EBAY_GB", "listings"],
                     ["listings", "--marketplace", "EBAY_GB"]):
            self.assertEqual(parse_with_defaults(argv).marketplace, "EBAY_GB", argv)

    def test_defaults_applied_for_every_subcommand(self):
        for command in ("setup", "status", "listings", "orders", "policies",
                        "locations", "pending", "logout"):
            args = parse_with_defaults([command])
            self.assertEqual(args.env_file, ".env", command)
            self.assertIsNone(args.marketplace, command)

    def test_main_applies_defaults_before_dispatch(self):
        """main() must fill the suppressed flags in, or commands see no attrs."""
        seen = {}

        def fake(args):
            seen.update(sandbox=args.sandbox, env_file=args.env_file,
                        marketplace=args.marketplace)
            return 0

        args = build_parser().parse_args(["status"])
        self.assertFalse(hasattr(args, "sandbox"))  # suppressed until main fills it
        args.func = fake
        with mock.patch("ebay.cli.build_parser") as build:
            build.return_value.parse_args.return_value = args
            self.assertEqual(cli_main(["status"]), 0)
        self.assertEqual(
            seen, {"sandbox": False, "env_file": ".env", "marketplace": None}
        )


# ---- seller program enrolment -------------------------------------------

from ebay.cli import cmd_programs  # noqa: E402


class ProgramClient:
    def __init__(self, enrolled=(), fail_opt_in=None):
        self.config = make_config()
        self.enrolled = list(enrolled)
        self.opted = []
        self._fail = fail_opt_in

    def opted_in_programs(self):
        return list(self.enrolled)

    def opt_in(self, program="SELLING_POLICY_MANAGEMENT"):
        if self._fail:
            raise EbayError(400, "u", {"errors": [{"errorId": 20403, "message": self._fail}]}, "")
        self.opted.append(program)
        self.enrolled.append(program)
        return None


class ProgramCommandTests(unittest.TestCase):
    def test_missing_program_is_reported_with_the_fix(self):
        code, out, _ = run_command(cmd_programs, ProgramClient(), ["programs"])
        self.assertEqual(code, 1)
        self.assertIn("SELLING_POLICY_MANAGEMENT", out)
        self.assertIn("programs --opt-in", out)

    def test_enrolled_account_passes(self):
        client = ProgramClient(enrolled=["SELLING_POLICY_MANAGEMENT"])
        code, out, _ = run_command(cmd_programs, client, ["programs"])
        self.assertEqual(code, 0)
        self.assertIn("All required programs enrolled", out)

    def test_opt_in_enrols_and_then_passes(self):
        client = ProgramClient()
        code, out, _ = run_command(cmd_programs, client, ["programs", "--opt-in"])
        self.assertEqual(client.opted, ["SELLING_POLICY_MANAGEMENT"])
        self.assertEqual(code, 0)
        self.assertIn("enrolled", out)

    def test_opt_in_is_idempotent(self):
        client = ProgramClient(enrolled=["SELLING_POLICY_MANAGEMENT"])
        _, out, _ = run_command(cmd_programs, client, ["programs", "--opt-in"])
        self.assertEqual(client.opted, [])  # no redundant call
        self.assertIn("already enrolled", out)


class OptInHintTests(unittest.TestCase):
    """A 20403 anywhere should name the fix, not just the eBay error text."""

    def test_20403_prints_the_opt_in_hint(self):
        import contextlib
        import io

        def boom(args):
            raise EbayError(
                400, "u",
                {"errors": [{"errorId": 20403,
                             "message": "User is not eligible for Business Policy."}]},
                "",
            )

        args = build_parser().parse_args(["policies"])
        args.func = boom
        err = io.StringIO()
        with mock.patch("ebay.cli.build_parser") as build:
            build.return_value.parse_args.return_value = args
            with contextlib.redirect_stderr(err):
                code = cli_main(["policies"])
        self.assertEqual(code, 3)
        self.assertIn("not opted in to eBay Business Policies", err.getvalue())
        self.assertIn("programs --opt-in", err.getvalue())

    def test_other_errors_do_not_get_the_opt_in_hint(self):
        import contextlib
        import io

        def boom(args):
            raise EbayError(401, "u", {"errors": [{"errorId": 1001, "message": "bad token"}]}, "")

        args = build_parser().parse_args(["policies"])
        args.func = boom
        err = io.StringIO()
        with mock.patch("ebay.cli.build_parser") as build:
            build.return_value.parse_args.return_value = args
            with contextlib.redirect_stderr(err):
                cli_main(["policies"])
        self.assertNotIn("Business Policies", err.getvalue())
        self.assertIn("scope", err.getvalue())


# ---- business policy creation -------------------------------------------

from ebay import policies as policies_mod  # noqa: E402
from ebay.policies import (  # noqa: E402
    CATEGORY_TYPE,
    create_missing,
    fulfillment_policy,
    payment_policy,
    return_policy,
)


class PolicyPayloadTests(unittest.TestCase):
    def test_every_policy_carries_marketplace_and_category_type(self):
        config = make_config(marketplace_id="EBAY_GB")
        for payload in (payment_policy(config), return_policy(config),
                        fulfillment_policy(config)):
            self.assertEqual(payload["marketplaceId"], "EBAY_GB")
            self.assertEqual(payload["categoryTypes"], [{"name": CATEGORY_TYPE}])

    def test_payment_policy_requires_immediate_pay(self):
        self.assertTrue(payment_policy(make_config())["immediatePay"])

    def test_return_policy_window_and_payer(self):
        payload = return_policy(make_config(), days=14, buyer_pays_return=False)
        self.assertEqual(payload["returnPeriod"], {"value": 14, "unit": "DAY"})
        self.assertEqual(payload["returnShippingCostPayer"], "SELLER")
        self.assertEqual(payload["refundMethod"], "MONEY_BACK")

    def test_flat_rate_shipping_carries_a_cost(self):
        service = fulfillment_policy(make_config(), cost="7.25")[
            "shippingOptions"][0]["shippingServices"][0]
        self.assertEqual(service["shippingCost"], {"value": "7.25", "currency": "USD"})
        self.assertFalse(service["freeShipping"])

    def test_free_shipping_omits_the_cost(self):
        service = fulfillment_policy(make_config(), free_shipping=True)[
            "shippingOptions"][0]["shippingServices"][0]
        self.assertNotIn("shippingCost", service)
        self.assertTrue(service["freeShipping"])

    def test_currency_and_region_follow_the_marketplace(self):
        payload = fulfillment_policy(make_config(marketplace_id="EBAY_GB"))
        service = payload["shippingOptions"][0]["shippingServices"][0]
        self.assertEqual(service["shippingCost"]["currency"], "GBP")
        self.assertEqual(payload["shipToLocations"]["regionIncluded"],
                         [{"regionName": "GB"}])

    def test_handling_time_and_service_are_configurable(self):
        payload = fulfillment_policy(make_config(), handling_days=3, service="USPSPriority")
        self.assertEqual(payload["handlingTime"], {"value": 3, "unit": "DAY"})
        self.assertEqual(
            payload["shippingOptions"][0]["shippingServices"][0]["shippingServiceCode"],
            "USPSPriority",
        )


class PolicyCreationClient:
    def __init__(self, existing=None, reject=()):
        self.config = make_config()
        self._existing = existing or {}
        self._reject = set(reject)
        self.created = {}

    def payment_policies(self):
        return self._existing.get("payment", [])

    def return_policies(self):
        return self._existing.get("return", [])

    def fulfillment_policies(self):
        return self._existing.get("fulfillment", [])

    def _make(self, kind, id_field, payload):
        if kind in self._reject:
            raise EbayError(400, "u", {"errors": [{"errorId": 20500,
                                                   "message": f"bad {kind}"}]}, "")
        self.created[kind] = payload
        return {id_field: f"{kind.upper()}-1"}

    def create_payment_policy(self, p):
        return self._make("payment", "paymentPolicyId", p)

    def create_return_policy(self, p):
        return self._make("return", "returnPolicyId", p)

    def create_fulfillment_policy(self, p):
        return self._make("fulfillment", "fulfillmentPolicyId", p)


class CreateMissingTests(unittest.TestCase):
    def test_creates_all_three_on_a_bare_account(self):
        client = PolicyCreationClient()
        result = create_missing(client)
        self.assertEqual(
            sorted(result["created"]), ["fulfillment", "payment", "return"]
        )
        self.assertEqual(result["failed"], {})

    def test_existing_policies_are_left_alone(self):
        client = PolicyCreationClient(
            existing={"payment": [{"paymentPolicyId": "P9", "name": "Mine"}]}
        )
        result = create_missing(client)
        self.assertEqual(result["existing"], {"payment": "P9"})
        self.assertNotIn("payment", client.created)
        self.assertIn("return", result["created"])

    def test_one_rejection_does_not_stop_the_others(self):
        client = PolicyCreationClient(reject={"fulfillment"})
        result = create_missing(client)
        self.assertIn("fulfillment", result["failed"])
        self.assertEqual(sorted(result["created"]), ["payment", "return"])

    def test_failure_message_keeps_ebays_wording(self):
        client = PolicyCreationClient(reject={"return"})
        result = create_missing(client)
        self.assertIn("bad return", result["failed"]["return"])

    def test_builder_options_reach_the_payloads(self):
        client = PolicyCreationClient()
        create_missing(client, builder_options={
            "fulfillment": {"handling_days": 2, "free_shipping": True},
            "return": {"days": 60},
        })
        self.assertEqual(client.created["fulfillment"]["handlingTime"]["value"], 2)
        self.assertEqual(client.created["return"]["returnPeriod"]["value"], 60)

    def test_events_are_reported_for_each_kind(self):
        events = []
        create_missing(PolicyCreationClient(), on_event=events.append)
        self.assertEqual(len(events), 3)
        self.assertTrue(all("created" in e for e in events))


# ---- shipping service fallback ------------------------------------------

from ebay.policies import SERVICE_FALLBACKS  # noqa: E402


class FallbackClient(PolicyCreationClient):
    """Rejects shipping service codes until it sees `accepts`."""

    def __init__(self, accepts, **kwargs):
        super().__init__(**kwargs)
        self.accepts = accepts
        self.attempts = []

    def create_fulfillment_policy(self, payload):
        service = payload["shippingOptions"][0]["shippingServices"][0][
            "shippingServiceCode"
        ]
        self.attempts.append(service)
        if service != self.accepts:
            raise EbayError(
                400, "u",
                {"errors": [{"errorId": 20403,
                             "message": f"LSAS validation failed : {service} "
                                        "(SHIPELIG_ERROR_CODE_NAME=UNKNOWN_SHIPPING_SERVICE_CODE)"}]},
                "",
            )
        self.created["fulfillment"] = payload
        return {"fulfillmentPolicyId": "F-OK"}


class ServiceFallbackTests(unittest.TestCase):
    def test_first_candidate_is_used_when_accepted(self):
        client = FallbackClient(accepts=SERVICE_FALLBACKS[0])
        result = create_missing(client)
        self.assertEqual(client.attempts, [SERVICE_FALLBACKS[0]])
        self.assertEqual(result["created"]["fulfillment"], "F-OK")

    def test_walks_the_list_until_one_is_accepted(self):
        client = FallbackClient(accepts=SERVICE_FALLBACKS[2])
        create_missing(client)
        self.assertEqual(client.attempts, list(SERVICE_FALLBACKS[:3]))

    def test_gives_up_after_every_candidate(self):
        client = FallbackClient(accepts="NOTHING_MATCHES")
        result = create_missing(client)
        self.assertEqual(client.attempts, list(SERVICE_FALLBACKS))
        self.assertIn("fulfillment", result["failed"])

    def test_an_explicit_service_is_not_second_guessed(self):
        client = FallbackClient(accepts=SERVICE_FALLBACKS[1])
        result = create_missing(
            client, builder_options={"fulfillment": {"service": "MyCarrierCode"}}
        )
        self.assertEqual(client.attempts, ["MyCarrierCode"])  # tried once, no fallback
        self.assertIn("fulfillment", result["failed"])

    def test_unrelated_errors_are_not_retried(self):
        class Broken(PolicyCreationClient):
            def __init__(self):
                super().__init__()
                self.calls = 0

            def create_fulfillment_policy(self, payload):
                self.calls += 1
                raise EbayError(400, "u", {"errors": [{"errorId": 99,
                                                       "message": "something else"}]}, "")

        client = Broken()
        result = create_missing(client)
        self.assertEqual(client.calls, 1)  # no fallback walk for an unrelated error
        self.assertIn("something else", result["failed"]["fulfillment"])

    def test_progress_is_reported_for_each_rejected_code(self):
        events = []
        create_missing(FallbackClient(accepts=SERVICE_FALLBACKS[2]), on_event=events.append)
        rejections = [e for e in events if "rejected, trying next" in e]
        self.assertEqual(len(rejections), 2)


# ---- inventory location -------------------------------------------------

from ebay.policies import inventory_location  # noqa: E402


class InventoryLocationTests(unittest.TestCase):
    def test_minimal_location_needs_only_postcode_and_country(self):
        payload = inventory_location(postal_code="93401")
        self.assertEqual(
            payload["location"]["address"], {"postalCode": "93401", "country": "US"}
        )
        self.assertEqual(payload["locationTypes"], ["WAREHOUSE"])
        self.assertEqual(payload["merchantLocationStatus"], "ENABLED")

    def test_optional_address_parts_are_included_when_given(self):
        address = inventory_location(
            postal_code="93401", address_line1="1 Main St", city="Ashland", state="OR"
        )["location"]["address"]
        self.assertEqual(address["addressLine1"], "1 Main St")
        self.assertEqual(address["city"], "Ashland")
        self.assertEqual(address["stateOrProvince"], "OR")

    def test_blank_optional_parts_are_omitted_rather_than_sent_empty(self):
        address = inventory_location(postal_code="93401", city="", state="")[
            "location"]["address"]
        self.assertNotIn("city", address)
        self.assertNotIn("stateOrProvince", address)

    def test_missing_postal_code_is_rejected(self):
        for bad in ("", "   "):
            with self.assertRaises(ValueError):
                inventory_location(postal_code=bad)

    def test_country_is_configurable(self):
        payload = inventory_location(postal_code="SW1A 1AA", country="GB")
        self.assertEqual(payload["location"]["address"]["country"], "GB")


# ---- flags override --from-file -----------------------------------------

from ebay.cli import cmd_create  # noqa: E402


class FromFileOverrideTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.path = Path(self._tmp.name) / "draft.json"
        self.addCleanup(self._tmp.cleanup)
        self.path.write_text(json.dumps({
            "sku": "LOT-1",
            "title": "From the file",
            "price": "10.00",
            "category_id": "",
            "quantity": 1,
            "image_urls": ["https://a.example.com/1.jpg"],
        }))
        self.captured = {}

        def capture(client, draft, **kwargs):
            self.captured["draft"] = draft
            return {"sku": draft.sku, "offerId": "OF-1", "offerReused": False,
                    "published": False}

        patcher = mock.patch("ebay.cli.create_listing", capture)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, extra):
        return run_command(
            cmd_create, FakeClient(),
            ["create", "LOT-1", "--from-file", str(self.path), "--draft"] + extra,
        )

    def test_file_values_are_used_when_no_flags_given(self):
        self._run([])
        self.assertEqual(self.captured["draft"].title, "From the file")
        self.assertEqual(self.captured["draft"].price, "10.00")

    def test_category_flag_fills_the_blank_the_file_cannot_know(self):
        self._run(["--category", "261328"])
        self.assertEqual(self.captured["draft"].category_id, "261328")

    def test_price_and_title_flags_win_over_the_file(self):
        self._run(["--price", "24.99", "--title", "Better title"])
        self.assertEqual(self.captured["draft"].price, "24.99")
        self.assertEqual(self.captured["draft"].title, "Better title")

    def test_quantity_only_overrides_when_actually_passed(self):
        self._run([])
        self.assertEqual(self.captured["draft"].quantity, 1)
        self._run(["--quantity", "4"])
        self.assertEqual(self.captured["draft"].quantity, 4)

    def test_extra_images_append_rather_than_replace(self):
        self._run(["--image", "https://b.example.com/2.jpg"])
        self.assertEqual(self.captured["draft"].image_urls, [
            "https://a.example.com/1.jpg", "https://b.example.com/2.jpg",
        ])


class CreatePublishedOutputTests(unittest.TestCase):
    """A finished publish always prints a link, so there's a page to look at."""

    def test_publishing_prints_the_live_listing_url(self):
        with mock.patch("ebay.cli.create_listing", return_value={
            "sku": "LOT-1", "offerId": "OF-1", "offerReused": False,
            "published": True, "listingId": "178451166492",
        }):
            _, out, _ = run_command(
                cmd_create, FakeClient(),
                ["create", "LOT-1", "--title", "t", "--price", "1.00",
                 "--category", "1", "--image", "https://a.example.com/1.jpg"],
            )
        self.assertIn("https://www.ebay.com/itm/178451166492", out)


# ---- seeding tokens from the environment --------------------------------

class SeededTokenTests(unittest.TestCase):
    """EBAY_REFRESH_TOKEN lets a fresh container connect with no browser step."""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.path = Path(self._tmp.name) / "tokens.json"
        self.addCleanup(self._tmp.cleanup)

    def test_refresh_token_from_the_environment_is_used(self):
        with mock.patch.dict(os.environ, {"EBAY_REFRESH_TOKEN": "SEEDED"}, clear=True):
            tokens = TokenStore(make_config(), self.path).load()
        self.assertEqual(tokens.refresh_token, "SEEDED")
        self.assertTrue(tokens.access_expired)   # forces a refresh
        self.assertFalse(tokens.refresh_expired)

    def test_first_call_refreshes_into_a_real_access_token(self):
        store = TokenStore(make_config(), self.path)
        with mock.patch.dict(os.environ, {"EBAY_REFRESH_TOKEN": "SEEDED"}, clear=True):
            with mock.patch.object(
                auth, "request",
                lambda *a, **k: {"access_token": "LIVE", "expires_in": 7200},
            ):
                self.assertEqual(store.access_token(), "LIVE")

    def test_a_token_file_wins_over_the_environment(self):
        store = TokenStore(make_config(), self.path)
        now = time.time()
        store.save(Tokens("FROM-FILE", "RT-FILE", now + 7200, now + 100000))
        with mock.patch.dict(os.environ, {"EBAY_REFRESH_TOKEN": "SEEDED"}, clear=True):
            fresh = TokenStore(make_config(), self.path).load()
        self.assertEqual(fresh.refresh_token, "RT-FILE")

    def test_no_file_and_no_variable_names_both_options(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(AuthError) as ctx:
                TokenStore(make_config(), self.path).access_token()
        message = str(ctx.exception)
        self.assertIn("EBAY_REFRESH_TOKEN", message)
        self.assertIn("login", message)

    def test_blank_variable_is_ignored(self):
        with mock.patch.dict(os.environ, {"EBAY_REFRESH_TOKEN": "   "}, clear=True):
            self.assertIsNone(TokenStore(make_config(), self.path).load())


# ---- offers_for_sku 404-means-empty quirk --------------------------------

class NoOffersYetTests(unittest.TestCase):
    """eBay's getOffers returns 404 [25713] for a SKU with zero offers,
    rather than 200 with an empty array - a documented quirk, not an error."""

    def test_25713_is_treated_as_no_offers(self):
        def fake_request(method, url, **kwargs):
            raise EbayError(
                404, url,
                {"errors": [{"errorId": 25713, "message": "This Offer is not available."}]},
                "",
            )
        client = EbayClient(make_config(), FakeTokens())
        with mock.patch.object(client_mod, "request", fake_request):
            self.assertEqual(client.offers_for_sku("NEW-SKU"), [])

    def test_a_different_404_is_still_raised(self):
        def fake_request(method, url, **kwargs):
            raise EbayError(404, url, {"errors": [{"errorId": 11000, "message": "nope"}]}, "")
        client = EbayClient(make_config(), FakeTokens())
        with mock.patch.object(client_mod, "request", fake_request):
            with self.assertRaises(EbayError):
                client.offers_for_sku("SKU")

    def test_a_non_404_with_25713_is_still_raised(self):
        # Sanity: the code checks status too, not just the error id, in case
        # eBay ever reuses an errorId across different HTTP statuses.
        def fake_request(method, url, **kwargs):
            raise EbayError(400, url, {"errors": [{"errorId": 25713, "message": "x"}]}, "")
        client = EbayClient(make_config(), FakeTokens())
        with mock.patch.object(client_mod, "request", fake_request):
            with self.assertRaises(EbayError):
                client.offers_for_sku("SKU")


# ---- Trading API: seeing every active listing, not just Inventory-API ones

import urllib.error  # noqa: E402

from ebay import trading as trading_mod  # noqa: E402


def _fake_http_response(body: bytes):
    resp = mock.MagicMock()
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    resp.read.return_value = body
    return resp


def _active_list_page(items, total_pages=1):
    """Build a minimal GetMyeBaySellingResponse XML page.

    ``items`` is a list of (item_id, sku, title, price, quantity, url) tuples,
    optionally with a seventh element giving a PrimaryCategory id. Left off,
    the element is omitted entirely - which is what eBay does, and what the
    parser has to survive.
    """
    entries = "".join(
        f"<Item><ItemID>{row[0]}</ItemID><Title>{row[2]}</Title><SKU>{row[1]}</SKU>"
        f'<SellingStatus><CurrentPrice currencyID="USD">{row[3]}</CurrentPrice></SellingStatus>'
        f"<QuantityAvailable>{row[4]}</QuantityAvailable>"
        + (f"<PrimaryCategory><CategoryID>{row[6]}</CategoryID></PrimaryCategory>"
           if len(row) > 6 else "")
        + f"<ListingDetails><ViewItemURL>{row[5]}</ViewItemURL></ListingDetails></Item>"
        for row in items
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<GetMyeBaySellingResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
        "<Ack>Success</Ack><ActiveList>"
        f"<ItemArray>{entries}</ItemArray>"
        f"<PaginationResult><TotalNumberOfPages>{total_pages}</TotalNumberOfPages></PaginationResult>"
        "</ActiveList></GetMyeBaySellingResponse>"
    ).encode()


class TradingActiveListingsTests(unittest.TestCase):
    def test_reads_items_a_single_page_returns(self):
        page = _active_list_page([("111", "SKU1", "Widget", "9.99", "1", "https://ebay.com/itm/111")])
        with mock.patch.object(trading_mod.urllib.request, "urlopen", return_value=_fake_http_response(page)):
            items = list(trading_mod.active_listings(make_config(), FakeTokens()))
        self.assertEqual(items, [{
            "itemId": "111", "sku": "SKU1", "title": "Widget",
            "price": "9.99", "currency": "USD", "quantity": "1",
            "viewItemUrl": "https://ebay.com/itm/111",
        }])

    def test_items_with_no_sku_still_come_back(self):
        # Listings made outside the Inventory API (Seller Hub, File Exchange,
        # crosslisting tools) typically have no SKU at all - this is the
        # whole reason this call exists instead of just inventory_items.
        page = _active_list_page([("222", "", "Bulk-listed card", "1.99", "1", "https://ebay.com/itm/222")])
        with mock.patch.object(trading_mod.urllib.request, "urlopen", return_value=_fake_http_response(page)):
            items = list(trading_mod.active_listings(make_config(), FakeTokens()))
        self.assertEqual(items[0]["sku"], "")

    def test_pagination_walks_every_page(self):
        page1 = _active_list_page([("1", "", "A", "1", "1", "u1")], total_pages=2)
        page2 = _active_list_page([("2", "", "B", "2", "1", "u2")], total_pages=2)
        responses = [_fake_http_response(page1), _fake_http_response(page2)]
        with mock.patch.object(trading_mod.urllib.request, "urlopen", side_effect=responses):
            items = list(trading_mod.active_listings(make_config(), FakeTokens()))
        self.assertEqual([i["itemId"] for i in items], ["1", "2"])

    def test_max_items_stops_before_a_second_page(self):
        page = _active_list_page([("1", "", "A", "1", "1", "u1")], total_pages=5)
        with mock.patch.object(trading_mod.urllib.request, "urlopen", return_value=_fake_http_response(page)) as urlopen:
            items = list(trading_mod.active_listings(make_config(), FakeTokens(), max_items=1))
        self.assertEqual(len(items), 1)
        self.assertEqual(urlopen.call_count, 1)

    def test_ack_failure_raises_trading_error_with_ebays_message(self):
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<GetMyeBaySellingResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
            "<Ack>Failure</Ack><Errors><ShortMessage>Bad</ShortMessage>"
            "<LongMessage>Bad request</LongMessage><ErrorCode>123</ErrorCode></Errors>"
            "</GetMyeBaySellingResponse>"
        ).encode()
        with mock.patch.object(trading_mod.urllib.request, "urlopen", return_value=_fake_http_response(xml)):
            with self.assertRaises(trading_mod.TradingError) as ctx:
                list(trading_mod.active_listings(make_config(), FakeTokens()))
        self.assertIn("Bad request", str(ctx.exception))

    def test_no_active_list_element_yields_nothing(self):
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<GetMyeBaySellingResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
            "<Ack>Success</Ack></GetMyeBaySellingResponse>"
        ).encode()
        with mock.patch.object(trading_mod.urllib.request, "urlopen", return_value=_fake_http_response(xml)):
            self.assertEqual(list(trading_mod.active_listings(make_config(), FakeTokens())), [])


# ---- `find`: duplicate check across every active listing, not just SKUs -

from ebay import browse  # noqa: E402
from ebay.cli import cmd_find  # noqa: E402
from ebay.trading import TradingError  # noqa: E402


class FindCommandTests(unittest.TestCase):
    def setUp(self):
        self.client = ApprovalQueueClient(items=[], offers={})
        self.client.active_listings = lambda max_items=None: iter([
            {"itemId": "1", "sku": "PKMN-CHATOT-AR-081-SV5K", "title": "Chatot Perap AR", "price": "5.99", "currency": "USD"},
            {"itemId": "2", "sku": "", "title": "2024 Pokemon Grotle AR Wild Force", "price": "8.99", "currency": "USD"},
            {"itemId": "3", "sku": "", "title": "1989 Topps Tony Gwynn", "price": "2.20", "currency": "USD"},
        ])

    def test_matches_a_no_sku_listing_by_title(self):
        code, out, _ = run_command(cmd_find, self.client, ["find", "grotle"])
        self.assertEqual(code, 0)
        self.assertIn("2024 Pokemon Grotle", out)
        self.assertIn("1 possible match", out)

    def test_requires_all_words_to_match(self):
        code, out, _ = run_command(cmd_find, self.client, ["find", "chatot gwynn"])
        self.assertEqual(code, 0)
        self.assertIn("No active listing matches", out)

    def test_no_matches_says_so_without_a_table(self):
        code, out, _ = run_command(cmd_find, self.client, ["find", "nonexistent-item-xyz"])
        self.assertEqual(code, 0)
        self.assertIn("No active listing matches", out)

    def test_json_output_is_the_raw_matches(self):
        code, out, _ = run_command(cmd_find, self.client, ["find", "chatot", "--json"])
        self.assertEqual(code, 0)
        matches = json.loads(out)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["sku"], "PKMN-CHATOT-AR-081-SV5K")

    def _throttle_trading(self):
        """Make the Trading feed fail the way an over-quota app does."""
        def over_quota(max_items=None):
            raise TradingError("GetMyeBaySelling", [{
                "ErrorCode": "218050",
                "LongMessage": "Your application has exceeded usage limit on this call.",
            }])
            yield  # pragma: no cover - generator never runs

        self.client.active_listings = over_quota

    def test_falls_back_to_browse_when_trading_is_over_quota(self):
        self._throttle_trading()
        with mock.patch.object(browse, "seller_username", return_value="kibed-0"), \
             mock.patch.object(browse, "seller_listings", return_value=iter([
                 {"itemId": "9", "sku": "", "title": "2024 Pokemon Grotle AR Wild Force",
                  "price": "8.99", "currency": "USD"},
             ])) as search:
            code, out, err = run_command(cmd_find, self.client, ["find", "grotle"])
        self.assertEqual(code, 0)
        self.assertIn("2024 Pokemon Grotle", out)
        self.assertIn("1 possible match", out)
        self.assertIn("over its call quota", err)
        self.assertEqual(search.call_args.kwargs["query"], "grotle")

    def test_browse_results_still_need_every_word(self):
        self._throttle_trading()
        with mock.patch.object(browse, "seller_username", return_value="kibed-0"), \
             mock.patch.object(browse, "seller_listings", return_value=iter([
                 {"itemId": "9", "sku": "", "title": "1989 Topps Tony Gwynn",
                  "price": "2.20", "currency": "USD"},
             ])):
            code, out, _ = run_command(cmd_find, self.client, ["find", "chatot gwynn"])
        self.assertEqual(code, 0)
        self.assertIn("No active listing matches", out)

    def test_other_trading_errors_are_not_swallowed(self):
        def broken(max_items=None):
            raise TradingError("GetMyeBaySelling", [{
                "ErrorCode": "931", "LongMessage": "Auth token is invalid.",
            }])
            yield  # pragma: no cover - generator never runs

        self.client.active_listings = broken
        with self.assertRaises(TradingError):
            run_command(cmd_find, self.client, ["find", "grotle"])


# ---- price sanity: catch a listing priced below every comparable ---------

from ebay.browse import price_sanity  # noqa: E402


class PriceSanityTests(unittest.TestCase):
    def _comps(self, prices):
        return [
            {"price": p, "currency": "USD", "title": f"comp {p}", "seller": "someone"}
            for p in prices
        ]

    def test_price_below_every_comparable_is_flagged(self):
        with mock.patch("ebay.browse.comparable_prices",
                        return_value=self._comps([70.0, 129.99, 163.6])):
            v = price_sanity(make_config(), "Ho-oh No.250 Neo Revelation", "24.99")
        self.assertTrue(v["checked"])
        self.assertTrue(v["below_lowest"])
        self.assertEqual(v["low"], 70.0)
        self.assertEqual(v["median"], 129.99)

    def test_fair_price_is_not_flagged(self):
        with mock.patch("ebay.browse.comparable_prices",
                        return_value=self._comps([7.0, 17.99, 40.46])):
            v = price_sanity(make_config(), "Playboy December 1970", "22.99")
        self.assertTrue(v["checked"])
        self.assertFalse(v["below_lowest"])
        self.assertFalse(v["far_below_median"])

    def test_far_below_median_is_flagged_even_if_not_lowest(self):
        with mock.patch("ebay.browse.comparable_prices",
                        return_value=self._comps([1.0, 90.0, 100.0, 110.0])):
            v = price_sanity(make_config(), "something", "2.00")
        self.assertTrue(v["far_below_median"])

    def test_too_few_comparables_is_not_a_verdict(self):
        with mock.patch("ebay.browse.comparable_prices",
                        return_value=self._comps([10.0, 12.0])):
            v = price_sanity(make_config(), "obscure thing", "1.00")
        self.assertFalse(v["checked"])
        self.assertIn("too few", v["reason"])

    def test_the_sellers_own_listing_is_excluded(self):
        comps = self._comps([50.0, 60.0, 70.0])
        comps[0]["seller"] = "kibed-0"
        with mock.patch("ebay.browse.comparable_prices", return_value=comps):
            v = price_sanity(make_config(), "thing", "55.00", seller_to_skip="kibed-0")
        self.assertFalse(v["checked"])  # only two comps left after the skip


# ---- publish refuses an offer priced below every comparable -------------

from ebay.cli import _offer_price_warning  # noqa: E402


class PublishPriceGuardTests(unittest.TestCase):
    class _Client:
        def __init__(self, price, title):
            self._price, self._title = price, title
            self.config = make_config()

        def get_offer(self, offer_id):
            return {"sku": "SKU-1", "categoryId": "183454",
                    "pricingSummary": {"price": {"value": self._price, "currency": "USD"}}}

        def get_inventory_item(self, sku):
            return {"product": {"title": self._title}}

    def _verdict(self, **kw):
        base = {"checked": True, "asking": 24.99, "count": 15, "low": 70.0,
                "median": 163.6, "high": 2700.0, "below_lowest": False,
                "far_below_median": False, "comps": []}
        base.update(kw)
        return base

    def test_underpriced_offer_is_blocked(self):
        with mock.patch("ebay.browse.price_sanity",
                        return_value=self._verdict(below_lowest=True)):
            flagged = _offer_price_warning(self._Client("24.99", "Ho-oh"), "1", skip=False)
        self.assertTrue(flagged)

    def test_fair_offer_passes(self):
        with mock.patch("ebay.browse.price_sanity", return_value=self._verdict()):
            flagged = _offer_price_warning(self._Client("99.00", "Ho-oh"), "1", skip=False)
        self.assertFalse(flagged)

    def test_yes_price_skips_the_check_entirely(self):
        with mock.patch("ebay.browse.price_sanity",
                        side_effect=AssertionError("must not be called")):
            flagged = _offer_price_warning(self._Client("1.00", "Ho-oh"), "1", skip=True)
        self.assertFalse(flagged)

    def test_a_failing_check_never_blocks_the_publish(self):
        with mock.patch("ebay.browse.price_sanity", side_effect=RuntimeError("network")):
            flagged = _offer_price_warning(self._Client("1.00", "Ho-oh"), "1", skip=False)
        self.assertFalse(flagged)

    def test_offer_without_a_title_is_not_judged(self):
        client = self._Client("1.00", "")
        with mock.patch("ebay.browse.price_sanity",
                        side_effect=AssertionError("must not be called")):
            flagged = _offer_price_warning(client, "1", skip=False)
        self.assertFalse(flagged)


# ---- `lot-photo`: compose one image showing every item in a lot ---------

from ebay.cli import _lot_photo_columns, cmd_lot_photo  # noqa: E402


class LotPhotoTests(unittest.TestCase):
    def setUp(self):
        self.client = ApprovalQueueClient(items=[], offers={})

    def test_grid_stays_close_to_square(self):
        self.assertEqual(_lot_photo_columns(2), 2)
        self.assertEqual(_lot_photo_columns(4), 2)
        self.assertEqual(_lot_photo_columns(5), 3)
        self.assertEqual(_lot_photo_columns(9), 3)
        self.assertEqual(_lot_photo_columns(12), 4)

    def test_missing_photos_are_named(self):
        with self.assertRaises(ValueError) as caught:
            run_command(cmd_lot_photo, self.client,
                        ["lot-photo", "out.jpg", "/no/such/a.jpg", "/no/such/b.jpg"])
        self.assertIn("/no/such/a.jpg", str(caught.exception))

    def test_one_photo_is_not_a_lot(self):
        with tempfile.NamedTemporaryFile(suffix=".jpg") as only:
            with self.assertRaises(ValueError) as caught:
                run_command(cmd_lot_photo, self.client, ["lot-photo", "out.jpg", only.name])
        self.assertIn("at least two", str(caught.exception))

    def test_swift_missing_is_explained(self):
        with tempfile.NamedTemporaryFile(suffix=".jpg") as a, \
             tempfile.NamedTemporaryFile(suffix=".jpg") as b:
            with mock.patch("ebay.cli.shutil.which", return_value=None):
                with self.assertRaises(ValueError) as caught:
                    run_command(cmd_lot_photo, self.client,
                                ["lot-photo", "out.jpg", a.name, b.name])
        self.assertIn("swift", str(caught.exception).lower())


# ---- `duplicates`: flag likely accidental re-listings --------------------

from ebay.cli import _normalize_title, cmd_duplicates  # noqa: E402


class NormalizeTitleTests(unittest.TestCase):
    def test_case_and_punctuation_are_folded(self):
        self.assertEqual(
            _normalize_title("Chatot Perap AR 081/071!"),
            _normalize_title("chatot perap ar 081 071"),
        )

    def test_different_titles_stay_different(self):
        self.assertNotEqual(_normalize_title("Chatot"), _normalize_title("Squirtle"))


class DuplicatesCommandTests(unittest.TestCase):
    def setUp(self):
        self.client = ApprovalQueueClient(items=[], offers={})

    def _with_listings(self, listings):
        self.client.active_listings = lambda max_items=None: iter(listings[:max_items] if max_items else listings)

    def test_repeated_titles_are_grouped_and_reported(self):
        self._with_listings([
            {"itemId": "1", "sku": "A", "title": "Chatot Perap AR 081/071", "price": "5.99", "currency": "USD"},
            {"itemId": "2", "sku": "", "title": "chatot perap ar 081 071", "price": "6.99", "currency": "USD"},
            {"itemId": "3", "sku": "", "title": "1989 Topps Tony Gwynn", "price": "2.20", "currency": "USD"},
        ])
        code, out, _ = run_command(cmd_duplicates, self.client, ["duplicates"])
        self.assertEqual(code, 0)
        self.assertIn("1 duplicate title group(s) among 3 active listing(s)", out)
        self.assertIn("1", out)
        self.assertIn("2", out)

    def test_falls_back_to_browse_when_trading_is_over_quota(self):
        def over_quota(max_items=None):
            raise TradingError("GetMyeBaySelling", [{
                "ErrorCode": "218050",
                "LongMessage": "Your application has exceeded usage limit on this call.",
            }])
            yield  # pragma: no cover - generator never runs

        self.client.active_listings = over_quota
        with mock.patch.object(browse, "seller_username", return_value="kibed-0"), \
             mock.patch.object(browse, "all_seller_listings", return_value=iter([
                 {"itemId": "1", "sku": "", "title": "Chatot Perap AR 081/071",
                  "price": "5.99", "currency": "USD", "viewItemUrl": ""},
                 {"itemId": "2", "sku": "", "title": "chatot perap ar 081 071",
                  "price": "6.99", "currency": "USD", "viewItemUrl": ""},
             ])):
            code, out, err = run_command(cmd_duplicates, self.client, ["duplicates"])
        self.assertEqual(code, 0)
        self.assertIn("1 duplicate title group(s) among 2 active listing(s)", out)
        self.assertIn("over its call quota", err)

    def test_no_repeats_says_so(self):
        self._with_listings([
            {"itemId": "1", "sku": "A", "title": "Chatot", "price": "5.99", "currency": "USD"},
            {"itemId": "2", "sku": "B", "title": "Squirtle", "price": "4.99", "currency": "USD"},
        ])
        code, out, _ = run_command(cmd_duplicates, self.client, ["duplicates"])
        self.assertEqual(code, 0)
        self.assertIn("No duplicate titles found among 2 active listing(s)", out)

    def test_json_output_is_groups_of_matching_items(self):
        self._with_listings([
            {"itemId": "1", "sku": "A", "title": "Chatot", "price": "5.99", "currency": "USD"},
            {"itemId": "2", "sku": "B", "title": "Chatot", "price": "5.99", "currency": "USD"},
        ])
        code, out, _ = run_command(cmd_duplicates, self.client, ["duplicates", "--json"])
        self.assertEqual(code, 0)
        groups = json.loads(out)
        self.assertEqual(len(groups), 1)
        self.assertEqual(len(groups[0]), 2)


# ---- backlog: physical items tracked locally, not by eBay ----------------

from ebay.inventory import InventoryError, InventoryStore  # noqa: E402
from ebay.cli import cmd_backlog_add, cmd_backlog_list, cmd_backlog_remove, cmd_backlog_update  # noqa: E402


class InventoryStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.path = Path(self._tmp.name) / "inventory.json"
        self.addCleanup(self._tmp.cleanup)
        self.store = InventoryStore(self.path)

    def test_add_assigns_incrementing_ids(self):
        first = self.store.add("box of postcards")
        second = self.store.add("star wars figures")
        self.assertEqual(first.id, "1")
        self.assertEqual(second.id, "2")

    def test_new_items_default_to_unlisted(self):
        item = self.store.add("box of postcards")
        self.assertEqual(item.status, "unlisted")

    def test_blank_description_is_rejected(self):
        with self.assertRaises(InventoryError):
            self.store.add("   ")

    def test_data_survives_a_reload_from_disk(self):
        self.store.add("box of postcards", category="postcards")
        reloaded = InventoryStore(self.path).all()
        self.assertEqual(len(reloaded), 1)
        self.assertEqual(reloaded[0].category, "postcards")

    def test_update_changes_only_the_given_fields(self):
        item = self.store.add("box of postcards", notes="from estate sale")
        updated = self.store.update(item.id, status="listed", sku="SKU-1")
        self.assertEqual(updated.status, "listed")
        self.assertEqual(updated.sku, "SKU-1")
        self.assertEqual(updated.notes, "from estate sale")  # untouched

    def test_update_rejects_an_unknown_status(self):
        item = self.store.add("box of postcards")
        with self.assertRaises(InventoryError):
            self.store.update(item.id, status="on_the_moon")

    def test_update_unknown_id_raises(self):
        with self.assertRaises(InventoryError):
            self.store.update("999", status="listed")

    def test_remove_deletes_the_item(self):
        item = self.store.add("box of postcards")
        self.store.remove(item.id)
        self.assertEqual(self.store.all(), [])

    def test_remove_unknown_id_raises(self):
        with self.assertRaises(InventoryError):
            self.store.remove("999")

    def test_get_returns_the_matching_item(self):
        item = self.store.add("box of postcards")
        self.assertEqual(self.store.get(item.id).description, "box of postcards")

    def test_get_unknown_id_raises(self):
        with self.assertRaises(InventoryError):
            self.store.get("999")


class BacklogCommandTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.path = str(Path(self._tmp.name) / "inventory.json")
        self.addCleanup(self._tmp.cleanup)

    def _run(self, func, argv):
        # These commands are pure-local and take no eBay client, but
        # run_command always swaps one in; a plain object satisfies that
        # without adding an unused dependency on ApprovalQueueClient here.
        return run_command(func, object(), argv)

    def test_add_then_list_round_trips(self):
        code, out, _ = self._run(cmd_backlog_add, ["backlog-add", "box of postcards", "--file", self.path])
        self.assertEqual(code, 0)
        self.assertIn("Added #1", out)
        code, out, _ = self._run(cmd_backlog_list, ["backlog-list", "--file", self.path])
        self.assertEqual(code, 0)
        self.assertIn("box of postcards", out)
        self.assertIn("unlisted", out)

    def test_list_filters_by_status(self):
        self._run(cmd_backlog_add, ["backlog-add", "item A", "--file", self.path])
        self._run(cmd_backlog_add, ["backlog-add", "item B", "--file", self.path])
        self._run(cmd_backlog_update, ["backlog-update", "1", "--status", "listed", "--file", self.path])
        code, out, _ = self._run(cmd_backlog_list, ["backlog-list", "--status", "unlisted", "--file", self.path])
        self.assertNotIn("item A", out)
        self.assertIn("item B", out)

    def test_empty_backlog_says_so(self):
        code, out, _ = self._run(cmd_backlog_list, ["backlog-list", "--file", self.path])
        self.assertEqual(code, 0)
        self.assertIn("No backlog items", out)

    def test_update_links_sku_and_item_id(self):
        self._run(cmd_backlog_add, ["backlog-add", "box of postcards", "--file", self.path])
        code, out, _ = self._run(cmd_backlog_update, [
            "backlog-update", "1", "--status", "listed",
            "--sku", "SKU-1", "--item-id", "12345", "--file", self.path,
        ])
        self.assertEqual(code, 0)
        self.assertIn("[listed]", out)
        items = InventoryStore(self.path).all()
        self.assertEqual(items[0].sku, "SKU-1")
        self.assertEqual(items[0].ebay_item_id, "12345")

    def test_update_unknown_id_is_a_clean_error_not_a_crash(self):
        with self.assertRaises(ValueError):
            self._run(cmd_backlog_update, ["backlog-update", "999", "--status", "listed", "--file", self.path])

    def test_remove_takes_an_item_out_of_the_list(self):
        self._run(cmd_backlog_add, ["backlog-add", "box of postcards", "--file", self.path])
        code, out, _ = self._run(cmd_backlog_remove, ["backlog-remove", "1", "--file", self.path])
        self.assertEqual(code, 0)
        self.assertIn("Removed #1", out)
        self.assertEqual(InventoryStore(self.path).all(), [])

    def test_json_output_round_trips_through_add(self):
        code, out, _ = self._run(cmd_backlog_add, ["backlog-add", "box of postcards", "--file", self.path, "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["description"], "box of postcards")
        self.assertEqual(payload["status"], "unlisted")


# ---- mercari: paste-ready drafts, since Mercari has no API ---------------

from ebay import mercari  # noqa: E402
from ebay.cli import cmd_mercari_draft  # noqa: E402


def make_listing(**overrides):
    """The same shape as a drafts/*.json file for `create --from-file`."""
    data = {
        "sku": "CARD-1",
        "title": "Chatot Perap AR 081/071 Japanese Pokemon Card",
        "description": "A card.\n\nCondition: sleeved from the pack.",
        "price": "5.99",
        "category_id": "183454",
        "condition_id": "4000",
        "condition_descriptors": {"40001": "400010"},
        "condition_description": "Ungraded raw single.",
        "quantity": 1,
        "aspects": {"Language": ["Japanese"], "Features": ["Holo"], "Graded": ["No"]},
    }
    data.update(overrides)
    return data


class MercariConditionTests(unittest.TestCase):
    def test_every_ebay_condition_maps_to_a_mercari_one(self):
        for condition in CONDITIONS:
            mapped, _ = mercari.map_condition({"condition": condition}, [])
            self.assertIn(mapped, mercari.CONDITIONS)

    def test_the_used_scale_lands_where_a_buyer_would_expect(self):
        for ebay_value, expected in (
            ("NEW", "New"), ("USED_EXCELLENT", "Like New"), ("USED_GOOD", "Good"),
            ("USED_ACCEPTABLE", "Fair"), ("FOR_PARTS_OR_NOT_WORKING", "Poor"),
        ):
            self.assertEqual(mercari.map_condition({"condition": ebay_value}, [])[0], expected)

    def test_ungraded_card_descriptor_values(self):
        for value, expected in (
            ("400010", "Like New"), ("400015", "Good"), ("400016", "Fair"), ("400017", "Poor"),
        ):
            data = {"condition_id": "4000", "condition_descriptors": {"40001": value}}
            mapped, label = mercari.map_condition(data, [])
            self.assertEqual(mapped, expected)
            self.assertTrue(label.startswith("Ungraded, "))

    def test_ungraded_card_falls_back_to_the_card_condition_text(self):
        data = {"condition_id": "4000", "aspects": {"Card Condition": ["Near Mint or Better"]}}
        warnings = []
        self.assertEqual(mercari.map_condition(data, warnings)[0], "Like New")
        self.assertEqual(warnings, [])

    def test_ungraded_card_without_any_condition_warns(self):
        warnings = []
        mapped, _ = mercari.map_condition({"condition_id": "4000"}, warnings)
        self.assertEqual(mapped, "Good")
        self.assertEqual(len(warnings), 1)

    def test_graded_card_goes_by_grade(self):
        for grade_id, expected in (
            ("275020", "Like New"), ("275024", "Good"), ("2750210", "Fair"), ("2750216", "Poor"),
        ):
            data = {"condition_id": "2750", "condition_descriptors": {"27502": grade_id}}
            self.assertEqual(mercari.map_condition(data, [])[0], expected)

    def test_graded_card_without_a_numeric_grade_warns(self):
        warnings = []
        data = {"condition_id": "2750", "condition_descriptors": {"27502": "2750219"}}  # Authentic
        self.assertEqual(mercari.map_condition(data, warnings)[0], "Like New")
        self.assertEqual(len(warnings), 1)

    def test_refurbished_and_new_with_defects_warn_since_mercari_has_neither(self):
        for condition in ("SELLER_REFURBISHED", "NEW_WITH_DEFECTS"):
            warnings = []
            mercari.map_condition({"condition": condition}, warnings)
            self.assertEqual(len(warnings), 1, condition)

    def test_unknown_condition_defaults_with_a_warning(self):
        warnings = []
        self.assertEqual(mercari.map_condition({"condition": "MINTY"}, warnings)[0], "Good")
        self.assertEqual(len(warnings), 1)

    def test_condition_override_is_case_insensitive_but_must_be_real(self):
        self.assertEqual(mercari.normalise_condition("like new"), "Like New")
        self.assertEqual(mercari.normalise_condition("LIKE_NEW"), "Like New")
        with self.assertRaises(mercari.MercariError):
            mercari.normalise_condition("Mint")


class MercariTextTests(unittest.TestCase):
    def test_html_is_stripped_with_paragraphs_and_lists_kept(self):
        text = mercari.plain_text(
            "<p>Hello &amp; welcome</p><p>Line<br>Break</p><ul><li>one</li><li>two</li></ul>"
        )
        self.assertEqual(text, "Hello & welcome\n\nLine\nBreak\n\n- one\n- two")

    def test_hand_wrapped_text_is_reflowed_but_lists_are_not(self):
        text = "First line\nsecond line.\n\n- item one\n- item two\n\nCondition: fine\nreally."
        self.assertEqual(
            mercari.plain_text(text),
            "First line second line.\n\n- item one\n- item two\n\nCondition: fine really.",
        )

    def test_html_line_breaks_are_deliberate_so_not_reflowed(self):
        self.assertEqual(mercari.plain_text("<p>One<br>Two</p>"), "One\nTwo")

    def test_fit_cuts_at_a_word_boundary_and_reports_the_loss(self):
        text, dropped = mercari.fit("alpha beta gamma delta", 12)
        self.assertEqual(text, "alpha beta")
        self.assertEqual(dropped, len("alpha beta gamma delta") - len("alpha beta"))

    def test_fit_prefers_a_sentence_boundary(self):
        text, _ = mercari.fit("One sentence. Two sentence. Three", 30)
        self.assertEqual(text, "One sentence. Two sentence.")

    def test_fit_leaves_short_text_alone(self):
        self.assertEqual(mercari.fit("short", 80), ("short", 0))

    def test_detail_lines_skip_values_already_said_and_plain_no(self):
        lines = mercari.detail_lines(
            {"Language": ["Japanese"], "Features": ["Holo"], "Graded": ["No"], "Set": ["Wild Force"]},
            "Japanese Pokémon card", "from the wild force set",
        )
        self.assertEqual(lines, ["Features: Holo"])

    def test_detail_lines_match_accents_loosely(self):
        self.assertEqual(mercari.detail_lines({"Game": ["Pokémon"]}, "pokemon card"), [])


class MercariDraftTests(unittest.TestCase):
    def test_a_card_draft_carries_across(self):
        draft = mercari.from_listing(make_listing(), photos=["a.jpg", "b.jpg"])
        self.assertEqual(draft.title, "Chatot Perap AR 081/071 Japanese Pokemon Card")
        self.assertEqual(draft.condition, "Like New")
        self.assertEqual(draft.price, "5.99")
        self.assertEqual(draft.photos, ["a.jpg", "b.jpg"])
        self.assertIn("Features: Holo", draft.description)
        self.assertNotIn("Graded: No", draft.description)
        self.assertNotIn("Language: Japanese", draft.description)  # already in the title
        self.assertEqual(draft.source["sku"], "CARD-1")

    def test_condition_note_is_not_repeated_when_the_body_has_one(self):
        draft = mercari.from_listing(make_listing())
        self.assertEqual(draft.description.count("Condition:"), 1)

    def test_condition_note_is_added_when_the_body_lacks_one(self):
        draft = mercari.from_listing(make_listing(description="Just a card."))
        self.assertIn("Condition: Ungraded raw single.", draft.description)

    def test_long_title_is_cut_at_a_word_with_a_warning(self):
        draft = mercari.from_listing(make_listing(title="word " * 30))
        self.assertLessEqual(len(draft.title), mercari.MAX_TITLE)
        self.assertFalse(draft.title.endswith(" "))
        self.assertTrue(any(w.startswith("title cut") for w in draft.warnings))

    def test_long_description_is_cut_and_the_cut_point_shown(self):
        body = "Opening paragraph.\n\n" + ("Filler sentence here. " * 60) + "\n\nShipping: fast."
        draft = mercari.from_listing(make_listing(description=body))
        self.assertLessEqual(len(draft.description), mercari.MAX_DESCRIPTION)
        cut = [w for w in draft.warnings if w.startswith("description cut")]
        self.assertEqual(len(cut), 1)
        self.assertIn("from: 'Filler sentence", cut[0])
        self.assertIn('"mercari"', cut[0])
        self.assertIn("Features: Holo", cut[0])  # the details it could not add

    def test_hashtags_keep_their_room_even_when_the_body_overflows(self):
        body = "Filler sentence here. " * 60
        draft = mercari.from_listing(
            make_listing(description=body),
            overrides={"hashtags": ["pokemon", "#TCG", "wild force"]},
        )
        self.assertTrue(draft.description.endswith("\n\n#pokemon #TCG #wildforce"))
        self.assertLessEqual(len(draft.description), mercari.MAX_DESCRIPTION)

    def test_details_that_do_not_fit_are_reported_not_dropped_silently(self):
        draft = mercari.from_listing(make_listing(description="x" * 990))
        self.assertEqual(draft.description, "x" * 990)
        self.assertTrue(any("condition note" in w for w in draft.warnings))
        self.assertTrue(any("Features: Holo" in w for w in draft.warnings))

    def test_photos_are_capped_at_twelve_with_a_warning(self):
        draft = mercari.from_listing(make_listing(), photos=[f"{i}.jpg" for i in range(14)])
        self.assertEqual(len(draft.photos), 12)
        self.assertTrue(any("12.jpg" in w and "13.jpg" in w for w in draft.warnings))

    def test_no_photos_warns(self):
        draft = mercari.from_listing(make_listing())
        self.assertTrue(any(w.startswith("no photos") for w in draft.warnings))

    def test_price_outside_mercaris_range_warns(self):
        low = mercari.from_listing(make_listing(price="0.50"))
        high = mercari.from_listing(make_listing(price="2500"))
        self.assertTrue(any("minimum" in w for w in low.warnings))
        self.assertTrue(any("price limit" in w for w in high.warnings))
        self.assertEqual(high.price, "2500.00")

    def test_bad_price_is_an_error(self):
        with self.assertRaises(mercari.MercariError):
            mercari.from_listing(make_listing(price="five"))

    def test_brand_comes_from_the_brand_then_manufacturer_specific(self):
        by_brand = mercari.from_listing(make_listing(aspects={"Brand": ["Topps"], "Manufacturer": ["X"]}))
        self.assertEqual(by_brand.brand, "Topps")
        self.assertEqual(by_brand.source["brand_from"], "Brand item specific")
        by_maker = mercari.from_listing(make_listing(aspects={"Manufacturer": ["Topps"]}))
        self.assertEqual(by_maker.brand, "Topps")
        self.assertEqual(mercari.from_listing(make_listing(aspects={})).brand, "")

    def test_the_drafts_mercari_block_applies_and_flags_win(self):
        data = make_listing(mercari={"category": "Trading cards", "brand": "Pokemon", "condition": "good"})
        draft = mercari.from_listing(data, overrides={"brand": "Pokémon TCG"})
        self.assertEqual(draft.category, "Trading cards")
        self.assertEqual(draft.brand, "Pokémon TCG")
        self.assertEqual(draft.condition, "Good")
        self.assertEqual(draft.source["ebay_condition"], "set by hand")
        self.assertFalse(any("categories" in w for w in draft.warnings))

    def test_unknown_mercari_block_keys_are_rejected(self):
        with self.assertRaises(mercari.MercariError):
            mercari.from_listing(make_listing(mercari={"colour": "red"}))

    def test_a_mercari_description_replaces_the_ebay_one(self):
        draft = mercari.from_listing(make_listing(mercari={"description": "Short and sweet."}))
        self.assertEqual(draft.description, "Short and sweet.")

    def test_missing_title_is_an_error(self):
        with self.assertRaises(mercari.MercariError):
            mercari.from_listing(make_listing(title=""))

    def test_render_shows_every_form_field_and_the_warnings(self):
        draft = mercari.from_listing(make_listing(), photos=["a.jpg"])
        text = mercari.render(draft, source="drafts/x.json")
        for needle in (
            "from drafts/x.json (SKU CARD-1)", "TITLE (", "DESCRIPTION (",
            "CONDITION  Like New   (eBay: Ungraded, Near mint or better)",
            "PRICE      $5.99", "1. a.jpg", "CHECK BEFORE POSTING",
        ):
            self.assertIn(needle, text)


class MercariPhotoLookupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "drafts").mkdir()
        (self.root / "photos" / "lot-1").mkdir(parents=True)
        self.draft = self.root / "drafts" / "lot-1.json"
        self.draft.write_text("{}")
        for name in ("02-back.jpg", "01-front.JPG", "notes.txt"):
            (self.root / "photos" / "lot-1" / name).write_bytes(b"")

    def test_photos_next_to_the_drafts_folder_are_found_in_name_order(self):
        found = mercari.photos_for(self.draft)
        self.assertEqual([Path(p).name for p in found], ["01-front.JPG", "02-back.jpg"])

    def test_an_explicit_folder_wins_and_must_exist(self):
        other = self.root / "elsewhere"
        other.mkdir()
        (other / "z.png").write_bytes(b"")
        self.assertEqual([Path(p).name for p in mercari.photos_for(self.draft, other)], ["z.png"])
        with self.assertRaises(mercari.MercariError):
            mercari.photos_for(self.draft, self.root / "missing")

    def test_no_matching_folder_means_no_photos(self):
        lonely = self.root / "drafts" / "lot-2.json"
        lonely.write_text("{}")
        self.assertEqual(mercari.photos_for(lonely), [])


class MercariCommandTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "drafts").mkdir()
        (self.root / "photos" / "lot-1").mkdir(parents=True)
        (self.root / "photos" / "lot-1" / "01.jpg").write_bytes(b"")
        self.draft = self.root / "drafts" / "lot-1.json"
        self.draft.write_text(json.dumps(make_listing()))
        self.inventory = str(self.root / "inventory.json")

    def _run(self, extra):
        return run_command(cmd_mercari_draft, None, ["mercari-draft", str(self.draft)] + extra)

    def test_prints_a_paste_ready_listing_with_the_photos_it_found(self):
        code, out, _ = self._run([])
        self.assertEqual(code, 0)
        self.assertIn("TITLE (", out)
        self.assertIn("01.jpg", out)

    def test_json_output(self):
        code, out, _ = self._run(["--json"])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["condition"], "Like New")
        self.assertEqual([Path(p).name for p in payload["photos"]], ["01.jpg"])

    def test_flags_override_the_file(self):
        _, out, _ = self._run(["--condition", "fair", "--price", "7", "--brand", "Pokemon", "--json"])
        payload = json.loads(out)
        self.assertEqual(payload["condition"], "Fair")
        self.assertEqual(payload["price"], "7.00")
        self.assertEqual(payload["brand"], "Pokemon")

    def test_explicit_photos_replace_the_folder_lookup(self):
        _, out, _ = self._run(["--photo", "x.jpg", "--photo", "y.jpg", "--json"])
        self.assertEqual(json.loads(out)["photos"], ["x.jpg", "y.jpg"])

    def test_backlog_item_is_marked_drafted_for_mercari(self):
        item = InventoryStore(self.inventory).add("chatot card")
        code, out, _ = self._run(["--backlog", item.id, "--backlog-file", self.inventory])
        self.assertEqual(code, 0)
        self.assertEqual(InventoryStore(self.inventory).get(item.id).mercari, "drafted")
        self.assertIn(f"backlog-update {item.id} --mercari-url", out)

    def test_backlog_item_already_on_mercari_is_not_demoted(self):
        store = InventoryStore(self.inventory)
        item = store.add("chatot card")
        store.update(item.id, mercari_url="m12345678901")
        self._run(["--backlog", item.id, "--backlog-file", self.inventory])
        self.assertEqual(InventoryStore(self.inventory).get(item.id).mercari, "listed")

    def test_unknown_backlog_id_is_a_clean_error(self):
        with self.assertRaises(ValueError):
            self._run(["--backlog", "999", "--backlog-file", self.inventory])

    def test_missing_draft_file_is_a_clean_error(self):
        with self.assertRaises(ValueError):
            run_command(cmd_mercari_draft, None, ["mercari-draft", str(self.root / "nope.json")])

    def test_bad_condition_flag_is_rejected_by_the_parser(self):
        with self.assertRaises(SystemExit):
            with contextlib_redirect_stderr():
                build_parser().parse_args(["mercari-draft", "x.json", "--condition", "Mint"])

    def test_create_from_file_ignores_the_mercari_block(self):
        self.draft.write_text(json.dumps({
            "sku": "LOT-1", "title": "t", "price": "1.00", "category_id": "1",
            "image_urls": ["https://a.example.com/1.jpg"],
            "mercari": {"category": "Trading cards"},
        }))
        with mock.patch("ebay.cli.create_listing", return_value={
            "sku": "LOT-1", "offerId": "OF-1", "offerReused": False, "published": False,
        }):
            code, _, _ = run_command(
                cmd_create, FakeClient(),
                ["create", "LOT-1", "--from-file", str(self.draft), "--draft"],
            )
        self.assertEqual(code, 0)


def contextlib_redirect_stderr():
    import contextlib
    import io
    return contextlib.redirect_stderr(io.StringIO())


class BacklogMercariTests(unittest.TestCase):
    """Each backlog item tracks the Mercari side next to the eBay side."""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = str(Path(self._tmp.name) / "inventory.json")
        self.store = InventoryStore(self.path)

    def _run(self, func, argv):
        return run_command(func, None, argv + ["--file", self.path])

    def test_new_items_are_not_on_mercari(self):
        item = self.store.add("box of postcards")
        self.assertEqual(item.mercari, "unlisted")
        self.assertEqual(item.mercari_url, "")

    def test_records_saved_before_mercari_tracking_still_load(self):
        Path(self.path).write_text(json.dumps([{
            "id": "1", "description": "old record", "status": "listed", "category": "",
            "sku": "S", "ebay_item_id": "1", "notes": "", "added": "x", "updated": "x",
        }]))
        items = self.store.all()
        self.assertEqual(items[0].mercari, "unlisted")

    def test_a_url_marks_mercari_listed_and_expands_a_bare_id(self):
        item = self.store.add("box of postcards")
        updated = self.store.update(item.id, mercari_url="m12345678901")
        self.assertEqual(updated.mercari, "listed")
        self.assertEqual(updated.mercari_url, "https://www.mercari.com/us/item/m12345678901/")

    def test_a_full_url_is_kept_as_given(self):
        item = self.store.add("box of postcards")
        url = "https://www.mercari.com/us/item/m12345678901/"
        self.assertEqual(self.store.update(item.id, mercari_url=url).mercari_url, url)

    def test_an_explicit_mercari_status_wins_over_the_url_default(self):
        item = self.store.add("box of postcards")
        updated = self.store.update(item.id, mercari="sold", mercari_url="m1")
        self.assertEqual(updated.mercari, "sold")

    def test_a_url_does_not_demote_a_sold_item(self):
        item = self.store.add("box of postcards")
        self.store.update(item.id, mercari="sold")
        self.assertEqual(self.store.update(item.id, mercari_url="m2").mercari, "sold")

    def test_unknown_mercari_status_is_rejected(self):
        item = self.store.add("box of postcards")
        with self.assertRaises(InventoryError):
            self.store.update(item.id, mercari="gone")

    def test_adding_with_a_url_starts_listed_on_mercari(self):
        item = self.store.add("box of postcards", mercari_url="m1")
        self.assertEqual(item.mercari, "listed")
        self.assertEqual(item.status, "unlisted")

    def test_list_filters_by_mercari_status_and_shows_both_sides(self):
        self._run(cmd_backlog_add, ["backlog-add", "box of postcards"])
        self._run(cmd_backlog_add, ["backlog-add", "star wars figures", "--mercari-url", "m1"])
        code, out, _ = self._run(cmd_backlog_list, ["backlog-list", "--mercari", "unlisted"])
        self.assertEqual(code, 0)
        self.assertIn("MERCARI", out)
        self.assertIn("box of postcards", out)
        self.assertNotIn("star wars", out)
        _, out, _ = self._run(cmd_backlog_list, ["backlog-list", "--mercari", "listed", "--json"])
        self.assertEqual(json.loads(out)[0]["mercari_url"], "https://www.mercari.com/us/item/m1/")

    def test_update_prints_the_mercari_side(self):
        self._run(cmd_backlog_add, ["backlog-add", "box of postcards"])
        code, out, _ = self._run(cmd_backlog_update, ["backlog-update", "1", "--mercari-url", "m1"])
        self.assertEqual(code, 0)
        self.assertIn("Mercari: listed https://www.mercari.com/us/item/m1/", out)

    def test_sold_on_mercari_while_live_on_ebay_prints_a_reminder(self):
        self._run(cmd_backlog_add, ["backlog-add", "box of postcards"])
        self._run(cmd_backlog_update, ["backlog-update", "1", "--status", "listed", "--item-id", "123"])
        _, out, _ = self._run(cmd_backlog_update, ["backlog-update", "1", "--mercari", "sold"])
        self.assertIn("reminder:", out)
        self.assertIn("https://www.ebay.com/itm/123", out)

    def test_sold_on_ebay_while_live_on_mercari_prints_a_reminder(self):
        self._run(cmd_backlog_add, ["backlog-add", "box of postcards", "--mercari-url", "m1"])
        _, out, _ = self._run(cmd_backlog_update, ["backlog-update", "1", "--status", "sold"])
        self.assertIn("reminder:", out)
        self.assertIn("https://www.mercari.com/us/item/m1/", out)

    def test_no_reminder_when_both_sides_agree(self):
        self._run(cmd_backlog_add, ["backlog-add", "box of postcards", "--mercari-url", "m1"])
        _, out, _ = self._run(cmd_backlog_update, ["backlog-update", "1", "--status", "sold", "--mercari", "sold"])
        self.assertNotIn("reminder:", out)

    def test_list_repeats_outstanding_reminders(self):
        self._run(cmd_backlog_add, ["backlog-add", "box of postcards", "--mercari-url", "m1"])
        self._run(cmd_backlog_update, ["backlog-update", "1", "--status", "sold"])
        _, out, _ = self._run(cmd_backlog_list, ["backlog-list"])
        self.assertIn("reminder: #1: sold on eBay but still listed on Mercari", out)


class ShippingGuardTests(unittest.TestCase):
    """Kiley's rule: only cards ship free, and every listing has a package."""

    FREE = {"FREE"}
    PKG = {"weight": {"value": 32}, "dimensions": {"length": 14, "width": 10, "height": 2}}

    def test_magazine_on_free_envelope_is_refused(self):
        from ebay import shipping_guard
        wrong = shipping_guard.problems("280", "FREE", self.PKG, self.FREE)
        self.assertTrue(any("flat-rate" in w for w in wrong))

    def test_missing_package_is_refused(self):
        from ebay import shipping_guard
        for pkg in (None, {}, {"weight": {"value": 0}, "dimensions": {}}):
            self.assertTrue(shipping_guard.problems("280", "PAID", pkg, self.FREE))

    def test_flat_rate_policy_counts_as_a_violation(self):
        from ebay import shipping_guard
        client = ApprovalQueueClient([], {})
        ids = shipping_guard.free_policy_ids(client)
        self.assertIn("FLAT5", ids)
        self.assertNotIn("PAID", ids)

    def test_card_on_free_envelope_is_fine(self):
        from ebay import shipping_guard
        self.assertEqual(shipping_guard.problems("183454", "FREE", None, self.FREE), [])

    def test_graded_card_on_free_shipping_is_refused(self):
        from ebay import shipping_guard
        wrong = shipping_guard.problems("261328", "FREE", self.PKG, self.FREE, graded=True)
        self.assertTrue(any("graded" in w for w in wrong))

    def test_graded_card_on_envelope_is_refused(self):
        from ebay import shipping_guard
        wrong = shipping_guard.problems("261328", "ENV", self.PKG, self.FREE,
                                        graded=True, envelope_ids={"ENV"})
        self.assertTrue(any("envelope" in w for w in wrong))

    def test_graded_card_on_buyer_paid_parcel_is_fine(self):
        from ebay import shipping_guard
        self.assertEqual(shipping_guard.problems(
            "261328", "PAID", self.PKG, self.FREE, graded=True, envelope_ids={"ENV"}), [])

    def test_is_graded_reads_id_or_enum_on_cards_only(self):
        from ebay import shipping_guard
        self.assertTrue(shipping_guard.is_graded("261328", "2750"))
        self.assertTrue(shipping_guard.is_graded("183454", "LIKE_NEW"))
        self.assertFalse(shipping_guard.is_graded("261328", "4000"))
        self.assertFalse(shipping_guard.is_graded("280", "LIKE_NEW"))

    def test_publish_refuses_a_free_shipping_magazine(self):
        offer = {"offerId": "OF-1", "sku": "MAG", "categoryId": "280",
                 "listingPolicies": {"fulfillmentPolicyId": "FREE"}}
        client = ApprovalQueueClient([], {"MAG": [offer]})
        code, _, err = run_command(cmd_publish, client, ["publish", "OF-1"])
        self.assertEqual(client.published, [])
        self.assertIn("REFUSED", err)
        self.assertNotEqual(code, 0)


# ---- photo import / archive-before-end safeguard ------------------------

_FAKE_JPEG = b"\xff\xd8\xff\xe0" + b"not a real jpeg, just needs the right magic bytes"
_FAKE_PNG = b"\x89PNG\r\n\x1a\n" + b"also not real, same idea"
_NOT_AN_IMAGE = b"<html><body>404 not found</body></html>"


def _get_item_response(item_id, title, sku="", picture_urls=()):
    pictures = "".join(f"<PictureURL>{u}</PictureURL>" for u in picture_urls)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<GetItemResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
        "<Ack>Success</Ack><Item>"
        f"<ItemID>{item_id}</ItemID><Title>{title}</Title><SKU>{sku}</SKU>"
        "<Description>a description</Description>"
        f"<PictureDetails>{pictures}</PictureDetails>"
        "</Item></GetItemResponse>"
    ).encode()


class TradingPhotoImportTests(unittest.TestCase):
    """`import_item_photos` / `archive_item_photos` - the safeguard against
    ending or splitting a listing whose photos exist nowhere else.

    Network access is mocked throughout since the real target,
    i.ebayimg.com, is unreachable from this hosted environment - these
    tests are what actually proves the download-and-verify logic is
    correct, independent of whichever machine ends up running it for real.
    """

    def test_downloads_every_photo_and_writes_a_manifest(self):
        item_xml = _get_item_response(
            "999", "Vintage Lot", sku="",
            picture_urls=["https://i.ebayimg.com/1.jpg", "https://i.ebayimg.com/2.jpg"],
        )
        responses = [
            _fake_http_response(item_xml),
            _fake_http_response(_FAKE_JPEG),
            _fake_http_response(_FAKE_PNG),
        ]
        with TemporaryDirectory() as tmp:
            with mock.patch.object(trading_mod.urllib.request, "urlopen", side_effect=responses):
                manifest = trading_mod.import_item_photos(make_config(), FakeTokens(), "999", tmp)

            self.assertEqual(manifest["itemId"], "999")
            self.assertEqual(manifest["sku"], "")
            self.assertEqual(manifest["title"], "Vintage Lot")
            self.assertEqual(len(manifest["images"]), 2)

            # No SKU -> folder keyed by item-<id>, not left unkeyed or blank.
            expected_dir = Path(tmp) / "item-999"
            self.assertEqual(Path(manifest["localDir"]), expected_dir)

            # Extensions are corrected to match what actually downloaded,
            # not assumed from the URL (both URLs above end in .jpg, but
            # the second response is really a PNG).
            self.assertEqual(manifest["images"][0]["filename"], "01.jpg")
            self.assertEqual(manifest["images"][1]["filename"], "02.png")
            self.assertEqual((expected_dir / "01.jpg").read_bytes(), _FAKE_JPEG)
            self.assertEqual((expected_dir / "02.png").read_bytes(), _FAKE_PNG)

            on_disk = json.loads((expected_dir / "manifest.json").read_text())
            self.assertEqual(on_disk["images"], manifest["images"])

    def test_sku_is_used_as_the_folder_key_when_present(self):
        item_xml = _get_item_response("999", "A Card", sku="CARD-001", picture_urls=["https://i.ebayimg.com/1.jpg"])
        responses = [_fake_http_response(item_xml), _fake_http_response(_FAKE_JPEG)]
        with TemporaryDirectory() as tmp:
            with mock.patch.object(trading_mod.urllib.request, "urlopen", side_effect=responses):
                manifest = trading_mod.import_item_photos(make_config(), FakeTokens(), "999", tmp)
            self.assertEqual(Path(manifest["localDir"]), Path(tmp) / "CARD-001")

    def test_a_failed_download_raises_and_writes_no_manifest(self):
        item_xml = _get_item_response(
            "999", "Lot", picture_urls=["https://i.ebayimg.com/1.jpg", "https://i.ebayimg.com/2.jpg"]
        )
        responses = [
            _fake_http_response(item_xml),
            _fake_http_response(_FAKE_JPEG),
            urllib.error.URLError("Tunnel connection failed: 403 Forbidden"),
        ]
        with TemporaryDirectory() as tmp:
            with mock.patch.object(trading_mod.urllib.request, "urlopen", side_effect=responses):
                with self.assertRaises(trading_mod.PhotoArchiveError) as cm:
                    trading_mod.import_item_photos(make_config(), FakeTokens(), "999", tmp)
            self.assertIn("photo 2/2", str(cm.exception))
            self.assertFalse((Path(tmp) / "item-999" / "manifest.json").exists())

    def test_a_non_image_response_is_rejected_not_saved_as_a_photo(self):
        item_xml = _get_item_response("999", "Lot", picture_urls=["https://i.ebayimg.com/1.jpg"])
        responses = [_fake_http_response(item_xml), _fake_http_response(_NOT_AN_IMAGE)]
        with TemporaryDirectory() as tmp:
            with mock.patch.object(trading_mod.urllib.request, "urlopen", side_effect=responses):
                with self.assertRaises(trading_mod.PhotoArchiveError) as cm:
                    trading_mod.import_item_photos(make_config(), FakeTokens(), "999", tmp)
            self.assertIn("did not download as a valid image", str(cm.exception))

    def test_a_listing_with_no_pictures_is_a_clean_error(self):
        item_xml = _get_item_response("999", "Lot", picture_urls=[])
        with TemporaryDirectory() as tmp:
            with mock.patch.object(trading_mod.urllib.request, "urlopen", return_value=_fake_http_response(item_xml)):
                with self.assertRaises(trading_mod.PhotoArchiveError):
                    trading_mod.import_item_photos(make_config(), FakeTokens(), "999", tmp)

    def test_archive_item_photos_returns_the_paths_it_verified(self):
        item_xml = _get_item_response(
            "555", "Old Listing", picture_urls=["https://i.ebayimg.com/a.jpg", "https://i.ebayimg.com/b.jpg"]
        )
        responses = [_fake_http_response(item_xml), _fake_http_response(_FAKE_JPEG), _fake_http_response(_FAKE_JPEG)]
        with TemporaryDirectory() as tmp:
            with mock.patch.object(trading_mod.urllib.request, "urlopen", side_effect=responses):
                saved = trading_mod.archive_item_photos(make_config(), FakeTokens(), "555", tmp)
            self.assertEqual(len(saved), 2)
            for path in saved:
                self.assertTrue(path.is_file())
                self.assertEqual(path.read_bytes(), _FAKE_JPEG)


def _solid_png(width: int, height: int) -> bytes:
    """A minimal valid PNG, so image tests need no fixture files on disk."""
    raw = b"".join(
        b"\x00" + b"".join(bytes([(x * 7) % 256, (y * 5) % 256, 128]) for x in range(width))
        for y in range(height)
    )

    def chunk(kind: bytes, payload: bytes) -> bytes:
        return (struct.pack(">I", len(payload)) + kind + payload
                + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _jpeg_pixels(data: bytes) -> tuple[int, int]:
    """Width and height from a JPEG's frame header, ignoring any EXIF tag."""
    index = 2
    while index < len(data):
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB):
            height, width = struct.unpack(">HH", data[index + 5:index + 9])
            return width, height
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        index += 2 + struct.unpack(">H", data[index + 2:index + 4])[0]
    raise ValueError("no JPEG frame header")


def _jpeg_with_orientation(orientation: int, width: int = 40, height: int = 60) -> bytes:
    """A real, decodable JPEG carrying a chosen EXIF orientation tag.

    Built by asking sips for a solid image, then splicing in a minimal APP1
    segment, so the orientation tests run against bytes a decoder accepts
    rather than a hand-rolled stub.
    """
    with TemporaryDirectory() as tmp:
        png = Path(tmp) / "base.png"
        png.write_bytes(_solid_png(width, height))
        source = Path(tmp) / "base.jpg"
        subprocess.run(
            ["sips", "-s", "format", "jpeg", str(png), "--out", str(source)],
            check=True, capture_output=True,
        )
        data = bytearray(source.read_bytes())
    # TIFF header, one IFD entry (orientation), little-endian.
    tiff = (b"II\x2a\x00" + struct.pack("<I", 8) + struct.pack("<H", 1)
            + struct.pack("<HHI", 0x0112, 3, 1) + struct.pack("<HH", orientation, 0)
            + struct.pack("<I", 0))
    payload = b"Exif\x00\x00" + tiff
    app1 = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    return bytes(data[:2]) + app1 + bytes(data[2:])


@unittest.skipUnless(shutil.which("sips"), "sips is macOS-only")
class PhotoOrientationTests(unittest.TestCase):
    def test_orientation_is_read_back_from_the_tag(self):
        self.assertEqual(photo.exif_orientation(_jpeg_with_orientation(6)), 6)
        self.assertEqual(photo.exif_orientation(_jpeg_with_orientation(1)), 1)

    def test_a_file_with_no_exif_declares_no_orientation(self):
        self.assertIsNone(photo.exif_orientation(b"\xff\xd8\xff\xdb not exif"))

    def test_clearing_sets_the_tag_to_one_without_moving_pixels(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.jpg"
            path.write_bytes(_jpeg_with_orientation(6))
            before = path.read_bytes()
            self.assertTrue(photo.clear_orientation(path))
            self.assertEqual(photo.exif_orientation(path.read_bytes()), 1)
            self.assertEqual(len(path.read_bytes()), len(before))
            # Idempotent: a second pass has nothing left to change.
            self.assertFalse(photo.clear_orientation(path))

    def test_an_upright_photo_is_returned_untouched(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.jpg"
            path.write_bytes(_jpeg_with_orientation(1))
            self.assertEqual(photo.normalize_orientation(path), path)

    def test_a_rotated_photo_comes_back_baked_and_tagged_upright(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.jpg"
            path.write_bytes(_jpeg_with_orientation(6, width=40, height=60))
            out = Path(tmp) / "out"
            result = photo.normalize_orientation(path, workdir=out)
            self.assertNotEqual(result, path)
            self.assertEqual(photo.exif_orientation(result.read_bytes()), 1)
            # 90 degrees of rotation baked in swaps the pixel dimensions.
            self.assertEqual(_jpeg_pixels(result.read_bytes()),
                             tuple(reversed(_jpeg_pixels(path.read_bytes()))))
            # The caller's original is left exactly as it was.
            self.assertEqual(photo.exif_orientation(path.read_bytes()), 6)

    def test_mirrored_orientations_are_left_for_ebay_to_apply(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.jpg"
            path.write_bytes(_jpeg_with_orientation(5))
            self.assertEqual(photo.normalize_orientation(path), path)

    def test_upload_normalizes_before_sending_bytes(self):
        sent = {}

        def fake_request(method, url, **kwargs):
            sent["body"] = kwargs.get("raw_body", b"")
            return None, {"Location": "https://api.ebay.com/image/IMG1"}

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.jpg"
            path.write_bytes(_jpeg_with_orientation(6))
            api = EbayClient(make_config(), FakeTokens())
            with mock.patch.object(client_mod, "request", side_effect=fake_request):
                with mock.patch.object(api, "image_url", lambda image_id: f"url/{image_id}"):
                    api.upload_image(path)
        self.assertIn("body", sent)
        start = sent["body"].find(b"\xff\xd8")
        self.assertEqual(photo.exif_orientation(sent["body"][start:]), 1)


class RevisePriceTests(unittest.TestCase):
    """Repricing reaches listings the Sell Inventory API cannot see."""

    _OK = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<ReviseFixedPriceItemResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
        "<Ack>Success</Ack><ItemID>178134798534</ItemID>"
        "</ReviseFixedPriceItemResponse>"
    ).encode()

    def test_it_sends_only_the_price_and_returns_the_item_id(self):
        sent = {}

        def capture(req, timeout=None):
            sent["call"] = req.headers.get("X-ebay-api-call-name")
            sent["body"] = req.data.decode()
            return _fake_http_response(self._OK)

        with mock.patch.object(trading_mod.urllib.request, "urlopen", side_effect=capture):
            result = trading_mod.revise_price(make_config(), FakeTokens(), "178134798534", "6.99")

        self.assertEqual(result, "178134798534")
        self.assertEqual(sent["call"], "ReviseFixedPriceItem")
        self.assertIn("<StartPrice currencyID=\"USD\">6.99</StartPrice>", sent["body"])
        self.assertIn("<ItemID>178134798534</ItemID>", sent["body"])
        # Nothing else about the listing travels, so nothing else can be lost.
        for field in ("<Title>", "<Description>", "<PictureDetails>", "<ItemSpecifics>"):
            self.assertNotIn(field, sent["body"])

    def test_prices_are_normalised_to_two_decimals(self):
        sent = {}

        def capture(req, timeout=None):
            sent["body"] = req.data.decode()
            return _fake_http_response(self._OK)

        with mock.patch.object(trading_mod.urllib.request, "urlopen", side_effect=capture):
            trading_mod.revise_price(make_config(), FakeTokens(), "1", "7")
        self.assertIn(">7.00<", sent["body"])

    def test_a_non_positive_price_is_refused_before_any_call(self):
        with mock.patch.object(trading_mod.urllib.request, "urlopen") as urlopen:
            for bad in ("0", "-1.00"):
                with self.assertRaises(ValueError):
                    trading_mod.revise_price(make_config(), FakeTokens(), "1", bad)
        urlopen.assert_not_called()

    def test_an_inventory_managed_listing_surfaces_ebays_refusal(self):
        failure = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<ReviseFixedPriceItemResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
            "<Ack>Failure</Ack><Errors><ShortMessage>Inventory-based listing"
            "</ShortMessage><LongMessage>Inventory-based listing management is not"
            " currently supported by this tool.</LongMessage><ErrorCode>21916635"
            "</ErrorCode><SeverityCode>Error</SeverityCode></Errors>"
            "</ReviseFixedPriceItemResponse>"
        ).encode()
        with mock.patch.object(trading_mod.urllib.request, "urlopen",
                               return_value=_fake_http_response(failure)):
            with self.assertRaises(trading_mod.TradingError) as caught:
                trading_mod.revise_price(make_config(), FakeTokens(), "1", "9.99")
        self.assertIn("Inventory-based", str(caught.exception))


def _seller_list_page(items, total_pages=1):
    """A minimal GetSellerListResponse page.

    ``items`` is a list of (item_id, title, price, category) tuples; pass
    None as the category to omit the PrimaryCategory element entirely, the
    way eBay does for listings that have none.
    """
    entries = "".join(
        f"<Item><ItemID>{item_id}</ItemID><Title>{title}</Title>"
        f'<SellingStatus><CurrentPrice currencyID="USD">{price}</CurrentPrice></SellingStatus>'
        + (f"<PrimaryCategory><CategoryID>{category}</CategoryID></PrimaryCategory>"
           if category is not None else "")
        + "</Item>"
        for item_id, title, price, category in items
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<GetSellerListResponse xmlns="urn:ebay:apis:eBLBaseComponents">'
        "<Ack>Success</Ack>"
        f"<ItemArray>{entries}</ItemArray>"
        f"<PaginationResult><TotalNumberOfPages>{total_pages}</TotalNumberOfPages></PaginationResult>"
        "</GetSellerListResponse>"
    ).encode()


class ListingsWithCategoryTests(unittest.TestCase):
    """The category-bearing feed a price comparison needs."""

    def test_each_listing_carries_its_own_category(self):
        page = _seller_list_page([("111", "Raw card", "2.25", "183454")])
        with mock.patch.object(trading_mod.urllib.request, "urlopen", return_value=_fake_http_response(page)):
            items = list(trading_mod.listings_with_category(make_config(), FakeTokens()))
        self.assertEqual(items[0]["categoryId"], "183454")
        self.assertEqual(items[0]["itemId"], "111")
        self.assertEqual(items[0]["price"], "2.25")

    def test_a_missing_category_is_empty_rather_than_an_error(self):
        page = _seller_list_page([("222", "No category", "1.99", None)])
        with mock.patch.object(trading_mod.urllib.request, "urlopen", return_value=_fake_http_response(page)):
            items = list(trading_mod.listings_with_category(make_config(), FakeTokens()))
        self.assertEqual(items[0]["categoryId"], "")

    def test_it_asks_getsellerlist_not_getmyebayselling(self):
        sent = {}

        def capture(req, timeout=None):
            sent["call"] = req.headers.get("X-ebay-api-call-name")
            sent["body"] = req.data.decode()
            return _fake_http_response(_seller_list_page([]))

        with mock.patch.object(trading_mod.urllib.request, "urlopen", side_effect=capture):
            list(trading_mod.listings_with_category(make_config(), FakeTokens()))
        self.assertEqual(sent["call"], "GetSellerList")
        self.assertIn("<GranularityLevel>Coarse</GranularityLevel>", sent["body"])
        self.assertIn("<EndTimeFrom>", sent["body"])

    def test_the_end_time_window_stays_inside_ebays_120_day_limit(self):
        sent = {}

        def capture(req, timeout=None):
            sent["body"] = req.data.decode()
            return _fake_http_response(_seller_list_page([]))

        with mock.patch.object(trading_mod.urllib.request, "urlopen", side_effect=capture):
            list(trading_mod.listings_with_category(make_config(), FakeTokens()))
        start = re.search(r"<EndTimeFrom>(.*?)</EndTimeFrom>", sent["body"]).group(1)
        end = re.search(r"<EndTimeTo>(.*?)</EndTimeTo>", sent["body"]).group(1)
        fmt = "%Y-%m-%dT%H:%M:%S.000Z"
        span = datetime.datetime.strptime(end, fmt) - datetime.datetime.strptime(start, fmt)
        self.assertLessEqual(span.days, 120)
        self.assertGreater(span.days, 100)

    def test_pagination_walks_every_page(self):
        page1 = _seller_list_page([("1", "A", "1.00", "1")], total_pages=2)
        page2 = _seller_list_page([("2", "B", "2.00", "2")], total_pages=2)
        responses = [_fake_http_response(page1), _fake_http_response(page2)]
        with mock.patch.object(trading_mod.urllib.request, "urlopen", side_effect=responses):
            items = list(trading_mod.listings_with_category(make_config(), FakeTokens()))
        self.assertEqual([i["itemId"] for i in items], ["1", "2"])

    def test_max_items_stops_early_without_fetching_more_pages(self):
        page1 = _seller_list_page([("1", "A", "1.00", "1"), ("2", "B", "2.00", "2")], total_pages=5)
        with mock.patch.object(trading_mod.urllib.request, "urlopen",
                               return_value=_fake_http_response(page1)) as urlopen:
            items = list(trading_mod.listings_with_category(make_config(), FakeTokens(), max_items=1))
        self.assertEqual(len(items), 1)
        self.assertEqual(urlopen.call_count, 1)


class ApprovedFreeShippingTests(unittest.TestCase):
    def test_approved_sku_may_use_free_policy_but_still_needs_package(self):
        from ebay import shipping_guard as g
        pkg = {"weight": {"value": 160}, "dimensions": {"length": 16, "width": 13, "height": 4}}
        self.assertEqual(g.problems("29223", "F", pkg, {"F"}, allow_free=True), [])
        self.assertTrue(g.problems("29223", "F", pkg, {"F"}))
        self.assertTrue(g.problems("29223", "F", None, {"F"}, allow_free=True))
        self.assertTrue(g.approved_free("BOOK-LENIN-1939-OGIZ-ENGLISH"))
        self.assertFalse(g.approved_free("OTHER", ""))
