"""Interpret research and collection receipts without changing the original observations."""
import re


def attempt_outcome(source, status):
    if status == 'OK':
        return 'SUCCESS'
    if source in ('eastmoney_daily', 'sina_daily'):
        if status == 'ACCEPTED':
            return 'SUCCESS'
        if status == 'SKIPPED':
            return 'NOT_ATTEMPTED'
    if status == 'PARTIAL' and source in ('financials', 'market_comparison', 'research_budget'):
        return 'COVERAGE_GAP'
    return 'FAILURE'


def subscription_issue(source, detail):
    """Only a model step can diagnose this project's ChatGPT subscription."""
    if source not in ('research_analysis', 'research_pipeline', 'review_analysis'):
        return None
    if re.search(r'登录|认证|unauthorized|not logged in', detail, re.I):
        return 'AUTH'
    if re.search(r'额度|quota|rate.?limit|usage.?limit', detail, re.I):
        return 'QUOTA'
    return None
