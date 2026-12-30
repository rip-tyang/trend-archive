"""
One-off backfill of past days from historical sources, written in the same
archive format as the daily run. Days that already have data are skipped,
so a backfill can be stopped and rerun safely.

Usage: python backfill.py <source> <start YYYY-MM-DD> <end YYYY-MM-DD>
"""
import html
import json
import os
import re
import sys
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from os import path
from typing import Callable, Dict, Iterator, List, Optional
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from apis import (
    BaiduAPI, BaseApi, CryptoFearGreedAPI, GithubAPI, HuggingFaceAPI, HuggingFacePapersAPI, PolymarketAPI, SteamAPI,
    WeiboAPI, WikipediaAPI, YahooFinanceAPI,
)
from writer import write_raw_data

# The daily workflow runs with TZ=America/New_York; match it so timestamps render the same
os.environ['TZ'] = 'America/New_York'
time.tzset()


def _days(start: date, end: date) -> Iterator[date]:
    day = start
    while day <= end:
        yield day
        day += timedelta(days=1)


def _missing_days(api: type, start: date, end: date) -> List[date]:
    return [day for day in _days(start, end) if not api.has_data(day)]


WIKIPEDIA_ACCESS_TYPES = ['desktop', 'mobile-web', 'mobile-app']


def _wikipedia_top_by_access_sum(day: date) -> Optional[list]:
    # Wikimedia skipped the all-access top list on some days; the per-access-type lists
    # (top 1000 each) still exist, and summing them approximates all-access closely
    views: Dict[str, int] = {}
    for access in WIKIPEDIA_ACCESS_TYPES:
        url = f'{WikipediaAPI.BASE_URL.rsplit("/", 1)[0]}/{access}/{day:%Y/%m/%d}'
        try:
            json_data = WikipediaAPI._get_json(url, headers=WikipediaAPI.WIKI_HEADERS)
        except ValueError as e:
            if 'Status code: 404' in str(e):
                return None
            raise
        if not json_data.get('items'):
            return None
        for item in json_data['items'][0].get('articles', []):
            views[item['article']] = views.get(item['article'], 0) + item.get('views', 0)
    ranked = sorted(views.items(), key=lambda kv: -kv[1])
    raw = [{'article': article, 'views': count, 'rank': rank} for rank, (article, count) in enumerate(ranked, 1)]
    return WikipediaAPI._parse_articles(raw)


def backfill_wikipedia(start: date, end: date) -> None:
    # Folders are named after the day the views are for, same as the daily run
    for day in _missing_days(WikipediaAPI, start, end):
        articles = WikipediaAPI.get_top_pageviews(day) or _wikipedia_top_by_access_sum(day)
        if articles is None:
            print(f'[Wikipedia] No pageviews for {day}', file=sys.stderr)
            continue
        loc = WikipediaAPI.get_archive_dir(day)
        write_raw_data(articles, path.join(loc, 'top_pageviews.json'))
        WikipediaAPI._write_md_for_date(loc, articles)


def backfill_fear_greed(start: date, end: date) -> None:
    # The full history comes back in one request. The daily run's file for day D holds
    # the 30 daily values ending on D (newest first); time_until_update is only live.
    full = CryptoFearGreedAPI._get_json('https://api.alternative.me/fng/?limit=0')
    by_day = {
        datetime.fromtimestamp(int(item['timestamp']), timezone.utc).date(): item
        for item in full['data']
    }
    for day in _missing_days(CryptoFearGreedAPI, start, end):
        if day not in by_day:
            print(f'[CryptoFearGreed] No value for {day}', file=sys.stderr)
            continue
        window = [by_day[d] for d in (day - timedelta(days=k) for k in range(30)) if d in by_day]
        data = {'name': full['name'], 'data': window, 'metadata': {'error': None}}
        loc = CryptoFearGreedAPI.get_archive_dir(day)
        write_raw_data(data, path.join(loc, 'fng.json'))
        CryptoFearGreedAPI._write_md_for_date(loc, data)


HF_PAPERS_PER_DAY = 50
HF_PAPERS_LOOKBACK_DAYS = 7


def backfill_hf_papers(start: date, end: date) -> None:
    # The live endpoint returns the latest 50 papers, which span the newest daily list
    # and the ones before it. Rebuild that by taking the dated lists from day D backwards.
    cache: Dict[date, list] = {}

    def daily_list(day: date) -> list:
        if day not in cache:
            cache[day] = HuggingFacePapersAPI._get_json(
                f'{HuggingFacePapersAPI.BASE_URL}?date={day.isoformat()}'
            )
        return cache[day]

    for day in _missing_days(HuggingFacePapersAPI, start, end):
        papers_data = []
        for k in range(HF_PAPERS_LOOKBACK_DAYS):
            papers_data += daily_list(day - timedelta(days=k))
            if len(papers_data) >= HF_PAPERS_PER_DAY:
                break
        if not papers_data:
            print(f'[HuggingFacePapers] No papers for {day}', file=sys.stderr)
            continue
        papers = HuggingFacePapersAPI._parse_papers(papers_data[:HF_PAPERS_PER_DAY])
        loc = HuggingFacePapersAPI.get_archive_dir(day)
        write_raw_data(papers, path.join(loc, 'papers.json'))
        HuggingFacePapersAPI._write_md_for_date(loc, papers)


# The daily run is scheduled for 00:03 New York time, but GitHub usually starts it around
# 08:00; community archives are keyed by Beijing time
RUN_TIME = (8, 0)
RUN_TZ = ZoneInfo('America/New_York')
BEIJING_TZ = ZoneInfo('Asia/Shanghai')


def _run_time_in_beijing(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, *RUN_TIME, tzinfo=RUN_TZ).astimezone(BEIJING_TZ)


def _get_or_none(api: type, url: str) -> Optional[str]:
    try:
        return api._get(url)
    except ValueError as e:
        if 'Status code: 404' in str(e):
            return None
        raise


WEIBO_ARCHIVE_URL = 'https://raw.githubusercontent.com/iiecho1/hot_searches_for_apps/main/archives/{source}/{day:%Y/%m}/{day}.md'
WEIBO_SNAPSHOT_SIZE = 50


WEIBO_JUSTJAVAC_URL = 'https://raw.githubusercontent.com/justjavac/weibo-trending-hot-search/master/raw/{day}.json'


def _weibo_justjavac_entries(day: date) -> list:
    # iiecho1 starts in 2023-11; before that use justjavac/weibo-trending-hot-search. Its
    # file for a Beijing day merges every topic seen that day with the newest snapshot first,
    # so the first entries are the board at the end of the day (about 11:00 New York time):
    # a pinned Refer=new_time entry, then ranks 1-50 (Refer=top).
    text = _get_or_none(WeiboAPI, WEIBO_JUSTJAVAC_URL.format(day=day))
    words = json.loads(text) if text else []
    if words and 'Refer=new_time' in words[0]['url']:
        words = words[1:]
    return [(w['title'], w['url']) for w in words[:WEIBO_SNAPSHOT_SIZE]]


def backfill_weibo(start: date, end: date) -> None:
    # iiecho1/hot_searches_for_apps keeps one file per Beijing day that appends every new
    # topic seen hourly. Its first 50 entries are the day's first full snapshot (ranks 1-50),
    # taken around Beijing midnight, which is late morning of the previous day in New York.
    # Heat (num), tag and the raw API item are not in the archive.
    for day in _missing_days(WeiboAPI, start, end):
        url = WEIBO_ARCHIVE_URL.format(source=urllib.parse.quote('微博'), day=day + timedelta(days=1))
        text = _get_or_none(WeiboAPI, url)
        entries = re.findall(r'^\+ \[(.*)\]\((.*)\)$', text or '', re.M)[:WEIBO_SNAPSHOT_SIZE]
        if not entries:
            entries = _weibo_justjavac_entries(day)
        if not entries:
            print(f'[Weibo] No archive for {day}', file=sys.stderr)
            continue
        items = [
            {
                'rank': rank,
                'word': word.replace('|', '-'),
                'num': None,
                'tag': '',
                'url': f'https://s.weibo.com/weibo?q={urllib.parse.quote(word)}',
                'raw': None,
            }
            for rank, (word, _) in enumerate(entries, start=1)
        ]
        loc = WeiboAPI.get_archive_dir(day)
        write_raw_data(items, path.join(loc, 'hot_search.json'))
        WeiboAPI._write_md_for_date(loc, items)


BAIDU_ARCHIVE_URL = 'https://raw.githubusercontent.com/Allenyep/baidu_hor_rank_crawler/main/data/{day}/{day}_{hour:02d}.md'


def backfill_baidu(start: date, end: date) -> None:
    # Allenyep/baidu_hor_rank_crawler saves the realtime board a few times a day, one file
    # per Beijing hour. Use the snapshot closest to the daily run time. Its first entry is
    # the pinned (置顶) item, matching the daily run; heat and description are not saved.
    for day in _missing_days(BaiduAPI, start, end):
        target = _run_time_in_beijing(day)
        entries = []
        for hour in sorted(range(24), key=lambda h: abs(h - target.hour)):
            # Some snapshots are missing or empty; fall back to the next closest hour
            text = _get_or_none(BaiduAPI, BAIDU_ARCHIVE_URL.format(day=target.date(), hour=hour))
            # Snapshots before 2022 title the board 'realtime' and have no pinned entry
            heading = next((h for h in ('热搜', 'realtime') if f'\n{h}\n' in (text or '')), None)
            if heading is None:
                continue
            section = text.split(f'\n{heading}\n', 1)[1].split('\n\n', 1)[0]
            entries = re.findall(r'^\d+\.\[(.*)\]\((.*)\)$', section, re.M)
            if entries:
                break
        if not entries:
            print(f'[Baidu] No archive for {day}', file=sys.stderr)
            continue
        items = [
            {
                'rank': str(i + 1) if heading == 'realtime' else (str(i) if i else '置顶'),
                'title': html.unescape(title).replace('|', '-').replace('\n', ' '),
                'url': html.unescape(url),
                'heat': '',
                'desc': '',
            }
            for i, (title, url) in enumerate(entries)
        ]
        loc = BaiduAPI.get_archive_dir(day)
        write_raw_data(items, path.join(loc, 'hot_search.json'))
        BaiduAPI._write_md_for_date(loc, items)


STEAM_WEEKLY_URL = 'https://api.steampowered.com/IStoreTopSellersService/GetWeeklyTopSellers/v1/?input_json={}'


def _steam_weekly_top_sellers(week_start: date) -> list:
    # An empty country_code returns the global chart
    request = {
        'country_code': '',
        'start_date': int(datetime(week_start.year, week_start.month, week_start.day, tzinfo=timezone.utc).timestamp()),
        'page_count': 100,
        'context': {'language': 'english', 'country_code': 'US'},
        'data_request': {'include_all_purchase_options': True},
    }
    url = STEAM_WEEKLY_URL.format(urllib.parse.quote(json.dumps(request)))
    return SteamAPI._get_json(url).get('response', {}).get('ranks', [])


def _steam_rank_change(rank: int, last_week_rank: Optional[int]) -> str:
    if not last_week_rank:
        return 'New'
    if last_week_rank == rank:
        return '0'
    return f'▲ {last_week_rank - rank}' if last_week_rank > rank else f'▼ {rank - last_week_rank}'


def backfill_steam(start: date, end: date) -> None:
    # Steam's weekly global top sellers (weeks start Tuesday) for the week containing each
    # day stand in for the daily chart, so all days of a week share one list and rank_change
    # is week over week. Prices are today's regular prices, without the discount at the time.
    # Most played has no history, so most_played.json is an empty list.
    weeks: Dict[date, list] = {}
    for day in _missing_days(SteamAPI, start, end):
        week_start = day - timedelta(days=(day.weekday() - 1) % 7)
        if week_start not in weeks:
            weeks[week_start] = _steam_weekly_top_sellers(week_start)
        ranks = weeks[week_start]
        if not ranks:
            print(f'[Steam] No weekly chart for the week of {week_start}', file=sys.stderr)
            continue
        top_sellers = []
        for entry in ranks:
            item = entry.get('item', {})
            option = item.get('best_purchase_option') or {}
            price = 'Free To Play' if item.get('is_free') else (
                option.get('formatted_original_price') or option.get('formatted_final_price') or '')
            url_path = item.get('store_url_path')
            top_sellers.append({
                'rank': str(entry['rank']),
                'name': (item.get('name') or '').replace('|', '-'),
                'url': f'https://store.steampowered.com/{url_path}' if url_path else '',
                'price': price,
                'rank_change': _steam_rank_change(entry['rank'], entry.get('last_week_rank')),
                'weeks_on_chart': str(entry.get('consecutive_weeks', '')),
            })
        loc = SteamAPI.get_archive_dir(day)
        write_raw_data([], path.join(loc, 'most_played.json'))
        write_raw_data(top_sellers, path.join(loc, 'top_sellers.json'))
        SteamAPI._write_md_for_date(loc, [], top_sellers)


WAYBACK_CDX_URL = 'https://web.archive.org/cdx/search/cdx?url={url}&from={start:%Y%m%d}&to={end:%Y%m%d}&filter=statuscode:200&fl=timestamp,original&output=json'
WAYBACK_SNAPSHOT_URL = 'https://web.archive.org/web/{timestamp}id_/{original}'
# The Wayback Machine refuses connections for a while when hit too fast
WAYBACK_DELAY_SECONDS = 3
WAYBACK_BLOCKED_WAIT_SECONDS = 300
WAYBACK_MAX_ATTEMPTS = 4
# Only use snapshots taken within this many hours of the usual daily run time
WAYBACK_MAX_DISTANCE_HOURS = 12


class WaybackApi(BaseApi):
    LOC = 'Wayback'


def _wayback_get(url: str) -> str:
    for attempt in range(1, WAYBACK_MAX_ATTEMPTS + 1):
        time.sleep(WAYBACK_DELAY_SECONDS)
        try:
            return WaybackApi._get(url)
        except Exception as e:
            if attempt == WAYBACK_MAX_ATTEMPTS:
                raise
            print(f'[Wayback] {type(e).__name__}, waiting {WAYBACK_BLOCKED_WAIT_SECONDS}s', file=sys.stderr)
            time.sleep(WAYBACK_BLOCKED_WAIT_SECONDS)


def _run_time_utc(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, *RUN_TIME, tzinfo=RUN_TZ).astimezone(timezone.utc)


def _wayback_snapshots(url: str, days: List[date]) -> Dict[date, List[str]]:
    """
    For each day, the snapshot URLs of `url` ordered by closeness to the usual daily run time,
    keeping only those within WAYBACK_MAX_DISTANCE_HOURS. One CDX query covers all the days.
    """
    if not days:
        return {}
    cdx_url = WAYBACK_CDX_URL.format(
        url=urllib.parse.quote(url, safe=''), start=min(days) - timedelta(days=1), end=max(days) + timedelta(days=1))
    rows = json.loads(_wayback_get(cdx_url) or '[]')[1:]
    captures = [
        (datetime.strptime(ts, '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc), WAYBACK_SNAPSHOT_URL.format(timestamp=ts, original=original))
        for ts, original in rows
    ]
    result = {}
    for day in days:
        target = _run_time_utc(day)
        near = [(abs(t - target), u) for t, u in captures if abs(t - target) <= timedelta(hours=WAYBACK_MAX_DISTANCE_HOURS)]
        result[day] = [u for _, u in sorted(near)]
    return result


def _first_parsed_snapshot(snapshot_urls: List[str], parse: Callable[[BeautifulSoup], list]) -> list:
    # Snapshots can be error pages or a changed layout; use the closest one that parses
    for url in snapshot_urls:
        try:
            parsed = parse(BeautifulSoup(_wayback_get(url), 'html.parser'))
        except Exception as e:
            print(f'[Wayback] Could not parse {url}: {type(e).__name__}: {e}', file=sys.stderr)
            continue
        if parsed:
            return parsed
    return []


def backfill_github(start: date, end: date) -> None:
    # Wayback Machine snapshots of github.com/trending, parsed by the daily scraper
    days = _missing_days(GithubAPI, start, end)
    for day, snapshot_urls in _wayback_snapshots(f'{GithubAPI.BASE_URL}/trending', days).items():
        repos = _first_parsed_snapshot(snapshot_urls, GithubAPI._parse_trending)
        if not repos:
            print(f'[Github] No usable snapshot for {day}', file=sys.stderr)
            continue
        loc = GithubAPI.get_archive_dir(day)
        write_raw_data(repos, path.join(loc, 'trending.json'))
        GithubAPI._write_md_for_date(loc, repos)


def backfill_huggingface(start: date, end: date) -> None:
    # Wayback Machine snapshots of the trending models and datasets pages. Datasets are
    # rarely archived, so a day with only one of the two is saved with the other empty.
    days = _missing_days(HuggingFaceAPI, start, end)
    model_snapshots = _wayback_snapshots(f'{HuggingFaceAPI.BASE_URL}/{HuggingFaceAPI.MOST_TRENDING_MODEL}', days)
    dataset_snapshots = _wayback_snapshots(f'{HuggingFaceAPI.BASE_URL}/{HuggingFaceAPI.MOST_TRENDING_DATASET}', days)
    for day in days:
        models = _first_parsed_snapshot(model_snapshots[day], HuggingFaceAPI._parse_trending_model)
        datasets = _first_parsed_snapshot(dataset_snapshots[day], HuggingFaceAPI._parse_trending_dataset)
        if not models and not datasets:
            print(f'[HuggingFace] No usable snapshot for {day}', file=sys.stderr)
            continue
        loc = HuggingFaceAPI.get_archive_dir(day)
        write_raw_data(models, path.join(loc, 'trending_model.json'))
        write_raw_data(datasets, path.join(loc, 'trending_dataset.json'))
        HuggingFaceAPI._write_md_for_date(loc, models, datasets)


def backfill_stock(start: date, end: date) -> None:
    # Wayback Machine snapshots of Yahoo's most-active page, which embeds the same
    # screener records the daily run saves (the top 25)
    days = _missing_days(YahooFinanceAPI, start, end)
    snapshots = _wayback_snapshots('https://finance.yahoo.com/markets/stocks/most-active/', days)
    for day, snapshot_urls in snapshots.items():
        stocks = _first_parsed_snapshot(snapshot_urls, YahooFinanceAPI._parse_most_active_html)
        if not stocks:
            print(f'[Stock] No usable snapshot for {day}', file=sys.stderr)
            continue
        loc = YahooFinanceAPI.get_archive_dir(day)
        write_raw_data(stocks, path.join(loc, 'trending.json'))
        YahooFinanceAPI._write_md_for_date(loc, stocks)


def _polymarket_queries(soup: BeautifulSoup) -> list:
    # Until late June 2026 the React Query state is in __NEXT_DATA__; after that the site
    # streams it in self.__next_f.push([1, "..."]) chunks, where it appears as "queries":[...]
    next_data = soup.find('script', id='__NEXT_DATA__')
    if next_data:
        return json.loads(next_data.text)['props']['pageProps']['dehydratedState']['queries']
    chunks = []
    for script in soup.find_all('script'):
        match = re.match(r'\s*self\.__next_f\.push\((\[.*\])\)\s*;?\s*$', script.string or '', re.S)
        if match:
            chunk = json.loads(match.group(1))
            if len(chunk) > 1 and isinstance(chunk[1], str):
                chunks.append(chunk[1])
    stream = ''.join(chunks)
    decoder = json.JSONDecoder()
    queries = []
    for match in re.finditer(r'"queries":\[', stream):
        queries += decoder.raw_decode(stream, match.end() - 1)[0]
    return queries


def _parse_polymarket_homepage(soup: BeautifulSoup) -> list:
    # The homepage embeds its first page of events sorted by 24h volume, each with up to
    # 5 markets. Markets there carry volume_num instead of volumeNum.
    events = []
    for query in _polymarket_queries(soup):
        key = query.get('queryKey') or []
        if key[:2] == ['events', 'homepageFilters'] and 'volume_24hr' in key:
            for page in query['state']['data']['pages']:
                events += page['events']
    parsed = []
    for event in sorted(events, key=lambda e: -float(e.get('volume24hr') or 0))[:50]:
        markets = [dict(m, volumeNum=m.get('volumeNum', m.get('volume_num'))) for m in event.get('markets') or []]
        item = PolymarketAPI._parse_event(dict(event, markets=markets))
        item['marketCount'] = None  # only the first few markets are on the homepage
        parsed.append(item)
    return parsed


def backfill_polymarket(start: date, end: date) -> None:
    # Wayback Machine snapshots of the polymarket.com homepage: the top 20-30 events by
    # 24h volume rather than 50, with at most 5 markets each and no total market count.
    # liquidity, openInterest, commentCount, volume1wk and market price changes are not there.
    days = _missing_days(PolymarketAPI, start, end)
    for day, snapshot_urls in _wayback_snapshots('https://polymarket.com/', days).items():
        events = _first_parsed_snapshot(snapshot_urls, _parse_polymarket_homepage)
        if not events:
            print(f'[Polymarket] No usable snapshot for {day}', file=sys.stderr)
            continue
        loc = PolymarketAPI.get_archive_dir(day)
        write_raw_data(events, path.join(loc, 'top_events.json'))
        PolymarketAPI._write_md_for_date(loc, events)


BACKFILLS: Dict[str, Callable[[date, date], None]] = {
    'wikipedia': backfill_wikipedia,
    'fear_greed': backfill_fear_greed,
    'hf_papers': backfill_hf_papers,
    'weibo': backfill_weibo,
    'baidu': backfill_baidu,
    'steam': backfill_steam,
    'github': backfill_github,
    'huggingface': backfill_huggingface,
    'stock': backfill_stock,
    'polymarket': backfill_polymarket,
}


def main() -> None:
    if len(sys.argv) != 4 or sys.argv[1] not in BACKFILLS:
        print(f'Usage: python backfill.py <{"|".join(BACKFILLS)}> <start> <end>', file=sys.stderr)
        sys.exit(2)
    start, end = (date.fromisoformat(arg) for arg in sys.argv[2:4])
    BACKFILLS[sys.argv[1]](start, end)


if __name__ == '__main__':
    main()
