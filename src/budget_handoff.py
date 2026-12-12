"""Immutable bounded handoffs retaining the original accounting period (D118/D137)."""
from __future__ import annotations

from flab.ids import hash_obj
from flab.ledger import read_complete
from flab.timeutil import parse_iso

LEGACY_VERSION = "budget_handoff_v1"
VERSION = "budget_handoff_v2"
MAX_LINKS = 2
EXPANSION_VERSION = "budget_handoff_v3"
CONFIG_HANDOFF_VERSION = "budget_handoff_v4"
CREDITS_HANDOFF_VERSION = "budget_handoff_v5"
CAP_HANDOFF_VERSION = "budget_handoff_v6"
GPT_CAP_HANDOFF_VERSION = "budget_handoff_v7"
ADVISORY_CREDITS_HANDOFF_VERSION = "budget_handoff_v8"
MARKET_REFRESH_HANDOFF_VERSION = "budget_handoff_v9"
MAX_CONFIG_LINKS = 4
# Each run_config upgrade inside a live window is authorized by its own PLAN decision.
CONFIG_HANDOFF_AUTHORIZATIONS = frozenset({"PLAN D151", "PLAN D152", "PLAN D157", "PLAN D158", "PLAN D160", "PLAN D165"})


def superseded(campaign_id, rows):
    return any(isinstance(r.get("campaign", {}).get("budget_handoff"), dict)
               and r["campaign"]["budget_handoff"].get("source_campaign_id") == campaign_id
               for r in rows)


def registered(campaign_id, rows):
    own = [r for r in rows if r["campaign"]["campaign_id"] == campaign_id]
    if not own or any(r["sha256"] != hash_obj(r["campaign"]) or
                      r["sha256"] != own[0]["sha256"] for r in own):
        raise ValueError("handoff requires an intact registered campaign")
    return own[0]["campaign"]


def _legacy_source(policy, rows):
    """Validate the complete, immutable link without modifying either registration."""
    setting = policy.get("budget_handoff")
    if policy.get("version") != "continuous_v9" or not isinstance(setting, dict) \
            or set(setting) != {"version", "source_campaign_id", "source_sha256",
                                "accounting_start", "authorization"} \
            or setting["version"] != LEGACY_VERSION or setting["authorization"] != "PLAN D118" \
            or any(k in policy for k in ("rollover", "series_id", "series_sha256", "window_index")):
        raise ValueError("explicit single-window budget handoff required")
    old = registered(setting["source_campaign_id"], rows)
    if old["campaign_id"] == policy["campaign_id"] or setting["source_sha256"] != hash_obj(old) \
            or setting["accounting_start"] != old["budget_window_start"] \
            or any(k in old for k in ("budget_handoff", "rollover", "series_id")):
        raise ValueError("handoff source or accounting start differs from registration")
    if not parse_iso(old["budget_window_start"]) < parse_iso(policy["budget_window_start"]) \
            < parse_iso(old["budget_window_end"]):
        raise ValueError("handoff must start inside the source window")
    successors = [r["campaign"] for r in rows if
                  isinstance(r["campaign"].get("budget_handoff"), dict) and
                  r["campaign"]["budget_handoff"].get("source_campaign_id") == old["campaign_id"]]
    if any(r["campaign_id"] != policy["campaign_id"] for r in successors):
        raise ValueError("handoff source already has a successor")
    return old


def ancestors(policy, rows, *, seen=()):
    """Validate up to two immutable links; v1 rules remain unchanged."""
    if isinstance(policy.get("budget_handoff"), dict) and policy["budget_handoff"].get("version") == MARKET_REFRESH_HANDOFF_VERSION:
        if seen:
            raise ValueError("D164 market refresh handoff must be terminal")
        return market_refresh_ancestors(policy, rows)
    if isinstance(policy.get("budget_handoff"), dict) and policy["budget_handoff"].get("version") in (CONFIG_HANDOFF_VERSION, CREDITS_HANDOFF_VERSION, CAP_HANDOFF_VERSION, GPT_CAP_HANDOFF_VERSION, ADVISORY_CREDITS_HANDOFF_VERSION):
        return config_handoff_ancestors(policy, rows, seen=seen)
    if isinstance(policy.get('budget_handoff'),dict) and policy['budget_handoff'].get('version')==EXPANSION_VERSION:
        if seen:
            raise ValueError('v3 is terminal; fourth handoff is forbidden')
        return expansion_ancestors(policy, rows)
    if len(seen) >= MAX_LINKS:
        raise ValueError("handoff exceeds two links")
    identity = policy.get("campaign_id")
    if not isinstance(identity, str) or not identity or identity in seen:
        raise ValueError("handoff identity cycle")
    setting = policy.get("budget_handoff")
    if not isinstance(setting, dict):
        raise ValueError("explicit budget handoff required")
    if setting.get("version") == LEGACY_VERSION:
        return [_legacy_source(policy, rows)]
    if policy.get("version") != "continuous_v10" or set(setting) != {
            "version", "source_campaign_id", "source_sha256", "accounting_start", "authorization"} \
            or setting.get("version") != VERSION or setting.get("authorization") != "PLAN D137" \
            or any(k in policy for k in ("rollover", "series_id", "series_sha256", "window_index")):
        raise ValueError("explicit bounded v2 handoff required")
    old = registered(setting["source_campaign_id"], rows)
    if old["campaign_id"] in (*seen, identity) or setting["source_sha256"] != hash_obj(old):
        raise ValueError("handoff source identity or hash differs")
    previous = ancestors(old, rows, seen=(*seen, identity)) if "budget_handoff" in old else []
    chain = [old, *previous]
    if len(chain) > MAX_LINKS or len({p["campaign_id"] for p in chain}) != len(chain) \
            or any(p["campaign_id"] in (*seen, identity) for p in chain):
        raise ValueError("handoff exceeds two links or repeats an ancestor")
    if any(k in old for k in ("rollover", "series_id", "series_sha256", "window_index")):
        raise ValueError("handoff source cannot be a rollover series")
    start, end = parse_iso(policy["budget_window_start"]), parse_iso(policy["budget_window_end"])
    if not parse_iso(old["budget_window_start"]) < start < parse_iso(old["budget_window_end"]) \
            or not start < end <= parse_iso(old["budget_window_end"]):
        raise ValueError("v2 handoff cannot extend or leave the source window")
    if setting["accounting_start"] != chain[-1]["budget_window_start"]:
        raise ValueError("handoff must retain the root accounting start")
    for key in ("weekly_attempt_caps", "run_config_sha256", "quota_policy_sha256",
                "expected_new_questions", "repair_reserve", "urgent_slack_s"):
        if policy.get(key) != old.get(key):
            raise ValueError("v2 handoff must preserve source caps and fixed configuration")
    if not isinstance(policy.get("venues"), list) or not policy["venues"] \
            or not set(policy["venues"]) <= {"main", "minibench"}:
        raise ValueError("D137 handoff permits only approved competition venues")
    successors = [r["campaign"] for r in rows if
                  isinstance(r["campaign"].get("budget_handoff"), dict) and
                  r["campaign"]["budget_handoff"].get("source_campaign_id") == old["campaign_id"]]
    if any(r["campaign_id"] != identity for r in successors):
        raise ValueError("handoff source already has a successor")
    return chain


def source(policy, rows):
    return ancestors(policy, rows)[0]


def overlap_ids(policy, rows):
    return {p["campaign_id"] for p in ancestors(policy, rows)}


def accounting_start(root, runtime):
    """Budget admits work only for the registered successor, counting old usage too."""
    rows = read_complete(root / "continuous_campaigns.jsonl")
    # v10 never admits an unregistered policy, even if handoff is stripped.
    # Older standalone budget contracts retain their original compatibility.
    if runtime.get("version") in ("continuous_v10", "continuous_v11", "continuous_v12"):
        policy = {k: v for k, v in runtime.items() if k != "questions"}
        if hash_obj(registered(runtime["campaign_id"], rows)) != hash_obj(policy):
            raise ValueError("v10 budget runtime differs from registration")
        if runtime.get("version") == "continuous_v12":
            import discovery
            import market_policy
            discovery.validate(policy)
            market_policy.validate(policy)
    if superseded(runtime["campaign_id"], rows):
        raise ValueError("campaign has been superseded")
    registered_handoff = any(r["campaign"]["campaign_id"] == runtime["campaign_id"]
                             and "budget_handoff" in r["campaign"] for r in rows)
    if "budget_handoff" not in runtime and not registered_handoff:
        return parse_iso(runtime["budget_window_start"])
    # The continuous scheduler adds only its mutable question queue to the policy.
    policy = {k: v for k, v in runtime.items() if k != "questions"}
    chain = ancestors(policy, rows)
    if hash_obj(registered(policy["campaign_id"], rows)) != hash_obj(policy):
        raise ValueError("handoff runtime differs from registered successor")
    return parse_iso(chain[-1]["budget_window_start"])


def expansion_ancestors(policy, rows):
    """Exactly D105 -> D118 -> D137 -> D139; old v1/v2 limits do not change."""
    import discovery
    import market_policy
    setting = policy['budget_handoff']
    if policy.get('version')!='continuous_v11' or set(setting)!={
            'version','source_campaign_id','source_sha256','accounting_start','authorization'} or \
            setting.get('authorization')!='PLAN D139' or \
            any(k in policy for k in ('rollover','series_id','series_sha256','window_index')):
        raise ValueError('explicit terminal D139 v3 handoff required')
    old=registered(setting['source_campaign_id'],rows)
    if old.get('version')!='continuous_v10' or old.get('budget_handoff',{}).get('version')!=VERSION or \
            old['campaign_id']==policy['campaign_id'] or setting['source_sha256']!=hash_obj(old):
        raise ValueError('D139 requires exact registered D137 source')
    chain=[old,*ancestors(old,rows)]
    if len(chain)!=3 or len({p['campaign_id'] for p in chain})!=3 or \
            policy['campaign_id'] in {p['campaign_id'] for p in chain}:
        raise ValueError('D139 requires exactly three immutable ancestors')
    if setting['accounting_start']!=chain[-1]['budget_window_start']:
        raise ValueError('D139 must preserve root accounting start')
    start,end=parse_iso(policy['budget_window_start']),parse_iso(policy['budget_window_end'])
    if not parse_iso(old['budget_window_start'])<start<parse_iso(old['budget_window_end']) or \
            policy['budget_window_end']!=old['budget_window_end'] or not start<end:
        raise ValueError('D139 must preserve the original finite end')
    for key in ('weekly_attempt_caps','run_config_sha256','quota_policy_sha256',
                'expected_new_questions','repair_reserve','urgent_slack_s'):
        if policy.get(key)!=old.get(key):
            raise ValueError('D139 must preserve source caps and fixed configuration')
    if policy.get('venues')!=['main','minibench','market_pulse'] or old.get('venues')!=['main','minibench']:
        raise ValueError('D139 adds only Market Pulse to the existing live venues')
    discovery.validate(policy);market_policy.validate(policy)
    successors=[r['campaign'] for r in rows if isinstance(r['campaign'].get('budget_handoff'),dict)
                and r['campaign']['budget_handoff'].get('source_campaign_id')==old['campaign_id']]
    if any(r['campaign_id']!=policy['campaign_id'] for r in successors):
        raise ValueError('handoff source already has a successor')
    return chain


def market_refresh_ancestors(policy, rows):
    """D164 changes only the exact MP policy and versions, preserving all source accounting."""
    import discovery
    import market_policy as MP
    setting = policy.get("budget_handoff")
    if policy.get("version") != MP.CAMPAIGN_VERSION_V2 or not isinstance(setting, dict) or set(setting) != {
            "version", "source_campaign_id", "source_sha256", "accounting_start", "authorization"} \
            or setting.get("version") != MARKET_REFRESH_HANDOFF_VERSION or setting.get("authorization") != "PLAN D164" \
            or any(k in policy for k in ("rollover", "series_id", "series_sha256", "window_index")):
        raise ValueError("explicit D164 Market Pulse refresh handoff required")
    old = registered(setting["source_campaign_id"], rows)
    if old.get("version") != "continuous_v11" or hash_obj(old.get("market_pulse")) != hash_obj(MP.SETTING) \
            or setting["source_sha256"] != hash_obj(old) \
            or any(k in old for k in ("rollover", "series_id", "series_sha256", "window_index")):
        raise ValueError("D164 must preserve exact registered v11 source")
    discovery.validate(old)
    MP.validate(old)
    chain = [old, *(ancestors(old, rows) if "budget_handoff" in old else [])]
    ids = {p["campaign_id"] for p in chain}
    if len(ids) != len(chain) or not isinstance(policy.get("campaign_id"), str) \
            or not policy["campaign_id"] or policy["campaign_id"] in ids:
        raise ValueError("D164 handoff repeats an ancestor")
    if setting["accounting_start"] != chain[-1]["budget_window_start"]:
        raise ValueError("D164 must preserve root accounting start")
    start, end = parse_iso(policy["budget_window_start"]), parse_iso(policy["budget_window_end"])
    if not parse_iso(old["budget_window_start"]) < start < end \
            or policy["budget_window_end"] != old["budget_window_end"]:
        raise ValueError("D164 must preserve the source's finite window end")
    if start >= parse_iso(MP.DEPLOY_BEFORE):
        raise ValueError("D164 handoff must precede the preregistered deployment deadline")
    mutable = {"campaign_id", "version", "market_pulse", "budget_window_start", "budget_handoff"}
    if hash_obj({k: v for k, v in policy.items() if k not in mutable}) != hash_obj({k: v for k, v in old.items() if k not in mutable}):
        raise ValueError("D164 must preserve source caps, configuration, venues and schedule")
    discovery.validate(policy)
    MP.validate(policy)
    successors = [r["campaign"] for r in rows if isinstance(r["campaign"].get("budget_handoff"), dict)
                  and r["campaign"]["budget_handoff"].get("source_campaign_id") == old["campaign_id"]]
    if any(r["campaign_id"] != policy["campaign_id"] for r in successors):
        raise ValueError("handoff source already has a successor")
    return chain


def config_handoff_ancestors(policy, rows, *, seen=()):
    """Bounded config/policy upgrades with separately authorized exact cap changes."""
    import discovery
    import market_policy
    if len(seen) >= MAX_CONFIG_LINKS:
        raise ValueError("config handoff exceeds link bound")
    identity = policy.get("campaign_id")
    if not isinstance(identity, str) or not identity or identity in seen:
        raise ValueError("handoff identity cycle")
    setting = policy.get("budget_handoff")
    credits_handoff = isinstance(setting, dict) and setting.get("version") == CREDITS_HANDOFF_VERSION
    cap_handoff = isinstance(setting, dict) and setting.get("version") == CAP_HANDOFF_VERSION
    gpt_cap_handoff = isinstance(setting, dict) and setting.get("version") == GPT_CAP_HANDOFF_VERSION
    advisory_credits = isinstance(setting, dict) and setting.get("version") == ADVISORY_CREDITS_HANDOFF_VERSION
    policy_handoff = credits_handoff or cap_handoff or gpt_cap_handoff or advisory_credits
    d165 = isinstance(setting, dict) and setting.get("authorization") == "PLAN D165"
    campaign_version = "continuous_v12" if d165 else "continuous_v11"
    if policy.get("version") != campaign_version or not isinstance(setting, dict) or set(setting) != {
            "version", "source_campaign_id", "source_sha256", "accounting_start", "authorization"} \
            or setting.get("version") not in (CONFIG_HANDOFF_VERSION, CREDITS_HANDOFF_VERSION, CAP_HANDOFF_VERSION, GPT_CAP_HANDOFF_VERSION, ADVISORY_CREDITS_HANDOFF_VERSION) \
            or (setting.get("authorization") != "PLAN D156" if advisory_credits else
                setting.get("authorization") != "PLAN D155" if gpt_cap_handoff else
                setting.get("authorization") != "PLAN D154" if cap_handoff else
                setting.get("authorization") != "PLAN D153" if credits_handoff else
                setting.get("authorization") not in CONFIG_HANDOFF_AUTHORIZATIONS) \
            or any(k in policy for k in ("rollover", "series_id", "series_sha256", "window_index")):
        raise ValueError("explicit bounded D151/D152 v4, D153 v5, D154 v6, D155 v7 or D156 v8 config handoff required")
    old = registered(setting["source_campaign_id"], rows)
    if old.get("version") != campaign_version or old["campaign_id"] in (*seen, identity) \
            or setting["source_sha256"] != hash_obj(old) \
            or any(k in old for k in ("rollover", "series_id", "series_sha256", "window_index")):
        raise ValueError("config handoff source identity, version or hash differs")
    if d165:
        # Validate D164 independently under its original terminal-link rules.
        if seen or old.get("budget_handoff", {}).get("version") != MARKET_REFRESH_HANDOFF_VERSION:
            raise ValueError("D165 requires the registered D164 source and must be terminal")
        mutable = {"campaign_id", "budget_window_start", "budget_handoff", "run_config_sha256"}
        if hash_obj({k: v for k, v in policy.items() if k not in mutable}) != hash_obj(
                {k: v for k, v in old.items() if k not in mutable}):
            raise ValueError("D165 may only change the run configuration")
        previous = market_refresh_ancestors(old, rows)
    elif setting["authorization"] == "PLAN D158":
        # The current weekly window already has four links. Verify its registered
        # D157 source as a complete chain under the original four-link limit.
        if seen or old["campaign_id"] != "d157_agy_routing_20261117" or old.get("budget_handoff", {}).get("authorization") != "PLAN D157":
            raise ValueError("D158 requires the registered D157 source and must be terminal")
        previous = ancestors(old, rows)
    else:
        previous = ancestors(old, rows, seen=(*seen, identity)) if "budget_handoff" in old else []
    chain = [old, *previous]
    if len({p["campaign_id"] for p in chain}) != len(chain) \
            or any(p["campaign_id"] in (*seen, identity) for p in chain):
        raise ValueError("config handoff repeats an ancestor")
    if setting["accounting_start"] != chain[-1]["budget_window_start"]:
        raise ValueError("config handoff must preserve root accounting start")
    start, end = parse_iso(policy["budget_window_start"]), parse_iso(policy["budget_window_end"])
    if not parse_iso(old["budget_window_start"]) < start < parse_iso(old["budget_window_end"]) \
            or policy["budget_window_end"] != old["budget_window_end"] or not start < end:
        raise ValueError("config handoff must stay inside and preserve the source window end")
    if gpt_cap_handoff:
        if old.get("weekly_attempt_caps") != {"claude": 200, "gemini": 200, "gpt": 130} \
                or policy.get("weekly_attempt_caps") != {"claude": 200, "gemini": 200, "gpt": 200}:
            raise ValueError("D155 permits only GPT weekly cap 130 -> 200")
    elif cap_handoff:
        if old.get("weekly_attempt_caps") != {"claude": 130, "gemini": 200, "gpt": 130} \
                or policy.get("weekly_attempt_caps") != {"claude": 200, "gemini": 200, "gpt": 130}:
            raise ValueError("D154 permits only Claude weekly cap 130 -> 200")
    elif policy.get("weekly_attempt_caps") != old.get("weekly_attempt_caps"):
        raise ValueError("config handoff must preserve source caps")
    for key in ("run_config_sha256" if policy_handoff else "quota_policy_sha256", "expected_new_questions",
                "repair_reserve", "urgent_slack_s", "venues", "discovery", "market_pulse"):
        if policy.get(key) != old.get(key):
            raise ValueError("config handoff must preserve source caps, venues and schedule policy")
    changed_key = "quota_policy_sha256" if policy_handoff else "run_config_sha256"
    if not isinstance(policy.get(changed_key), str) or not policy[changed_key] or policy[changed_key] == old.get(changed_key):
        raise ValueError(f"config handoff requires a changed {changed_key}")
    discovery.validate(policy)
    market_policy.validate(policy)
    successors = [r["campaign"] for r in rows if isinstance(r.get("campaign", {}).get("budget_handoff"), dict)
                  and r["campaign"]["budget_handoff"].get("source_campaign_id") == old["campaign_id"]]
    if any(r["campaign_id"] != identity for r in successors):
        raise ValueError("handoff source already has a successor")
    return chain
