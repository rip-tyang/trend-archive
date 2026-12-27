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

from apis import BaiduAPI, CryptoFearGreedAPI, HuggingFacePapersAPI, SteamAPI, WeiboAPI, WikipediaAPI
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


def backfill_wikipedia(start: date, end: date) -> None:
    # Folders are named after the day the views are for, same as the daily run
    for day in _missing_days(WikipediaAPI, start, end):
        articles = WikipediaAPI.get_top_pageviews(day)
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
            section = (text or '').split('\n热搜\n', 1)[-1].split('\n\n', 1)[0]
            entries = re.findall(r'^\d+\.\[(.*)\]\((.*)\)$', section, re.M)
            if entries:
                break
        if not entries:
            print(f'[Baidu] No archive for {day}', file=sys.stderr)
            continue
        items = [
            {
                'rank': str(i) if i else '置顶',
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


BACKFILLS: Dict[str, Callable[[date, date], None]] = {
    'wikipedia': backfill_wikipedia,
    'fear_greed': backfill_fear_greed,
    'hf_papers': backfill_hf_papers,
    'weibo': backfill_weibo,
    'baidu': backfill_baidu,
    'steam': backfill_steam,
}


def main() -> None:
    if len(sys.argv) != 4 or sys.argv[1] not in BACKFILLS:
        print(f'Usage: python backfill.py <{"|".join(BACKFILLS)}> <start> <end>', file=sys.stderr)
        sys.exit(2)
    start, end = (date.fromisoformat(arg) for arg in sys.argv[2:4])
    BACKFILLS[sys.argv[1]](start, end)


if __name__ == '__main__':
    main()
