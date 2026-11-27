"""Capture FinKod's two public counters. Runs on Python 3.10+ without dependencies."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.request import HTTPRedirectHandler, Request, build_opener


SCHEMA = 'finkod-public-subscriber-observation/v1'
MOSCOW = timezone(timedelta(hours=3))
CHANNELS = {'Telegram': 'https://t.me/finkod_vtb', 'MAX': 'https://max.ru/channel_finkod_vtb'}
SOURCES = {**CHANNELS, 'MAX': CHANNELS['MAX'] + '/__data.json'}
MAX_COUNT = 2**53 - 1


def exact_count(value):
    if type(value) is not int or not 0 <= value <= MAX_COUNT:
        raise ValueError('Нет точного целого числа подписчиков')
    return value


class TelegramHeader(HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta = {}
        self.extra = []
        self.in_extra = False

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == 'meta':
            self.meta[values.get('property', values.get('name'))] = values.get('content')
        if tag == 'div' and 'tgme_page_extra' in (values.get('class') or '').split():
            self.extra.append('')
            self.in_extra = True

    def handle_endtag(self, tag):
        if tag == 'div':
            self.in_extra = False

    def handle_data(self, data):
        if self.in_extra:
            self.extra[-1] += data


def parse_telegram(raw, *, require_identity=False):
    header = TelegramHeader()
    header.feed(raw)
    header.close()
    if require_identity:
        if (header.meta.get('og:title') != 'ФинКод'
                or header.meta.get('al:android:url') != 'tg://resolve?domain=finkod_vtb'):
            raise ValueError('Не подтверждена принадлежность страницы каналу Telegram')
    elif 'ФинКод' not in raw:
        raise ValueError('Другой канал Telegram')
    if len(header.extra) != 1:
        raise ValueError('Не найден однозначный счётчик канала Telegram')
    match = re.fullmatch(r'\s*([0-9]+|[0-9]{1,3}(?:[ \u00a0\u202f][0-9]{3})+)\s+subscribers?\s*',
                         header.extra[0])
    if not match:
        raise ValueError('Нет точного счётчика канала Telegram')
    return {'subscribers': exact_count(int(''.join(match[1].split())))}


def max_field(values, obj, key):
    index = obj.get(key) if isinstance(obj, dict) else None
    if type(index) is not int or not 0 <= index < len(values):
        raise ValueError('Неизвестная структура карточки MAX')
    return values[index]


def parse_max(raw, *, require_identity=False):
    page = json.loads(raw)
    if not isinstance(page, dict) or not isinstance(page.get('nodes'), list):
        raise ValueError('Неизвестная структура ответа MAX')
    counters = []
    for node in page['nodes']:
        if not isinstance(node, dict) or not isinstance(node.get('data'), list) or not node['data']:
            continue
        values = node['data']
        if require_identity:
            root = values[0]
            if not isinstance(root, dict) or 'linkInfo' not in root:
                continue
            if max_field(values, root, 'canonical') != CHANNELS['MAX']:
                raise ValueError('Другой адрес канала MAX')
            link = max_field(values, root, 'linkInfo')
            candidates = [max_field(values, link, 'channel')]
        else:
            candidates = [v for v in values if isinstance(v, dict) and 'participantsCount' in v and 'title' in v]
        for candidate in candidates:
            if max_field(values, candidate, 'title') != 'ФинКод':
                raise ValueError('Другой канал MAX')
            counters.append(exact_count(max_field(values, candidate, 'participantsCount')))
    if len(counters) != 1:
        raise ValueError('Не найден однозначный счётчик MAX')
    return {'subscribers': counters[0]}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_public(url):
    request = Request(url, headers={'User-Agent': 'FinKodSubscriberArchive/1.0 public-counter-reader',
                                    'Accept-Language': 'en'})
    with build_opener(NoRedirect()).open(request, timeout=18) as response:
        if response.status != 200 or response.geturl() != url:
            raise ValueError('Не удалось подтвердить адрес ответа')
        expected = 'application/json' if url == SOURCES['MAX'] else 'text/html'
        if response.headers.get_content_type() != expected:
            raise ValueError('Неожиданный тип ответа канала')
        body = response.read(2_000_001)
        if len(body) > 2_000_000:
            raise ValueError('Ответ канала превышает 2 МБ')
        return body.decode('utf-8')


def write_once(path, observation):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', newline='\n', suffix='.tmp',
                                       dir=path.parent, delete=False)
    temp_path = Path(temp.name)
    try:
        with temp:
            json.dump(observation, temp, ensure_ascii=False, indent=2)
            temp.write('\n')
            temp.flush()
            os.fsync(temp.fileno())
        # Windows rename and POSIX link both publish atomically and refuse to replace a winner.
        if os.name == 'nt':
            os.rename(temp_path, path)
        else:
            os.link(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def check_existing(path, source, day):
    saved = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(saved, dict) or (saved.get('schema'), saved.get('source'), saved.get('date'),
                                      saved.get('channel_url')) != (SCHEMA, source, day, CHANNELS[source]):
        raise ValueError('Существующая запись не соответствует каналу и дате')
    exact_count(saved.get('subscribers'))
    timestamp = saved.get('captured_at')
    if not isinstance(timestamp, str):
        raise ValueError('Нет времени существующего замера')
    moment = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
    if moment.utcoffset() != timedelta(0) or moment.astimezone(MOSCOW).date().isoformat() != day:
        raise ValueError('Дата существующего замера не совпадает с файлом')


def utc_now():
    return datetime.now(timezone.utc)


def collect(root, *, fetch=fetch_public, now=utc_now):
    day = now().astimezone(MOSCOW).date()
    folder = Path(root) / 'data' / day.strftime('%Y') / day.strftime('%m') / day.isoformat()
    failed = False
    for source, url in SOURCES.items():
        target = folder / (source.lower() + '.json')
        try:
            if target.exists():
                check_existing(target, source, day.isoformat())
                print(f'{source} {day} — запись уже сохранена')
                continue
            raw = fetch(url)
            captured = now().astimezone(timezone.utc)
            if captured.astimezone(MOSCOW).date() != day:
                raise ValueError('Во время запроса наступили новые московские сутки')
            parse = parse_telegram if source == 'Telegram' else parse_max
            count = parse(raw, require_identity=True)['subscribers']
            observation = {'schema': SCHEMA, 'source': source, 'date': day.isoformat(),
                           'captured_at': captured.isoformat(timespec='seconds'),
                           'channel_url': CHANNELS[source], 'subscribers': count}
            try:
                write_once(target, observation)
                print(f'{source} {day} — {count}')
            except FileExistsError:
                check_existing(target, source, day.isoformat())
                print(f'{source} {day} — запись уже сохранена')
        except (HTTPException, ValueError, OSError) as error:
            print(f'{source} {day} — {error}', file=sys.stderr)
            failed = True
    return 1 if failed else 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Сохранить текущие публичные счётчики ФинКода')
    parser.add_argument('--root', type=Path, default=Path('.'), help='Корень архива с папкой data')
    sys.exit(collect(parser.parse_args().root))
