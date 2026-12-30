import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("WORKER_URL", "https://example.invalid")
os.environ.setdefault("UPLOAD_KEY", "test")
spec = importlib.util.spec_from_file_location("scanner", Path(__file__).parents[1] / "amazon_price_scanner/scanner.py")
scanner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scanner)

GOOD = '<title>Product</title><span id="productTitle">Product</span><span id="glow-ingress-line2">Israele</span>'


class ScannerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for target, value in [("DATA_DIR", Path(self.tmp.name)), ("TRANSPORT", "requests"), ("_NEXT_PAGE_AT", 0.0)]:
            p = patch.object(scanner, target, value)
            p.start()
            self.addCleanup(p.stop)
        sleeper = patch.object(scanner.time, "sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)
        self.state = {"cookies": {"it": "session-id=original"}, "products": [
            {"key": "one", "asinsByStore": {"it": ["B000000001", "B000000002"]}},
            {"key": "two", "asinsByStore": {"it": ["B000000003"]}}]}

    def test_detects_challenge_without_form(self):
        self.assertTrue(scanner.parse('<title>Robot Check</title>')["captcha"])
        self.assertTrue(scanner.parse('<input id="captchacharacters">')["captcha"])
        self.assertFalse(scanner.parse(GOOD)["captcha"])

    def test_replaces_invalid_locale_cookies(self):
        jar = scanner.jar_dict(scanner.request_cookies("session-id=original; lc-acbes=-", "es"))
        self.assertEqual(jar["lc-acbes"], "es_ES")
        self.assertEqual(jar["session-id"], "original")
        self.assertEqual(jar["i18n-prefs"], "EUR")

    def test_challenge_cannot_replace_delivery_cookies(self):
        response = Mock(status_code=503, text='<form action="/errors/validateCaptcha"></form>')
        response.cookies = [Mock(name="session-id", value="bad")]
        raw, jar = scanner.fetch(Mock(get=Mock(return_value=response)), "it", "B000000001", "session-id=original")
        self.assertTrue(raw["captcha"])
        self.assertEqual(jar, "session-id=original")

    def test_stops_store_on_first_challenge_and_persists_cooldown(self):
        with patch.object(scanner, "fetch", return_value=({"captcha": True}, "session-id=bad")) as fetch:
            result = scanner.scan_store(self.state, "it")
            self.assertEqual(fetch.call_count, 2)                      # 2.0.7: one reload, then the pause
            self.assertEqual(len(result["items"]), 3)
            self.assertEqual(result["jar"], "session-id=original")
            scanner.scan_store(self.state, "it")
            self.assertEqual(fetch.call_count, 2)                      # still paused: no new page
        self.assertGreater(scanner.load_cooldowns()["it"], scanner.time.time())

    def test_rate_limit_stops_store(self):
        with patch.object(scanner, "fetch", return_value=({"status": "http 429"}, "")) as fetch:
            scanner.scan_store(self.state, "it")
            self.assertEqual(fetch.call_count, 2)                      # 2.0.7: one reload, then the pause

    def test_diagnostic_uses_only_one_product(self):
        with patch.object(scanner, "fetch", return_value=(scanner.parse(GOOD), "session-id=new")) as fetch:
            result = scanner.scan_store(self.state, "it", diagnostic=True)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(result["jar"], "session-id=new")

    def test_foreign_destination_does_not_replace_cookies(self):
        raw = scanner.parse(GOOD.replace("Israele", "Rome"))
        with patch.object(scanner, "fetch", return_value=(raw, "session-id=foreign")):
            result = scanner.scan_store(self.state, "it", diagnostic=True)
        self.assertEqual(result["jar"], "session-id=original")

    def test_delay_between_requests(self):
        with patch.object(scanner, "fetch", return_value=(scanner.parse(GOOD), "session-id=new")), \
                patch.object(scanner.time, "sleep") as sleep:
            scanner.scan_store(self.state, "it")
        self.assertEqual(sleep.call_count, 2)
        self.assertTrue(all(c.args[0] >= scanner.REQUEST_DELAY for c in sleep.call_args_list))

    def test_expired_cooldown_allows_next_scan(self):
        scanner.save_cooldowns({"it": scanner.time.time() - 1})
        with patch.object(scanner, "fetch", return_value=(scanner.parse(GOOD), "")) as fetch:
            scanner.scan_store(self.state, "it", diagnostic=True)
        self.assertEqual(fetch.call_count, 1)

    def test_cooldown_created_during_scan_stops_next_request(self):
        def get(*args):
            scanner.set_cooldown("it")
            return scanner.parse(GOOD), ""
        with patch.object(scanner, "fetch", side_effect=get) as fetch:
            result = scanner.scan_store(self.state, "it")
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(result["items"][1]["raw"]["status"], "blocked (store cooldown)")

    def test_scan_cooldown_preserves_other_threads_cooldown(self):
        def get(*args):
            scanner.set_cooldown("fr")
            return {"captcha": True}, ""
        with patch.object(scanner, "fetch", side_effect=get):
            scanner.scan_store(self.state, "it")
        self.assertEqual(set(scanner.load_cooldowns()), {"it", "fr"})

    def test_page_queue_is_shared_across_stores(self):
        with patch.object(scanner.time, "monotonic", return_value=100), \
                patch.object(scanner.random, "uniform", return_value=0), \
                patch.object(scanner.time, "sleep") as sleep:
            scanner.amazon_page("it", lambda: {})
            scanner.amazon_page("fr", lambda: {})
        sleep.assert_called_once_with(scanner.REQUEST_DELAY)

    def test_page_queue_rechecks_cooldown_after_wait(self):
        scanner._NEXT_PAGE_AT = 200
        get = Mock(return_value={})
        with patch.object(scanner.time, "monotonic", return_value=100), \
                patch.object(scanner.time, "sleep", side_effect=lambda _: scanner.set_cooldown("it")):
            with self.assertRaises(scanner.Blocked):
                scanner.amazon_page("it", get)
        get.assert_not_called()

    def test_seller_page_uses_full_delay(self):
        with patch.object(scanner, "fetch", return_value=({}, "")), \
                patch.object(scanner.time, "monotonic", return_value=100), \
                patch.object(scanner.random, "uniform", return_value=0), \
                patch.object(scanner.time, "sleep") as sleep:
            scanner.read_product(None, None, "it", "B000000001", "")
            scanner.read_product(None, None, "it", "B000000001", "", "?smid=test")
        sleep.assert_called_once_with(scanner.REQUEST_DELAY)

    def test_store_operations_cannot_open_same_profile_together(self):
        import threading
        started, entered = threading.Event(), threading.Event()
        @scanner.serialized_store
        def operation(job, store):
            entered.set()
        def task():
            started.set()
            operation({}, "it")
        with scanner._STORE_LOCKS["it"]:
            thread = threading.Thread(target=task)
            thread.start()
            self.assertTrue(started.wait(1))
            self.assertFalse(entered.wait(0.05))
        thread.join(2)
        self.assertTrue(entered.is_set())

    # ---- seller: prefer Amazon's own offer
    def test_seller_kind(self):
        self.assertEqual(scanner.seller_kind({"seller": "Speditore / Venditore Amazon Amazon"}), "amazon")
        self.assertEqual(scanner.seller_kind({"seller": "Sold by Amazon Export Sales LLC"}), "amazon")
        self.assertEqual(scanner.seller_kind({"seller": "Shipper / Seller Amazon.com Amazon.com"}), "amazon")
        self.assertEqual(scanner.seller_kind({"seller": "Venduto e spedito da Negozio XYZ"}), "other")
        self.assertEqual(scanner.seller_kind({"seller": "Vendu et expédié par Amazon"}), "amazon")
        self.assertEqual(scanner.seller_kind({"buybox": "Ships from and sold by Amazon.com"}), "amazon")
        self.assertEqual(scanner.seller_kind({"seller": "Sold by Direct sales USA",
                                              "buybox": "Ships from: Amazon Sold by: Direct sales USA"}), "other")
        self.assertEqual(scanner.seller_kind({"seller": "Vendu par MBS Merchandise Store"}), "other")
        self.assertEqual(scanner.seller_kind({"seller": ""}), "")

    def test_prefers_amazon_offer_and_keeps_marketplace_offer(self):
        third = {"to": "Israël", "title": "x", "price": "648,70€", "seller": "Vendu par MBS Merchandise Store"}
        own = {"to": "Israël", "title": "x", "price": "651,38€", "seller": "Expéditeur / Vendeur Amazon"}
        get = Mock(return_value=dict(own))
        raw, blocked = scanner.prefer_amazon(get, "fr", "B000000001", third)
        self.assertFalse(blocked)
        get.assert_called_once_with("?smid=A1X6FK5RDHNB96&psc=1")
        self.assertEqual(raw["price"], "651,38€")
        self.assertEqual(raw["alt"]["price"], "648,70€")
        self.assertIn("smid=A1X6FK5RDHNB96", raw["url"])

    def test_keeps_marketplace_offer_without_amazon_offer(self):
        third = {"to": "Israël", "title": "x", "price": "648,70€", "seller": "Vendu par MBS"}
        for other, blocked in (({"captcha": True}, True), ({"title": "x", "seller": "Vendu par MBS", "price": "1€"}, False),
                               ({"status": "http 404"}, False), ({"status": "http 503"}, True)):
            raw, was_blocked = scanner.prefer_amazon(Mock(return_value=other), "fr", "B000000001", third)
            self.assertIs(raw, third)
            self.assertEqual(was_blocked, blocked)
        get = Mock()
        amazon = {"price": "1€", "seller": "Sold by Amazon"}
        self.assertEqual(scanner.prefer_amazon(get, "us", "B000000001", amazon), (amazon, False))
        get.assert_not_called()

    def test_reads_the_deal_badge(self):
        page = GOOD + ('<div id="corePriceDisplay_desktop_feature_div"><div id="dealBadge_feature_div"><span>Early Black Friday Deal</span></div>'
                       '<span class="savingsPercentage">-25%</span><span class="a-offscreen">$29.99</span>'
                       '<div class="basisPrice">Typical price: <span class="a-offscreen">$39.99</span></div></div>'
                       '<div id="dealBadgeSupportingText_feature_div">Ends in 12:30:05</div>')
        raw = scanner.parse(page)
        self.assertIn("Early Black Friday Deal", raw["deal"])
        self.assertIn("Ends in 12:30:05", raw["deal"])
        self.assertEqual(raw["savings"], "-25%")
        self.assertIn("$39.99", raw["basis"])
        self.assertIn("Early Black Friday Deal", raw["core"])
        self.assertEqual(scanner.parse(GOOD)["deal"], "")

    def test_no_buy_box_reads_amazon_offer(self):
        # amazon.com B0FY4KZQVH (7.11.2026): no featured offer on the page, Amazon's own offer only under its smid
        nobox = {"to": "Israel", "title": "x", "price": "", "avail": "", "buybox": "No featured offers available See All Buying Options"}
        own = {"to": "Israel", "title": "x", "price": "$25.99", "seller": "Ships from and sold by Amazon.com"}
        get = Mock(return_value=dict(own))
        raw, blocked = scanner.prefer_amazon(get, "us", "B000000001", nobox)
        self.assertFalse(blocked)
        get.assert_called_once_with("?smid=A2XZ7JICGUQ1CX&psc=1")
        self.assertEqual(raw["price"], "$25.99")
        self.assertNotIn("alt", raw)           # no marketplace offer to compare with
        self.assertIn("smid=A2XZ7JICGUQ1CX", raw["url"])
        # no Amazon offer either: the page stays as it was
        raw, _ = scanner.prefer_amazon(Mock(return_value={"title": "x", "price": ""}), "us", "B000000001", nobox)
        self.assertIs(raw, nobox)
        # a real "out of stock" / "can't ship" page costs no extra page
        get = Mock()
        for page in ({"title": "x", "avail": "Currently unavailable."}, {"title": "x", "avail": "This item cannot be shipped to your selected delivery location."},
                     {"title": "x", "avail": ""}, {"title": "", "avail": ""}, {"captcha": True}):
            self.assertEqual(scanner.prefer_amazon(get, "us", "B000000001", page), (page, False))
        get.assert_not_called()
        self.assertTrue(scanner.no_buy_box({"title": "x", "avail": "Alle Kaufoptionen anzeigen"}))
        # the buy box replaced by similar items that do ship to Israel (amazon.com B0FY4KZQVH)
        self.assertTrue(scanner.no_buy_box({"title": "x", "to": "Israel", "buybox": "Deliver to Israel Similar items shipping to Israel IL Israel See Similar Items"}))

    def test_scan_reads_amazon_offer_for_marketplace_buy_box(self):
        page = GOOD + '<div id="corePrice_feature_div"><span class="a-offscreen">10,00€</span></div>'
        third = scanner.parse(page + '<div id="merchantInfoFeature_feature_div">Venduto da Negozio</div>')
        own = scanner.parse(page + '<div id="merchantInfoFeature_feature_div">Speditore / Venditore Amazon</div>')
        state = {"cookies": {"it": ""}, "products": [{"key": "one", "asinsByStore": {"it": ["B000000001"]}}]}
        with patch.object(scanner, "fetch", side_effect=[(third, ""), (own, "")]) as fetch, \
                patch.object(scanner.time, "sleep"):
            item = scanner.scan_store(state, "it")["items"][0]
        self.assertEqual(fetch.call_args_list[1].args[4], "?smid=A11IL2PNWYJU7H&psc=1")
        self.assertEqual(scanner.seller_kind(item["raw"]), "amazon")
        self.assertIn("alt", item["raw"])

    # ---- precise "add product" check
    def test_model_matching(self):
        self.assertEqual(scanner.model_core("ECAM472.50.B"), "ECAM47250")
        self.assertTrue(scanner.page_matches({"title": "x", "details": ["ECAM 472.50.B"]}, "ECAM472.50.B"))
        self.assertFalse(scanner.page_matches({"title": "Eletta Ultra ECAM472.50.B", "details": ["ECAM450.65.G"]},
                                              "ECAM472.50.B"))
        self.assertTrue(scanner.page_matches({"title": "Eletta Explore", "pageTitle": "ECAM472.50.B - Amazon"},
                                             "ECAM472.50.B"))
        self.assertFalse(scanner.page_matches({"captcha": True, "title": "x"}, "ECAM472.50.B"))

    def test_search_results_skip_accessories(self):
        html = ('<div data-component-type="s-search-result" data-asin="B000000001"><h2>De\'Longhi ECAM472.50.B</h2></div>'
                '<div data-component-type="s-search-result" data-asin="B000000002"><h2>Caraffa compatibile ECAM472</h2></div>'
                '<div data-component-type="s-search-result" data-asin=""><h2>Ad</h2></div>')
        self.assertEqual([h["asin"] for h in scanner.parse_search(html)], ["B000000001"])

    def test_variations(self):
        html = '"dimensionValuesDisplayData" : {"B000000001":["Nero"],"B000000002":["Titanio"]}'
        self.assertEqual(scanner.variations_from(html), [{"asin": "B000000001", "label": "Nero"},
                                                         {"asin": "B000000002", "label": "Titanio"}])

    def test_check_job_searches_when_asin_is_other_product(self):
        wrong = {"title": "Eletta Explore", "details": ["ECAM450.65.G"], "seller": "Sold by Amazon"}
        right = {"title": "Eletta Ultra", "details": ["ECAM472.50.B"], "seller": "Sold by Amazon", "price": "1€"}

        class Client:
            def __init__(self, store, jar):
                self.store = store

            def product(self, asin, query=""):
                return right if (asin == "B000000009" or self.store == "it") else wrong

            def search(self, model):
                return [{"asin": "B000000009", "title": "De'Longhi Eletta Ultra ECAM472.50.B"}]

            def close(self):
                pass

        job = {"id": "j", "asin": "B000000001", "linkStore": "it", "model": "ECAM472.50.B",
               "stores": ["it", "fr"], "cookies": {}}
        with patch.object(scanner, "StoreClient", Client):
            res = scanner.check_job(job)
        self.assertEqual(res["stores"]["it"]["via"], "same")
        self.assertEqual(res["stores"]["fr"], {"asin": "B000000009", "via": "search", "raw": right})

    def test_check_job_respects_cooldown(self):
        scanner.save_cooldowns({"fr": scanner.time.time() + 100})
        with patch.object(scanner, "StoreClient") as client:
            res = scanner.check_job({"id": "j", "asin": "B000000001", "linkStore": "fr", "model": "X1",
                                     "stores": ["fr"], "cookies": {}})
        client.assert_not_called()
        self.assertTrue(res["stores"]["fr"]["raw"]["status"].startswith("blocked"))

    # ---- 2.1.11: "stop the scan" from the dashboard
    def test_stop_answer_ends_the_scan_and_keeps_what_was_read(self):
        good = scanner.parse(GOOD)
        calls = []

        def fetch(*a, **k):
            calls.append(1)
            if len(calls) == 1:                      # after the first page the dashboard's "stop" arrives
                scanner.STOP["on"] = True
            return good, ""
        self.addCleanup(lambda: scanner.STOP.update(on=False))
        with patch.object(scanner, "fetch", side_effect=fetch), patch.object(scanner.time, "sleep"):
            items = scanner.scan_store(self.state, "it")["items"]
        self.assertEqual(len(calls), 1, "no page is opened after the stop")
        self.assertIsNone(items[0]["raw"].get("status"))
        self.assertTrue(all(i["raw"]["status"] == "skipped (stopped)" for i in items[1:]) and len(items) >= 3)
        self.assertNotIn("it", scanner.load_cooldowns())

    def test_progress_answer_stop_sets_the_flag(self):
        state = {"stores": ["it"], "products": [{"key": "a", "skip": [], "asinsByStore": {"it": ["A1"]}}]}
        self.addCleanup(lambda: scanner.STOP.update(on=False))
        self.addCleanup(scanner.progress_end)
        answer = Mock(ok=True)
        answer.json.return_value = {"ok": True}
        with patch.object(scanner.requests, "post", return_value=answer), patch.object(scanner, "DRY", False):
            scanner.progress_start("2026-10-06 15", state, ["it"])
            self.assertFalse(scanner.STOP["on"])
            answer.json.return_value = {"ok": True, "kept": True, "stop": True}
            scanner.progress_store("it", state="running")
            self.assertTrue(scanner.STOP["on"])

    # ---- 1.3.0: robustness
    def test_one_missing_page_does_not_stop_the_store(self):
        good = scanner.parse(GOOD)
        with patch.object(scanner, "fetch", side_effect=[({"status": "error: product page missing"}, ""), (good, ""),
                                                         (good, "")]) as fetch, patch.object(scanner.time, "sleep"):
            items = scanner.scan_store(self.state, "it")["items"]
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual([i["raw"].get("status") for i in items], ["error: product page missing", None, None])

    def test_two_errors_in_a_row_skip_the_rest_without_cooldown(self):
        with patch.object(scanner, "fetch", return_value=({"status": "error: ConnectionError"}, "")) as fetch, \
                patch.object(scanner.time, "sleep"):
            items = scanner.scan_store(self.state, "it")["items"]
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(items[2]["raw"]["status"], "skipped (store aborted)")
        self.assertNotIn("it", scanner.load_cooldowns())

    def test_blocked_amazon_offer_page_pauses_the_store(self):
        page = GOOD + '<div id="corePrice_feature_div"><span class="a-offscreen">10,00€</span></div>'
        third = scanner.parse(page + '<div id="merchantInfoFeature_feature_div">Venduto da Negozio</div>')
        with patch.object(scanner, "fetch", side_effect=[(third, ""), ({"captcha": True}, "")]) as fetch, \
                patch.object(scanner.time, "sleep"):
            items = scanner.scan_store(self.state, "it")["items"]
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(items[0]["raw"]["price"], "10,00€")      # the page that was read is kept
        self.assertEqual(items[1]["raw"]["status"], "blocked (store cooldown)")
        self.assertGreater(scanner.load_cooldowns()["it"], scanner.time.time())

    def test_check_store_reports_unreadable_page_as_transient(self):
        class Client:
            def __init__(self, store, jar):
                pass

            def product(self, asin, query=""):
                return {"status": "error: browser navigation timeout"}

            def search(self, model):
                return []

            def close(self):
                pass

        with patch.object(scanner, "StoreClient", Client):
            res = scanner.check_store({"asin": "B000000001", "cookies": {}}, "fr", "ECAM472.50.B")
        self.assertEqual(res["raw"]["status"], "error: browser navigation timeout")

    def test_check_store_search_captcha_pauses_store(self):
        class Client:
            def __init__(self, store, jar):
                pass

            def product(self, asin, query=""):
                return {"title": "Other", "details": ["XYZ123"]}

            def search(self, model):
                raise scanner.Blocked()

            def close(self):
                pass

        with patch.object(scanner, "StoreClient", Client):
            res = scanner.check_store({"asin": "B000000001", "cookies": {}}, "de", "ECAM472.50.B", "")
        self.assertTrue(res["raw"]["status"].startswith("blocked"))
        self.assertIn("de", scanner.load_cooldowns())

    def test_due_slot_uses_the_workers_mode_per_day(self):
        state = {"settings": {"mode": "2h", "primeAuto": True}, "primeDays": [],
                 "schedules": {"3x": [8, 14, 20], "2h": [8, 10, 12, 14, 16, 18, 20, 22], "1h": list(range(7, 24))},
                 "modes": {"2026-09-29": "2h", "2026-09-28": "3x"}}
        class Clock(scanner.datetime):
            @classmethod
            def now(cls, tz=None):
                return scanner.datetime(2026, 9, 29, 0, 10, tzinfo=scanner.IL)

        with patch.object(scanner, "datetime", Clock):
            self.assertEqual(scanner.due_slot(state), "2026-09-28 20")   # not 22 (yesterday was 3x/day)

    def test_failed_ingest_is_resent_not_rescanned(self):
        state = {"settings": {"engine": "home", "mode": "3x"}, "stores": ["it"], "products": [], "cookies": {},
                 "schedules": {"3x": [8, 14, 20]}, "lastScanSlot": "2026-09-24 14", "scanRequest": None}
        resp = Mock(ok=True)
        resp.json.return_value = state
        scanner.PENDING.update(slot=None, payload=None, tries=0)
        with patch.object(scanner.requests, "get", return_value=resp), \
                patch.object(scanner, "due_slot", return_value="2026-09-24 20"), \
                patch.object(scanner, "scan_store", return_value={"jar": "", "items": []}) as scan, \
                patch.object(scanner, "progress_send"), patch.object(scanner, "send_partial"), patch.object(scanner.time, "sleep"), \
                patch.object(scanner, "send_ingest", side_effect=[False, False, True]) as send:
            self.assertEqual(scanner.main(), 1)
            self.assertEqual(scanner.main(), 1)
            self.assertEqual(scanner.main(), 0)
            self.assertEqual(scanner.main(), 0)          # payload delivered - nothing more to do
        self.assertEqual(scan.call_count, 1)
        self.assertEqual(send.call_count, 3)
        self.assertEqual(send.call_args.args[0]["version"], scanner.VERSION)

    # ---- 2.0.2: review findings
    def test_page_without_model_needs_a_clear_title_match(self):
        ref = "De'Longhi Eletta Ultra ECAM472.50.B Kaffeevollautomat"
        self.assertFalse(scanner.page_matches({"title": "Kitchen toaster"}, "ECAM472.50", ref))
        self.assertFalse(scanner.page_matches({"title": "De'Longhi Eletta Explore ECAM452.57"}, "ECAM472.50", ref))
        self.assertTrue(scanner.page_matches({"title": "De'Longhi Eletta Ultra macchina da caffè"}, "ECAM472.50", ref))
        carafe_ref = "De'Longhi Rivelia LatteCrema Cool DLSC032 upgrade kit"
        self.assertTrue(scanner.page_matches({"title": "De'Longhi Rivelia LatteCrema Cool Upgrade Kit"}, "DLSC032", carafe_ref))
        self.assertFalse(scanner.page_matches({"title": "Kitchen toaster"}, "ECAM472.50", ""))

    def test_search_that_did_not_load_is_temporary_not_missing(self):
        class Client:
            def __init__(self, store, jar):
                pass

            def product(self, asin, query=""):
                return {"title": "Other", "details": ["XYZ123"]}

            def search(self, model):
                raise scanner.SearchFailed()

            def close(self):
                pass

        with patch.object(scanner, "StoreClient", Client):
            res = scanner.check_store({"asin": "B000000001", "cookies": {}}, "fr", "ECAM472.50.B", "ref title")
        self.assertTrue(res["raw"]["status"].startswith("error:"))
        self.assertNotEqual(res["raw"]["status"], "not listed")

    def test_requested_scan_resends_instead_of_rescanning(self):
        state = {"settings": {"engine": "home", "mode": "3x"}, "stores": ["it"], "products": [], "cookies": {},
                 "schedules": {"3x": [8, 14, 20]}, "lastScanSlot": "2026-09-24 14", "scanRequest": "2026-09-24 20:10"}
        resp = Mock(ok=True)
        resp.json.return_value = state
        scanner.PENDING.update(slot=None, payload=None, tries=0)
        with patch.object(scanner.requests, "get", return_value=resp), \
                patch.object(scanner, "due_slot", return_value="2026-09-24 20"), \
                patch.object(scanner, "scan_store", return_value={"jar": "", "items": []}) as scan, \
                patch.object(scanner, "progress_send"), patch.object(scanner, "send_partial"), patch.object(scanner.time, "sleep"), \
                patch.object(scanner, "send_ingest", side_effect=[False, True]) as send:
            self.assertEqual(scanner.main(), 1)          # scanned, upload failed
            self.assertEqual(scanner.main(), 0)          # still requested: re-sent, NOT rescanned
        self.assertEqual(scan.call_count, 1)
        self.assertEqual(send.call_count, 2)

    # ---- 2.1.9
    def test_coupon_box_is_read(self):
        html = GOOD + '<div id="promoPriceBlockMessage_feature_div"> Coupon: <span>Apply 10% coupon</span> Shop items | Terms </div>'
        self.assertEqual(scanner.parse(html)["promo"], "Coupon: Apply 10% coupon Shop items | Terms")
        self.assertEqual(scanner.parse(GOOD)["promo"], "")

    # ---- 2.1.7
    def test_follows_the_site_to_its_new_address(self):
        old = scanner.WORKER
        paused = Mock(status_code=409)
        paused.json.return_value = {"ok": False, "paused": True, "movedTo": "https://amazon-price-tracker.newacct.workers.dev"}
        with patch.object(scanner, "MOVE_FILE", Path(self.tmp.name) / "moved.json"),                 patch.object(scanner.requests, "get", return_value=paused):
            self.assertEqual(scanner.main(), 0)
            self.assertEqual(scanner.WORKER, "https://amazon-price-tracker.newacct.workers.dev")
            scanner.WORKER = old
            scanner.load_move()
            self.assertEqual(scanner.WORKER, "https://amazon-price-tracker.newacct.workers.dev", "remembered across a restart")
            self.assertFalse(scanner.follow_move({"movedTo": "javascript:alert(1)"}), "only a plain https address")
            scanner.CONFIGURED_WORKER, cfg = "https://other.example", scanner.CONFIGURED_WORKER
            scanner.WORKER = old
            scanner.load_move()
            self.assertEqual(scanner.WORKER, old, "a new worker_url in the options wins over the remembered move")
            scanner.CONFIGURED_WORKER = cfg
        scanner.WORKER = old

    # ---- 2.1.6
    def test_job_poll_also_wakes_a_waiting_scan(self):
        resp = Mock(ok=True)
        resp.json.return_value = {"request": "2026-09-29 13:00:01 #dd44"}
        scanner.WAKE.clear()
        scanner._WOKEN["request"] = None
        scanner._COMBINED["on"] = False
        scanner.PENDING.update(request=None)
        with patch.object(scanner.requests, "get", return_value=resp), patch.object(scanner, "check_job") as job:
            self.assertFalse(scanner.poll_jobs())
            self.assertTrue(scanner.WAKE.is_set())
            self.assertTrue(scanner._COMBINED["on"], "no separate scan-pending calls from now on")
            job.assert_not_called()
        scanner._COMBINED["on"] = False

    # ---- 2.1.5
    def test_prime_join_line_is_read(self):
        html = GOOD + ('<div id="corePrice_feature_div"><span class="a-offscreen">73,40 €</span></div>'
                       '<a id="pep-signup-link" class="prime-signup-ingress">Trete Prime bei und kaufe diesen Artikel bei 73,40 €</a>')
        raw = scanner.parse(html)
        self.assertEqual(raw["price"], "73,40 €")
        self.assertEqual(raw["pep"], "Trete Prime bei und kaufe diesen Artikel bei 73,40 €")
        self.assertEqual(scanner.parse(GOOD)["pep"], "")

    # ---- 2.1.4
    def test_progress_reports_pages_per_store_throttled(self):
        state = {"stores": ["it", "fr"], "products": [
            {"key": "a", "skip": [], "asinsByStore": {"it": ["A1", "A2"], "fr": ["A1"]}},
            {"key": "b", "skip": ["fr"], "asinsByStore": {"it": ["B1"], "fr": ["B1"]}},
            {"key": "c", "skip": [], "asinsByStore": {"it": None, "fr": []}}]}
        sent = []
        clock = [1000.0]
        with patch.object(scanner.requests, "post", side_effect=lambda url, **kw: sent.append(kw["json"])),                 patch.object(scanner.time, "time", side_effect=lambda: clock[0]), patch.object(scanner, "DRY", False):
            scanner.progress_start("2026-09-27 20", state, ["it", "fr"], ["a"])
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["stores"]["it"]["total"], 3)       # a: 2 + b: 1 (c has no pages)
            self.assertEqual(sent[0]["stores"]["fr"]["total"], 1)       # b skips fr
            self.assertEqual(sent[0]["only"], ["a"])
            scanner.progress_store("it", force=False, state="running")
            scanner.progress_item("it", "a")
            scanner.progress_item("it", "a", done=True)
            self.assertEqual(len(sent), 1, "page updates within 12 s are not sent")
            clock[0] += 13
            scanner.progress_item("it", "a", done=True)
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[1]["stores"]["it"], {"total": 3, "done": 2, "state": "running", "cur": "a"})
            self.assertEqual(sent[1]["store"], "it")
            scanner.store_finished("it", {"stats": {"cooldown_until": 0}})
            self.assertEqual(sent[2]["stores"]["it"]["state"], "done", "a finished store is reported at once")
            scanner.store_finished("fr", {"stats": {"cooldown_until": clock[0] + 3600}})
            self.assertEqual(sent[3]["stores"]["fr"]["state"], "paused")
            scanner.progress_end()
            scanner.progress_item("it", "a", done=True)
            clock[0] += 60
            scanner.progress_send(force=True)
            self.assertEqual(len(sent), 4, "nothing after the scan ended")

    def test_scan_now_wakes_the_loop_once_per_request(self):
        resp = Mock(ok=True)
        resp.json.return_value = {"request": "2026-09-27 21:00:01 #aa11 p:a"}
        scanner.WAKE.clear()
        scanner._WOKEN["request"] = None
        scanner.PENDING.update(request=None)
        with patch.object(scanner.requests, "get", return_value=resp):
            scanner.poll_scan_request()
            self.assertTrue(scanner.WAKE.is_set())
            scanner.WAKE.clear()
            scanner.poll_scan_request()
            self.assertFalse(scanner.WAKE.is_set(), "the same request doesn't wake it again")
            resp.json.return_value = {"request": None}
            scanner.poll_scan_request()
            self.assertFalse(scanner.WAKE.is_set())
            scanner.PENDING.update(request="2026-09-27 21:05:00 #bb22")
            resp.json.return_value = {"request": "2026-09-27 21:05:00 #bb22"}
            scanner.poll_scan_request()
            self.assertFalse(scanner.WAKE.is_set(), "a request this scanner already served (not acknowledged yet) doesn't wake it")

    # ---- 2.1.3
    def test_product_scan_does_not_take_the_slot(self):
        state = {"settings": {"engine": "home", "mode": "3x"}, "stores": ["it"], "products": [], "cookies": {},
                 "schedules": {"3x": [8, 14, 20]}, "lastScanSlot": "2026-09-24 14", "scanRequest": "2026-09-24 20:01:10 #ab12 p:oral_io9"}
        resp = Mock(ok=True)
        resp.json.return_value = state
        scanner.PENDING.update(slot="2026-09-24 14", payload=None, tries=0, request=None)
        with patch.object(scanner.requests, "get", return_value=resp),                 patch.object(scanner, "due_slot", return_value="2026-09-24 20"),                 patch.object(scanner, "scan_store", return_value={"jar": "", "items": [], "stats": {"cooldown_until": scanner.time.time() + 999}}) as scan,                 patch.object(scanner, "progress_send"), patch.object(scanner, "send_partial"), patch.object(scanner.time, "sleep"),                 patch.object(scanner, "send_ingest", return_value=True):
            scanner.FOLLOWUP["stores"] = []
            self.assertEqual(scanner.main(), 0)
            self.assertEqual(scanner.PENDING["slot"], "2026-09-24 14", "a product scan doesn't mark the 20:00 slot as scanned")
            self.assertEqual(scanner.FOLLOWUP["stores"], [], "no follow-up for a product scan")
            state["scanRequest"] = None                # request served: the slot's own scan still runs
            self.assertEqual(scanner.main(), 0)
            self.assertEqual(scan.call_count, 2)
            self.assertEqual(scanner.PENDING["slot"], "2026-09-24 20")

    # ---- 2.0.3
    def test_same_request_never_scans_twice_even_after_giving_up(self):
        state = {"settings": {"engine": "home", "mode": "3x"}, "stores": ["it"], "products": [], "cookies": {},
                 "schedules": {"3x": [8, 14, 20]}, "lastScanSlot": "2026-09-24 14", "scanRequest": "2026-09-24 20:10"}
        resp = Mock(ok=True)
        resp.json.return_value = state
        scanner.PENDING.update(slot=None, payload=None, tries=0, request=None)
        with patch.object(scanner.requests, "get", return_value=resp), \
                patch.object(scanner, "due_slot", return_value="2026-09-24 20"), \
                patch.object(scanner, "scan_store", return_value={"jar": "", "items": []}) as scan, \
                patch.object(scanner, "progress_send"), patch.object(scanner, "send_partial"), patch.object(scanner.time, "sleep"), \
                patch.object(scanner, "send_ingest", return_value=False) as send:
            for _ in range(8):                        # the Worker keeps failing, the old request stays open
                scanner.main()
            self.assertEqual(scan.call_count, 1)
            self.assertEqual(send.call_count, scanner.MAX_INGEST_RETRIES)
            state["scanRequest"] = "2026-09-24 20:40"  # a NEW request from the dashboard scans again
            scanner.main()
            self.assertEqual(scan.call_count, 2)

    def test_search_hit_that_did_not_load_is_temporary(self):
        class Client:
            def __init__(self, store, jar):
                pass

            def product(self, asin, query=""):
                if asin == "B000000009":
                    return {"status": "error: browser navigation timeout"}
                return {"title": "Other", "details": ["XYZ123"]}

            def search(self, model):
                return [{"asin": "B000000009", "title": "De'Longhi ECAM472.50.B"}]

            def close(self):
                pass

        with patch.object(scanner, "StoreClient", Client):
            res = scanner.check_store({"asin": "B000000001", "cookies": {}}, "fr", "ECAM472.50.B", "ref")
        self.assertEqual(res["raw"]["status"], "error: browser navigation timeout")

    def test_same_asin_with_wrong_title_is_kept(self):
        # amazon.fr showed an "Explore" title on the Eletta Ultra's ASIN (Amazon's own mistake): same ASIN, same product
        ref = "De'Longhi Eletta Ultra ECAM472.50.B"
        self.assertTrue(scanner.page_matches({"title": "De'Longhi Eletta Explore Machine à café"}, "ECAM472.50", ref))

    # ---- 2.0.4
    def test_pace_speeds_up_after_clean_scans_and_resets_on_a_challenge(self):
        with patch.object(scanner, "REQUEST_DELAY", 30.0), patch.object(scanner, "MIN_REQUEST_DELAY", 20.0):
            self.assertEqual(scanner.current_delay(), 30.0)
            for _ in range(3):
                scanner.update_pace(0, True)
            self.assertEqual(scanner.current_delay(), 27.5)
            for _ in range(30):
                scanner.update_pace(0, True)
            self.assertEqual(scanner.current_delay(), 20.0)             # never below the floor
            scanner.update_pace(1, False)
            self.assertEqual(scanner.current_delay(), 30.0)             # first challenge: straight back

    def test_scan_sends_each_store_and_does_not_wait_between_stores(self):
        state = {"settings": {"engine": "home", "mode": "3x"}, "stores": ["it", "fr", "es"], "products": [],
                 "cookies": {}, "schedules": {"3x": [8, 14, 20]}, "lastScanSlot": "2026-09-24 14", "scanRequest": None}
        resp = Mock(ok=True)
        resp.json.return_value = state
        scanner.PENDING.update(slot=None, payload=None, tries=0, request=None)
        with patch.object(scanner.requests, "get", return_value=resp), \
                patch.object(scanner, "due_slot", return_value="2026-09-24 20"), \
                patch.object(scanner, "scan_store", return_value={"jar": "", "items": [], "stats": {"challenges": 0}}), \
                patch.object(scanner, "progress_send"), patch.object(scanner, "send_partial") as partial, \
                patch.object(scanner.time, "sleep") as sleep, patch.object(scanner, "send_ingest", return_value=True):
            scanner.main()
        self.assertEqual([c.args[1] for c in partial.call_args_list], ["it", "fr", "es"])
        sleep.assert_not_called()

    def test_result_says_when_it_started_and_which_request_it_served(self):
        state = {"settings": {"engine": "home", "mode": "3x"}, "stores": ["it"], "products": [], "cookies": {},
                 "schedules": {"3x": [8, 14, 20]}, "lastScanSlot": "2026-09-24 14", "scanRequest": "2026-09-24 19:50"}
        resp = Mock(ok=True)
        resp.json.return_value = state
        scanner.PENDING.update(slot=None, payload=None, tries=0, request=None)
        sent = []
        with patch.object(scanner.requests, "get", return_value=resp), patch.object(scanner, "due_slot", return_value="2026-09-24 20"),                 patch.object(scanner, "scan_store", return_value={"jar": "", "items": [], "stats": {"challenges": 0, "cooldown_until": 0}}),                 patch.object(scanner, "progress_send"), patch.object(scanner, "send_partial"),                 patch.object(scanner, "send_ingest", side_effect=lambda p: sent.append(p) or True):
            scanner.main()
        self.assertEqual(sent[0]["request"], "2026-09-24 19:50")
        self.assertRegex(sent[0]["started"], r"^\d{4}-\d\d-\d\d \d\d:\d\d$")

    # ---- 2.0.5
    def test_challenge_slows_down_immediately(self):
        with patch.object(scanner, "REQUEST_DELAY", 30.0), patch.object(scanner, "MIN_REQUEST_DELAY", 20.0):
            scanner.save_pace({"delay": 20.0, "clean": 0})
            scanner.amazon_page("it", lambda: ({"captcha": True}, ""))      # a CAPTCHA in the middle of a scan
            self.assertEqual(scanner.current_delay(), 30.0)               # the very next page already waits 30 s
            scanner.save_pace({"delay": 20.0, "clean": 0})

            def blocked():
                raise scanner.Blocked()
            with self.assertRaises(scanner.Blocked):
                scanner.amazon_page("de", blocked)                         # e.g. a product check's search page
            self.assertEqual(scanner.current_delay(), 30.0)

    def test_scans_with_errors_do_not_speed_up(self):
        failed = {"it": {"items": [{"raw": {"status": "error: ConnectionError"}}, {"raw": {"status": "skipped (store aborted)"}}],
                         "stats": {"challenges": 0}}}
        good = {"it": {"items": [{"raw": {"title": "x", "price": "1€"}}], "stats": {"challenges": 0}}}
        self.assertEqual(scanner.scan_was_clean(failed), (0, False))
        self.assertEqual(scanner.scan_was_clean(good), (0, True))
        # a page that doesn't exist in this store is a result: the scan is still clean (there is one in every scan)
        with_missing = {"it": {"items": good["it"]["items"] + [{"raw": {"status": "error: product page missing"}}], "stats": good["it"].get("stats", {})}}
        self.assertEqual(scanner.scan_was_clean(with_missing), (0, True))
        with patch.object(scanner, "REQUEST_DELAY", 30.0), patch.object(scanner, "MIN_REQUEST_DELAY", 20.0):
            scanner.save_pace({"delay": 30.0, "clean": 0})
            for _ in range(3):
                scanner.update_pace(*scanner.scan_was_clean(failed))
            self.assertEqual(scanner.current_delay(), 30.0)

    # ---- 2.0.6
    def test_challenge_records_the_pace_it_came_at(self):
        with patch.object(scanner, "REQUEST_DELAY", 30.0), patch.object(scanner, "MIN_REQUEST_DELAY", 20.0):
            scanner.save_pace({"delay": 22.5, "clean": 0})
            before = len(scanner._CHALLENGE_DELAYS["uk"])
            scanner.amazon_page("uk", lambda: ({"captcha": True}, ""))
            self.assertEqual(scanner._CHALLENGE_DELAYS["uk"][before:], [22.5])   # not the 30 it was reset to
            self.assertEqual(scanner.current_delay(), 30.0)

    # ---- 2.0.7
    def test_first_challenge_is_reloaded_once_before_pausing(self):
        good = ({"title": "Product", "to": "Israele", "price": "1€", "captcha": False}, "session-id=original")
        with patch.object(scanner, "fetch", side_effect=[({"captcha": True}, "session-id=bad"), good, good, good]) as fetch, \
                patch.object(scanner.time, "sleep") as sleep:
            result = scanner.scan_store(self.state, "it")
        self.assertEqual(fetch.call_count, 4)                          # captcha, reload ok, then the other two pages
        self.assertEqual([i["raw"].get("price") for i in result["items"]], ["1€", "1€", "1€"])
        self.assertEqual(result["stats"]["challenges"], 1)
        self.assertNotIn("it", scanner.load_cooldowns())               # no pause
        self.assertIn(scanner.CHALLENGE_RETRY, [c.args[0] for c in sleep.call_args_list])

    def test_paused_stores_are_scanned_again_after_the_pause(self):
        state = {"settings": {"engine": "home", "mode": "3x"}, "stores": ["it", "fr", "uk"], "products": [],
                 "cookies": {}, "schedules": {"3x": [8, 14, 20]}, "lastScanSlot": "2026-09-26 08", "scanRequest": None}
        resp = Mock(ok=True)
        resp.json.return_value = state
        scanner.PENDING.update(slot="2026-09-26 08", payload=None, tries=1, request=None)
        kept = {"uk": {"jar": "", "items": [{"product": "x", "asin": "A", "raw": {"title": "t", "price": "1"}}], "stats": {"challenges": 0, "cooldown_until": 0}}}
        scanner.FOLLOWUP.update(slot="2026-09-26 08", stores=["it", "fr"], after=scanner.time.time() - 1, kept=kept)
        sent = []
        with patch.object(scanner.requests, "get", return_value=resp), patch.object(scanner, "due_slot", return_value="2026-09-26 08"), \
                patch.object(scanner, "scan_store", return_value={"jar": "", "items": [{"product": "x", "asin": "B", "raw": {"title": "t", "price": "2"}}], "stats": {"challenges": 0, "cooldown_until": 0}}) as scan, \
                patch.object(scanner, "progress_send"), patch.object(scanner, "send_partial"), \
                patch.object(scanner, "send_ingest", side_effect=lambda p: sent.append(p) or True):
            scanner.main()
        self.assertEqual([c.args[1] for c in scan.call_args_list], ["it", "fr"])   # only the paused stores
        self.assertEqual(sorted(sent[0]["stores"]), ["fr", "it"])                   # only the stores read again
        self.assertEqual(sent[0]["slot"], "2026-09-26 08")
        self.assertEqual(scanner.FOLLOWUP["stores"], [])
        # a scan whose stores got paused plans the follow-up
        payload = {"stores": {"it": {"stats": {"cooldown_until": scanner.time.time() + 3000}}, "uk": {"stats": {"cooldown_until": 0}}}}
        scanner.plan_followup("2026-09-26 14", payload)
        self.assertEqual(scanner.FOLLOWUP["stores"], ["it"])
        self.assertEqual(scanner.FOLLOWUP["kept"], {})
        self.assertGreater(scanner.FOLLOWUP["after"], scanner.time.time() + 3000)
        scanner.FOLLOWUP.update(slot=None, stores=[], after=0.0, kept={})

    # ---- 2.1.1
    def test_a_page_waiting_in_turbo_goes_safe_after_a_challenge(self):
        with patch.object(scanner, "TURBO", True), patch.object(scanner, "TURBO_DELAY", 0.0), patch.object(scanner, "REQUEST_DELAY", 30.0), \
                patch.object(scanner, "MIN_REQUEST_DELAY", 20.0), patch.object(scanner.time, "sleep") as sleep:
            scanner._BACKOFF["on"] = False
            scanner.save_pace({"delay": 20.0, "clean": 0, "rest": 0})
            scanner._TURBO_NEXT.update({s: 0.0 for s in scanner._TURBO_NEXT})
            opened = []
            calls = [0]
            def challenge_then_wait(*a):          # while Italy's next page waits its turn, France is challenged
                calls[0] += 1
                if calls[0] == 1:
                    scanner.amazon_page("fr", lambda: ({"captcha": True}, ""))
            scanner._TURBO_NEXT["it"] = scanner.time.monotonic() + 5
            sleep.side_effect = challenge_then_wait
            scanner.amazon_page("it", lambda: opened.append("it") or ({"title": "t", "price": "1"}, ""))
            self.assertEqual(opened, ["it"])
            self.assertFalse(scanner.turbo_now())
            waits = [c.args[0] for c in sleep.call_args_list]
            self.assertTrue(any(w > 25 for w in waits), waits)   # Italy's page waited the safe gap on the safe queue
        scanner._BACKOFF["on"] = False
        scanner.save_pace({"delay": 30.0, "clean": 0, "rest": 0})

    def test_pace_saves_from_many_threads_do_not_collide(self):
        import threading
        errors = []
        def work():
            try:
                for _ in range(20):
                    scanner.slow_down_now(); scanner.update_pace(0, True); scanner.turbo_after_scan(0)
            except Exception as e:
                errors.append(e)
        threads = [threading.Thread(target=work) for _ in range(6)]
        [x.start() for x in threads]; [x.join() for x in threads]
        self.assertEqual(errors, [])
        self.assertIn("delay", scanner.load_pace())
        scanner._BACKOFF["on"] = False

    def test_partials_are_sent_one_at_a_time(self):
        import contextlib, threading
        def run(lock):
            inside, most, guard = [0], [0], threading.Lock()
            gate = threading.Event()
            def post(*a, **k):
                with guard:
                    inside[0] += 1; most[0] = max(most[0], inside[0])
                gate.wait(0.2)                       # a real, bounded overlap window (Event.wait is not patched)
                with guard:
                    inside[0] -= 1
            with patch.object(scanner.requests, "post", side_effect=post), patch.object(scanner, "_PARTIAL_LOCK", lock):
                threads = [threading.Thread(target=scanner.send_partial, args=("s", st, {"items": []})) for st in ("it", "fr", "es")]
                [x.start() for x in threads]; [x.join() for x in threads]
            return most[0]
        self.assertEqual(run(threading.Lock()), 1)                # with the lock: never two at once
        self.assertGreater(run(contextlib.nullcontext()), 1)      # the probe really detects overlap without it

    def test_a_second_challenge_pushes_a_page_that_is_already_waiting(self):
        with patch.object(scanner, "TURBO", False), patch.object(scanner.time, "sleep") as sleep:
            now = scanner.time.monotonic()
            scanner._NEXT_PAGE_AT = now + 30
            pushed = [False]
            def second_challenge(sec):
                if not pushed[0]:
                    pushed[0] = True
                    scanner._NEXT_PAGE_AT = now + 40        # another store's challenge while we wait
            sleep.side_effect = second_challenge
            scanner.amazon_page("it", lambda: ({"title": "t", "price": "1"}, ""))
            waits = [c.args[0] for c in sleep.call_args_list]
            self.assertEqual(len(waits), 2, waits)
            self.assertGreater(waits[1], 35)                # waited again, towards the later deadline
        scanner._NEXT_PAGE_AT = 0.0

    def test_turbo_rests_after_a_check_challenge_and_counts_only_scans_that_read(self):
        with patch.object(scanner, "TURBO", True), patch.object(scanner, "REQUEST_DELAY", 30.0), patch.object(scanner, "MIN_REQUEST_DELAY", 20.0):
            scanner.save_pace({"delay": 20.0, "clean": 0, "rest": 0})
            scanner._BACKOFF["on"] = False
            scanner.slow_down_now()                          # e.g. a challenge during a product check
            scanner._BACKOFF["on"] = False                   # the next scan resets the in-scan flag ...
            self.assertFalse(scanner.turbo_now())            # ... but turbo still rests
            self.assertEqual(scanner.turbo_after_scan(0, read_pages=False)["rest"], 3)   # a scan that read nothing
            self.assertEqual(scanner.turbo_after_scan(0, read_pages=True)["rest"], 2)
        scanner._BACKOFF["on"] = False
        scanner.save_pace({"delay": 30.0, "clean": 0, "rest": 0})

    # ---- 2.1.0
    def test_turbo_scans_stores_at_the_same_time(self):
        import threading
        state = {"settings": {"engine": "home", "mode": "3x"}, "stores": ["it", "fr", "es"], "products": [], "cookies": {},
                 "schedules": {"3x": [8, 14, 20]}, "lastScanSlot": "2026-09-24 14", "scanRequest": None}
        resp = Mock(ok=True)
        resp.json.return_value = state
        scanner.PENDING.update(slot=None, payload=None, tries=0, request=None)
        together = threading.Barrier(3, timeout=5)       # only passes if the three stores run at once
        def fake_scan(st, store):
            together.wait()
            return {"jar": "", "items": [{"product": "x", "asin": store, "raw": {"title": "t", "price": "1"}}], "stats": {"challenges": 0, "cooldown_until": 0}}
        sent = []
        with patch.object(scanner, "TURBO", True), patch.object(scanner, "TURBO_PARALLEL", 3), \
                patch.object(scanner.requests, "get", return_value=resp), patch.object(scanner, "due_slot", return_value="2026-09-24 20"), \
                patch.object(scanner, "scan_store", side_effect=fake_scan), patch.object(scanner, "progress_send"), \
                patch.object(scanner, "send_partial") as partial, patch.object(scanner, "send_ingest", side_effect=lambda p: sent.append(p) or True):
            scanner.main()
        self.assertEqual(sorted(c.args[1] for c in partial.call_args_list), ["es", "fr", "it"])
        self.assertEqual(list(sent[0]["stores"]), ["it", "fr", "es"])                # payload keeps the store order

    # ---- 2.1.12: the number of stores at once is learned
    def test_parallel_level_is_learned_from_the_scans(self):
        with patch.object(scanner, "TURBO", True), patch.object(scanner, "TURBO_PARALLEL", 3):
            scanner.save_pace({"delay": 30.0, "clean": 0, "rest": 0})
            self.assertEqual(scanner.turbo_parallel(), 3)                       # starts at the configured number
            # three at once: 30 s to load a page, 10.4 s a page overall -> choked, try two
            self.assertEqual(scanner.tune_parallel(3, 375, 3900, 375 * 30.0), 2)
            self.assertEqual(scanner.turbo_parallel(), 2)
            # two at once: still choked (14 s a page to load) -> try one
            self.assertEqual(scanner.tune_parallel(2, 375, 2800, 375 * 14.0), 1)
            # one at a time: 6 s a page overall - the fastest; two and three are known and slower: stays
            self.assertEqual(scanner.tune_parallel(1, 375, 2250, 375 * 3.9), 1)
            self.assertEqual(scanner.tune_parallel(1, 375, 2250, 375 * 3.9), 1)
            self.assertEqual(scanner.load_pace()["perf"]["3"]["s"], 10.4)
            # a short scan teaches nothing
            self.assertIsNone(scanner.tune_parallel(1, 20, 600, 20 * 25.0))
            self.assertEqual(scanner.turbo_parallel(), 1)

    def test_parallel_goes_back_up_when_measurements_expire_and_pages_are_light(self):
        with patch.object(scanner, "TURBO", True), patch.object(scanner, "TURBO_PARALLEL", 3):
            old = scanner.time.time() - 8 * 86400
            scanner.save_pace({"delay": 30.0, "clean": 0, "rest": 0, "par": 1, "perf": {"2": {"s": 9.0, "t": old}, "3": {"s": 10.4, "t": old}}})
            self.assertEqual(scanner.tune_parallel(1, 375, 2250, 375 * 3.9), 2)   # the old numbers are forgotten: try two again
            self.assertEqual(scanner.tune_parallel(2, 375, 1300, 375 * 5.0), 3)   # light: try three
            self.assertEqual(scanner.tune_parallel(3, 375, 1000, 375 * 7.0), 3)   # three is the fastest: stays
            self.assertNotIn("par", [])                                           # (no exception on odd files)
            scanner.save_pace({"delay": 30.0, "clean": 0, "rest": 0, "par": "x", "perf": "bad"})
            self.assertEqual(scanner.turbo_parallel(), 3)

    def test_a_store_never_gets_pages_closer_than_the_minimum_interval(self):
        clock = [1000.0]
        with patch.object(scanner, "TURBO", True), patch.object(scanner, "TURBO_DELAY", 0.0), \
                patch.object(scanner.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(scanner.time, "sleep", side_effect=lambda x: clock.__setitem__(0, clock[0] + x)) as sleep:
            scanner._BACKOFF["on"] = False
            scanner.save_pace({"delay": 30.0, "clean": 0, "rest": 0})
            scanner._TURBO_NEXT.update({s: 0.0 for s in scanner._TURBO_NEXT})
            def page():
                clock[0] += 3.9                       # a page that loads in 3.9 s
                return {"title": "t", "price": "1"}, ""
            scanner.amazon_page("it", page)
            scanner.amazon_page("it", page)
            self.assertEqual(sleep.call_count, 1)
            self.assertGreaterEqual(sleep.call_args.args[0], 2.0)       # 6 s between the starts: waits ~2.1 s more
            self.assertLess(sleep.call_args.args[0], 3.2)

    def test_cpu_share_separates_the_scanner_from_everything_else(self):
        # 4 CPUs, 10 s: 4000 ticks; 3000 busy; the scanner used 12 s of CPU = 1200 ticks
        a = {"total": 10000, "idle": 5000, "ours_us": 0}
        b = {"total": 14000, "idle": 6000, "ours_us": 12_000_000}
        with patch.object(scanner.os, "sysconf", return_value=100, create=True):
            self.assertEqual(scanner.cpu_share(a, b), {"busy": 75, "ours": 30, "others": 45})
        self.assertEqual(scanner.cpu_share({}, b), {})
        self.assertEqual(scanner.cpu_share({"total": 1, "idle": 1}, {"total": 1, "idle": 1}), {})
        self.assertEqual(scanner.cpu_share({"total": 0, "idle": 0}, {"total": 100, "idle": 40}), {"busy": 60})
        self.assertIsInstance(scanner.cpu_snapshot(), dict)        # never fails (Windows test machine: empty)
        # the idle window: the previous loop's snapshot against this one
        scanner.CPU_IDLE.update(snap=None, at=0.0, share=None)
        with patch.object(scanner, "cpu_snapshot", side_effect=[a, b]), patch.object(scanner.os, "sysconf", return_value=100, create=True):
            scanner.note_idle_cpu(); scanner.note_idle_cpu()
        self.assertEqual(scanner.CPU_IDLE["share"], {"busy": 75, "ours": 30, "others": 45})

    def test_host_info_never_fails(self):
        info = scanner.host_info()
        self.assertIn("cpus", info)
        scanner._HOST_PEAK.clear()
        with patch.object(scanner, "host_info", side_effect=[{"mem_avail_mb": 900, "load1": 1.0}, {"mem_avail_mb": 300, "load1": 4.5}, {"mem_avail_mb": 700, "load1": 2.0}]):
            scanner.host_sample(); scanner.host_sample(); scanner.host_sample()
        self.assertEqual(scanner._HOST_PEAK, {"mem_avail_mb": 300, "load1": 4.5})

    def test_turbo_paces_each_store_on_its_own(self):
        with patch.object(scanner, "TURBO", True), patch.object(scanner, "TURBO_DELAY", 5.0), patch.object(scanner.time, "sleep") as sleep:
            scanner._BACKOFF["on"] = False
            scanner.save_pace({"delay": 30.0, "clean": 0, "rest": 0})
            scanner._TURBO_NEXT.update({s: 0.0 for s in scanner._TURBO_NEXT})
            ok = lambda: ({"title": "t", "price": "1"}, "")
            scanner.amazon_page("it", ok)
            scanner.amazon_page("fr", ok)                    # another store: doesn't wait for Italy's gap
            self.assertEqual(sleep.call_count, 0)
            scanner.amazon_page("it", ok)                    # the same store: waits its own gap
            self.assertEqual(sleep.call_count, 1)
            self.assertGreater(sleep.call_args.args[0], 3.0)

    def test_a_challenge_in_turbo_falls_back_and_turbo_rests(self):
        with patch.object(scanner, "TURBO", True), patch.object(scanner, "TURBO_DELAY", 0.0), \
                patch.object(scanner, "REQUEST_DELAY", 30.0), patch.object(scanner, "MIN_REQUEST_DELAY", 20.0):
            scanner._BACKOFF["on"] = False
            scanner.save_pace({"delay": 20.0, "clean": 0, "rest": 0})
            self.assertTrue(scanner.turbo_now())
            scanner.amazon_page("de", lambda: ({"captcha": True}, ""))
            self.assertFalse(scanner.turbo_now())                         # the rest of this scan: the safe path
            self.assertEqual(scanner.current_delay(), 30.0)                # at the safe pace
            self.assertEqual(scanner._CHALLENGE_DELAYS["de"][-1], 0.0)     # the challenge came at the turbo pace
            self.assertEqual(scanner.turbo_after_scan(1)["rest"], 3)       # turbo rests for three scans
            scanner._BACKOFF["on"] = False                                 # next scan
            for left in (2, 1, 0):
                self.assertFalse(scanner.turbo_now())
                self.assertEqual(scanner.turbo_after_scan(0)["rest"], left)
            self.assertTrue(scanner.turbo_now())                           # and tries again
        scanner.save_pace({"delay": 30.0, "clean": 0, "rest": 0})

    # ---- 2.0.12
    def test_missing_pages_do_not_abort_the_store(self):
        missing = ({"status": "error: product page missing"}, "session-id=original")
        good = ({"title": "Product", "to": "Israele", "price": "1€", "captcha": False}, "session-id=original")
        with patch.object(scanner, "fetch", side_effect=[missing, missing, good]) as fetch:
            result = scanner.scan_store(self.state, "it")
        self.assertEqual(fetch.call_count, 3)                                       # the third page was still read
        self.assertEqual([i["raw"].get("status") for i in result["items"]], ["error: product page missing", "error: product page missing", None])

    # ---- 2.0.10
    def test_image_from_the_page_image_list_when_the_main_image_has_no_hires(self):
        html = ('<title>Product</title><span id="productTitle">Product</span><img id="landingImage" src="data:image/gif;base64,R0lGOD">'
                '<script>var data = {"colorImages":{"initial":[{"hiRes":"https://m.media-amazon.com/images/I/81x._AC_SL1500_.jpg","large":"https://m.media-amazon.com/images/I/81x.jpg"}]}};</script>')
        self.assertEqual(scanner.parse(html)["image"], "https://m.media-amazon.com/images/I/81x._AC_SL1500_.jpg")
        self.assertEqual(scanner.parse('<title>P</title><img id="landingImage" data-old-hires="https://m.media-amazon.com/images/I/a.jpg">')["image"],
                         "https://m.media-amazon.com/images/I/a.jpg")
        self.assertEqual(scanner.parse('<title>P</title><img id="landingImage" src="data:image/gif;base64,R0">')["image"], "")

    # ---- 2.0.9
    def test_home_page_goes_through_the_paced_queue_and_its_challenge_pauses_the_store(self):
        import types
        calls = []

        class FakeBrowser:
            def __init__(self, *a):
                self.warm = True

            def needs_warm_up(self):
                return self.warm

            def warm_up(self, parse):
                calls.append("home")
                self.warm = False
                return {"captcha": True, "title": ""}

            def fetch(self, asin, parse, jar, query=""):
                calls.append("product")
                return {"title": "Product", "to": "Israele", "price": "1€", "captcha": False}, jar

            def close(self):
                pass
        fake = types.ModuleType("browser_client")
        fake.BrowserClient = FakeBrowser
        with patch.dict(scanner.sys.modules, {"browser_client": fake}), patch.object(scanner, "TRANSPORT", "browser"), \
                patch.object(scanner.time, "sleep") as sleep:
            result = scanner.scan_store(self.state, "it")
        self.assertEqual(calls, ["home", "home"])                       # home, reload once, no product page
        self.assertEqual(result["stats"]["requested_pages"], 2)
        self.assertEqual(result["stats"]["challenges"], 2)
        self.assertGreaterEqual(result["stats"]["wait_seconds"], scanner.CHALLENGE_RETRY)   # the wait is accounted
        self.assertTrue(all(i["raw"]["status"] == "blocked (store cooldown)" for i in result["items"]))
        self.assertGreater(scanner.load_cooldowns()["it"], scanner.time.time())
        self.assertIn(scanner.CHALLENGE_RETRY, [c.args[0] for c in sleep.call_args_list])

    # ---- 2.1.18
    def test_a_store_that_lost_israel_restarts_its_session_once_and_reads_again(self):
        import types
        calls = []

        class FakeBrowser:
            def __init__(self, *a):
                self.israel = False

            def needs_warm_up(self):
                return False

            def reset_session(self, jar):
                calls.append(("reset", jar))
                self.israel = True

            def fetch(self, asin, parse, jar, query=""):
                calls.append(asin)
                return {"title": "Product", "to": "Israele" if self.israel else "Netherlands", "price": "1€", "captcha": False}, jar

            def close(self):
                pass
        fake = types.ModuleType("browser_client")
        fake.BrowserClient = FakeBrowser
        with patch.dict(scanner.sys.modules, {"browser_client": fake}), patch.object(scanner, "TRANSPORT", "browser"):
            result = scanner.scan_store(self.state, "it")
        resets = [c for c in calls if isinstance(c, tuple)]
        self.assertEqual(len(resets), 1)
        self.assertIn("session-id=original", resets[0][1])               # the tracker's cookies
        self.assertEqual(calls[:3], ["B000000001", resets[0], "B000000001"])  # the page is read again
        self.assertTrue(all(i["raw"]["to"] == "Israele" for i in result["items"]))

    # ---- 2.1.19
    def test_a_store_that_lost_israel_chooses_israel_in_the_page_first(self):
        import types
        calls = []

        class FakeBrowser:
            def __init__(self, *a):
                self.israel = False

            def needs_warm_up(self):
                return False

            def choose_israel(self):
                calls.append("choose")
                self.israel = True
                return True

            def reset_session(self, jar):
                calls.append("reset")

            def fetch(self, asin, parse, jar, query=""):
                calls.append(asin)
                return {"title": "Product", "to": "Israël" if self.israel else "États-Unis", "price": "1€", "captcha": False}, jar

            def close(self):
                pass
        fake = types.ModuleType("browser_client")
        fake.BrowserClient = FakeBrowser
        with patch.dict(scanner.sys.modules, {"browser_client": fake}), patch.object(scanner, "TRANSPORT", "browser"):
            result = scanner.scan_store(self.state, "it")
        self.assertEqual(calls[:3], ["B000000001", "choose", "B000000001"])
        self.assertNotIn("reset", calls)                                   # the session is kept
        self.assertTrue(all(i["raw"]["to"] == "Israël" for i in result["items"]))

    def test_regain_israel_falls_back_to_the_tracker_cookies_then_chooses_again(self):
        calls, pages = [], iter(["États-Unis", "Israël"])

        class B:
            def choose_israel(self):
                calls.append("choose")
                return len(calls) > 1                       # the first try finds no list; the one after the reset works

            def reset_session(self, jar):
                calls.append("reset " + jar)
        raw, jar = scanner.regain_israel(B(), lambda: ({"title": "P", "to": next(pages)}, "j"), "session-id=x")
        self.assertEqual(calls, ["choose", "reset session-id=x", "choose"])
        self.assertEqual(raw["to"], "Israël")

    def test_foreign_delivery_is_a_real_page_elsewhere_only(self):
        self.assertTrue(scanner.foreign_delivery({"title": "P", "to": "Netherlands"}))
        self.assertFalse(scanner.foreign_delivery({"title": "P", "to": "Israël"}))
        self.assertFalse(scanner.foreign_delivery({"title": "", "to": "Netherlands"}))
        self.assertFalse(scanner.foreign_delivery({"title": "P", "to": ""}))
        self.assertFalse(scanner.foreign_delivery({"title": "P", "to": "Netherlands", "captcha": True}))

    # ---- 2.1.20
    @staticmethod
    def page(shown, parent="B0PARENT01", to="Israel", extra=""):
        """The parts of a real product page that name its ASIN (the canonical link names the parent)."""
        return (f'<title>Glasses</title><link rel="canonical" href="https://www.amazon.co.uk/Glasses/dp/{parent}">'
                f'<span id="glow-ingress-line2">{to}</span>'
                f'<div id="title_feature_div" data-csa-c-asin="{shown}"><span id="productTitle">Glasses 100 ml</span></div>'
                f'<div id="averageCustomerReviews" data-asin="{shown}"></div>'
                f'<div id="corePrice_feature_div"><span class="a-offscreen">£12.42</span></div>'
                f'<form id="addToCart"><input type="hidden" id="ASIN" name="ASIN" value="{shown}"></form>'
                f'<script>var d = {{"currentAsin" : "{shown}", "parentAsin" : "{parent}", "landingAsin" : "{parent}"}};</script>{extra}')

    def read(self, html, asin="B0D2J67FVK"):
        with patch.object(scanner, "fetch", return_value=(scanner.parse(html), "session-id=new")):
            return scanner.read_product(None, None, "uk", asin, "session-id=old")

    def test_page_names_its_asin(self):
        raw = scanner.parse(self.page("B0DNTT1GT1"))
        self.assertEqual((raw["pageAsins"], raw["parentAsin"]), (["B0DNTT1GT1"], "B0PARENT01"))
        for part in ('<input id="ASIN" value="B0DNTT1GT1">', '<div id="title_feature_div" data-csa-c-asin="B0DNTT1GT1"></div>',
                     '<div id="averageCustomerReviews" data-asin="B0DNTT1GT1"></div>', '<script>{"currentAsin":"B0DNTT1GT1"}</script>'):
            self.assertEqual(scanner.parse(part)["pageAsins"], ["B0DNTT1GT1"], part)       # each one alone is enough
        self.assertEqual(scanner.parse('<link rel="canonical" href="https://www.amazon.it/dp/B0DNTT1GT1">')["pageAsins"], [])

    def test_a_sibling_variations_page_is_not_listed(self):
        raw, jar = self.read(self.page("B0DNTT1GT1"))
        self.assertEqual(raw["status"], "not listed")
        self.assertNotIn("price", raw)
        self.assertNotIn("image", raw)
        self.assertEqual(jar, "session-id=new")

    def test_the_requested_page_and_pages_that_name_no_asin_stay_as_they_are(self):
        for html, asin in ((self.page("B0D2J67FVK"), "B0D2J67FVK"), (GOOD, "B0D2J67FVK"),
                           (self.page("B0DNTT1GT1"), "B0PARENT01"),                        # the family's parent was requested
                           (self.page("B0DNTT1GT1", to="Netherlands"), "B0D2J67FVK")):     # lost location: temporary
            raw, _ = self.read(html, asin)
            self.assertNotIn("status", raw)
            self.assertEqual(raw, scanner.parse(html))
        challenge = self.page("B0DNTT1GT1", extra='<input id="captchacharacters">')
        raw, _ = self.read(challenge)
        self.assertTrue(raw["captcha"])
        self.assertNotIn("status", raw)

    def test_scan_reports_a_sibling_page_as_a_clean_result_and_reads_no_amazon_offer(self):
        pages = {"B000000001": self.page("B000000009", extra='<div id="buybox">Sold by Shop</div>')}

        def fetch(session, store, asin, jar, query=""):
            self.assertEqual(query, "")                                    # no extra ?smid= page for a sibling
            return scanner.parse(pages.get(asin, self.page(asin))), jar
        with patch.object(scanner, "fetch", side_effect=fetch):
            result = scanner.scan_store(self.state, "it")
        self.assertEqual([i["raw"].get("status") for i in result["items"]], ["not listed", None, None])
        self.assertEqual(scanner.scan_was_clean({"it": result}), (0, True))

    def test_product_check_does_not_take_a_sibling(self):
        job = {"id": "1", "asin": "B0D2J67FVK", "cookies": {}}
        with patch.object(scanner, "fetch", return_value=(scanner.parse(self.page("B0DNTT1GT1")), "")):
            self.assertEqual(scanner.check_store(job, "uk", ""), {"asin": None, "via": None, "raw": {"status": "not listed"}})

    def test_undelivered_followup_is_resent_even_when_the_slot_counts_as_scanned(self):
        state = {"settings": {"engine": "home", "mode": "3x"}, "stores": ["it"], "products": [], "cookies": {},
                 "schedules": {"3x": [8, 14, 20]}, "lastScanSlot": "2026-09-26 08", "scanRequest": None}
        resp = Mock(ok=True)
        resp.json.return_value = state
        payload = {"slot": "2026-09-26 08", "stores": {}}
        scanner.PENDING.update(slot="2026-09-26 08", payload=payload, tries=1, request=None)
        scanner.FOLLOWUP.update(slot=None, stores=[], after=0.0, kept={})
        with patch.object(scanner.requests, "get", return_value=resp), patch.object(scanner, "due_slot", return_value="2026-09-26 08"), \
                patch.object(scanner, "scan_store") as scan, patch.object(scanner, "send_ingest", return_value=True) as send:
            scanner.main()
        send.assert_called_once_with(payload)
        scan.assert_not_called()
        self.assertIsNone(scanner.PENDING["payload"])

    def test_partial_scan_never_counts_as_clean(self):
        with patch.object(scanner, "REQUEST_DELAY", 30.0), patch.object(scanner, "MIN_REQUEST_DELAY", 20.0):
            scanner.save_pace({"delay": 30.0, "clean": 2})
            state = {"stores": ["it"], "products": [], "cookies": {}}
            scanner.FOLLOWUP.update(slot="s", stores=["it"], after=0.0, kept={})
            with patch.object(scanner, "scan_store", return_value={"jar": "", "items": [{"product": "x", "asin": "A", "raw": {"title": "t", "price": "1"}}], "stats": {"challenges": 0, "cooldown_until": 0}}), \
                    patch.object(scanner, "progress_send"), patch.object(scanner, "send_partial"), patch.object(scanner, "send_ingest", return_value=True):
                scanner.run_followup(state, "s")
            self.assertEqual({k: scanner.load_pace()[k] for k in ("delay", "clean", "rest")}, {"delay": 30.0, "clean": 2, "rest": 0})    # unchanged: not a full clean scan


if __name__ == "__main__":
    unittest.main()
