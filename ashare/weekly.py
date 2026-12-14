"""Daily evaluation job and the weekly evaluation report. Deterministic and model-free: the report is
the evidence a person or a desktop agent reads before proposing any strategy change."""
import json
from datetime import datetime, timedelta
from .storage import now, normalize_time, json_write, digest
from .calendar import local, next_year_warning


def run_daily(store, config, at=None):
    """Score matured registry rows and advance the shadow books. Idempotent."""
    from .evaluation import score, registry_counts, SCORE_METHOD
    from .shadow import run as run_shadow
    at = normalize_time(at or now())
    result = {'at': at, 'registry': score(store, config, at), 'shadow': run_shadow(store, config, at), 'counts': registry_counts(store)}
    if config.get('deployment_role') != 'cloud':
        from .quick_diagnostics import safe_run
        result['quick_diagnostics'] = safe_run(store, config, at)
    from .selfcheck import run as selfcheck
    result['selfcheck'] = selfcheck(store, config, at)
    if config.get('deployment_role') != 'cloud':
        from .experiment_runner import advance
        result['experiments'] = advance(store, config, at)
    with store.db:
        store.db.execute("INSERT OR REPLACE INTO service_state VALUES('evaluation_last',?)", (json.dumps(result, ensure_ascii=False),))
    path = store.root / 'workflow' / 'evaluation' / SCORE_METHOD / 'daily' / (local(at).date().isoformat() + '-' + digest(json.dumps(result, sort_keys=True))[:12] + '.json')
    json_write(path, result)
    return result


def _pct(bps):
    return '—' if bps is None else f'{bps / 100:+.2f}%'


def collect(store, config, at=None, days=7, *, window_end=None):
    from .evaluation import comparisons, registry_counts, SCORE_METHOD, METHOD_SQL, method_params
    from .us_score_windows import audit as us_window_audit
    from .shadow import summary, status as shadow_status
    from .governance import issues, proposals
    from .maintenance import disk_status
    from .selfcheck import status as selfcheck_status
    from .quick_diagnostics import view as diagnostic_view
    at = normalize_time(at or now())
    from .morning_readiness import period as morning_period
    from .manual_windows import PREFIX
    from .weekly_operations import activity, research_inputs, execution_checks, manual_window_counts, issuer_source_gaps
    end = normalize_time(window_end or at)
    if end > at:
        raise ValueError('周报统计截止时点晚于生成时点')
    since = normalize_time((datetime.fromisoformat(end) - timedelta(days=days)).isoformat())
    # A report rebuilt after a profile change must still include the windows that actually ran.
    show_windows = config.get('manual_stock_scope') is True or store.db.execute(
        'SELECT 1 FROM jobs WHERE id>=? AND id<? LIMIT 1', (PREFIX + since, PREFIX + end)
    ).fetchone() is not None
    week_start = local(since).date().isoformat()
    batch = shadow_status(store, at=end)
    builds = [json.loads(r[0]) | {'first_seen_at': r[1]} for r in store.db.execute(
        'SELECT payload_json,first_seen_at FROM builds WHERE first_seen_at>=? AND first_seen_at<? ORDER BY first_seen_at', (since, end))]
    events = activity(store, since, end)
    portfolio_runs = {r[0]: r[1] for r in store.db.execute("""
        SELECT CASE WHEN finished_at IS NULL OR finished_at>=? THEN 'NO_FINAL_STATUS_IN_WINDOW' ELSE status END AS outcome,
               count(*) FROM portfolio_runs WHERE started_at>=? AND started_at<? GROUP BY outcome""", (end, since, end))}
    renewed = store.db.execute("SELECT count(*) FROM plan_events WHERE at>=? AND at<? AND reason LIKE 'RENEWED:%'", (since, end)).fetchone()[0]
    return {'generated_at': at, 'state_observed_at': now(), 'window': {'from': since, 'to': end}, 'horizon_days': config.get('evaluation_horizon_days', 20),
            'quick_diagnostics': diagnostic_view(store),
            'selfcheck': selfcheck_status(store),
            'registry': {'counts': registry_counts(store, at=end), 'all_time': comparisons(store, config, at=end),
                         'us_window_audit': us_window_audit(store, end),
                         'scored_this_week': store.db.execute(f"""SELECT count(*) FROM signal_registry r
                             JOIN signal_scores s ON s.signal_id=r.id AND s.method={METHOD_SQL}
                             WHERE s.status='SCORED' AND s.scored_at>=? AND s.scored_at<?""",
                             (*method_params(SCORE_METHOD), since, end)).fetchone()[0]},
            'shadow': {'status': batch, 'all_time': summary(store, config, batch=batch),
                       'this_week': summary(store, config, week_start, batch=batch),
                       'funded': {'all_time': summary(store, config, batch=batch, funded=True),
                                  'this_week': summary(store, config, week_start, batch=batch, funded=True)}},
            'builds_this_week': builds,
            'model_usage': {'attempts': events['attempts'], 'portfolio_runs': portfolio_runs, 'research_renewals_without_model': renewed},
            'operations': {'sources_and_steps': events['sources_and_steps'], 'unclassified_research_receipts': events['unclassified_research_receipts'],
                           'renewal_receipts': events['renewal_receipts'], 'research_inputs': research_inputs(store, since, end),
                           'execution_checks': execution_checks(store, since, end),
                           'issuer_source_gaps': issuer_source_gaps(store,since,end) if show_windows else [],
                           'manual_windows': manual_window_counts(store,since,end) if show_windows else {},
                           'morning_readiness': morning_period(store, since, end) if show_windows else {}},
            'engineering_issues': [{k: i[k] for k in ('id', 'issue_key', 'category', 'symbol', 'title', 'occurrences', 'first_seen_at', 'last_seen_at')} for i in issues(store, 'OPEN')][:30],
            'proposals': {s: [{k: p[k] for k in ('id', 'kind', 'target', 'title', 'created_at')} for p in proposals(store, s)][:30]
                          for s in ('DRAFT', 'READY', 'APPROVED', 'ADOPTED')},
            'proposals_closed': closed_proposals(store),
            'disk': disk_status(store, config), 'calendar_warning': next_year_warning(at)}


def closed_proposals(store):
    """Closed proposals are counted, and a superseded one names its replacement, so that
    "rejected" is not read as "the hypothesis failed"."""
    from .governance import proposals
    count = lambda status: store.db.execute('SELECT count(*) FROM strategy_proposals WHERE status=?', (status,)).fetchone()[0]
    return {'REJECTED': count('REJECTED'), 'SUPERSEDED': count('SUPERSEDED'),
            'replacements': [{'id': p['id'], 'title': p['title'], 'replaced_by': p['payload'].get('superseded_by')}
                             for p in proposals(store, 'SUPERSEDED')][:30]}


def _shadow_table(books):
    if not books:
        return ['暂无可报告区间。']
    lines = ['| 账本 | 起止 | 期末权益（元） | 累计收益 | 最大回撤 | 平均仓位 | 已平仓笔数 | 胜率 | 平均持有天数 |',
             '|---|---|---|---|---|---|---|---|---|']
    labels = {'A': 'A 纯规则', 'B': 'B 规则+研究资格', 'C': 'C 规则+研究+组合决策', 'D': 'D 规则仓位（模型只否决或下调）'}
    for name, s in books.items():
        book, variant = name.split('-')
        lines.append(f"| {labels[book]}（{variant}） | {s['from']}~{s['to']} | {s['equity_cents'] / 100:,.2f} | {s['return_pct']:+.2f}% | "
                     f"{s['max_drawdown_pct']}% | {s['avg_exposure_pct']}% | {s['closed_trades']} | {s['win_rate'] if s['win_rate'] is not None else '—'} | "
                     f"{s['avg_held_days'] if s['avg_held_days'] is not None else '—'} |")
    return lines


def markdown(report, title=None, period='本周'):
    lines = [f"# {title or '周度评估报告'}（{report['window']['from'][:10]} 至 {report['window']['to'][:10]}）", '',
             '本报告由程序生成，不含模型判断。持有期不重叠不等于独立；跨标的重叠窗口按时间簇处理，不足30簇不显示区间。所有比较仍属观察性描述。', '']
    if report.get('state_observed_at'):
        lines += [f"当前运行状态、快诊、自检、提案与磁盘在北京时间 {local(report['state_observed_at']):%Y-%m-%d %H:%M:%S} 读取。"
                  "这些项目反映生成时的现场；重新生成时可能变化。", '']
    lines += ['## 结论注册表', '', f"评估期限：{report['horizon_days']}个交易日；{period}新完成打分 {report['registry']['scored_this_week']} 条。", '']
    audit = report['registry'].get('us_window_audit')
    if audit:
        lines += [f"美股按交易日锁定评分窗口（{' / '.join(audit['target_methods'])}）。"
                  f"截至期末，旧版主评分与快诊共核对 {audit['screened']} 条，错窗 {audit['shifted']} 条，"
                  f"无法判定 {audit['unknown']} 条，仅起止日期相符 {audit['endpoints_match']} 条。旧版记录保留，未纳入新版统计。", '']
    lines += [report['registry']['all_time'].get('notice', '旧版统计口径，仅供历史追溯。'), '',
              '| 比较项 | 分组 | 每日样本数 | 平均超额 | 不重叠样本数 / 时间簇 | 不重叠平均超额 | 95%聚类近似区间 |', '|---|---|---|---|---|---|---|']
    names = {'trend_filter': '趋势过滤是否有效', 'research_veto': '研究否决是否有效（仅趋势成立样本）',
             'portfolio_allow': '组合放行是否有效（有选择余地的样本）', 'global_stance': '全球资产做多判断是否有效'}
    for key, groups in report['registry']['all_time']['groups'].items():
        for label, stats in groups.items():
            d, i = stats['daily'], stats.get('non_overlapping', stats.get('independent', {}))
            ci = i.get('ci95_bps')
            lines.append(f"| {names.get(key, key)} | {label} | {d.get('n', 0)} | {_pct(d.get('mean_bps'))} | {i.get('n', 0)} / {i.get('time_clusters', 0)} | {_pct(i.get('mean_bps'))} | "
                         + (f"{_pct(ci[0])} ~ {_pct(ci[1])}" if ci else '样本不足') + ' |')
    lines += ['', '### 按 build 分层（同一采样集合）', '', '| build | 比较项 | 分组 | 不重叠样本 / 时间簇 | 平均超额 |', '|---|---|---|---|---|']
    for build, groups in report['registry']['all_time'].get('by_build', {}).items():
        for key, labels_by_group in groups.items():
            for label, stats in labels_by_group.items():
                s = stats['non_overlapping']
                if s['n']:
                    lines.append(f"| {build} | {names.get(key, key)} | {label} | {s['n']} / {s.get('time_clusters', 0)} | {_pct(s.get('mean_bps'))} |")
    if report.get('quick_diagnostics'):
        from .quick_diagnostics import markdown as diagnostic_markdown
        lines += ['', diagnostic_markdown(report['quick_diagnostics']), '']
    health = report['shadow'].get('status', {})
    lines += ['', f"对照回放：{health.get('status', 'UNKNOWN')}；回放至 {health.get('through') or '未知'}；请求至 {health.get('requested_through') or '未知'}。",
              f"待补数据：{json.dumps(health.get('missing', []), ensure_ascii=False)}", health.get('limitations', '')]
    if report['shadow']['all_time'] and not report['shadow'].get('this_week'):
        lines += ['本期没有可用的对照回放结果，以下只列历史区间。']
    lines += ['', '## 对照账本', '', '四本账共用日线价格与费用。lot 按整手，frac 允许零股。', '',
              f"批次 {health.get('run_id') or '未知'}，生效时间 {health.get('activated_at') or '未知'}。"
              f"历史名单核验 {health.get('membership', {}).get('status', '未知')}。",
              '', '### 固定10万元基线', '']
    lines += _shadow_table(report['shadow']['all_time'])
    capital = health.get('capital_path', {})
    lines += ['', '### 模拟账户实际资金流对照', '',
              '从空仓起算。初始资金、追加和提取按到账后首个开盘计入，收益和回撤按扣除外部资金流影响的单位净值计算。'
              '仅重放A股，未复制模拟账户的实际成交及其他资产。']
    if capital.get('run_id'):
        lines += [f"截至 {local(capital['cutoff_exclusive']):%Y-%m-%d} 开盘前，累计净投入 {capital['net_cents'] / 100:,.2f} 元。"
                  f"该路径状态 {capital['status']}。", '']
        lines += _shadow_table(report['shadow'].get('funded', {}).get('all_time', {}))
    else:
        lines += [f"证据不足或无法完成资金流对照（{capital.get('reason', 'UNKNOWN')}），不展示收益。"]
    lines += ['', '## 版本变化', '']
    lines += [f"- {b['first_seen_at']}：build {b['build_id']}（代码 {b['code']}，配置 {b['config']}，模型 {b['model']}，采纳规则 {b['guidance']}）" for b in report['builds_this_week']] or [f'- {period}没有新版本上线。']
    usage = report['model_usage']
    lines += ['', '## 研究与组合运行记录', '', f"- 研究与复盘尝试（已排除带明确沿用标记的记录；失败可能发生于调用之前）：{json.dumps(usage['attempts'], ensure_ascii=False)}",
              f"- 组合决策运行：{json.dumps(usage['portfolio_runs'], ensure_ascii=False)}",
              f"- 沿用结论、重新生成计划的已提交事件：{usage['research_renewals_without_model']} 次"]
    if report.get('operations'):
        op = report['operations']
        inputs = op['research_inputs']
        checks = op['execution_checks']
        window = report['window']
        lines += ['', '## 窗口内运行诊断', '',
                  f"北京时间 {local(window['from']):%Y-%m-%d %H:%M:%S}（含）至 {local(window['to']):%Y-%m-%d %H:%M:%S}（不含）。",
                  f"- 已记录研究沿用 {op['renewal_receipts']} 次；性质未明的研究尝试记录 {op['unclassified_research_receipts']} 条。",
                  f"- 窗口内已结束任务回执中有 {inputs['successful_studies_in_finished_jobs']} 份不同的成功个股研究。"
                  f"其中无文档增量 {inputs['document_delta'].get('no_document_delta', 0)} 份，有文档增量 {inputs['document_delta'].get('with_document_delta', 0)} 份，"
                  f"其他模式或未知 {inputs['document_delta'].get('other_or_unknown', 0)} 份。行情、到期或策略变化仍可触发必要的重评。",
                  f"- 可核对完整提示词身份 {inputs['known_prompt_identity']} 份；相同标的、版本、模型及力度、提示词哈希完全一致的后续成功研究 "
                  f"{inputs['extra_studies_with_identical_prompt']} 份。语义相同但措辞或时点不同的输入无法据此识别。无法解析的任务回执 {inputs['unreadable_job_receipts']} 个。",
                  f"- 截止时已就绪的日复盘 {checks['review_windows']} 个窗口；缺核验清单 {checks['without_checks']} 个；"
                  f"异常按检查项和窗口计数：{json.dumps(checks['exceptions_by_check'], ensure_ascii=False)}。",
                  '', '资料来源和处理步骤按回执计数，仅列出现异常状态的项。同一资料可有重试或备用源回执。', '',
                  '| 来源或步骤 | 回执数 | 异常状态及次数 |', '|---|---:|---|']
        anomalies = []
        for source, counts in op['sources_and_steps'].items():
            if source=='us_company_research':continue
            unexpected = {k: n for k, n in counts.items() if k not in ('OK', 'ACCEPTED', 'SKIPPED')}
            if unexpected:
                anomalies.append(f"| {source} | {sum(counts.values())} | " + '、'.join(f'{k} {n}' for k, n in unexpected.items()) + ' |')
        lines += anomalies or ['| 未记录异常 | — | — |']
        issuer_gaps = op.get('issuer_source_gaps', [])
        if issuer_gaps:
            lines += ['', '资料缺口按标的和来源列出次数最多的40组。SEC_DISABLED、SEC_CONTACT_REQUIRED 与 BLOCKED_BY_FX 均表示对应请求未发起。', '',
                      '| 来源 | 标的 | 状态 | 次数 |', '|---|---|---|---:|']
            for gap in issuer_gaps:
                lines.append(f"| {gap['source']} | {gap['symbol']} | {gap['status']} | {gap['count']} |")
        windows = op.get('manual_windows', {})
        if windows:
            lines += ['', '### 北京时间公司研究窗口', '',
                      '无窗口回执表示无法核对该时段是否已启用手工名单。跨截止时点完成的任务只计入截止前未确认。','',
                      '| 研究时段 | 计划窗口数 | 截止时状态及次数 |','|---|---:|---|']
            labels = {'NO_WINDOW_RECORD':'无窗口回执','NO_DATED_COMPLETION_BY_CUTOFF':'截止前无完成回执'}
            for window, counts in windows.items():
                states = '、'.join(f'{labels.get(s,s)} {n}' for s,n in counts.items())
                lines.append(f'| {window} | {sum(counts.values())} | {states} |')
        us_outcomes = op['sources_and_steps'].get('us_company_research', {})
        if us_outcomes:
            lines += ['', '手工美股每个标的的研究回执。模型成功、模型延迟、资料不足等待、继续等待、在有效期内沿用、到期后沿用原研究分别计数。',
                      '、'.join(f'{s} {n}' for s,n in us_outcomes.items())+'。']
        morning = op.get('morning_readiness', {})
        if morning.get('days'):
            lines += ['', '### 09:25 开盘前就绪核对', '', '| 北京日期 | A股按时就绪 | 全部研究 | A股有效/当期 | 美股有效/当期 | 本次签发范围 | 缺口或回执 |',
                      '|---|---|---|---:|---:|---|---|']
            scope_names = {'A_ONLY_US_DEFERRED':'A股，美股新增买入延后', 'CURRENT_LIST':'当期名单', 'UNCONFIRMED':'待核对'}
            for r in morning['days']:
                counts, ready = r['expected'], r['ready_plans']
                gaps = sorted(set(r['missing_plans']) | set(r['data_gaps']) | set(r['unmatched_sources']))
                detail = '、'.join(r['reasons'] + gaps) or '同批研究及云端回执齐全'
                lines.append(f"| {r['day']} | {r['a_status']} | {r['research_status']} | "
                             f"{ready['A']} / {counts.get('A','—')} | {ready['US']} / {counts.get('US','—')} | "
                             f"{scope_names.get(r['publication_scope'],'未知')} | {detail} |")
    lines += ['', '## 未关闭的工程问题', '']
    lines += [f"- [{i['category']}] {i['title']}（{i['symbol']}，出现{i['occurrences']}次，最近 {i['last_seen_at']}，编号 {i['id']}）" for i in report['engineering_issues']] or ['- 无。']
    lines += ['', '## 变更提案', '']
    for status, items in report['proposals'].items():
        lines.append(f"- {status}：{len(items)} 条" + ('' if not items else '；' + '；'.join(f"{p['id']} {p['title']}" for p in items[:8])))
    closed = report.get('proposals_closed')
    sc = report.get('selfcheck') or {}
    if sc.get('last'):
        lines += ['', '## 长期自检', '', f"最近检查：{sc['last'].get('at')}；报告：{sc['last'].get('report')}。",
                  f"自动候选 {len(sc.get('candidates', []))} 项；每周最多 {sc.get('weekly_budget', 3)} 项新候选；登记不等于启动。",
                  '结论：证据不足时维持现行方法，草稿与复盘不会自动进入生产研究。']
    if sc.get('experiments'):
        lines += ['', '## 隔离前向实验', '', '仅观察研究输出的可检验结构，不代表预测兑现、收益提高或生产采纳。']
        for trial in sc['experiments']:
            lines.append(f"- {trial['status']}；登记{trial['enrolled']}对，完整{trial['complete']}对，失败{trial['failed']}对；"
                         f"订阅调用{trial['model_calls']}/{trial['max_model_calls']}次；主要指标：可检验结构比例。")
    if closed:
        replaced = closed['replacements']
        lines.append(f"- REJECTED（驳回，累计）：{closed['REJECTED']} 条")
        lines.append(f"- SUPERSEDED（被新版替代，累计）：{closed['SUPERSEDED']} 条" + ('' if not replaced else '；旧→新 ' + '；'.join(f"{p['id']}→{p['replaced_by']}" for p in replaced[:8])))
    disk = report['disk']
    budget = f"，程序合计 {disk['program_gb']}GB / 预算 {disk['budget_gb']}GB（{disk['budget_pct']}%）" if disk.get('program_gb') is not None else ''
    lines += ['', '## 运行健康', '', f"- 磁盘可用 {disk['free_gb']}GB，数据库 {disk['db_gb']}GB，备份 {disk['backups_gb']}GB" + budget + ('（超过警戒线）' if disk['warning'] else '')]
    if report['calendar_warning']:
        lines.append(f"- {report['calendar_warning']['year']}年交易日历尚未录入，距年底 {report['calendar_warning']['days_left']} 天。")
    return '\n'.join(lines) + '\n'


def weekly_report(store, config, at=None, *, window_end=None):
    from .evaluation import SCORE_METHOD
    at = normalize_time(at or now())
    from .selfcheck import run as selfcheck
    selfcheck(store, config, at, generate=True)
    report = collect(store, config, at, window_end=window_end)
    year, week, _ = local(window_end or at).isocalendar()
    folder = store.root / 'workflow' / 'evaluation' / SCORE_METHOD / 'weekly'
    stem = f'{year}-W{week:02d}-' + digest(json.dumps(report, sort_keys=True))[:12]
    json_write(folder / (stem + '.json'), report)
    (folder / (stem + '.md')).write_text(markdown(report), encoding='utf-8')
    return {'status': 'SUCCEEDED', 'report': str((folder / (stem + '.md')).relative_to(store.root)), 'week': stem}
