"""离线预审上交所年度休市通知。只生成候选文件，须人工核对原文和两端版本。"""
import argparse
import hashlib
import importlib.util
import json
import re
import unicodedata
from datetime import date, datetime, timedelta
from pathlib import Path

CALENDAR = Path(__file__).resolve().parents[1] / 'ashare' / 'calendar.py'
SOURCE = re.compile(r'https://www\.sse\.com\.cn/disclosure/announcement/general/c/c_([0-9]{8})_[0-9]+\.shtml')
DAY = r'\d{1,2}月\d{1,2}日\(星期[一二三四五六日]\)'
CLOSURE = re.compile(rf'([^:]+):({DAY})(?:至({DAY}))?休市,({DAY})起照常开市。'
                     rf'(?:另外,({DAY}(?:、{DAY})*)为周末休市。)?')
FESTIVALS = {'元旦', '春节', '清明节', '劳动节', '端午节', '中秋节', '国庆节'}


def parse_notice(text, url):
    source = SOURCE.fullmatch(url)
    if not source:
        raise ValueError('需要上海证券交易所官网公告原始 HTTPS 地址')
    issued = datetime.strptime(source[1], '%Y%m%d').date()
    body = re.sub(r'\s+', '', unicodedata.normalize('NFKC', text))
    titles = set(re.findall(r'关于上海证券交易所(\d{4})年部分节假日休市安排的通知', body))
    numbers = re.findall(r'上证公告〔(\d{4})〕([1-9]\d*)号', body)
    if titles != {str(issued.year + 1)} or len(numbers) != 1 or int(numbers[0][0]) != issued.year:
        raise ValueError('年度通知标题、文号和来源年份不一致')
    if f'上海证券交易所{issued.year}年{issued.month}月{issued.day}日' not in body:
        raise ValueError('缺少与公告地址日期一致的交易所落款')
    year = issued.year + 1
    sections = re.findall(r'一、休市安排(.*?)二、', body)
    if len(sections) != 1:
        raise ValueError('缺少完整休市安排章节')

    def read_day(raw):
        month, number = map(int, re.findall(r'\d+', raw))
        day = date(year, month, number)
        if '一二三四五六日'[day.weekday()] != raw[-2]:
            raise ValueError('日期和星期不符：' + raw)
        return day

    parts = re.split(r'\(([一二三四五六七])\)', sections[0])
    if parts[0] or ''.join(parts[1::2]) not in ('一二三四五六', '一二三四五六七'):
        raise ValueError('休市条款序号缺失或异常')
    holidays, reopen, names = [], [], []
    for item in parts[2::2]:
        matched = CLOSURE.fullmatch(item)
        if not matched:
            raise ValueError('未能完整识别休市、复市或周末条款，请人工复核公告格式')
        label, begin, end, resume, weekends = matched.groups()
        start, finish, opens = read_day(begin), read_day(end or begin), read_day(resume)
        if start > finish or (reopen and start.isoformat() <= reopen[-1]):
            raise ValueError('休市日期重叠、倒序或与复市日冲突')
        expected = finish + timedelta(days=1)
        while expected.weekday() >= 5:
            expected += timedelta(days=1)
        if opens != expected or any(read_day(w).weekday() < 5 for w in (weekends or '').split('、') if w):
            raise ValueError('复市日或周末安排存在未解释的差异')
        names.extend(label.split('、'))
        holidays.append([start.isoformat(), finish.isoformat()])
        reopen.append(opens.isoformat())
    if set(names) != FESTIVALS or len(names) != len(FESTIVALS) or names[0] != '元旦' or holidays[0][0] != f'{year}-01-01':
        raise ValueError('法定节日缺漏、重复或元旦首日异常')
    return year, {'version': f'CN-A-{year}-SSE-{issued.year}-{numbers[0][1]}',
                  'source': url, 'holidays': holidays}, reopen


def rehearse(years, year, entry, reopen):
    # Load calendar.py in a private module so no worker, scheduler or global
    # calendar object can see these unapproved dates.
    spec = importlib.util.spec_from_file_location('candidate_calendar', CALENDAR)
    preview = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(preview)
    preview.YEARS = {**years, year: entry}
    first = reopen[0]
    prior = preview.previous_trading_day(first)
    if not prior or not prior.startswith(f'{year - 1}-'):
        raise ValueError('无法核实跨年上一交易日')
    if (preview.phase(first + 'T10:00:00+08:00') != 'CONTINUOUS'
            or preview.last_completed_day(first + 'T15:04:00+08:00') != prior
            or preview.last_completed_day(first + 'T15:05:00+08:00') != first):
        raise ValueError('首个交易日或收盘取数边界异常')
    for (start, end), opens in zip(entry['holidays'], reopen):
        if preview.trading_day(start) is not False or preview.trading_day(end) is not False or not preview.trading_day(opens):
            raise ValueError('休市或复市边界异常')
    unknown = preview.phase(f'{year + 1}-01-08T10:00:00+08:00')
    if unknown != 'CALENDAR_UNKNOWN':
        raise ValueError('未知年份交易保护失效')
    return {'prior_session': prior, 'first_session': first, 'reopening_days': reopen, 'following_year': unknown}


def prepare(text, url):
    year, entry, reopen = parse_notice(text, url)
    calendar_path = CALENDAR.parent / 'data' / 'cn_a_calendar.json'
    current = json.loads(calendar_path.read_text(encoding='utf-8'))
    years = {int(k): v for k, v in current.items() if not k.startswith('_')}
    if year != max(years) + 1:
        raise ValueError('只允许预审当前日历紧邻的下一年度，不覆盖已有年份')
    return {'status': 'REVIEW_REQUIRED', 'notice_sha256': hashlib.sha256(text.encode()).hexdigest(),
            'checks': rehearse(years, year, entry, reopen), 'candidate': {str(year): entry},
            'review': '仅校验离线文本格式与日期。请核对官网原文、两端版本和退出时隙，候选尚未生效。'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--notice', type=Path, required=True, help='含标题、文号、完整条款和落款的 UTF-8 纯文本')
    parser.add_argument('--url', required=True, help='上交所公告原始网页地址')
    parser.add_argument('--output', type=Path, required=True, help='尚不存在的候选 JSON 路径')
    args = parser.parse_args()
    try:
        result = prepare(args.notice.read_text(encoding='utf-8'), args.url)
        with args.output.open('x', encoding='utf-8') as target:
            json.dump(result, target, indent=2, ensure_ascii=False)
            target.write('\n')
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
