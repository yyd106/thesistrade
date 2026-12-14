"""Public SEC fundamentals and filing text for dynamically discovered US companies."""
import json
import math
import re
from datetime import date, datetime
from . import sources
from .storage import now, normalize_time, atomic_write

TAGS={'revenue':('RevenueFromContractWithCustomerExcludingAssessedTax','Revenues','SalesRevenueNet'),
      'profit':('NetIncomeLoss','ProfitLoss'),'assets':('Assets',),'liabilities':('Liabilities',),
      'cash':('CashAndCashEquivalentsAtCarryingValue',),'operating_cashflow':('NetCashProvidedByUsedInOperatingActivities',),
      'capex':('PaymentsToAcquirePropertyPlantAndEquipment',)}


IFRS_TAGS = {'revenue':('Revenue','RevenueFromContractsWithCustomers'),
             'profit':('ProfitLoss',),'assets':('Assets',),'liabilities':('Liabilities',),
             'cash':('CashAndCashEquivalents',),'operating_cashflow':('CashFlowsFromUsedInOperatingActivities',),
             'capex':('PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities','PurchaseOfPropertyPlantAndEquipment')}


def _valid_fact(v, cutoff):
    try:
        end = date.fromisoformat(v['end'])
        start = date.fromisoformat(v['start']) if 'start' in v else end
        return (start <= end <= date.fromisoformat(v['filed']) <= cutoff
                and type(v['val']) in (int, float) and math.isfinite(v['val']))
    except (ValueError, TypeError, KeyError, OverflowError):
        return False


def financial_metrics(data, symbol, at):
    # TSM's ADR trades in USD. Its consolidated IFRS statements are in TWD.
    foreign_issuer = symbol == 'US:TSM'
    taxonomy, currency = ('ifrs-full','TWD') if foreign_issuer else ('us-gaap','USD')
    forms = {'20-F','6-K'} if foreign_issuer else {'10-Q','10-K','20-F'}
    facts = data.get('facts',{}).get(taxonomy,{})
    cutoff = date.fromisoformat(at[:10])
    metrics = {}
    for key, tags in (IFRS_TAGS if foreign_issuer else TAGS).items():
        # Group across aliases, keeping quarterly and year-to-date periods distinct.
        periods = {}
        for tag in tags:
            for v in facts.get(tag, {}).get('units', {}).get(currency, []):
                if not _valid_fact(v, cutoff) or (v.get('form') or '').removesuffix('/A') not in forms:
                    continue
                period = v.get('start'), v['end']
                periods.setdefault(period, []).append({**v, 'unit': currency, 'tag': tag})
        values = []
        for rows in periods.values():
            # Latest filing wins. Prefer /A for same-day corrections. Disagreement
            # at the winning rank is an evidence gap, never an arbitrary value.
            rank = lambda v: (v['filed'], v['form'].endswith('/A'))
            current = max(map(rank, rows))
            candidates = [v for v in rows if rank(v) == current]
            best = min(candidates, key=lambda v: (tags.index(v['tag']), v.get('accn', '')))
            if len({v['val'] for v in candidates}) > 1:
                best = {**best, 'conflict': True}
            values.append(best)
        metrics[key] = sorted(values, key=lambda v: (v['end'], v['filed'], v.get('start') or ''), reverse=True)[:6]
    return taxonomy, currency, metrics


def _financial_gaps(metrics, currency, at):
    cutoff = date.fromisoformat(at[:10])
    gaps, ends = [], set()
    for key in ('revenue', 'profit', 'assets', 'cash', 'operating_cashflow'):
        rows = metrics.get(key)
        if not rows:
            gaps.append(key)
            continue
        latest = rows[0]
        if (not _valid_fact(latest, cutoff) or latest.get('unit') != currency
                or (key in ('revenue', 'profit', 'operating_cashflow') and not latest.get('start'))):
            gaps.append('invalid_period_or_unit:' + key)
            continue
        ends.add(latest['end'])
        if (cutoff - date.fromisoformat(latest['end'])).days > 180:
            gaps.append('stale_financial_period')
        if any(v.get('conflict') and v['end'] == latest['end'] for v in rows):
            gaps.append('conflicting_financial_values:' + key)
    if len(ends) > 1:
        gaps.append('inconsistent_financial_periods')
    return list(dict.fromkeys(gaps))


def collect(store,symbol,at,fetch_fn=None,config=None):
    from .sec_source import Client, SECUnavailable, availability, contact, reject_private_value
    from .stock_scope import provider_ticker
    if (config or {}).get('manual_stock_scope'):
        from .stock_scope import us_symbols
        if symbol not in us_symbols(config):raise ValueError('不在手工美股名单')
    state=availability(config or {})
    if state!='READY':raise SECUnavailable(state)
    fetch=fetch_fn or Client(config,store.root).fetch
    private_contact=contact(config)
    if not re.fullmatch(r'US:[A-Z][A-Z0-9.-]{0,9}',symbol):raise ValueError('美股身份错误')
    cache=store.root/'cache/sec-tickers.json'
    cached=cache.exists() and datetime.fromtimestamp(cache.stat().st_mtime).date()==datetime.fromisoformat(at).date()
    raw=cache.read_bytes() if cached else fetch('https://www.sec.gov/files/company_tickers.json',max_bytes=5000000)
    tickers=json.loads(raw);reject_private_value(tickers,private_contact)
    if not cached:atomic_write(cache,raw)
    code = provider_ticker(symbol)
    matches=[v for v in tickers.values() if provider_ticker(v['ticker'])==code]
    if len(matches)!=1:raise ValueError('SEC主体无法唯一确认')
    cik=int(matches[0]['cik_str']);url=f'https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json'
    raw=fetch(url,max_bytes=20000000);data=json.loads(raw)
    reject_private_value(data,private_contact)
    if data['cik']!=cik:raise ValueError('SEC主体不匹配')
    if symbol=='US:TSM' and cik!=1046179:raise ValueError('SEC台积电ADR主体不匹配')
    taxonomy,currency,metrics=financial_metrics(data,symbol,at)
    suburl=f'https://data.sec.gov/submissions/CIK{cik:010d}.json';subraw=fetch(suburl,max_bytes=5000000);sub=json.loads(subraw)
    reject_private_value(sub,private_contact)
    if 'cik' in sub and int(sub['cik']) != cik:
        raise ValueError('SEC披露主体不匹配')
    if not any(provider_ticker(t)==code for t in sub.get('tickers',[])):raise ValueError('SEC证券映射变化')
    recent=sub['filings']['recent'];filings=[];texts=[]
    for i,form in enumerate(recent['form']):
        base_form = form.removesuffix('/A') if (config or {}).get('manual_stock_scope') else form
        if base_form not in ('10-Q','10-K','20-F','8-K','6-K') or recent['filingDate'][i]>at[:10]:continue
        accession=recent['accessionNumber'][i].replace('-','');doc=recent['primaryDocument'][i]
        if not re.fullmatch(r'\d{18}',accession) or not re.fullmatch(r'[A-Za-z0-9_.-]+',doc):continue
        item={'form':form,'filed':recent['filingDate'][i],'accession':accession,'url':f'https://www.sec.gov/Archives/edgar/data/{cik}/{accession}/{doc}'};filings.append(item)
        if len(filings)>=2:break
    # An EDGAR accession + primary document identifies the filed original. An
    # amendment has its own accession and is fetched as a new version.
    prior_filings = {d['url']: d['id'] for d in store.documents_as_of(at,symbol)
                     if d['symbol']==symbol and d['kind']=='company_report' and d['source']=='SEC' and d['cloud_allowed']} if (config or {}).get('manual_stock_scope') else {}
    for f in filings:
        if f['url'] in prior_filings:
            texts.append(prior_filings[f['url']])
            continue
        body=fetch(f['url'],max_bytes=12000000);parser=sources.ArticleParser();parser.feed(body.decode('utf8'))
        text='\n'.join(parser.parts)
        reject_private_value(text,private_contact)
        if len(text)<200:raise ValueError('SEC正文未解析')
        published=f['filed']+'T00:00:00+00:00'
        doc_id,_=store.add_document(symbol=symbol,kind='company_report',title=sub['name']+' '+f['form'],source='SEC',url=f['url'],published_at=published,time_precision='date',pages=[(None,text)],raw_path=store.raw(body,'.html'),quality='html_text_layout_unverified',cloud_allowed=True)
        texts.append(doc_id)
    gaps = _financial_gaps(metrics, currency, at)
    if not filings:gaps.append('recent_filings')
    packet={'financial_taxonomy':taxonomy,'reporting_currency':currency,'symbol':symbol,'cik':cik,'name':sub['name'],'metrics':metrics,'filings':filings,'documents':texts,'gaps':gaps,'status':'PARTIAL' if gaps else 'READY','scope':'合并口径；原始期间与币种；未推算分部、单季和一致预期'}
    published=max((v['filed'] for vv in metrics.values() for v in vv),default=at[:10])+'T00:00:00+00:00'
    dossier_id,_=store.add_document(symbol=symbol,kind='us_financial_data',title=sub['name']+' SEC财务底稿',source='SEC',url=url,published_at=published,time_precision='date',pages=[(None,json.dumps(packet,ensure_ascii=False))],raw_path=store.raw(raw,'.json'),quality='structured_source',cloud_allowed=True)
    store.raw(subraw,'.json')
    if (config or {}).get('manual_stock_scope'):
        packet['doc_id']=dossier_id
        store.record_attempt('sec_company',symbol,'PARTIAL' if gaps else 'OK',resource_key=dossier_id,at=at)
    return packet


def _refresh_dossier(store, symbol, at, config):
    from .sec_source import SECUnavailable
    try:
        return collect(store, symbol, at, config=config)
    except Exception as exc:
        # Never expose a request, response, or contact address.
        transport = isinstance(exc, SECUnavailable)
        source_status = 'SEC_FETCH_FAILED' if transport else 'SEC_PARSE_OR_STORAGE_FAILURE'
        detail = str(exc) if transport and re.fullmatch(r'SEC_[A-Z0-9_]{1,64}', str(exc)) else source_status
        store.record_attempt('sec_company', symbol, 'FAILED', detail, at=at)
        return {'status': 'PARTIAL', 'source_status': source_status, 'gaps': ['SEC资料未取得'],
                'metrics': {}, 'documents': []}


def dossier(store,symbol,at,refresh=False,config=None):
    from .sec_source import availability
    state=availability(config or {})
    if (config or {}).get('manual_stock_scope'):
        from .stock_scope import us_symbols
        if symbol not in us_symbols(config):return {'status':'OUT_OF_SCOPE','metrics':{},'documents':[]}
    docs=[d for d in store.documents_as_of(at,symbol) if d['kind']=='us_financial_data']
    verified = docs[0]['ready_at'] if docs else None
    if (config or {}).get('manual_stock_scope') and refresh:
        if state!='READY':
            store.record_attempt('sec_company',symbol,state,at=at)
        elif docs:
            # A successful check with unchanged bytes does not create a new document.
            # Keep observation time separate from the filing's original availability.
            row = store.db.execute('''SELECT checked_at FROM data_attempts WHERE symbol=? AND source='sec_company'
                AND resource_key=? AND checked_at<=? AND status IN ('OK','PARTIAL')
                ORDER BY checked_at DESC,id DESC LIMIT 1''',(symbol,docs[0]['id'],at)).fetchone()
            if row:verified=max(verified,row[0])
    if state=='READY' and refresh and (not verified or (datetime.fromisoformat(at)-datetime.fromisoformat(verified)).total_seconds()>86400):
        return _refresh_dossier(store, symbol, at, config)
    if not docs:return {'status':'MISSING' if state=='READY' else state,'source_status':state,'gaps':['SEC公司底稿尚未取得'] if state=='READY' else [state],'metrics':{},'documents':[]}
    from .storage import CHUNK_SIZE,CHUNK_STEP
    chunks=list(store.db.execute('SELECT text FROM chunks WHERE doc_id=? ORDER BY ordinal',(docs[0]['id'],)))
    body=''.join(r['text'][:CHUNK_STEP] if i<len(chunks)-1 else r['text'] for i,r in enumerate(chunks))
    packet={**json.loads(body),'doc_id':docs[0]['id'],'ready_at':docs[0]['ready_at']}
    if symbol=='US:TSM' and (packet.get('financial_taxonomy'),packet.get('reporting_currency'))!=('ifrs-full','TWD'):
        if state=='READY' and refresh:
            return _refresh_dossier(store, symbol, at, config)
        packet.update(status='PARTIAL',metrics={},gaps=['需要有期间和原币种的台积电IFRS披露'])
    if packet.get('status') == 'READY':
        expected = ('ifrs-full', 'TWD') if symbol == 'US:TSM' else ('us-gaap', 'USD')
        gaps = _financial_gaps(packet.get('metrics') or {}, expected[1], at)
        if (packet.get('financial_taxonomy'), packet.get('reporting_currency')) != expected:
            gaps.append('invalid_taxonomy_or_currency')
        if gaps:
            packet.update(status='PARTIAL', gaps=list(packet.get('gaps', [])) + gaps)
    if state!='READY':
        packet.update(status='PARTIAL',source_status=state,gaps=list(packet.get('gaps',[]))+[state+'（保留已有资料；未刷新）'])
    return packet
