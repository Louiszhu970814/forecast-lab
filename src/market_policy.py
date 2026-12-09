"""Predeclared Market Pulse 26Q4 policy; never adjusted from open forecasts."""
from flab.ids import hash_obj

VERSION = 'market_pulse_v1'
VERSION_V2 = 'market_pulse_v2'
CAMPAIGN_VERSION_V2 = 'continuous_v12'
PROJECT_ID = 33131
DEPLOY_BEFORE = '2026-12-14T16:00:00Z'
SETTING = {'version':VERSION,'project_id':PROJECT_ID,'slug':'market-pulse-26q4',
           'first_forecast':'first_eligible_spare_capacity','updates':0,
           'comment':'private_per_child','priority':'after_main_and_minibench',
           'reserve_both_tiers_for_expected_arrivals':True}
SETTING_V2 = {**SETTING, 'version': VERSION_V2, 'updates': 1, 'refresh_before_close_s': 21600}


def validate(policy):
    present='market_pulse' in policy.get('venues',[])
    expected = {'continuous_v11': SETTING, CAMPAIGN_VERSION_V2: SETTING_V2}.get(policy.get('version'))
    if present and (expected is None or policy.get('market_pulse') != expected):
        raise ValueError('exact predeclared Market Pulse policy required')
    if present and policy.get('version') == CAMPAIGN_VERSION_V2:
        setting = policy['market_pulse']
        if hash_obj(setting) != hash_obj(SETTING_V2):
            raise ValueError('exact typed Market Pulse refresh policy required')
    if not present and 'market_pulse' in policy:
        raise ValueError('Market Pulse policy requires its venue')


def refresh_enabled(policy):
    """Only a correctly configured D164 campaign may schedule a refresh."""
    validate(policy)
    return policy.get('version') == CAMPAIGN_VERSION_V2 and 'market_pulse' in policy.get('venues', [])
