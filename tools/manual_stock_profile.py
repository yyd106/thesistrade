"""Preview or apply the owner's stock research settings with an exact configuration approval."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ashare import config_ops
from ashare.manual_windows import TRADING_TIMES
from ashare.pipeline import load_config
from ashare.settings import validate_settings

US_STOCKS = (
    ('AMZN', '亚马逊'), ('HPQ', '惠普'), ('INTC', '英特尔'),
    ('NVDA', '英伟达'), ('TSLA', '特斯拉'), ('MRVL', '迈威尔'), ('TSM', '台积电'),
)
REASON = '启用本人指定的中美股票和公司新闻范围，按 A 股交易日安排研究，停用动态发现和行业、宏观研究。'


def prepare(config):
    if config.get('deployment_role') != 'research':
        raise ValueError('请在本地研究端使用此配置。')
    if config.get('manual_stock_scope'):
        return {}
    changes = dict(manual_stock_scope=True,
                   manual_us_stocks=[{'symbol': 'US:' + symbol, 'name': name} for symbol, name in US_STOCKS],
                   collection_times=list(TRADING_TIMES), dynamic_enabled=False,
                   industry_enabled=False, global_macro_context_enabled=False)
    validate_settings({**config, **changes})
    return changes


PEER_PRICES = {
    'sz301563': [('sz300184','力源信息'), ('sz300975','商络电子')],
    'sz301682': [('sh603267','鸿远电子'), ('sh603678','火炬电子')],
    'sh603444': [('sz002558','巨人网络'), ('sz002555','三七互娱')],
}
PEER_REASON = '为固定名单内三家公司的缺失业务参考篮子补齐指定同行，只采集参考证券日线。'


def prepare_peer_prices(config):
    if config.get('deployment_role')!='research':
        raise ValueError('请在本地研究端使用此配置。')
    existing=config.get('comparison_peers',{})
    watchlist={item['symbol'] for item in config['watchlist']}
    additions={symbol:[{'symbol':code,'name':name} for code,name in choices]
               for symbol,choices in PEER_PRICES.items() if symbol in watchlist and symbol not in existing}
    if not additions:return {}
    return {'comparison_peers':{**existing,**additions}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('preview', 'request', 'apply'))
    parser.add_argument('--profile', choices=('stocks','peer-prices'), default='stocks')
    parser.add_argument('--config', type=Path, default=ROOT / 'config.json')
    parser.add_argument('--approval', help='已在管理页面确认的 AR 编号')
    args = parser.parse_args()
    config = load_config(args.config, configure_model=False)
    recovered = []
    if args.action != 'preview' and config.get('deployment_role') == 'research':
        # The config file can already show the new list while its approval is
        # still reserved. Finish that publication before deciding this is a retry.
        recovered = config_ops.recover(args.config, data_dir=config['data_dir'])
        if recovered:
            config = load_config(args.config, configure_model=False)
    peer_prices = args.profile == 'peer-prices'
    changes = prepare_peer_prices(config) if peer_prices else prepare(config)
    reason = PEER_REASON if peer_prices else REASON
    if peer_prices and not changes:
        result = {'status': 'NO_MISSING_PEER_KEYS', 'profile': args.profile}
    elif not changes:
        result = {'status': 'ALREADY_ENABLED', 'A': len(config['watchlist']), 'US': config.get('manual_us_stocks', [])}
    elif args.action == 'preview':
        result = {'A': [r['symbol'] for r in config['watchlist']], 'changes': changes}
    elif args.action == 'request':
        result = config_ops.request_change(args.config, changes, reason=reason)
    else:
        if not args.approval:
            parser.error('apply 需要有效的 --approval AR 编号')
        result = config_ops.apply(args.config, changes, reason=reason, approval_id=args.approval)
    if recovered:
        result['recovered_operations'] = [row['operation_id'] for row in recovered]
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
