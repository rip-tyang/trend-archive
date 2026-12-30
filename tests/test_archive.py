import json
import os
import sys
import unittest
from datetime import date, datetime
from unittest.mock import MagicMock, patch

from apis import (
    BaseApi,
    BilibiliApi,
    GithubAPI,
    YahooFinanceAPI,
    HuggingFaceAPI,
    HuggingFacePapersAPI,
    CoinGeckoAPI,
    CryptoFearGreedAPI,
    WeiboAPI,
    ZhihuAPI,
    SteamAPI,
    WikipediaAPI,
    GoogleTrendsAPI,
    BaiduAPI,
    PolymarketAPI,
    AppleChartsAPI,
)
import api as legacy_api
import backfill
import save_raw

HISTORICAL_APIS = [BilibiliApi, GithubAPI, YahooFinanceAPI, HuggingFaceAPI]
ALL_APIS = [
    BilibiliApi,
    GithubAPI,
    YahooFinanceAPI,
    HuggingFaceAPI,
    HuggingFacePapersAPI,
    CoinGeckoAPI,
    CryptoFearGreedAPI,
    WeiboAPI,
    ZhihuAPI,
    SteamAPI,
    WikipediaAPI,
    GoogleTrendsAPI,
    BaiduAPI,
    PolymarketAPI,
    AppleChartsAPI,
]
# APIs that archive one snapshot per run date via _archive_for_date (Wikipedia backfills by data date instead)
SNAPSHOT_APIS = [a for a in ALL_APIS if a is not WikipediaAPI]


class TestBackwardCompatibility(unittest.TestCase):
    def test_legacy_api_module_exports(self):
        for api_cls in ALL_APIS:
            self.assertIs(getattr(legacy_api, api_cls.__name__), api_cls)
        self.assertIs(legacy_api.BaseApi, BaseApi)


class TestDateFormatting(unittest.TestCase):
    def test_format_date_none(self):
        today_str = date.today().isoformat()
        self.assertEqual(BaseApi.format_date(None), today_str)

    def test_format_date_date_obj(self):
        d = date(2026, 9, 30)
        self.assertEqual(BaseApi.format_date(d), "2026-09-30")

    def test_format_date_datetime_obj(self):
        dt = datetime(2026, 9, 30, 15, 30)
        self.assertEqual(BaseApi.format_date(dt), "2026-09-30")

    def test_format_date_str(self):
        self.assertEqual(BaseApi.format_date("2026-09-30"), "2026-09-30")


class TestIdempotency(unittest.TestCase):
    def test_has_data_existing_date(self):
        # 2026-09-30 is already archived for historical APIs
        for api_cls in HISTORICAL_APIS:
            self.assertTrue(
                api_cls.has_data("2026-09-30"),
                f"{api_cls.LOC} should have data for 2026-09-30",
            )

    def test_has_data_nonexistent_date(self):
        for api_cls in ALL_APIS:
            self.assertFalse(
                api_cls.has_data("1990-01-01"),
                f"{api_cls.LOC} should not have data for 1990-01-01",
            )

    def test_has_data_partial_files(self):
        class DummyApi(BaseApi):
            LOC = "Dummy"
            EXPECTED_FILES = ["a.json", "b.json", "README.md"]

        with patch("apis.base.path.exists") as mock_exists:
            # Case 1: directory doesn't exist
            mock_exists.return_value = False
            self.assertFalse(DummyApi.has_data("2026-01-01"))

            # Case 2: dir exists, but one file missing
            def side_effect(p):
                return not p.endswith("b.json")

            mock_exists.side_effect = side_effect
            self.assertFalse(DummyApi.has_data("2026-01-01"))

            # Case 3: all exist
            mock_exists.side_effect = None
            mock_exists.return_value = True
            self.assertTrue(DummyApi.has_data("2026-01-01"))

    def test_archive_for_date_skips_fetch_when_data_exists(self):
        for api_cls in HISTORICAL_APIS:
            with patch.object(api_cls, "_archive_for_date") as mock_archive:
                api_cls.archive_for_date("2026-09-30")
                mock_archive.assert_not_called()

    def test_archive_for_date_fetches_when_forced(self):
        for api_cls in SNAPSHOT_APIS:
            with patch.object(api_cls, "_archive_for_date") as mock_archive:
                api_cls.archive_for_date("2026-09-30", force=True)
                mock_archive.assert_called_once()

    def test_archive_for_date_fetches_when_no_data(self):
        for api_cls in SNAPSHOT_APIS:
            with patch.object(api_cls, "has_data", return_value=False), patch.object(
                api_cls, "_archive_for_date"
            ) as mock_archive:
                api_cls.archive_for_date("2099-01-01")
                mock_archive.assert_called_once()


class TestErrorIsolation(unittest.TestCase):
    def test_one_failure_does_not_halt_others(self):
        executed = []

        def make_archive_fn(dest_name, should_fail=False):
            def fn(target_date=None, force=False):
                executed.append(dest_name)
                if should_fail:
                    raise RuntimeError(f"{dest_name} network error")
            return fn

        patches = []
        for api_cls in save_raw.APIS:
            dest_name = getattr(api_cls, 'LOC', api_cls.__name__)
            should_fail = (dest_name == "Github")
            p = patch.object(api_cls, "archive_for_date", side_effect=make_archive_fn(dest_name, should_fail=should_fail))
            patches.append(p)
            p.start()

        try:
            with patch("save_raw.time.sleep") as mock_sleep:
                failed = save_raw.save_raw_for_date("2099-01-01")
            # every destination runs once, then the failed one is retried once after a pause
            self.assertEqual(len(executed), len(save_raw.APIS) + 1)
            self.assertEqual(executed[-1], "Github")
            mock_sleep.assert_called_once_with(save_raw.RETRY_PASS_DELAY_SECONDS)
            self.assertEqual(failed, ["Github"])
        finally:
            for p in patches:
                p.stop()

    def test_failed_destination_recovers_on_retry_pass(self):
        attempts = []

        def flaky(target_date=None, force=False):
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("504")

        patches = [patch.object(api_cls, "archive_for_date") for api_cls in save_raw.APIS
                   if api_cls is not save_raw.APIS[0]]
        patches.append(patch.object(save_raw.APIS[0], "archive_for_date", side_effect=flaky))
        for p in patches:
            p.start()
        try:
            with patch("save_raw.time.sleep"):
                failed = save_raw.save_raw_for_date("2099-01-01")
            self.assertEqual(failed, [])
            self.assertEqual(len(attempts), 2)
        finally:
            for p in patches:
                p.stop()

    def test_all_succeed_without_retry_pass(self):
        patches = [patch.object(api_cls, "archive_for_date") for api_cls in save_raw.APIS]
        for p in patches:
            p.start()
        try:
            with patch("save_raw.time.sleep") as mock_sleep:
                failed = save_raw.save_raw_for_date("2099-01-01")
            self.assertEqual(failed, [])
            mock_sleep.assert_not_called()
        finally:
            for p in patches:
                p.stop()

    def test_all_succeed(self):
        patches = [patch.object(api_cls, "archive_for_date") for api_cls in save_raw.APIS]
        for p in patches:
            p.start()
        try:
            failed = save_raw.save_raw_for_date("2099-01-01")
            self.assertEqual(failed, [])
        finally:
            for p in patches:
                p.stop()

    def test_main_exit_code_zero_on_success(self):
        with patch("save_raw.save_raw_for_date", return_value=[]), \
             patch("sys.argv", ["save_raw.py", "2026-09-30"]):
            save_raw.main()

    def test_main_exit_code_one_on_failure(self):
        with patch("save_raw.save_raw_for_date", return_value=["Github"]):
            with self.assertRaises(SystemExit) as cm:
                save_raw.main()
            self.assertEqual(cm.exception.code, 1)


class TestNewApisStructure(unittest.TestCase):
    def test_huggingface_papers_structure(self):
        self.assertEqual(HuggingFacePapersAPI.LOC, "HuggingFacePapers")
        self.assertEqual(HuggingFacePapersAPI.EXPECTED_FILES, ["papers.json", "README.md"])

    def test_coingecko_structure(self):
        self.assertEqual(CoinGeckoAPI.LOC, "CoinGecko")
        self.assertEqual(CoinGeckoAPI.EXPECTED_FILES, ["trending.json", "README.md"])

    def test_crypto_fear_greed_structure(self):
        self.assertEqual(CryptoFearGreedAPI.LOC, "CryptoFearGreed")
        self.assertEqual(CryptoFearGreedAPI.EXPECTED_FILES, ["fng.json", "README.md"])

    def test_weibo_structure(self):
        self.assertEqual(WeiboAPI.LOC, "Weibo")
        self.assertEqual(WeiboAPI.EXPECTED_FILES, ["hot_search.json", "README.md"])

    def test_zhihu_structure(self):
        self.assertEqual(ZhihuAPI.LOC, "Zhihu")
        self.assertEqual(ZhihuAPI.EXPECTED_FILES, ["hot_list.json", "README.md"])

    def test_steam_structure(self):
        self.assertEqual(SteamAPI.LOC, "Steam")
        self.assertEqual(SteamAPI.EXPECTED_FILES, ["most_played.json", "top_sellers.json", "README.md"])

    def test_wikipedia_structure(self):
        self.assertEqual(WikipediaAPI.LOC, "Wikipedia")
        self.assertEqual(WikipediaAPI.EXPECTED_FILES, ["top_pageviews.json", "README.md"])

    def test_wikipedia_backfills_by_data_date(self):
        # Run on 10-18: 10-17 and 10-16 not published yet, 10-15 published, 10-14 already archived
        published = {"2026/10/15"}
        archived = {"2026-10-14"}

        def fake_get_json(url, headers=None):
            if url[-10:] in published:
                return {"items": [{"articles": [{"article": "Main_Page", "views": 1, "rank": 1}]}]}
            raise ValueError("Status code: 404\n Content: not found")

        def fake_has_data(day):
            return WikipediaAPI.format_date(day) in archived

        with patch.object(WikipediaAPI, "_get_json", side_effect=fake_get_json), \
             patch.object(WikipediaAPI, "has_data", side_effect=fake_has_data), \
             patch("apis.wikipedia.write_raw_data") as mock_write, \
             patch.object(WikipediaAPI, "_write_md_for_date"):
            WikipediaAPI.archive_for_date("2026-10-18")
        written = [os.path.basename(os.path.dirname(c.args[1])) for c in mock_write.call_args_list]
        self.assertEqual(written, ["2026-10-15"])

    def test_wikipedia_raises_when_window_empty(self):
        with patch.object(WikipediaAPI, "_get_json", side_effect=ValueError("Status code: 404")), \
             patch.object(WikipediaAPI, "has_data", return_value=False):
            with self.assertRaises(ValueError):
                WikipediaAPI.archive_for_date("2026-10-18")

    def test_wikipedia_non_404_errors_propagate(self):
        with patch.object(WikipediaAPI, "_get_json", side_effect=ValueError("Status code: 500")), \
             patch.object(WikipediaAPI, "has_data", return_value=False):
            with self.assertRaisesRegex(ValueError, "500"):
                WikipediaAPI.archive_for_date("2026-10-18")

    def test_google_trends_structure(self):
        self.assertEqual(GoogleTrendsAPI.LOC, "GoogleTrends")
        self.assertEqual(GoogleTrendsAPI.EXPECTED_FILES, ["daily_searches.json", "README.md"])

    def test_baidu_structure(self):
        self.assertEqual(BaiduAPI.LOC, "Baidu")
        self.assertEqual(BaiduAPI.EXPECTED_FILES, ["hot_search.json", "README.md"])

    def test_polymarket_structure(self):
        self.assertEqual(PolymarketAPI.LOC, "Polymarket")
        self.assertEqual(PolymarketAPI.EXPECTED_FILES, ["top_events.json", "README.md"])

    def test_apple_charts_structure(self):
        self.assertEqual(AppleChartsAPI.LOC, "AppleCharts")
        self.assertEqual(AppleChartsAPI.EXPECTED_FILES[-1], "README.md")
        self.assertIn("top_free_apps.json", AppleChartsAPI.EXPECTED_FILES)
        self.assertIn("top_songs.json", AppleChartsAPI.EXPECTED_FILES)

    def test_polymarket_parse_event(self):
        raw = {
            "id": "1", "slug": "s", "title": "T", "volume24hr": 10, "volume": 20,
            "tags": [{"label": "Politics"}],
            "markets": [{"question": "Q", "outcomes": '["Yes", "No"]', "outcomePrices": '["0.7", "0.3"]'}],
        }
        e = PolymarketAPI._parse_event(raw)
        self.assertEqual(e["tags"], ["Politics"])
        self.assertEqual(e["markets"][0]["outcomes"], ["Yes", "No"])
        self.assertEqual(e["markets"][0]["outcomePrices"], [0.7, 0.3])
        self.assertEqual(PolymarketAPI._leading(e), "Yes (70%)")



class TestRequestRetries(unittest.TestCase):
    @staticmethod
    def _response(status, text=""):
        res = MagicMock()
        res.status_code = status
        res.text = text
        res.headers = {}
        return res

    def test_retries_transient_status_then_succeeds(self):
        responses = [self._response(504), self._response(200, "ok")]
        with patch("apis.base.requests.get", side_effect=responses) as mock_get, \
             patch("apis.base.time.sleep") as mock_sleep:
            self.assertEqual(BaseApi._get("https://example.com"), "ok")
        self.assertEqual(mock_get.call_count, 2)
        mock_sleep.assert_called_once()

    def test_retries_timeout_then_succeeds(self):
        import requests
        side_effect = [requests.exceptions.Timeout(), self._response(200, "ok")]
        with patch("apis.base.requests.get", side_effect=side_effect), patch("apis.base.time.sleep"):
            self.assertEqual(BaseApi._get("https://example.com"), "ok")

    def test_gives_up_after_max_attempts(self):
        with patch("apis.base.requests.get", return_value=self._response(504)) as mock_get, \
             patch("apis.base.time.sleep"):
            with self.assertRaisesRegex(ValueError, "Status code: 504"):
                BaseApi._get("https://example.com")
        self.assertEqual(mock_get.call_count, BaseApi.MAX_ATTEMPTS)

    def test_rate_limit_honors_retry_after(self):
        limited = self._response(429)
        limited.headers = {"Retry-After": "12"}
        with patch("apis.base.requests.get", side_effect=[limited, self._response(200, "ok")]), \
             patch("apis.base.time.sleep") as mock_sleep:
            self.assertEqual(BaseApi._get("https://example.com"), "ok")
        mock_sleep.assert_called_once_with(12.0)

    def test_retry_after_is_capped(self):
        limited = self._response(429)
        limited.headers = {"Retry-After": "3600"}
        with patch("apis.base.requests.get", side_effect=[limited, self._response(200, "ok")]), \
             patch("apis.base.time.sleep") as mock_sleep:
            BaseApi._get("https://example.com")
        mock_sleep.assert_called_once_with(BaseApi.MAX_RETRY_AFTER_SECONDS)

    def test_rate_limit_without_retry_after_uses_backoff(self):
        limited = self._response(429)
        limited.headers = {}
        with patch("apis.base.requests.get", side_effect=[limited, self._response(200, "ok")]), \
             patch("apis.base.time.sleep") as mock_sleep:
            BaseApi._get("https://example.com")
        mock_sleep.assert_called_once_with(BaseApi.RETRY_BACKOFF_SECONDS)

    def test_does_not_retry_client_errors(self):
        with patch("apis.base.requests.get", return_value=self._response(404)) as mock_get, \
             patch("apis.base.time.sleep") as mock_sleep:
            with self.assertRaisesRegex(ValueError, "Status code: 404"):
                BaseApi._get("https://example.com")
        self.assertEqual(mock_get.call_count, 1)
        mock_sleep.assert_not_called()


class TestAppleChartsPartialFailure(unittest.TestCase):
    def test_saves_successful_feeds_and_reports_failures(self):
        def fake_get_feed(feed):
            if "top-paid" in feed and "apps" in feed:
                raise ValueError("Status code: 504")
            return [{"rank": 1}]

        with patch.object(AppleChartsAPI, "get_feed", side_effect=fake_get_feed), \
             patch("apis.apple_charts.write_raw_data") as mock_write, \
             patch("apis.apple_charts.time.sleep"), \
             patch.object(AppleChartsAPI, "_write_md_for_date") as mock_md:
            with self.assertRaisesRegex(ValueError, "top_paid_apps"):
                AppleChartsAPI._archive_for_date("archive/AppleCharts/2099-01-01")
        written = sorted(os.path.basename(c.args[1]) for c in mock_write.call_args_list)
        self.assertEqual(len(written), len(AppleChartsAPI.FEEDS) - 1)
        self.assertNotIn("top_paid_apps.json", written)
        mock_md.assert_not_called()

    def test_rerun_of_partial_day_fetches_only_missing_feeds(self):
        loc = "archive/AppleCharts/2099-01-01"
        saved = {os.path.join(loc, f"{name}.json") for name in AppleChartsAPI.FEEDS if name != "top_songs"}

        with patch("apis.apple_charts.path.exists", side_effect=lambda p: p in saved), \
             patch("apis.apple_charts.read_json", return_value=[{"rank": 1}]), \
             patch.object(AppleChartsAPI, "get_feed", return_value=[{"rank": 1}]) as mock_get_feed, \
             patch("apis.apple_charts.write_raw_data") as mock_write, \
             patch("apis.apple_charts.time.sleep"), \
             patch.object(AppleChartsAPI, "_write_md_for_date") as mock_md:
            AppleChartsAPI._archive_for_date(loc)
        mock_get_feed.assert_called_once_with(AppleChartsAPI.FEEDS["top_songs"][1])
        self.assertEqual(mock_write.call_args_list[0].args[1], os.path.join(loc, "top_songs.json"))
        mock_md.assert_called_once()

    def test_complete_day_refetches_all_feeds_when_forced(self):
        with patch("apis.apple_charts.path.exists", return_value=True), \
             patch.object(AppleChartsAPI, "get_feed", return_value=[{"rank": 1}]) as mock_get_feed, \
             patch("apis.apple_charts.write_raw_data"), \
             patch("apis.apple_charts.time.sleep"), \
             patch.object(AppleChartsAPI, "_write_md_for_date"):
            AppleChartsAPI._archive_for_date("archive/AppleCharts/2099-01-01")
        self.assertEqual(mock_get_feed.call_count, len(AppleChartsAPI.FEEDS))


class TestBackfill(unittest.TestCase):
    def test_fear_greed_window_ends_on_day(self):
        day_ts = lambda d: str(int(datetime(d.year, d.month, d.day, tzinfo=backfill.timezone.utc).timestamp()))
        history = {
            "name": "Fear and Greed Index",
            "data": [{"value": str(i), "timestamp": day_ts(date(2026, 3, 31) - backfill.timedelta(days=i))} for i in range(60)],
            "metadata": {"error": None},
        }
        with patch.object(CryptoFearGreedAPI, "_get_json", return_value=history), \
             patch.object(CryptoFearGreedAPI, "has_data", return_value=False), \
             patch("backfill.write_raw_data") as mock_write, \
             patch.object(CryptoFearGreedAPI, "_write_md_for_date"):
            backfill.backfill_fear_greed(date(2026, 3, 20), date(2026, 3, 20))
        data = mock_write.call_args.args[0]["data"]
        self.assertEqual(len(data), 30)
        self.assertEqual(data[0]["value"], "11")  # 2026-03-20 is 11 days before 03-31
        self.assertEqual(data[-1]["value"], "40")

    def test_wikipedia_falls_back_to_access_type_sum(self):
        lists = {
            "desktop": [{"article": "A", "views": 10}, {"article": "B", "views": 50}],
            "mobile-web": [{"article": "A", "views": 30}, {"article": "C", "views": 5}],
            "mobile-app": [{"article": "A", "views": 1}],
        }

        def fake_get_json(url, headers=None):
            access = url.split("/")[-4]
            if access == "all-access":
                raise ValueError("Status code: 404, url: " + url)
            return {"items": [{"articles": lists[access]}]}

        with patch.object(WikipediaAPI, "_get_json", side_effect=fake_get_json), \
             patch.object(WikipediaAPI, "has_data", return_value=False), \
             patch("backfill.write_raw_data") as mock_write, \
             patch.object(WikipediaAPI, "_write_md_for_date"):
            backfill.backfill_wikipedia(date(2021, 1, 5), date(2021, 1, 5))
        articles = mock_write.call_args.args[0]
        self.assertEqual([(a["rank"], a["article"], a["views"]) for a in articles], [(1, "B", 50), (2, "A", 41), (3, "C", 5)])

    def test_hf_papers_fills_from_earlier_days(self):
        lists = {"2026-03-02": [{"paper": {"id": "a"}}], "2026-03-01": [], "2026-02-28": [{"paper": {"id": f"b{i}"}} for i in range(60)]}
        with patch.object(HuggingFacePapersAPI, "_get_json", side_effect=lambda url: lists.get(url[-10:], [])), \
             patch.object(HuggingFacePapersAPI, "has_data", return_value=False), \
             patch("backfill.write_raw_data") as mock_write, \
             patch.object(HuggingFacePapersAPI, "_write_md_for_date"):
            backfill.backfill_hf_papers(date(2026, 3, 2), date(2026, 3, 2))
        papers = mock_write.call_args.args[0]
        self.assertEqual(len(papers), backfill.HF_PAPERS_PER_DAY)
        self.assertEqual([p["id"] for p in papers[:2]], ["a", "b0"])

    def test_weibo_uses_next_beijing_day_first_snapshot(self):
        md = "## 微博 \n### 2026-03-16\n\n" + "".join(f"+ [词{i}](https://s.weibo.com/weibo?q=x&band_rank={i})\n\n" for i in range(1, 80))
        with patch.object(WeiboAPI, "_get", return_value=md) as mock_get, \
             patch.object(WeiboAPI, "has_data", return_value=False), \
             patch("backfill.write_raw_data") as mock_write, \
             patch.object(WeiboAPI, "_write_md_for_date"):
            backfill.backfill_weibo(date(2026, 3, 15), date(2026, 3, 15))
        self.assertIn("2026-03-16.md", mock_get.call_args.args[0])
        items = mock_write.call_args.args[0]
        self.assertEqual(len(items), backfill.WEIBO_SNAPSHOT_SIZE)
        self.assertEqual((items[0]["rank"], items[0]["word"], items[0]["num"]), (1, "词1", None))

    def test_weibo_falls_back_to_justjavac_without_pinned_entry(self):
        words = [{"title": "置顶", "url": "/weibo?q=%23x%23&Refer=new_time"}] + \
                [{"title": f"词{i}", "url": f"/weibo?q=w{i}&Refer=top"} for i in range(1, 80)]

        def fake_get(api, url):
            return json.dumps(words) if "justjavac" in url and url.endswith("2021-06-01.json") else None

        with patch("backfill._get_or_none", side_effect=fake_get), \
             patch.object(WeiboAPI, "has_data", return_value=False), \
             patch("backfill.write_raw_data") as mock_write, \
             patch.object(WeiboAPI, "_write_md_for_date"):
            backfill.backfill_weibo(date(2021, 6, 1), date(2021, 6, 1))
        items = mock_write.call_args.args[0]
        self.assertEqual(len(items), backfill.WEIBO_SNAPSHOT_SIZE)
        self.assertEqual((items[0]["rank"], items[0]["word"]), (1, "词1"))

    def test_baidu_picks_closest_non_empty_snapshot(self):
        empty = "\n热搜\n\n小说\n"
        full = "\n热搜\n1.[置顶标题](https://www.baidu.com/s?wd=a&amp;sa=fyb_news)\n2.[标题](https://www.baidu.com/s?wd=b)\n\n小说\n1.[书](u)\n"

        def fake_get(api, url):
            # 08:00 New York on 2026-03-15 is 20:00 in Beijing; 20:00 is empty and 19:00 is missing
            return {"2026-03-15_20.md": empty, "2026-03-15_21.md": full}.get(url.rsplit("/", 1)[-1])

        with patch("backfill._get_or_none", side_effect=fake_get), \
             patch.object(BaiduAPI, "has_data", return_value=False), \
             patch("backfill.write_raw_data") as mock_write, \
             patch.object(BaiduAPI, "_write_md_for_date"):
            backfill.backfill_baidu(date(2026, 3, 15), date(2026, 3, 15))
        items = mock_write.call_args.args[0]
        self.assertEqual([i["rank"] for i in items], ["置顶", "1"])
        self.assertEqual(items[0]["url"], "https://www.baidu.com/s?wd=a&sa=fyb_news")

    def test_baidu_old_realtime_snapshot_has_no_pinned_entry(self):
        old = "\nrealtime\n1.[标题一](https://www.baidu.com/s?wd=a)\n2.[标题二](https://www.baidu.com/s?wd=b)\n\nnovel\n1.[书](u)\n"
        with patch("backfill._get_or_none", return_value=old), \
             patch.object(BaiduAPI, "has_data", return_value=False), \
             patch("backfill.write_raw_data") as mock_write, \
             patch.object(BaiduAPI, "_write_md_for_date"):
            backfill.backfill_baidu(date(2021, 8, 1), date(2021, 8, 1))
        items = mock_write.call_args.args[0]
        self.assertEqual([(i["rank"], i["title"]) for i in items], [("1", "标题一"), ("2", "标题二")])

    def test_steam_uses_week_containing_day(self):
        ranks = [
            {"rank": 1, "item": {"name": "A", "store_url_path": "app/1/A", "is_free": True}, "last_week_rank": 3, "consecutive_weeks": 5},
            {"rank": 2, "item": {"name": "B", "store_url_path": "app/2/B", "best_purchase_option": {"formatted_original_price": "$9.99", "formatted_final_price": "$4.99"}}, "consecutive_weeks": 1},
        ]
        with patch("backfill._steam_weekly_top_sellers", return_value=ranks) as mock_weekly, \
             patch.object(SteamAPI, "has_data", return_value=False), \
             patch("backfill.write_raw_data") as mock_write, \
             patch.object(SteamAPI, "_write_md_for_date"):
            backfill.backfill_steam(date(2026, 3, 15), date(2026, 3, 16))  # Sunday and Monday
        mock_weekly.assert_called_once_with(date(2026, 3, 10))  # the Tuesday the week starts
        top_sellers = mock_write.call_args_list[1].args[0]
        self.assertEqual(top_sellers[0], {"rank": "1", "name": "A", "url": "https://store.steampowered.com/app/1/A",
                                          "price": "Free To Play", "rank_change": "▲ 2", "weeks_on_chart": "5"})
        self.assertEqual((top_sellers[1]["price"], top_sellers[1]["rank_change"]), ("$9.99", "New"))
        self.assertEqual(mock_write.call_args_list[0].args[0], [])  # most_played has no history

    def test_steam_rank_change(self):
        self.assertEqual(backfill._steam_rank_change(5, 5), "0")
        self.assertEqual(backfill._steam_rank_change(8, 5), "▼ 3")

    def test_wayback_snapshots_ordered_by_distance_to_run_time(self):
        cdx = json.dumps([
            ["timestamp", "original"],
            ["20260314233000", "https://github.com/trending"],  # 12.5h before 08:00 New York (12:00 UTC)
            ["20260315113000", "https://github.com/trending"],
            ["20260315230000", "https://github.com/trending"],
            ["20260316000000", "https://github.com/trending"],  # 12h after, still in range
        ])
        with patch("backfill._wayback_get", return_value=cdx):
            snapshots = backfill._wayback_snapshots("https://github.com/trending", [date(2026, 3, 15)])
        self.assertEqual([u.split("/")[4] for u in snapshots[date(2026, 3, 15)]],
                         ["20260315113000id_", "20260315230000id_", "20260316000000id_"])

    def test_first_parsed_snapshot_skips_unusable_pages(self):
        pages = {"a": "<html>error</html>", "b": "<html><p>ok</p></html>"}
        parse = lambda soup: [p.text for p in soup.find_all("p")]
        with patch("backfill._wayback_get", side_effect=lambda url: pages[url]):
            self.assertEqual(backfill._first_parsed_snapshot(["a", "b"], parse), ["ok"])
    def test_github_ignores_mentions_in_description(self):
        html = (
            '<article class="Box-row"><h2><a href="/o/r">o / r</a></h2>'
            '<p>Thanks <a data-hovercard-type="user" href="https://github.com/x">@x</a></p>'
            '<a data-hovercard-type="user" href="/y"><img alt="@y" src="avatar"></a></article>'
        )
        from bs4 import BeautifulSoup
        repos = GithubAPI._parse_trending(BeautifulSoup(html, "html.parser"))
        self.assertEqual([c["name"] for c in repos[0]["contributors"]], ["y"])
    def test_polymarket_homepage_parse(self):
        def event(i, vol):
            return {"id": str(i), "slug": f"e{i}", "title": f"E{i}", "volume": 10.0, "volume24hr": vol, "negRisk": False,
                    "markets": [{"id": "m", "outcomes": '["Yes", "No"]', "outcomePrices": '["0.3", "0.7"]', "volume_num": 5.0}]}
        next_data = {"props": {"pageProps": {"dehydratedState": {"queries": [
            {"queryKey": ["events", "featured", ""], "state": {"data": {"pages": [{"events": [event(9, 999.0)]}]}}},
            {"queryKey": ["events", "homepageFilters", False, None, None, None, "volume_24hr", "active", None, "0"],
             "state": {"data": {"pages": [{"events": [event(1, 5.0), event(2, 50.0)]}]}}},
        ]}}}}
        from bs4 import BeautifulSoup
        html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(next_data)}</script>'
        events = backfill._parse_polymarket_homepage(BeautifulSoup(html, "html.parser"))
        self.assertEqual([e["id"] for e in events], ["2", "1"])  # featured ignored, sorted by 24h volume
        self.assertIsNone(events[0]["marketCount"])
        self.assertEqual(events[0]["markets"][0]["volumeNum"], 5.0)
    def test_polymarket_homepage_parse_streamed_payload(self):
        query = {"queryKey": ["events", "homepageFilters", False, None, None, None, "volume_24hr", "active", None, "0", "en"],
                 "state": {"data": {"pages": [{"events": [{"id": "7", "slug": "s", "title": "T", "volume24hr": 1.0, "markets": []}]}]}}}
        payload = 'x:{"queries":' + json.dumps([query]) + '}'
        half = len(payload) // 2
        from bs4 import BeautifulSoup
        html = "".join(f"<script>self.__next_f.push({json.dumps([1, part])})</script>" for part in (payload[:half], payload[half:]))
        events = backfill._parse_polymarket_homepage(BeautifulSoup(html, "html.parser"))
        self.assertEqual([e["id"] for e in events], ["7"])

if __name__ == "__main__":
    unittest.main()
