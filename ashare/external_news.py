"""Bounded public source collection, with explicit brief/fulltext distinction and item failures."""
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urljoin,urlsplit
from . import sources,events
from .storage import now,normalize_time

FEEDS = (
    ('un_news','联合国新闻','https://news.un.org/feed/subscribe/zh/news/all/rss.xml','rss'),
    ('mofcom_news','商务部新闻','https://www.mofcom.gov.cn/xwfb/index.html','html'),
)


class BodyParser(HTMLParser):
    """Known article containers only. Never fall back to the whole navigation page."""
    def __init__(self):
        super().__init__();self.depth=0;self.active=None;self.parts=[];self.meta={};self.ignored=0

    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=='meta':self.meta[(a.get('name') or a.get('property') or '').lower()]=a.get('content','')
        if tag in ('area','base','br','col','embed','hr','img','input','link','meta','param','source','track','wbr'):return
        self.depth+=1
        if tag in ('script','style','nav'):self.ignored+=1
        classes=a.get('class','').lower().split()
        if self.active is None and any(x in classes for x in ('vF_detail_content','vf_detail_content','art-con','trs_editor','field--name-field-text-column','views-field-field-news-story-lead')):
            self.active=self.depth

    def handle_startendtag(self,tag,attrs):
        if tag=='meta':self.handle_starttag(tag,attrs)

    def handle_endtag(self,tag):
        if tag in ('script','style','nav'):self.ignored=max(0,self.ignored-1)
        if self.active==self.depth:self.active=None
        if tag not in ('br','hr','img','meta','link','input','source'):self.depth=max(0,self.depth-1)

    def handle_data(self,text):
        if self.active is not None and not self.ignored and text.strip():self.parts.append(text.strip())


def parse_feed(raw,url,kind):
    if kind=='rss':
        if b'<!DOCTYPE' in raw.upper() or b'<!ENTITY' in raw.upper():raise ValueError('新闻订阅包含不支持的实体声明')
        root=ET.fromstring(raw);rows=[]
        for item in root.findall('./channel/item')[:30]:
            title=item.findtext('title','').strip();link=item.findtext('link','').strip()
            description=sources.ArticleParser();description.feed(item.findtext('description',''))
            if not title or not link:continue
            sources.check_url(link)
            published=normalize_time(parsedate_to_datetime(item.findtext('pubDate','')).isoformat())
            rows.append({'title':title,'url':link,'published_at':published,'precision':'second',
                         'brief':title+'\n'+'\n'.join(description.parts)})
    else:
        page=sources.ArticleParser();page.feed(raw.decode('utf8'));rows=[];seen=set()
        for href,title in page.links:
            link=urljoin(url,href)
            if len(title)<10 or '/art/' not in link or not link.endswith('.html') or link in seen:continue
            if urlsplit(link).hostname!=urlsplit(url).hostname:continue
            sources.check_url(link);seen.add(link)
            rows.append({'title':title,'url':link,'published_at':now(),'precision':'date','brief':title})
    if not rows:raise ValueError('外部新闻目录没有解析到文章，需核查来源格式')
    return rows[:40]


def parse_article(raw,fallback):
    parser=BodyParser();parser.feed(raw.decode('utf8'))
    text='\n'.join(parser.parts)
    if len(text)<40:raise ValueError('未识别足够的文章正文，不采用页面导航充当正文')
    value=parser.meta.get('article:published_time') or parser.meta.get('pubdate')
    published=fallback['published_at'];precision=fallback['precision']
    if value:
        dt=datetime.fromisoformat(value.replace('Z','+00:00'))
        if dt.tzinfo is None:dt=dt.replace(tzinfo=sources.SH)
        published=normalize_time(dt.isoformat());precision='second' if len(value)>10 else 'date'
    return text,published,precision


def collect_article(store,run_id,row,source):
    """Collect or retry one identified article, clearing only its matching failure."""
    try:
        data=sources.fetch(row['url'],max_bytes=3000000)
        text,published,precision=parse_article(data,row)
        store.add_document(symbol='MARKET',kind='news',title=row['title'],source=source,url=row['url'],
            published_at=published,time_precision=precision,pages=[(None,text)],raw_path=store.raw(data,'.html'),
            quality='article_body',cloud_allowed=True)
        store.record_attempt('external_news_article','MARKET','OK',resource_key=row['url'],title=row['title'],run_id=run_id)
        return True
    except Exception as exc:
        store.record_attempt('external_news_article','MARKET','FAILED',str(exc),resource_key=row['url'],title=row['title'],run_id=run_id)
        return False


def collect(store,run_id,config):
    if config.get('manual_stock_scope'):
        return collect_company_news(store, run_id, config, market=config.get('_manual_news_market'))
    from .universe import company_targets
    companies=company_targets(store,config)
    active_topics={topic for item in companies for topic in events.profile(config,item['symbol'])}
    for key,name,url,kind in FEEDS:
        try:
            raw=sources.fetch(url,max_bytes=3000000);raw_path=store.raw(raw,'.xml' if kind=='rss' else '.html')
            rows=parse_feed(raw,url,kind)
            relevant=[r for r in rows if active_topics.intersection(events.classify(r['brief']))]
            for r in relevant:
                store.add_document(symbol='MARKET',kind='news_brief',title=r['title'],source=key,url=r['url'],
                    published_at=r['published_at'],time_precision=r['precision'],pages=[(None,r['brief'])],raw_path=raw_path,
                    quality='source_brief_only',cloud_allowed=True)
            store.record_attempt('external_news_list','MARKET','OK',resource_key=url,title=name,run_id=run_id)
        except Exception as exc:
            store.record_attempt('external_news_list','MARKET','FAILED',str(exc),resource_key=url,title=name,run_id=run_id)
            store.check(run_id,key,'MARKET','FAILED',str(exc),track=False)
            continue
        # New/missed articles first; rotate old articles for content revision checks.
        def last_check(row):
            last=store.db.execute("SELECT checked_at FROM data_attempts WHERE source='external_news_article' AND resource_key=? ORDER BY checked_at DESC,id DESC LIMIT 1",(row['url'],)).fetchone()
            return last[0] if last else ''
        def relevance_priority(row):
            matches=[events.relevance(config,item['symbol'],row['title'],row['brief']) for item in companies]
            return 0 if 'COMPANY' in matches else 1 if 'BUSINESS' in matches else 2
        selected=sorted(relevant,key=lambda r:(relevance_priority(r),last_check(r)))[:config.get('external_news_articles_per_source',3)]
        completed=0
        for r in selected:
            completed+=int(collect_article(store,run_id,r,key))
        store.check(run_id,key,'MARKET','PARTIAL',f'{name}：本页{len(rows)}条，主题筛选{len(relevant)}条，本轮核验{completed}篇正文；仅覆盖选定公开来源，不代表全网新闻',track=False)


class SinaCompanyPage(HTMLParser):
    """Sina puts the local publication time immediately before the headline link."""
    def __init__(self):
        super().__init__()
        self.prefix = ''
        self.link = None
        self.label = []
        self.rows = []

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.link = dict(attrs).get('href')
            self.label = []

    def handle_data(self, data):
        if self.link is None:
            self.prefix = (self.prefix + data)[-100:]
        else:
            self.label.append(data)

    def handle_endtag(self, tag):
        if tag != 'a':
            return
        clock = re.search(r'(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})\s*$', self.prefix)
        if clock and self.link:
            address = urlsplit(urljoin('https://vip.stock.finance.sina.com.cn', self.link))
            if (address.scheme in ('http','https') and address.hostname in ('finance.sina.com.cn','cj.sina.cn','t.cj.sina.cn')
                    and not address.username and not address.password and address.port in (None,80,443)):
                title = ''.join(self.label).strip()
                stamp = normalize_time(clock[1] + 'T' + clock[2] + ':00+08:00')
                self.rows.append((stamp,title,address._replace(scheme='https',netloc=address.hostname).geturl()))
        self.prefix = ''
        self.link = None
        self.label = []


def sina_company_headlines(symbol):
    address = 'https://vip.stock.finance.sina.com.cn/corp/go.php/vCB_AllNewsStock/symbol/' + symbol + '.phtml'
    raw = sources.fetch(address, max_bytes=800000)
    try:
        page = raw.decode('utf-8')
    except UnicodeDecodeError:
        page = raw.decode('gb18030')
    if not re.search(r'<title>[^<]*' + re.escape(symbol[2:]) + r'[^<]*个股资讯',page,re.I):
        raise ValueError('新浪个股资讯没有确认请求证券')
    parser = SinaCompanyPage()
    parser.feed(page)
    if not parser.rows:
        raise ValueError('新浪个股资讯没有可解析的带日期标题')
    return parser.rows


def us_company_headlines(query):
    from urllib.parse import urlencode
    params = {'q': '"' + query.replace('"', ' ') + '" when:14d', 'hl':'en-US','gl':'US','ceid':'US:en'}
    body = sources.fetch('https://news.google.com/rss/search?' + urlencode(params), max_bytes=800000)
    if b'<!DOCTYPE' in body.upper() or b'<!ENTITY' in body.upper():
        raise ValueError('新闻返回不支持的XML')
    channel = ET.fromstring(body).find('channel')
    if channel is None:
        raise ValueError('公司新闻未返回RSS频道')
    rows = []
    for entry in channel.findall('item'):
        title = (entry.findtext('title') or '').strip()
        url = (entry.findtext('link') or '').strip()
        sources.check_url(url)
        if urlsplit(url).hostname == 'news.google.com':
            stamp = normalize_time(parsedate_to_datetime(entry.findtext('pubDate', '')).isoformat())
            rows.append((stamp,title,url))
    return rows


# Query with the issuer name; do not treat the country, industry or venue as
# its identity. Check headlines again because publisher indexes also return peers.
US_ISSUERS = {
    'US:AMZN': ('Amazon.com','Amazon','亚马逊'),
    'US:HPQ': ('HP Inc.','HP Inc','HPQ','惠普公司','惠普'),
    'US:INTC': ('Intel Corporation','Intel','英特尔'),
    'US:NVDA': ('NVIDIA','英伟达','辉达'),
    'US:TSLA': ('Tesla, Inc.','Tesla','特斯拉'),
    'US:MRVL': ('Marvell Technology','Marvell','美满电子','迈威尔','邁威爾'),
    'US:TSM': ('Taiwan Semiconductor Manufacturing','TSMC','台积电','台積電'),
}
AMBIGUOUS_NAMES = {
    'US:AMZN': r'Amazon(?:ian)?\s+(?:rainforest|rain forest|basin|river|jungle)|(?:river|rainforest)\s+(?:in|of)\s+the\s+Amazon|亚马逊(?:地区|河|流域|雨林|森林)',
    'US:HPQ': r'Hewlett[ -]Packard Enterprise|惠普(?:企业|企業)|慧与|慧與',
    'US:INTC': r'(?:US|U\.S\.|British|Ukrainian|military|classified|new)\s+intel\b|\bintel\s+(?:on|agenc(?:y|ies))\b',
    'US:TSLA': r'Nikola Tesla|Tesla coil|尼古拉[·・ ]?特斯拉|特斯拉线圈',
}


def issuer_headline_match(symbol, title, terms):
    if symbol in AMBIGUOUS_NAMES:
        title = re.sub(AMBIGUOUS_NAMES[symbol], ' ', title, flags=re.I)
    if symbol=='US:TSM' and re.search(r"\bTaiwan Semiconductor(?:[’']s)?\s+(?:ADR|stock|shares|earnings)\b", title, re.I):
        return True
    return any(term and term.search(title) for term in terms)


def collect_company_news(store, run_id, config, *, market=None):
    """Issuer queries only. Persist matched headline evidence, never a full search feed."""
    import json
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta
    from .news_relevance import COMPANIES, phrase, ticker
    from .stock_scope import a_share_symbols, us_symbols
    from .universe import company_targets

    allowed = a_share_symbols(store, config) | us_symbols(config)
    companies = {i['symbol']: i.get('name') or i['symbol'] for i in
                 [*company_targets(store, config), *config.get('manual_us_stocks', [])] if i['symbol'] in allowed}
    if market not in (None, 'A', 'US'):
        raise ValueError('未知公司新闻市场')
    if market is not None:
        companies = {symbol:name for symbol,name in companies.items()
                     if symbol.startswith('US:') == (market=='US')}
    at = now()
    earliest = normalize_time((datetime.fromisoformat(at) - timedelta(days=14)).isoformat())

    def query(item):
        symbol, name = item
        is_us = symbol.startswith('US:')
        code = symbol[3:] if is_us else symbol[2:]
        names = [n for n in [name, *COMPANIES.get(symbol, ('', ''))[0].split('|')]
                 if n and n not in (symbol, code)]
        names = US_ISSUERS.get(symbol, names)
        terms = [phrase(n) for n in names] + [ticker(symbol)]
        try:
            news = us_company_headlines(names[0] if names else code) if is_us else sina_company_headlines(symbol)
            rows = [(stamp,title,url) for stamp,title,url in news if earliest <= stamp <= at
                    and issuer_headline_match(symbol, title, terms)]
            return symbol, sorted(set(rows), reverse=True)[:8], None
        except Exception as exc:
            return symbol, [], str(exc)[:180]

    with ThreadPoolExecutor(max_workers=4) as workers:
        for symbol, rows, error in workers.map(query, companies.items()):
            if error:
                store.check(run_id, 'company_news_search', symbol, 'FAILED', error)
                continue
            added = 0
            for stamp, title, url in rows:
                raw = json.dumps({'symbol':symbol,'published_at':stamp,'title':title,'url':url},
                                 ensure_ascii=False,sort_keys=True).encode('utf-8')
                _, created = store.add_document(symbol=symbol, kind='stock_news_brief', title=title,
                    source='company_news_search', url=url, published_at=stamp, pages=[(None, title)],
                    raw_path=store.raw(raw, '.json'), quality='headline_only', cloud_allowed=True)
                added += int(created)
            store.check(run_id, 'company_news_search', symbol, 'OK',
                        f'按公司查询并核对标题，命中{len(rows)}条，新增或修订{added}条；仅作新闻线索')


def company_news_evidence(store, symbol, at):
    """Return current, dated company headlines separately from filing evidence."""
    from datetime import timedelta
    cutoff = normalize_time((datetime.fromisoformat(at) - timedelta(days=14)).isoformat())
    rows = store.db.execute("""
        SELECT d.id, d.title, d.url, d.published_at FROM documents d JOIN document_meta m ON m.doc_id=d.id
        WHERE d.symbol=? AND d.kind='stock_news_brief' AND d.published_at>=? AND d.available_at<=?
        AND d.cloud_allowed=1 AND m.ready_at<=? AND NOT EXISTS(
            SELECT 1 FROM document_meta n JOIN documents nd ON nd.id=n.doc_id WHERE n.family_id=m.family_id
            AND n.ready_at<=? AND nd.available_at<=? AND (n.ready_at>m.ready_at OR (n.ready_at=m.ready_at AND nd.rowid>d.rowid)))
        ORDER BY d.published_at DESC,d.id LIMIT 8""", (symbol,cutoff,at,at,at,at))
    return [{'doc_id': d['id'], 'evidence_id': d['id'] + ':0', 'title': d['title'],
             'text': d['title'], 'url': d['url'], 'published_at': d['published_at'],
             'quality': 'headline_only'} for d in rows]
