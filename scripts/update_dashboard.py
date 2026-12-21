"""
App Growth Dashboard — Auto Update Script
Queries BigQuery directly. No Claude/Anthropic API. $0 token cost.
Cost data is managed manually via the Budget tab in the dashboard (localStorage).
"""
import json, os, datetime, calendar
from google.cloud import bigquery

PROJECT = "chotot-dwh"
# First month the dashboard covers. Every query below filters on this same date;
# keep them in step, and note the workbook the sheet half reads is per-year too
# (see TARGET_YEAR), so a 2027 rollover touches more than this line.
DATA_START_MONTH = datetime.date(2026, 1, 1)
DATA_JSON = os.path.join(os.path.dirname(__file__), '..', 'data.json')

client = bigquery.Client(project=PROJECT)

def run(sql):
    return [dict(r) for r in client.query(sql).result()]

def to_date(val):
    if isinstance(val, datetime.date): return val
    return datetime.datetime.strptime(str(val)[:10], '%Y-%m-%d').date()

def month_label(d, today):
    label = d.strftime("%b %Y")
    return label + "*" if d >= datetime.date(today.year, today.month, 1) else label

def get_arr(rows, key, months, channel=None):
    lookup = {}
    for r in rows:
        m = to_date(r['month'])
        ch = str(r.get('channel', r.get('channelGrouping', '')))
        if channel is None or ch == channel:
            lookup[m] = r.get(key)
    return [lookup.get(m) for m in months]

def safe_div(a, b):
    return round(a/b, 4) if a and b else None

def daily(arr, days):
    return [round(arr[i]/days[i]) if arr[i] else None for i in range(len(arr))]

def pad(arr, length, val=None):
    return list(arr) + [val]*(length-len(arr))

def stale(section, key):
    """A section's values from the previous run, padded to the current spine.

    Every fallback below reaches for last night's array, and the spine is built
    from the maturity probe rather than from the arrays themselves, so it can
    carry a month the stored copy never had — month rollover during an outage is
    exactly when that happens. Padding is what keeps the `range(n)` loops that
    read these from running off the end; the extra slots render as "—".
    """
    return pad(D[section].get(key, []), n)

# Every section below is wrapped in try/except so one broken query cannot stop
# the other seven from publishing: the handler keeps whatever that section had in
# the previous data.json and the run carries on. The price of that is silence. On
# 2026-08-22 and 08-23 the camp-detail query died on an upstream column rename,
# both runs went green, and section 6 plus the "data đến" badge served 08-19
# figures for two days while every other section moved — nobody was told,
# because nothing had failed.
#
# So each handler now also records itself here, and the workflow turns a
# non-empty list into a failed run in a step that comes *after* the commit. That
# ordering is the whole point: the sections that did work still ship, and the
# failure notification still goes out. Do not make this script exit non-zero
# instead — that runs before the commit and would freeze all eight sections to
# punish one.
SKIPPED_FILE = '/tmp/dashboard_skipped_sections.txt'
SKIPPED = []

def note_skipped(section, err):
    SKIPPED.append(f"{section}: {err}")
    print(f"  WARNING {section} skipped: {err}")
    # GitHub renders this as an annotation on the run page, so the reason is
    # visible without opening the log.
    print(f"::error title=Dashboard section skipped::{section}: {err}")

print("Loading current data.json...")
with open(DATA_JSON) as f:
    D = json.load(f)

print("Querying BigQuery...")
today = datetime.date.today()

# ── Cohort maturity ─────────────────────────────────────────────────────────
# A retention rate with an H-day horizon is structurally zero for the newest H
# days — someone who installed yesterday cannot have a D7 yet. Dividing SUM(dN)
# by SUM(d0) over a running month therefore puts real returners over a
# denominator padded with cohorts that never had the chance to return, and the
# fresher the month the harder it drags. Measured 2026-08-11: August NURR D7 was
# published as 3.8% when the honest figure over matured cohorts is 13.0%, a 3.4x
# understatement on the number people read first. Same cause behind a campaign's
# RR D1 reading 24.3% against a true 30.8% in section 6, which is how this was
# found — someone compared the dashboard with Looker Studio and the two agreed on
# a number that was wrong in both places.
#
# So every rate below is computed only over cohorts old enough to have the
# metric, with the cutoff read from the data rather than assumed: the last day
# the column is actually populated, floored at max_date - horizon so one freak
# zero cannot drag the window backwards. Absolute counts (d0, install, cost)
# keep the full window — they are not cohort metrics, and trimming them would
# make this section contradict the Cost column.
#
# `lead7` is the exception among the counts, because it *is* a cohort metric: it
# counts new users who contacted within 7 days of installing, so a cohort from
# yesterday has only had one of its seven days. Unlike d7 it is not structurally
# zero while it waits — it fills in gradually — which makes it more dangerous,
# not less: the number looks plausible at every moment and simply runs low. It
# therefore gets the same cutoff as the rates, and the cost it is divided by is
# trimmed to match, so Cost/Lead compares the same days on both sides.
#
# Two failure modes have to stay separate, because only one of them is benign:
#   maturity — the window ends at max_date - horizon. Expected, and the partial
#     month is still publishable: its numerator and denominator agree.
#   staleness — the column stopped publishing *earlier* than that. Then the
#     window is short for a reason that has nothing to do with cohort age and
#     the affected months must be blanked, not shown as a decline. `m1` in the
#     activation table has been broken this way since 2026-04-13 (populated
#     04-01..04-12, dead 04-13..05-17, back 05-18..06-15, nothing since) and was
#     publishing Apr 7.4% / May 12.4% / Jun 9.0% against Mar 29.8% — read on the
#     dashboard as a retention collapse that never happened.
MAT_HORIZON = {'d1': 1, 'd7': 7, 'm1': 31, 'lead7': 7}
# Fraction of a month's in-window days that may be missing before the month is
# blanked instead of published. The activation table's d7 has exactly two holes
# (2026-07-07, 2026-07-08 — d7 = 0 while both neighbours are ~1,480, an upstream
# gap, not maturity) and blanking July D7 over 2 days out of 31 would lose more
# than it protects; it understates July by ~6%, so it is flagged instead.
MAT_GAP_TOLERANCE = 0.10
# When a column is stale, a month also has to cover most of itself to be worth
# showing: June m1 has no holes below its cutoff only because the cutoff is
# 06-15, i.e. half the month is simply absent.
MAT_MIN_COVER = 0.80

# lead7 is NULL for ret90, which has no such column — _build_maturity skips a
# metric a source does not carry rather than reporting it as an empty window.
mat_rows = run("""
SELECT src, dt, d1 > 0 AS has_d1, d7 > 0 AS has_d7, m1 > 0 AS has_m1,
       lead7 > 0 AS has_lead7 FROM (
  SELECT 'act' AS src, visit_date AS dt, SUM(d1) AS d1, SUM(d7) AS d7, SUM(m1) AS m1,
         SUM(user_1lead_7d) AS lead7
  FROM ct_digital.dashboard__retention_mapping_activation_by_source_campaign
  WHERE return_status='new' AND campaign='all' AND channel='all' AND vertical_user='all'
    AND visit_date >= '2026-01-01'
  GROUP BY 1, 2
  UNION ALL
  SELECT 'ret90', min_date, SUM(d1), SUM(d7), SUM(m1), NULL
  FROM ct_digital.dashboard__retention_90d
  WHERE new_status='return' AND min_date >= '2026-01-01'
  GROUP BY 1, 2
)
""")

def _build_maturity(rows):
    """Per (source, metric): the last cohort date whose rate is trustworthy, the
    days missing below it, and whether the column is stale rather than merely
    immature.

    Read at the 'all' grain on purpose. At that grain a zero is unambiguously a
    hole — a day with 30k+ new users cannot have 0 returners — whereas per
    campaign a zero is often the truth, so the same test applied there would
    quietly delete real 0% rows. The calendar derived here is then handed down to
    the per-campaign queries as a date cutoff.
    """
    out = {}
    for src in sorted({str(r['src']) for r in rows}):
        days = sorted((to_date(r['dt']), r) for r in rows if str(r['src']) == src)
        if not days:
            continue
        max_date = days[-1][0]
        for metric, horizon in MAT_HORIZON.items():
            flag = 'has_' + metric
            # A column the source does not carry comes back NULL on every row.
            # That is not an empty window, it is a question that does not apply,
            # so leave the key out entirely: the report stops printing a phantom
            # "ret90.lead7 — no data" line, and anyone who asks for the cutoff
            # anyway falls through mat_through's 1970 guard and gets nothing.
            if all(r[flag] is None for _, r in days):
                continue
            pop = [d for d, r in days if r[flag]]
            mature_end = max_date - datetime.timedelta(days=horizon)
            # No data at all: leave `through` None so callers blank the metric
            # outright instead of dividing by a window that does not exist.
            through = min(max(pop), mature_end) if pop else None
            popset = set(pop)
            gaps = ([d for d, _ in days if d <= through and d not in popset]
                    if through else [])
            out[(src, metric)] = {
                'through': through,
                'gaps': gaps,
                # Strictly earlier than the maturity frontier = the pipeline
                # stopped, not the cohorts being young.
                'stale': bool(through and through < mature_end),
                'max_date': max_date,
            }
    return out

MAT = _build_maturity(mat_rows)

# Every rate on the page now depends on these cutoffs, so a silent failure here
# would not show up as an error — it would show up as a dashboard full of zeros
# and "—", which looks like a bad month rather than a broken script. Refuse to
# write data.json instead: the previous file stays live and CI goes red.
for _src in ('act', 'ret90'):
    _d1 = MAT.get((_src, 'd1'), {}).get('through')
    if _d1 is None:
        raise RuntimeError(
            f"maturity probe returned no usable d1 window for {_src} — refusing to "
            f"rewrite data.json, since every retention rate would be blanked")
    _lag = (today - _d1).days
    if _lag > 10:
        raise RuntimeError(
            f"{_src}.d1 has not published since {_d1} ({_lag} days) — the source "
            f"table has stalled, so the numbers would be stale without saying so")

def mat_through(src, metric):
    """Cutoff as a SQL date literal. Falls back to a date that matches nothing
    when the column is empty, so a broken column yields NULL rates rather than
    silently reverting to the unfiltered (diluted) numbers."""
    t = MAT[(src, metric)]['through'] if (src, metric) in MAT else None
    return (t or datetime.date(1970, 1, 1)).strftime('%Y-%m-%d')

def mat_null(arr, src, metric, months):
    """Blank the months whose window is too short or too holey to publish.

    Applies only to breakage. A month trimmed purely by maturity keeps its value:
    that is the entire point of the cutoff above, and the front end labels the
    date the cohort matured through.
    """
    m = MAT.get((src, metric))
    result = list(arr)
    if not m:
        return result
    through = m['through']
    for i, mth in enumerate(months):
        if i >= len(result):
            break
        if through is None:
            result[i] = None
            continue
        last = min(mth.replace(day=calendar.monthrange(mth.year, mth.month)[1]),
                   m['max_date'])
        win = (min(through, last) - mth).days + 1
        elapsed = (last - mth).days + 1
        gaps = sum(1 for g in m['gaps'] if g.year == mth.year and g.month == mth.month)
        if win <= 0:
            result[i] = None
        elif gaps / win > MAT_GAP_TOLERANCE:
            result[i] = None
        elif m['stale'] and win < MAT_MIN_COVER * elapsed:
            result[i] = None
    return result

for (src, metric), m in sorted(MAT.items()):
    note = ' STALE' if m['stale'] else ''
    if m['gaps']:
        note += ' | %d gap day(s), first %s' % (len(m['gaps']), m['gaps'][0])
    print("  Maturity %s.%s: through %s%s" % (src, metric, m['through'], note))

# MAU / DAU / new users — three independent fetches, three independent fates.
#
# They were one bare run of four queries until Nov 2026, when the grant on
# ct_product.dashboard__user_management_login_monthly was revoked, the 403 came
# straight out of run(), and the script died before the spend sheet was read or
# a single section was built. Seven nightly runs produced no commit at all and
# the published dashboard sat on 11-08 data while FB/GG spend, two new pty
# comparead campaigns and a restarted job adview campaign piled up unseen in
# raw_total. The skipped-section notice could not help either: it runs after the
# commit step, and there was no commit.
#
# Split by table rather than wrapped as one block, because they do NOT share a
# fate. The outage hit one dataset: ct_product. traffic_visit_detail lives in
# chotot_data and was never implicated — and it is the one that matters most
# here, because total_n is the denominator under every rate in sections 2-5.
# Group them and a dead MAU table freezes that denominator while the numerators
# beside it stay live, so each night's run would divide a growing adview count
# by a total_n stuck on the day the grant broke and walk the rate upward on its
# own. Separately, only the columns whose own table is down go stale.
mau_rows, ct_rows, dau_rows, new_rows = [], [], [], []

# MAU + total CT MAU — one table, so genuinely one fate.
try:
    mau_rows = run("""
    SELECT month,
      SUM(mau) as mau_app,
      SUM(CASE WHEN login_status='login' THEN mau END) as mau_login
    FROM ct_product.dashboard__user_management_login_monthly
    WHERE platform IN ('Android','iOS') AND month >= '2026-01-01'
    GROUP BY 1 ORDER BY 1
    """)
    ct_rows = run("""
    SELECT month, SUM(mau) as total_ct_mau
    FROM ct_product.dashboard__user_management_login_monthly
    WHERE month >= '2026-01-01' GROUP BY 1 ORDER BY 1
    """)
    print(f"  MAU: {len(mau_rows)} months")
except Exception as e:
    note_skipped("Overview MAU", e)

# DAU
try:
    dau_rows = run("""
    SELECT DATE_TRUNC(date,MONTH) as month, AVG(daily_dau) as avg_dau
    FROM (SELECT date, SUM(dau) as daily_dau
    FROM ct_product.dashboard__user_management_DAU
    WHERE platform IN ('Android','iOS') AND date >= '2026-01-01' GROUP BY date)
    GROUP BY 1 ORDER BY 1
    """)
    print(f"  DAU: {len(dau_rows)} months")
except Exception as e:
    note_skipped("Overview DAU", e)

# New users by channel — the denominator for sections 2-5, hence its own fate.
try:
    new_rows = run("""
    SELECT DATE_TRUNC(date,MONTH) as month, channelGrouping,
      COUNT(DISTINCT clientId) as new_mau,
      COUNT(DISTINCT CASE WHEN account_id IS NOT NULL THEN clientId END) as new_login_mau
    FROM chotot_data.traffic_visit_detail
    WHERE newVisits=1 AND platform IN ('iOS','Android') AND date >= '2026-01-01'
    GROUP BY 1,2 ORDER BY 1,2
    """)
    print(f"  New users: {len(new_rows)} rows")
except Exception as e:
    note_skipped("New users", e)

# Activation (may fail with 403)
act_rows = []
try:
    # Each NURR divides over its own cohort window — see the maturity block up
    # top. The three windows deliberately differ (D1 through max-1, D7 through
    # max-7, M1 through max-31), so the three rates in one month are not over the
    # same denominator and are not meant to be.
    act_rows = run(f"""
    SELECT DATE_TRUNC(visit_date,MONTH) as month,
      CASE WHEN channel='all' THEN 'Total' ELSE channel END as channel,
      AVG(dau) as avg_new_dau,
      SUM(user_20adview_7d) as adview_total, SUM(user_1lead_7d) as lead_total,
      SUM(save_ad) as save_total,
      SAFE_DIVIDE(SUM(IF(visit_date <= DATE '{mat_through('act','d1')}', d1, 0)),
                  SUM(IF(visit_date <= DATE '{mat_through('act','d1')}', d0, 0))) as nurr_d1,
      SAFE_DIVIDE(SUM(IF(visit_date <= DATE '{mat_through('act','d7')}', d7, 0)),
                  SUM(IF(visit_date <= DATE '{mat_through('act','d7')}', d0, 0))) as nurr_d7,
      SAFE_DIVIDE(SUM(IF(visit_date <= DATE '{mat_through('act','m1')}', m1, 0)),
                  SUM(IF(visit_date <= DATE '{mat_through('act','m1')}', d0, 0))) as nurr_m1
    FROM ct_digital.dashboard__retention_mapping_activation_by_source_campaign
    WHERE return_status='new' AND campaign='all'
    AND vertical_user = 'all'
    AND channel IN ('all','Direct','Organic Search','Paid Search','Display','Growth','Social')
    AND visit_date >= '2026-01-01'
    GROUP BY 1,2 ORDER BY 1,2
    """)
    print(f"  Activation: {len(act_rows)} rows OK")
except Exception as e:
    note_skipped("Activation", e)

# Daily activation — last 90 days by day and channel (for date-range chart)
daily_act_rows = []
try:
    daily_act_rows = run("""
    SELECT visit_date,
      CASE WHEN channel='all' THEN 'Total'
           WHEN channel IN ('Paid Search','Display','Growth') THEN 'Growth'
           ELSE channel END as channel,
      SUM(d0) as new_users,
      SUM(user_20adview_7d) as adview_activated,
      SUM(user_1lead_7d) as lead_activated,
      SUM(save_ad) as save_activated
    FROM ct_digital.dashboard__retention_mapping_activation_by_source_campaign
    WHERE return_status='new' AND campaign='all'
      AND vertical_user='all'
      AND channel IN ('all','Direct','Organic Search','Paid Search','Display','Growth')
      AND visit_date >= DATE_SUB(CURRENT_DATE(), INTERVAL 90 DAY)
    GROUP BY 1,2 ORDER BY 1,2
    """)
    print(f"  Daily activation: {len(daily_act_rows)} rows OK")
except Exception as e:
    note_skipped("Daily activation", e)

# Retention (may fail with 403)
ret_total_rows = []
ret_app_rows = []
ret_web_rows = []
try:
    # Same cohort-window rule as the activation table above, with this table's own
    # cutoffs — they are not the same dates. This one is clean: measured
    # 2026-08-11 it has no missing days at all below its frontier, so the whole
    # correction here is maturity. It moved August D7 from 8.8% to 30.5% and gave
    # July M1 a real 41.2% where the old index-based blanking showed nothing.
    _r90 = lambda metric: (
        f"SAFE_DIVIDE(SUM(IF(min_date <= DATE '{mat_through('ret90', metric)}', {metric}, 0)),"
        f" SUM(IF(min_date <= DATE '{mat_through('ret90', metric)}', d0, 0)))")
    _r90_sel = (f"{_r90('d1')} as ret_d1, {_r90('d7')} as ret_d7, "
                f"{_r90('m1')} as ret_m1")
    ret_total_rows = run(f"""
    SELECT DATE_TRUNC(min_date,MONTH) as month, {_r90_sel}
    FROM ct_digital.dashboard__retention_90d
    WHERE new_status='return' AND min_date >= '2026-01-01'
    GROUP BY 1 ORDER BY 1
    """)
    ret_app_rows = run(f"""
    SELECT DATE_TRUNC(min_date,MONTH) as month, {_r90_sel}
    FROM ct_digital.dashboard__retention_90d
    WHERE new_status='return' AND min_date >= '2026-01-01'
      AND platform IN ('Android','iOS')
    GROUP BY 1 ORDER BY 1
    """)
    ret_web_rows = run(f"""
    SELECT DATE_TRUNC(min_date,MONTH) as month, {_r90_sel}
    FROM ct_digital.dashboard__retention_90d
    WHERE new_status='return' AND min_date >= '2026-01-01'
      AND platform NOT IN ('Android','iOS')
    GROUP BY 1 ORDER BY 1
    """)
    print(f"  Retention: total={len(ret_total_rows)}, app={len(ret_app_rows)}, web={len(ret_web_rows)} rows OK")
except Exception as e:
    note_skipped("Retention", e)
    ret_web_rows = []

# Build month list
#
# Derived from the maturity probe, not from mau_rows. Every section indexes its
# arrays against this spine, so whatever builds it decides whether the dashboard
# can be built at all — and hanging that on the MAU query is what turned one
# revoked table grant into seven days of frozen dashboard in Nov 2026.
#
# The probe is the right source for it precisely because it is the one query
# that is never allowed to fail quietly: the guard above refuses to rewrite
# data.json unless act.d1 and ret90.d1 both came back with a window inside the
# last 10 days. So by the time execution reaches here, max_date is known to
# exist and known to be fresh, which is more than mau_rows ever guaranteed.
#
# Months run from the start of the data to the month holding that latest day —
# consecutive, because every source here is a daily or monthly table with no
# missing months, and because a gap would misalign every array against the
# labels anyway.
_mat_max = max(m['max_date'] for m in MAT.values())
all_months, _m = [], DATA_START_MONTH
while _m <= _mat_max.replace(day=1):
    all_months.append(_m)
    _m = datetime.date(_m.year + _m.month // 12, _m.month % 12 + 1, 1)
months_labels = [month_label(m, today) for m in all_months]
partial = [m for m in months_labels if m.endswith("*")]
n = len(all_months)

# Days per month — partial month uses actual days elapsed (today.day - 1)
def days_in(d):
    if d.year == today.year and d.month == today.month:
        return max(1, today.day - 1)
    if d.month == 12: return 31
    return (datetime.date(d.year, d.month+1, 1) - datetime.timedelta(days=1)).day
days = [days_in(m) for m in all_months]

# Overview. Each of the three reads its own fetch, so one dead table does not
# drag the other two back to last night's values with it.
if mau_rows:
    mau_app   = get_arr(mau_rows, 'mau_app', all_months)
    mau_login = get_arr(mau_rows, 'mau_login', all_months)
    ct_mau    = get_arr(ct_rows, 'total_ct_mau', all_months)
else:
    print("  Using existing overview MAU data")
    mau_app = stale('overview','mau_app'); mau_login = stale('overview','mau_login')
    ct_mau = stale('overview','total_ct_mau')

if dau_rows:
    avg_dau = [round(v) if v else None for v in get_arr(dau_rows, 'avg_dau', all_months)]
else:
    print("  Using existing DAU data")
    avg_dau = stale('overview','avg_dau')

# New users aggregated
ch_map = {}
for r in new_rows:
    m = to_date(r['month'])
    ch = r.get('channelGrouping','')
    ch_map[(m,ch)] = r

def by_ch(ch, key='new_mau'):
    return [ch_map.get((m,ch),{}).get(key, 0) or 0 for m in all_months]

if new_rows:
    direct_n  = by_ch('Direct'); organic_n = by_ch('Organic Search')
    paid_n    = by_ch('Paid Search'); display_n= by_ch('Display')
    growth_crm= by_ch('Growth'); other_n   = by_ch('(Other)')
    growth_n  = [paid_n[i]+display_n[i]+growth_crm[i] for i in range(n)]
    total_n   = [direct_n[i]+organic_n[i]+growth_n[i]+other_n[i] for i in range(n)]
    new_login_total = [
        by_ch('Direct','new_login_mau')[i] + by_ch('Organic Search','new_login_mau')[i] +
        by_ch('Paid Search','new_login_mau')[i] + by_ch('Display','new_login_mau')[i] +
        by_ch('Growth','new_login_mau')[i] + by_ch('(Other)','new_login_mau')[i]
        for i in range(n)]
else:
    # Reached only when traffic_visit_detail itself is down — not when the MAU
    # tables are, which is the split above earning its keep.
    #
    # The three published channel splits come back, not the six queried ones:
    # paid/display/crm are only ever summed into growth_n, and that sum is what
    # was stored. total_n is read back rather than re-summed for the same reason
    # — it is the denominator under every rate in sections 2-5, so it has to be
    # the number those rates were already published against.
    print("  Using existing new-user data")
    direct_n = stale('acquisition','direct'); organic_n = stale('acquisition','organic')
    other_n = stale('acquisition','other'); growth_n = stale('acquisition','growth')
    paid_n = display_n = growth_crm = [None]*n
    total_n = stale('overview','new_mau')
    new_login_total = stale('overview','new_login_mau')

# Activation / NURR
if act_rows:
    def a(ch, key): return get_arr(act_rows, key, all_months, channel=ch)
    adview_total = a('Total','adview_total'); lead_total = a('Total','lead_total')
    save_total = a('Total','save_total')
    nurr_d1=a('Total','nurr_d1'); nurr_d7=a('Total','nurr_d7'); nurr_m1=a('Total','nurr_m1')
    dir_adv=a('Direct','adview_total'); org_adv=a('Organic Search','adview_total')
    paid_adv=a('Paid Search','adview_total'); disp_adv=a('Display','adview_total')
    crm_adv=a('Growth','adview_total')
    growth_adv=[( paid_adv[i] or 0)+(disp_adv[i] or 0)+(crm_adv[i] or 0) for i in range(n)]
    dir_lead=a('Direct','lead_total'); org_lead=a('Organic Search','lead_total')
    paid_lead=a('Paid Search','lead_total'); disp_lead=a('Display','lead_total')
    crm_lead=a('Growth','lead_total')
    growth_lead=[(paid_lead[i] or 0)+(disp_lead[i] or 0)+(crm_lead[i] or 0) for i in range(n)]
    dir_save=a('Direct','save_total'); org_save=a('Organic Search','save_total')
    paid_save=a('Paid Search','save_total'); disp_save=a('Display','save_total')
    crm_save=a('Growth','save_total')
    growth_save=[(paid_save[i] or 0)+(disp_save[i] or 0)+(crm_save[i] or 0) for i in range(n)]
    dir_d1=a('Direct','nurr_d1'); dir_d7=a('Direct','nurr_d7'); dir_m1=a('Direct','nurr_m1')
    org_d1=a('Organic Search','nurr_d1'); org_d7=a('Organic Search','nurr_d7'); org_m1=a('Organic Search','nurr_m1')
    paid_d1=a('Paid Search','nurr_d1'); paid_d7=a('Paid Search','nurr_d7'); paid_m1=a('Total','nurr_m1')
else:
    print("  Using existing activation data")
    adview_total=stale('activation','adview_total'); lead_total=stale('activation','lead_total')
    save_total=stale('activation','save_total')
    nurr_d1=stale('retention','nurr_d1'); nurr_d7=stale('retention','nurr_d7')
    nurr_m1=stale('retention','nurr_m1')
    dir_adv=stale('activation','direct_adview'); org_adv=stale('activation','organic_adview')
    growth_adv=stale('activation','growth_adview')
    dir_lead=stale('activation','direct_lead'); org_lead=stale('activation','organic_lead')
    growth_lead=stale('activation','growth_lead')
    dir_save=stale('activation','direct_save'); org_save=stale('activation','organic_save')
    growth_save=stale('activation','growth_save')
    dir_d1=stale('retention','direct_d1'); dir_d7=stale('retention','direct_d7')
    dir_m1=stale('retention','direct_m1')
    org_d1=stale('retention','organic_d1'); org_d7=stale('retention','organic_d7')
    org_m1=stale('retention','organic_m1')
    paid_d1=stale('growth_channel','nurr_d1'); paid_d7=stale('growth_channel','nurr_d7')
    paid_m1=stale('growth_channel','nurr_m1')

if ret_total_rows:
    tot_d1_bq=get_arr(ret_total_rows,'ret_d1',all_months); tot_d7_bq=get_arr(ret_total_rows,'ret_d7',all_months)
    tot_m1_bq=get_arr(ret_total_rows,'ret_m1',all_months)
    app_d1=get_arr(ret_app_rows,'ret_d1',all_months) if ret_app_rows else tot_d1_bq
    app_d7=get_arr(ret_app_rows,'ret_d7',all_months) if ret_app_rows else tot_d7_bq
    app_m1=get_arr(ret_app_rows,'ret_m1',all_months) if ret_app_rows else tot_m1_bq
    web_d1=get_arr(ret_web_rows,'ret_d1',all_months) if ret_web_rows else [None]*n
    web_d7=get_arr(ret_web_rows,'ret_d7',all_months) if ret_web_rows else [None]*n
    web_m1=get_arr(ret_web_rows,'ret_m1',all_months) if ret_web_rows else [None]*n
else:
    er=D['retention']
    tot_d1_bq=stale('retention','total_d1'); tot_d7_bq=stale('retention','total_d7')
    tot_m1_bq=stale('retention','total_m1')
    app_d1=stale('retention','app_d1') if 'app_d1' in er else tot_d1_bq
    app_d7=stale('retention','app_d7') if 'app_d7' in er else tot_d7_bq
    app_m1=stale('retention','app_m1') if 'app_m1' in er else tot_m1_bq
    web_d1=stale('retention','web_d1'); web_d7=stale('retention','web_d7')
    web_m1=stale('retention','web_m1')

def daily_or_stored(arr, live, section, key):
    """Per-day average, or the stored one when its monthly total is stale.

    `days` tracks today even for a month whose numbers are frozen, so dividing
    a republished total by a divisor that grows every night walks the per-day
    average down a little each run — a decline that never happened, in the one
    month people read first. Republishing the stored per-day array keeps it
    consistent with the total it was derived from.
    """
    return daily(arr, days) if live else stale(section, key)

tot_d1 = pad(tot_d1_bq, n)
tot_d7 = pad(tot_d7_bq, n)
tot_m1 = pad(tot_m1_bq, n)

prev_month_i = n - 2     # second-to-last = previous (last full) month

# M1 used to be blanked by position — "null the last two indices" — on the
# assumption that a 30-day window always needs the current and previous month to
# finish. That guessed at the calendar instead of reading the table, and got it
# wrong in both directions: it blanked ret90's July M1, which has ten fully
# matured days and a real 41.2%, while happily publishing the activation table's
# Apr/May/Jun M1, which is broken data (see the maturity block up top) and read on
# the dashboard as a fall from 29.8% to 7.4%. mat_null decides from the column
# itself, so the rates come from cohorts that actually matured and the months it
# cannot stand behind are the ones that go blank.
#
# Applied to every published rate, not just the ones known to be broken today. On
# a healthy column it is a no-op, so the cost of that is nothing and it means the
# next column to go stale gets blanked by itself instead of quietly shipping a
# fake decline until someone notices.
nurr_d1 = nurr_d1 if act_rows else D['retention']['nurr_d1']
nurr_d7 = nurr_d7 if act_rows else D['retention']['nurr_d7']
nurr_m1 = nurr_m1 if act_rows else D['retention']['nurr_m1']

_act_d1 = lambda a: mat_null(a, 'act', 'd1', all_months)
_act_d7 = lambda a: mat_null(a, 'act', 'd7', all_months)
_act_m1 = lambda a: mat_null(a, 'act', 'm1', all_months)
_r90_d1 = lambda a: mat_null(a, 'ret90', 'd1', all_months)
_r90_d7 = lambda a: mat_null(a, 'ret90', 'd7', all_months)
_r90_m1 = lambda a: mat_null(a, 'ret90', 'm1', all_months)

nurr_d1 = _act_d1(nurr_d1);  nurr_d7 = _act_d7(nurr_d7);  nurr_m1 = _act_m1(nurr_m1)
dir_d1  = _act_d1(dir_d1);   dir_d7  = _act_d7(dir_d7);   dir_m1  = _act_m1(dir_m1)
org_d1  = _act_d1(org_d1);   org_d7  = _act_d7(org_d7);   org_m1  = _act_m1(org_m1)
paid_d1 = _act_d1(paid_d1);  paid_d7 = _act_d7(paid_d7);  paid_m1 = _act_m1(paid_m1)
tot_d1  = _r90_d1(tot_d1);   tot_d7  = _r90_d7(tot_d7);   tot_m1  = _r90_m1(tot_m1)
app_d1  = _r90_d1(app_d1);   app_d7  = _r90_d7(app_d7);   app_m1  = _r90_m1(app_m1)
web_d1  = _r90_d1(web_d1);   web_d7  = _r90_d7(web_d7);   web_m1  = _r90_m1(web_m1)

# Campaign-level data — latest full month only
campaigns = []
try:
    # Fetch top 30 campaigns per month for ALL full months (Jan → last full month)
    last_full = all_months[prev_month_i]
    last_full_end = (last_full.replace(day=28) + datetime.timedelta(days=4)).replace(day=1).strftime('%Y-%m-%d')
    camp_rows = run(f"""
    SELECT * EXCEPT(rn) FROM (
      SELECT *,
        ROW_NUMBER() OVER (PARTITION BY month ORDER BY new_users DESC) as rn
      FROM (
        SELECT
          DATE_TRUNC(visit_date, MONTH) as month,
          campaign,
          LOWER(campaign) as campaign_lc,
          SUM(d0) as new_users,
          SUM(user_20adview_7d) as activated_adview,
          SUM(user_1lead_7d) as activated_lead,
          SAFE_DIVIDE(SUM(user_20adview_7d), SUM(d0)) as activation_rate,
          -- Restricted to full months already, which hides the maturity problem
          -- for most of the month but not all of it: run this on the 3rd and the
          -- D7 frontier sits at the 27th of the previous month, so the last four
          -- days of the "full" month would still dilute every campaign here.
          SAFE_DIVIDE(SUM(IF(visit_date <= DATE '{mat_through('act','d1')}', d1, 0)),
                      SUM(IF(visit_date <= DATE '{mat_through('act','d1')}', d0, 0))) as nurr_d1,
          SAFE_DIVIDE(SUM(IF(visit_date <= DATE '{mat_through('act','d7')}', d7, 0)),
                      SUM(IF(visit_date <= DATE '{mat_through('act','d7')}', d0, 0))) as nurr_d7
        FROM ct_digital.dashboard__retention_mapping_activation_by_source_campaign
        WHERE return_status = 'new'
          AND campaign NOT IN ('all', '(none)')
          AND channel NOT IN ('all', 'Direct', 'Organic Search', 'web_to_app')
          AND vertical_user = 'all'
          AND LOWER(campaign) NOT LIKE '%web_to_app%'
          AND LOWER(campaign) NOT LIKE '%web2app%'
          AND visit_date >= '2026-01-01' AND visit_date < '{last_full_end}'
        GROUP BY 1, 2, 3
        HAVING SUM(d0) >= 100
      )
    )
    WHERE rn <= 30
    ORDER BY month, new_users DESC
    """)
    def classify_camp(lc):
        if any(k in lc for k in ['pty','property','bds','nha dat','nha_dat','_5010','_5020','_5030','nha_vua','bat_dong_san']): return 'pty'
        if any(k in lc for k in ['job','viec lam','viec_lam','tuyen dung','tuyen_dung']): return 'job'
        if any(k in lc for k in ['veh','vehicle','autox','_2010','_2020','_2030','_2040']): return 'veh'
        if any(k in lc for k in ['gds','elt','electronics','world_cup','awo_rewards','app_install','digital_activate','digital_install']): return 'gds'
        return 'other'
    for r in camp_rows:
        lc = str(r.get('campaign_lc',''))
        m_date = to_date(r['month'])
        campaigns.append({
            'name': str(r['campaign']),
            'vertical': classify_camp(lc),
            'new_users': int(r['new_users']) if r['new_users'] else 0,
            'activated_adview': int(r['activated_adview']) if r['activated_adview'] else 0,
            'activated_lead': int(r['activated_lead']) if r['activated_lead'] else 0,
            'activation_rate': round(float(r['activation_rate']),4) if r['activation_rate'] else None,
            'nurr_d1': round(float(r['nurr_d1']),4) if r['nurr_d1'] else None,
            'nurr_d7': round(float(r['nurr_d7']),4) if r['nurr_d7'] else None,
            'month': m_date.strftime('%b %Y'),
        })
    months_fetched = sorted(set(c['month'] for c in campaigns))
    print(f"  Campaigns: {len(campaigns)} rows OK (months: {months_fetched})")
except Exception as e:
    note_skipped("Campaigns", e)
    campaigns = D.get('campaigns', [])

# ── Detail Camp Performance — Growth team, App phase ────────────────────────
# cost comes from the Google Sheet "[CT] App Growth - performance tracking
# 2026", tab raw_total. Install comes from Airbridge and activation metrics
# from BigQuery. All three are joined on campaign name.
#
# Install used to come from the sheet too — i.e. from each platform's own ads
# manager — and that is what made it disagree with Airbridge. The two count
# different things: a self-attributing network credits itself for a view-through
# it thinks it caused, Airbridge applies one attribution model across every
# channel. The gap is not uniform, which is what made it hard to see: over the
# 27 August campaigns the two totals sit within 0.2% of each other (69,334 vs
# 69,473), most Google campaigns read a few percent LOW in the sheet, and two
# Facebook campaigns read 2x HIGH — ..._2026theme_targeting at 2,244 vs 1,124
# and ..._2026theme at 1,905 vs 820. Netting to zero in aggregate while being
# wrong per campaign is the worst case for a table people read row by row, so
# install is now sourced from Airbridge for every row. Duyen's call, 2026-08-18:
# "tất cả các số install ở đây lấy từ source bảng airbridge chứ k phải từ ads
# manager".
#
# Cost deliberately stays on the sheet: it is real money, it reconciles against
# the target tab, and Airbridge's cost_channel_metric agrees with it to 99-100%
# anyway, so moving it would buy nothing and break that reconciliation.
#
# The sheet is read through the docs.google.com CSV export endpoint rather than
# the Sheets API on purpose: GOOGLE_CREDENTIALS is a user (authorized_user) ADC
# token whose account lacks serviceusage.serviceUsageConsumer on chotot-dwh, so
# any *.googleapis.com call needing a quota project returns 403. docs.google.com
# does not enforce a quota project, so a plain Bearer request works.
SHEET_ID = '1eLdUTKfR9yHcUnnEfyIouZlCiVDPvR6yn3igxdoy8eE'
SHEET_GID = '2065956136'         # raw_total
SHEET_TARGET_GID = '2028964073'  # target
SHEET_DEMAND_GID = '118997184'   # raw_retention

# The target tab's Month column is a bare month number, and the workbook itself
# is per-year ("[CT] App Growth - performance tracking 2026"), so the year has
# to be supplied here. Bump this when a 2027 workbook replaces it.
TARGET_YEAR = 2026

# Growth team / App phase ad accounts -> ad channel. Apple Search Ads is NOT
# here — unlike FB/GG, its cost/install come straight from Airbridge
# (fetch_apple_camp_cost() below) rather than a hand-typed row in raw_total,
# because Duyen has no manual entry for it in the sheet.
#
# ChatGPT Ads is not here either, but for the opposite reason to Apple's: see
# GPT_CAMPAIGN_PREFIX below. Its cost CAN only come from the sheet, so it is
# matched on the campaign name instead of the account name.
GROWTH_ACCOUNTS = {
    'chotot_growth_sgd': 'FB',
    'chotot_pty_app':    'FB',
    'chotot_job_app':    'FB',
    'chotot_veh_app':    'FB',
    'chotot_app_pty':    'GG',
    'chotot_app_veh':    'GG',
    'chotot_app_job':    'GG',
    'chotot_growth_new': 'GG',
}

# The same accounts under the naming scheme raw_total switched to on 2026-12-07:
# Chotot_pty_app -> Meta_App_pty, Chotot_app_job -> Google_App_job, and so on,
# one account per vertical instead of the old mixed scheme. Nobody told the
# script, so for 14 days every FB and GG row fell through GROWTH_ACCOUNTS.get()
# as an unknown account and was dropped: Dec cost read 170.9M VND (Apple only,
# which comes from Airbridge and was never affected) against ~390M actually
# spent, and because last_day below is what month_cover.through is built from,
# the whole dashboard went on claiming "data to 06/12" while BigQuery had
# everything through the 19th.
#
# Matched by prefix, not by the full name, so the next vertical someone opens
# (Meta_App_veh, Google_App_veh) is picked up without another code change —
# the suffix is only ever the vertical, and the vertical is read from the
# sheet's own column, not from here. No row dated before 2026-12-07 uses these
# prefixes, so history is untouched.
GROWTH_ACCOUNT_PREFIXES = (
    ('meta_app',   'FB'),
    ('google_app', 'GG'),
    # TikTok Ads, live since 2026-12-17 (TikTok_App_pty, TikTok_App_job),
    # folded into Growth on Duyen's call 2026-12-21: "Có gom vào, install lấy
    # từ airbridge". Cost is typed into raw_total daily like FB/GG; install
    # comes from Airbridge — see TIKTOK_CAMPAIGN_PREFIX.
    ('tiktok_app', 'TIK'),
)

# Channels kept OUT of fetch_camp_cost()'s last_day, which feeds sheet_max —
# the cap that stops the BigQuery activation/lead queries running ahead of the
# cost the sheet has actually recorded.
#
# GPT: spend is entered from a monthly screenshot, so one row dated at the end
# of the month would drag the cap forward for every other campaign and reopen
# the 2026-08-10 bug (leads counted for days with no matching cost).
# TIK: entered daily alongside FB/GG, but the channel is four days old and its
# entry habit is not proven yet. Leaving it out costs nothing (the cap simply
# stays where FB/GG put it) and a wrong cap is expensive, so it stays out until
# TikTok has a month of entries behind it.
SHEET_LAST_DAY_EXEMPT = {'GPT', 'TIK'}

# Accounts that are SUPPOSED to fall through the two maps above, so the
# unmapped-account warning at the end of fetch_camp_cost() stays quiet about
# them: Apple's cost comes from Airbridge (fetch_apple_camp_cost), not here.
KNOWN_NON_SHEET_PREFIXES = ('apple_ads',)

SHEET_PHASES = {'install', 'activate'}

# ChatGPT Ads, added 2026-11-02 on Duyen's ask ("update thêm channel chat gpt
# ads vào để tính đủ spend và số install"). It splits across BOTH sources,
# which is why it is neither a GROWTH_ACCOUNTS entry nor an Apple-style
# Airbridge-only fetch:
#
#   cost    -> raw_total ONLY. Airbridge carries the campaigns but reports
#              cost_channel_metric = 0 for every one of them (checked
#              2026-11-02, channels 'chatgpt' / 'chatgpt_ads' / 'openai'), so
#              there is no automated spend feed the way there is for Apple.
#   install -> Airbridge ONLY, via fetch_gpt_camp_install(). ChatGPT's own ads
#              manager reports Conversions = 0 on every campaign because it has
#              no install tracking, so the sheet's install column cannot carry
#              a real number here the way it does for FB/GG.
#
# Matching is on the campaign prefix rather than account_name because no
# ChatGPT row exists in raw_total yet (verified 2026-11-02: zero rows matching
# 'gpt' in account_name or campaign_name across all 5,424 data rows). Keying on
# the campaign name means whatever account label Duyen ends up typing, the row
# is picked up with no further code change — and every campaign seen so far
# follows gpt_growth_<vertical>_..., matching the fb_growth_/gg_growth_/
# asa_growth_ convention the other three channels already use.
GPT_CAMPAIGN_PREFIX = 'gpt_growth_'


def _camp_vertical(camp, fallback='other'):
    """Vertical parsed out of the campaign name.

    Used where the sheet cannot supply one. raw_total's vertical column is an
    ARRAYFORMULA that does not recognise the gpt_growth_ prefix and returns
    blank for it (checked 2026-11-02), and the Airbridge-sourced channels have
    no sheet row at all — both would otherwise bucket as 'other' and vanish
    from the vertical filter. The token is matched with underscores on both
    sides so a campaign with "jobs" or "goods" inside a longer word is not a
    false hit, and `re` is not imported in this script.
    """
    return next((v for v in ('job', 'veh', 'pty', 'gds') if f'_{v}_' in camp),
                fallback)

# Growth team / Demand phase ad accounts -> (ad channel, vertical). Section 6's
# table is App phase only; these feed the separate install-only panel under its
# scorecard, added 2026-09-14 on Duyen's ask ("số install đến từ toàn bộ campaign
# thuộc 8 account nhánh demand này. chỉ lấy số install").
#
# The four FB accounts are listed even though raw_retention has no rows for them:
# Duyen, 2026-09-14, "do hiện tại k chạy FB nên sheet đó k có data". Keeping them
# here means the panel starts counting Facebook by itself the day that spend
# resumes, with no code change.
DEMAND_ACCOUNTS = {
    'chotot_job_sgd':         ('FB', 'job'),
    'chotot_veh_sgd':         ('FB', 'veh'),
    'chotot_gds_elt_sgd':     ('FB', 'gds'),
    'chotot_pty_sgd':         ('FB', 'pty'),
    'chotot_job_vnd':         ('GG', 'job'),
    'chotot_veh_dau_new':     ('GG', 'veh'),
    'chotot_gds_elt_dau_new': ('GG', 'gds'),
    'chotot_pty_dau_new':     ('GG', 'pty'),
}


def _sheet_token():
    """Access token for the Drive/Docs export endpoint.

    Handles both a service-account key and a user ADC token so the script keeps
    working if GOOGLE_CREDENTIALS is ever swapped for a proper service account.
    """
    from google.auth.transport.requests import Request as GRequest
    path = os.environ.get('GOOGLE_APPLICATION_CREDENTIALS', '/tmp/gcp-creds.json')
    with open(path) as f:
        info = json.load(f)
    if info.get('type') == 'service_account':
        from google.oauth2 import service_account
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=['https://www.googleapis.com/auth/drive.readonly'])
    else:
        from google.oauth2.credentials import Credentials as UserCredentials
        creds = UserCredentials.from_authorized_user_info(info)
    creds.refresh(GRequest())
    return creds.token


def _sheet_num(v):
    """Sheet numbers carry display thousands separators, e.g. "483,546"."""
    s = str(v or '').replace(',', '').replace('₫', '').strip()
    if not s:
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _sheet_csv(gid):
    """Read one tab of the workbook as a list of CSV rows."""
    import csv, io, urllib.request
    url = (f'https://docs.google.com/spreadsheets/d/{SHEET_ID}'
           f'/export?format=csv&gid={gid}')
    req = urllib.request.Request(
        url, headers={'Authorization': 'Bearer ' + _sheet_token()})
    with urllib.request.urlopen(req, timeout=90) as r:
        text = r.read().decode('utf-8', 'replace')
    return list(csv.reader(io.StringIO(text)))


def fetch_camp_cost():
    """Aggregate cost + install by (month, campaign) for the growth accounts.

    Also returns how far into each month the spend data actually goes. A running
    month is only a few days old, so judging its actual against a whole month's
    target reads as a catastrophic miss when it may well be on pace. The last
    dated row per month is the honest denominator for that, and it has to come
    from here because raw_total is the only day-level source we have.

    Returns (agg, last_day, daily) where last_day maps the month's first-of-month
    date to the latest day seen for it, and daily maps (month, campaign) to
    {day: cost}. The day-level breakdown exists so a cost can be re-summed over a
    shorter window — needed when BigQuery has not published as many days as the
    sheet has, which would otherwise divide a longer stretch of spend by a shorter
    stretch of leads.
    """
    agg, seen, bad_dates = {}, 0, 0
    last_day, daily = {}, {}
    unmapped = {}
    for row in _sheet_csv(SHEET_GID)[1:]:  # [1:] drops the header row
        # Columns N onward hold an unrelated account_name/channel lookup block,
        # so hard-stop at column M.
        row = (row + [''] * 13)[:13]
        date_s, account, camp = row[0].strip(), row[1].strip(), row[2].strip()
        phase, vertical = row[10].strip().lower(), row[11].strip().lower()
        if not date_s or not camp:
            continue
        acct_key = account.lower()
        channel = GROWTH_ACCOUNTS.get(acct_key)
        if channel is None:
            for _pfx, _ch in GROWTH_ACCOUNT_PREFIXES:
                if acct_key.startswith(_pfx):
                    channel = _ch
                    break
        # ChatGPT Ads is matched on the campaign name, not the account name —
        # see GPT_CAMPAIGN_PREFIX. The phase column is also allowed to be blank
        # for these rows: it is a brand-new entry habit, and dropping the row
        # silently over an unfilled column would show the channel as zero spend
        # rather than as a mistake. Every gpt_ campaign so far is install phase.
        if channel is None and camp.lower().startswith(GPT_CAMPAIGN_PREFIX):
            channel, phase = 'GPT', (phase or 'install')
            vertical = vertical or _camp_vertical(camp.lower())
        if channel is None:
            # Remember it instead of dropping it silently. An account this
            # script does not know is either a channel it does not cover yet
            # (TikTok, as of 2026-12-17) or a rename of one it does — and the
            # rename case is the one that cost 14 days of December cost, with
            # nothing in the log to show for it.
            unmapped.setdefault(acct_key, {'cost': 0.0, 'last': None})
            unmapped[acct_key]['cost'] += _sheet_num(row[6])
            try:
                _m, _d, _y = (int(x) for x in date_s.split('/'))
                _seen_on = datetime.date(_y, _m, _d)
            except (ValueError, TypeError):
                _seen_on = None
            if _seen_on and (unmapped[acct_key]['last'] is None
                             or _seen_on > unmapped[acct_key]['last']):
                unmapped[acct_key]['last'] = _seen_on
            continue
        if phase not in SHEET_PHASES:
            continue
        try:
            mth, dy, yr = (int(x) for x in date_s.split('/'))  # M/D/YYYY
            m_date = datetime.date(yr, mth, 1)
            d_date = datetime.date(yr, mth, dy)
        except (ValueError, TypeError):
            bad_dates += 1
            continue
        seen += 1
        # Some channels are kept out of last_day for the same reason Apple's
        # row is dropped by the caller — see SHEET_LAST_DAY_EXEMPT.
        if channel not in SHEET_LAST_DAY_EXEMPT:
            prev = last_day.get(m_date)
            if prev is None or d_date > prev:
                last_day[m_date] = d_date
        e = agg.setdefault((m_date, camp), {
            'cost': 0.0, 'install': 0.0, 'channel': channel,
            'vertical': vertical or 'other', 'phases': set(),
        })
        cost = _sheet_num(row[6])
        e['cost'] += cost
        e['install'] += _sheet_num(row[5])
        e['phases'].add(phase)
        d = daily.setdefault((m_date, camp), {})
        d[d_date] = d.get(d_date, 0.0) + cost
    if bad_dates:
        print(f"  Sheet: {bad_dates} rows with unparseable dates skipped")
    print(f"  Sheet: {seen} growth rows -> {len(agg)} campaign-months")
    _loud = sorted(
        ((a, v) for a, v in unmapped.items()
         if v['cost'] > 0 and v['last'] is not None
         and (today - v['last']).days <= 30
         and not a.startswith(KNOWN_NON_SHEET_PREFIXES)),
        key=lambda kv: -kv[1]['cost'])
    for _a, _v in _loud:
        print("  Sheet: account %r is NOT in GROWTH_ACCOUNTS/"
              "GROWTH_ACCOUNT_PREFIXES — %s VND of spend through %s is being "
              "left out of every cost figure. Add it, or confirm it is not "
              "Growth-team App spend."
              % (_a, f"{_v['cost']:,.0f}", _v['last']))
    return agg, last_day, daily


# Airbridge's own channel string for Apple Search Ads, clustered alongside
# `campaign` on airbridge_attributed_impression_raw (confirmed against the
# table 2026-09-25: ~92.7M VND cost since 2025-12-16).
APPLE_CHANNEL = 'apple.searchads'

# channel='apple.searchads' is NOT Growth-team-exclusive: the same channel
# value also carries a second, unrelated campaign family prefixed
# digital_install_ios_asa_* / pty_digital_asa_* (confirmed 2026-09-25 — e.g.
# digital_install_ios_asa_search_tab, pty_digital_asa_search_result_
# brandcamp25_nhaquyhiem). Those belong to a different team, the same way
# GROWTH_ACCOUNTS' 8 accounts are only ONE slice of all FB/GG spend. This
# prefix is what GROWTH_ACCOUNTS does for FB/GG (scope to Growth team's own
# accounts) — every Growth Apple campaign seen so far follows
# asa_growth_<vertical>_app_..., matching the fb_growth_/gg_growth_ naming
# convention those two channels already use.
APPLE_CAMPAIGN_PREFIX = 'asa_growth_'


def fetch_apple_camp_cost():
    """Apple Search Ads cost + install straight from Airbridge, not the
    raw_total sheet.

    Every other Growth channel's cost is a person typing a number from that
    platform's ads manager into raw_total by hand (see GROWTH_ACCOUNTS).
    Nobody does that for Apple Search Ads — there is no account name for it in
    the sheet — but Airbridge already carries its cost natively
    (cost_channel_metric on channel='apple.searchads'), so this reads that
    directly instead of waiting on a manual entry that doesn't exist.

    Returns the same (agg, last_day, daily) shape as fetch_camp_cost(), keyed
    the same way ((month, campaign) -> {cost, install, channel, vertical,
    phases}), so the caller can merge it straight into that function's output
    and the rest of the pipeline — channel-agnostic beyond this point — picks
    it up with no further changes.

    `last_day`/`daily` are returned but deliberately NOT merged into
    fetch_camp_cost()'s own last_day by the caller: that dict feeds sheet_max,
    the cap that stops BigQuery activation/lead queries from running ahead of
    the sheet's (manually-entered, laggier) cost. Folding Apple's own —
    usually fresher — last day into it would raise that cap for every FB/GG
    campaign too and reopen the exact bug fixed 2026-08-10 (leads counted for
    days the sheet had no matching cost for). Apple campaigns simply inherit
    the shared FB/GG-set cap instead, so their freshest 1-3 days read
    "pending" until sheet_max catches up — the same maturity behaviour every
    other campaign already has, not a new one.

    Vertical is parsed off the campaign name (asa_growth_<vertical>_app_...)
    since there is no sheet row here to carry it.
    """
    rows = run(f"""
    SELECT event_date, campaign,
           SUM(cost_channel_metric) as cost,
           GREATEST(SUM(app_installs_metric),
                    SUM(app_install_users_metric)) as install
    FROM chotot_airbridge.airbridge_attributed_impression_raw
    WHERE channel = '{APPLE_CHANNEL}'
      AND campaign LIKE '{APPLE_CAMPAIGN_PREFIX}%'
      AND event_date >= '2026-01-01'
    GROUP BY 1, 2
    """)
    agg, last_day, daily = {}, {}, {}
    for r in rows:
        camp = str(r['campaign'])
        d_date = to_date(r['event_date'])
        m_date = d_date.replace(day=1)
        # Campaign names look like asa_growth_job_app_ios_install_... /
        # asa_growth_pty_let_app_ios_..., i.e. the vertical always sits between
        # two underscores right after the fixed asa_growth_ prefix.
        vertical = _camp_vertical(camp)
        prev = last_day.get(m_date)
        if prev is None or d_date > prev:
            last_day[m_date] = d_date
        e = agg.setdefault((m_date, camp), {
            'cost': 0.0, 'install': 0.0, 'channel': 'APPLE',
            'vertical': vertical, 'phases': {'install'},
        })
        cost = float(r['cost'] or 0)
        e['cost'] += cost
        e['install'] += float(r['install'] or 0)
        d = daily.setdefault((m_date, camp), {})
        d[d_date] = d.get(d_date, 0.0) + cost
    print(f"  Airbridge (Apple Search Ads): {len(rows)} rows -> "
          f"{len(agg)} campaign-months")
    return agg, last_day, daily


# Airbridge files ChatGPT Ads traffic under three different channel strings
# (seen 2026-11-02): 'chatgpt' carries essentially all of it, with a handful of
# rows under 'chatgpt_ads' and 'openai'. All three are included so a campaign
# does not lose installs to whichever label Airbridge happens to stamp on it.
# NOT included is 'chatgpt.com', which is organic referral traffic from the
# chatbot itself (campaign values there are things like 'zalo' and
# 'web_to_app_pty', nothing with a gpt_ prefix) — that is not paid ChatGPT Ads
# and must not be counted as such.
GPT_CHANNELS = ('chatgpt', 'chatgpt_ads', 'openai')


def fetch_gpt_camp_install():
    """ChatGPT Ads install (and active days) from Airbridge.

    Cost deliberately does NOT come from here — Airbridge reports
    cost_channel_metric = 0 for every ChatGPT campaign, so spend has to be
    typed into raw_total like FB/GG. See GPT_CAMPAIGN_PREFIX for the split.

    Returns (agg, daily) in fetch_camp_cost()'s shape, but with cost pinned to
    0.0: the caller adds the sheet's cost on top. The entries are created even
    when the sheet has no matching row yet, so the campaigns show up with real
    installs from day one and simply gain a cost column once someone enters the
    spend — the same "starts counting by itself" behaviour DEMAND_ACCOUNTS'
    four Facebook accounts have.

    `daily` marks the days the campaign actually ran rather than the days it
    cost money. It feeds the same cost-day fold that New user and leads use, so
    a ChatGPT campaign that ran 20/10-01/11 is not credited with d0 from days
    it was not live. Those two windows coincide for FB/GG (a day with spend is
    a day it ran); here the spend side may be entered monthly, so the active
    day is the honest window.

    STARTS_WITH rather than LIKE 'gpt_growth_%' because `_` is a single-char
    wildcard in LIKE, which would also match gptXgrowthY.
    """
    ch_list = ','.join(f"'{c}'" for c in GPT_CHANNELS)
    rows = run(f"""
    SELECT event_date, campaign,
           GREATEST(SUM(app_installs_metric),
                    SUM(app_install_users_metric)) as install
    FROM chotot_airbridge.airbridge_attributed_impression_raw
    WHERE channel IN ({ch_list})
      AND STARTS_WITH(campaign, '{GPT_CAMPAIGN_PREFIX}')
      AND event_date >= '2026-01-01'
    GROUP BY 1, 2
    """)
    agg, daily = {}, {}
    for r in rows:
        camp = str(r['campaign'])
        d_date = to_date(r['event_date'])
        m_date = d_date.replace(day=1)
        vertical = _camp_vertical(camp)
        e = agg.setdefault((m_date, camp), {
            'cost': 0.0, 'install': 0.0, 'channel': 'GPT',
            'vertical': vertical, 'phases': {'install'},
        })
        e['install'] += float(r['install'] or 0)
        daily.setdefault((m_date, camp), {})[d_date] = 0.0
    # Drop campaign-months with no install at all. The gpt_growth_ prefix also
    # catches web-click campaigns (gpt_growth_pty_apt_web_click_bau_011126 and
    # _house_ as of 2026-11-02) which never install an app, and this section is
    # App phase only — without this they render as rows of dashes. A zero-
    # install campaign that DOES have spend still appears: fetch_camp_cost
    # creates that entry off the sheet row independently of this function.
    dropped = [k for k, e in agg.items() if not e['install']]
    for k in dropped:
        del agg[k]
        daily.pop(k, None)
    print(f"  Airbridge (ChatGPT Ads): {len(rows)} rows -> "
          f"{len(agg)} campaign-months, "
          f"{sum(e['install'] for e in agg.values()):,.0f} installs"
          + (f" ({len(dropped)} zero-install campaign-months skipped)"
             if dropped else ""))
    return agg, daily


# TikTok Ads. Airbridge's own channel string is a plain 'tiktok' (confirmed
# 2026-12-21). The sibling values tiktok_chotot / tiktok_nhatot /
# tiktok_vieclamtot that sit next to it are the brands' organic social
# accounts — every row under them carries campaign='social_awo' and no spend —
# and must not be counted as paid TikTok Ads, the same way GPT_CHANNELS
# excludes the Zalo/web_to_app traffic clustered under the ChatGPT bot.
TIKTOK_CHANNEL = 'tiktok'
TIKTOK_CAMPAIGN_PREFIX = 'tiktok_growth_'

# tiktok_growth_ alone is not enough. The prefix is the Growth team's naming
# convention across ALL its TikTok spend, web included, and the web campaigns
# are both real and expensive (tiktok_growth_pty_web_let_allcate_reach_1226 at
# 8.7M VND, _web_let_traffic_1226 at 5.5M, both in December alone). This
# section is App phase only. The convention puts the surface in its own
# segment — tiktok_growth_pty_app_ios_... against tiktok_growth_pty_web_... —
# so that segment is the filter. GPT gets away without one because its web
# campaigns install nothing and fall to the zero-install drop below; TikTok's
# do pick up incidental installs (11 on _web_let_traffic_1226), so that filter
# would not catch them.
TIKTOK_APP_SEGMENT = '_app_'


def fetch_tiktok_camp_install(since):
    """TikTok Ads install (and active days) from Airbridge.

    Same split as ChatGPT Ads, for a different reason: there the platform
    reports no conversions, here it is simply the house rule that every install
    in this section comes from Airbridge rather than an ads manager (Duyen,
    2026-08-18). Cost stays on the sheet, where it is typed in daily under the
    TikTok_App_* accounts.

    Returns (agg, daily) in fetch_camp_cost()'s shape with cost pinned to 0.0;
    the caller adds the sheet's cost on top. See fetch_gpt_camp_install() for
    what `daily` is for.

    `since` is the first of the earliest month the sheet has TikTok cost for,
    and nothing before it is read. Airbridge has been attributing Growth's
    TikTok App campaigns since well before anyone started typing their spend
    into raw_total — tiktok_growth_pty_app_ios_..._bau_093026 in October (826
    installs), _app_let_room_bau_191126 in November (1,314) — and the first
    run after this channel went in put both into section 6 with their installs
    and no cost at all, which is not a neutral omission: it walked October's
    blended CPI from 11,334 down to 11,162 and November's from 9,066 to 8,899,
    both in the direction that flatters. A month enters this section when its
    cost does. Backfill those months in the sheet and they appear on their own,
    with the number that makes them honest.

    Returns empty when the sheet has no TikTok cost at all (since is None).
    """
    if since is None:
        print("  Airbridge (TikTok Ads): no TikTok_App_* cost in raw_total yet "
              "— skipped, so no install lands without the spend beside it.")
        return {}, {}
    rows = run(f"""
    SELECT event_date, campaign,
           GREATEST(SUM(app_installs_metric),
                    SUM(app_install_users_metric)) as install
    FROM chotot_airbridge.airbridge_attributed_impression_raw
    WHERE channel = '{TIKTOK_CHANNEL}'
      AND STARTS_WITH(campaign, '{TIKTOK_CAMPAIGN_PREFIX}')
      AND STRPOS(campaign, '{TIKTOK_APP_SEGMENT}') > 0
      AND event_date >= '{since}'
    GROUP BY 1, 2
    """)
    agg, daily = {}, {}
    for r in rows:
        camp = str(r['campaign'])
        d_date = to_date(r['event_date'])
        m_date = d_date.replace(day=1)
        e = agg.setdefault((m_date, camp), {
            'cost': 0.0, 'install': 0.0, 'channel': 'TIK',
            'vertical': _camp_vertical(camp), 'phases': {'install'},
        })
        e['install'] += float(r['install'] or 0)
        daily.setdefault((m_date, camp), {})[d_date] = 0.0
    dropped = [k for k, e in agg.items() if not e['install']]
    for k in dropped:
        del agg[k]
        daily.pop(k, None)
    print(f"  Airbridge (TikTok Ads): {len(rows)} rows -> "
          f"{len(agg)} campaign-months, "
          f"{sum(e['install'] for e in agg.values()):,.0f} installs"
          + (f" ({len(dropped)} zero-install campaign-months skipped)"
             if dropped else ""))
    return agg, daily


def merge_airbridge_install(sheet_agg, sheet_daily_cost, ab_agg, ab_daily):
    """Fold an Airbridge-install-only feed into the sheet's cost map.

    Used by the channels whose two halves come from different places (ChatGPT
    Ads, TikTok Ads), so it merges additively instead of with update(): the
    sheet rows (cost) are already in sheet_agg from fetch_camp_cost, and
    Airbridge supplies the install. Overwriting install rather than adding to
    it is deliberate — whatever sits in the sheet's install column for these
    rows is a copy or a placeholder, not a second measurement to be summed.
    """
    for k, v in ab_agg.items():
        e = sheet_agg.get(k)
        if e is None:
            sheet_agg[k] = v
        else:
            e['install'] = v['install']
        # setdefault, not assignment: a day the sheet already costed keeps its
        # cost, and a day Airbridge saw traffic but the sheet has not reached
        # yet joins the fold window at zero.
        d = sheet_daily_cost.setdefault(k, {})
        for day in ab_daily.get(k, {}):
            d.setdefault(day, 0.0)


def _ret_date(s):
    """run_date in raw_retention — ISO in the rows seen, M/D/YYYY defensively."""
    s = (s or '').strip()
    if not s:
        return None
    for parse in (
        lambda v: datetime.date(*(int(x) for x in v.split('-'))),
        lambda v: (lambda m, d, y: datetime.date(y, m, d))(
            *(int(x) for x in v.split('/'))),
    ):
        try:
            return parse(s)
        except (ValueError, TypeError):
            continue
    return None


def fetch_demand_campaigns():
    """Which campaign names belong to the Demand-phase growth accounts.

    This tab is the only source for that mapping anywhere CI can reach. Airbridge
    — where the installs come from — is keyed by campaign name and carries no ad
    account column at all, and raw_total holds App phase accounts only, so
    without raw_retention there is no way to tell a Demand campaign from any
    other. It refreshes daily (Duyen, 2026-09-14), so new campaigns appear on
    their own.

    One row per ad / asset group, so the same campaign repeats; we only want the
    distinct names. Returns (campaigns, first_run) where campaigns maps campaign
    name to (channel, vertical) and first_run is the earliest run_date present —
    the panel needs it to say which months the mapping can and cannot vouch for.
    """
    campaigns, first_run, seen, clash = {}, None, 0, 0
    raw = _sheet_csv(SHEET_DEMAND_GID)
    # Columns are looked up by header name, not position. The first cut of this
    # hard-coded indices taken from a different tab of the same workbook and
    # silently matched nothing, because col 3 there is numeric dau.
    header = [h.strip().lower() for h in (raw[0] if raw else [])]
    try:
        i_date = header.index('date')
        i_acc = header.index('account_name')
        i_camp = header.index('campaign')
    except ValueError:
        raise RuntimeError(
            f'raw_retention: need date/account_name/campaign columns, '
            f'gid={SHEET_DEMAND_GID} returned header {header[:10]}')
    width = max(i_date, i_acc, i_camp) + 1
    accounts_seen = set()
    for row in raw[1:]:  # [1:] drops the header row
        row = (row + [''] * width)[:width]
        account, camp = row[i_acc].strip(), row[i_camp].strip()
        if account:
            accounts_seen.add(account)
        who = DEMAND_ACCOUNTS.get(account.lower())
        if who is None or not camp:
            continue
        seen += 1
        d = _ret_date(row[i_date])
        if d is not None and (first_run is None or d < first_run):
            first_run = d
        prev = campaigns.setdefault(camp, who)
        if prev != who:
            clash += 1
    if not seen:
        # Zero matches has several very different causes — an empty tab, a gid that
        # resolved to some other tab, or account names that drifted. Print what the
        # export actually returned so the next reader does not have to guess.
        print(f"  raw_retention: NO demand rows matched. gid={SHEET_DEMAND_GID} "
              f"returned {len(raw)} rows; header={header[:10]}")
        print(f"  raw_retention: account_name values = "
              f"{sorted(accounts_seen)[:15] or '(none)'}")
        print(f"  raw_retention: expected one of {sorted(DEMAND_ACCOUNTS)}")
    if clash:
        print(f"  raw_retention: {clash} rows name a campaign already claimed by "
              f"another demand account — first account seen wins")
    by_acc = {}
    for ch, vert in campaigns.values():
        by_acc[(ch, vert)] = by_acc.get((ch, vert), 0) + 1
    print(f"  raw_retention: {seen} demand rows -> {len(campaigns)} campaigns "
          f"({', '.join(f'{c}/{v} {n}' for (c, v), n in sorted(by_acc.items()))})"
          f", mapping starts {first_run}")
    return campaigns, first_run


def fetch_targets():
    """Monthly budget / install targets per vertical from the `target` tab.

    Only columns A-H (the Input + Formula target columns) are read. Columns I/J,
    "Actual spend" and "Actual install", are deliberately NOT used as the actual
    values for the progress table, for two reasons:
      1. They are maintained by hand and lag reality — they were still empty for
         July on 2026-07-31 despite 880M ₫ having been spent.
      2. At least one is wrong: May 2026 `job` reads 318,439,532 ₫, which is the
         May job spend (143,582,736) plus the May gds spend (174,856,794) added
         together, i.e. gds is counted twice in that column.
    Actuals are therefore computed from camp_detail, off the same raw_total rows
    the rest of section 6 uses. I/J are still read here purely to warn in the log
    when the sheet disagrees with us, which is how the May bug surfaced.

    Returns (target_rows, sheet_actuals) where sheet_actuals maps
    (month_label, vertical) -> (cost, install) for the non-empty cells only.
    """
    out, sheet_actuals = [], {}
    for row in _sheet_csv(SHEET_TARGET_GID):
        row = (row + [''] * 12)[:12]
        mth_s, vertical = row[0].strip(), row[1].strip().lower()
        if not mth_s.isdigit() or not 1 <= int(mth_s) <= 12 or not vertical:
            continue  # header rows and the trailing blank block
        label = datetime.date(TARGET_YEAR, int(mth_s), 1).strftime('%b %Y')

        a_cost, a_install = row[8].strip(), row[9].strip()
        if a_cost or a_install:
            sheet_actuals[(label, vertical)] = (
                _sheet_num(a_cost), _sheet_num(a_install))

        budget, t_install = _sheet_num(row[2]), _sheet_num(row[3])
        # Future months sit in the tab as placeholder rows of zeros; keeping them
        # would render as "0% of 0 ₫" noise.
        if not budget and not t_install:
            continue
        out.append({
            'month': label,
            'vertical': vertical,
            'budget': round(budget),
            'target_install': round(t_install),
            'bau_budget': round(_sheet_num(row[4])),
            'bau_install': round(_sheet_num(row[5])),
            'test_budget': round(_sheet_num(row[6])),
            'test_install': round(_sheet_num(row[7])),
        })
    print(f"  Targets: {len(out)} month-vertical rows with a target "
          f"({sorted({r['month'] for r in out})})")
    return out, sheet_actuals


camp_detail = []
# Daily time series behind section 6's scorecards — one row per
# (day, channel, vertical), the volumes summable and the rates left as
# numerator/denominator pairs so the front end can re-aggregate them under the
# Channel/Vertical chips. Built inside this same try (it reuses sheet_agg,
# ab_daily and the maturity cutoffs) but in its own nested try, so a fault in
# the daily rollup republishes yesterday's daily data without taking the whole
# camp-detail section down with it.
camp_daily = []
# Same daily series as camp_daily but kept at (day, campaign) grain instead of
# collapsing the name into (day, channel, vertical) — this is what section 6's
# per-campaign daily-trend chart reads. Built in the same nested try, off the
# same source rows, and falls back to the last good copy the same way.
camp_daily_by_name = []
month_cover = {}
try:
    sheet_agg, sheet_last_day, sheet_daily_cost = fetch_camp_cost()
    if not sheet_agg:
        raise RuntimeError('no growth rows found in raw_total')

    # Apple Search Ads merges into the same campaign→(cost,install,channel,
    # vertical) map, straight from Airbridge — see fetch_apple_camp_cost() for
    # why it can't come from the sheet like FB/GG. Only agg and daily-cost get
    # merged; apple_last_day is intentionally dropped (see that function's
    # docstring) so sheet_max below stays anchored to FB/GG's sheet, not
    # Apple's usually-fresher Airbridge feed.
    apple_agg, _apple_last_day, apple_daily_cost = fetch_apple_camp_cost()
    sheet_agg.update(apple_agg)
    sheet_daily_cost.update(apple_daily_cost)

    # ChatGPT Ads and TikTok Ads each come from two places — cost from the
    # sheet, install from Airbridge — so they fold in additively rather than
    # with update(). See merge_airbridge_install().
    gpt_agg, gpt_daily = fetch_gpt_camp_install()
    merge_airbridge_install(sheet_agg, sheet_daily_cost, gpt_agg, gpt_daily)
    # Scoped to the months the sheet actually costs — see the docstring.
    tik_from = min((m for (m, _c), e in sheet_agg.items()
                    if e['channel'] == 'TIK' and e['cost'] > 0), default=None)
    tik_agg, tik_daily = fetch_tiktok_camp_install(tik_from)
    merge_airbridge_install(sheet_agg, sheet_daily_cost, tik_agg, tik_daily)
    for _ch, _ab_agg, _rows_hint in (
            ('GPT', gpt_agg, 'gpt_growth_*'),
            ('TIK', tik_agg, 'TikTok_App_* account')):
        costed = sum(1 for (m, c), e in sheet_agg.items()
                     if e['channel'] == _ch and e['cost'] > 0)
        if _ab_agg and not costed:
            print("  %s: installs found but NO cost — raw_total has no %s "
                  "rows yet, so CPI/Cost per new user stay blank until the "
                  "spend is entered." % (_ch, _rows_hint))

    names = sorted({c for _m, c in sheet_agg})
    in_list = ','.join(
        "'" + n.replace('\\', '\\\\').replace("'", "\\'") + "'" for n in names)
    # channel != 'all' because that value is a pre-aggregated total of the real
    # channels; d0 is summed across the remaining channels per campaign name.
    #
    # `lead` counts contact events, not people, which is what was asked for
    # ("tổng số lượt liên hệ"). It is attributed to visit_date, so summing it
    # over the month gives exactly the leads that happened inside the period —
    # and unlike save_ad it covers Facebook, so every campaign here has one.
    # Caveat worth knowing: every row is return_status='new', so this is leads
    # made on the install day. Someone who installs on the 3rd and contacts on
    # the 6th is not in it. The lead_7d/lead_30d columns look like the fix but
    # are per-row averages, not counts — they cannot be summed — and the 30d
    # window is still filling in for recent months, so it would undercount most
    # in exactly the newest month people read first.
    #
    # Upper-bounded by the last day the spend sheet has. raw_total is filled in by
    # hand and is the source that actually lags: on 2026-08-10 the 04:38 run had
    # this table through 08-09 but the sheet only through 08-08, so Aug leads ran a
    # day ahead of Aug cost and blended Cost/Lead read 37,679 ₫ against the matched
    # 41,964 ₫ — 11% too cheap, in the direction that flatters. Capping keeps every
    # figure in this section on the window the Cost column already claims through
    # month_cover.through. The opposite skew, BigQuery trailing the sheet, cannot be
    # fixed here (the cost is already banked) and is handled below by lead_cost.
    sheet_max = max(sheet_last_day.values())
    print(f"  Camp detail: BigQuery capped at {sheet_max}, "
          f"the last day raw_total has spend for")
    #
    # RR D1 and RR D7 divide over matured cohorts only — see the maturity block at
    # the top of this file for why, and note the consequence here: d1 and d0_d1 are
    # counted over a shorter window than d0, so `d1 / d0` as read off the screen
    # will not reproduce RR D1. That is why the mature denominator is published
    # alongside rather than left implicit, and why the front end divides by it.
    # This is the discrepancy that started the whole change. For
    # fb_growth_pty_app_android_install_app_pro_b2s_bau_072126_2026theme over
    # 1/8-10/8 both Looker and this dashboard showed RR D1 24.3% (96/395) — they
    # agreed because they made the same mistake, counting an 08-10 cohort of 83
    # users whose D1 had not happened yet. Over matured cohorts it is 96/312 =
    # 30.8%. RR D7 on the same row went 8/395 = 2.0% to 8/79 = 10.1%.
    # The sibling campaign ..._2026theme_targeting is the sharper case: it started
    # 04/08, so every one of its cohorts is inside the D7 window and the old
    # arithmetic published it as 0.0% D7 retention. It now reads "—".
    act_rows = run(f"""
    SELECT
      DATE_TRUNC(visit_date, MONTH) as month,
      campaign,
      SUM(dau) as dau,
      SUM(d0) as d0,
      SUM(IF(visit_date <= DATE '{mat_through('act','d1')}', d1, 0)) as d1,
      SUM(IF(visit_date <= DATE '{mat_through('act','d1')}', d0, 0)) as d0_d1,
      SUM(IF(visit_date <= DATE '{mat_through('act','d7')}', d7, 0)) as d7,
      SUM(IF(visit_date <= DATE '{mat_through('act','d7')}', d0, 0)) as d0_d7,
      SUM(IF(visit_date <= DATE '{mat_through('act','lead7')}',
             user_1lead_7d, 0)) as lead7,
      SUM(dau_lead) as dau_lead,
      SUM(save_ad) as save_ad,
      MAX(visit_date) as bq_through
    FROM ct_digital.dashboard__retention_mapping_activation_by_source_campaign
    WHERE return_status = 'new'
      AND vertical_user = 'all'
      AND channel != 'all'
      AND visit_date >= '2026-01-01'
      AND visit_date <= '{sheet_max}'
      AND campaign IN ({in_list})
    GROUP BY 1, 2
    """)
    act = {(to_date(r['month']), str(r['campaign'])): r for r in act_rows}

    # Lead EVENTS (lượt liên hệ), not people. Uses total_lead from
    # retention_activation_core_event_by_source_channel: an INTEGER count of a new
    # user's contact events attributed to their install day (D0), summable across
    # the per-user (clientId) grain. Deliberately NOT lead_7d: a 7-day forward
    # window needs cohort maturity (so the running month reads empty until cohorts
    # age 7 days) and does not match the ordinary "leads in the period ÷ spend in
    # the period" cost-per-lead this dashboard reports. total_lead is a same-period
    # count, so it fills the current month immediately and lines up with monthly
    # spend without any trimming. It is also the COMPLETE lead count — larger than
    # lead_veh+gds+pty+job because some contacts are not categorised to a vertical.
    # Capped at sheet_max like the other metrics; no channel='all'/campaign='all'
    # rows exist here, so summing across channels per campaign does not double count.
    ev_rows = run(f"""
    SELECT
      DATE_TRUNC(visit_date, MONTH) as month,
      campaign,
      SUM(total_lead) as lead_event
    FROM ct_digital.retention_activation_core_event_by_source_channel
    WHERE return_status = 'new'
      AND visit_date >= '2026-01-01'
      AND visit_date <= '{sheet_max}'
      AND campaign IN ({in_list})
    GROUP BY 1, 2
    """)
    lead_ev = {(to_date(r['month']), str(r['campaign'])): r for r in ev_rows}

    # REMOVED 2026-08-17: the per-vertical "User LH ngành" / "Cost/User LH ngành"
    # columns, which queried this table at vertical_user grain for dau_lead.
    #
    # They were D0-only, and once Lead moved to a 7-day window a D0 column sitting
    # beside it invites exactly the division that does not work — lead_own / lead
    # across two different windows, which reads as a collapse in own-vertical
    # share that never happened. Duyen's call: if it can only be D0, drop it.
    #
    # It cannot be anything but D0, and this is the part worth not re-deriving.
    # `dau_lead` is the ONLY column in this table that genuinely partitions by
    # vertical. Every 7-day user column — user_1lead_7d, user_1lead_30d — belongs
    # to the same family as `lead`: on a vertical row it carries the user's
    # activity across EVERY vertical, copied into each vertical bucket the user
    # falls into. Measured 2026-01-01..08-09 at the 'all' campaign grain, the
    # `other` bucket is decisive: dau_lead is exactly 0 across 221 days and
    # 392,576 users (structural — 'other' cannot receive a contact), yet the same
    # rows carry user_1lead_7d = 28,711 and user_1lead_30d = 45,194. Those users
    # contacted somewhere else. Summed over the five buckets, dau_lead lands
    # within +1.5% of the 'all' row (369,663 vs 364,264) while user_1lead_7d
    # overshoots by +25.3% (719,768 vs 574,415).
    #
    # The other route is already ruled out: contact events per vertical exist in
    # chotot_data.traffic_lead_detail joined to traffic_visit_detail, but that
    # pair has no Facebook campaigns at all — five FB names checked over 40 days
    # return zero rows while GG ones return ~29k each — and it scans 15.7 GB
    # against this table's 0.04 GB.
    #
    # So: no own-vertical 7-day metric exists today. Restoring the columns needs a
    # new source from DA, not a different query against this table.

    # How far this table has published, per month. Cost/Lead is the first number on
    # the page that divides a sheet figure by a BigQuery one, and the two sources
    # land a day apart in both directions: the cap above covers BigQuery running
    # ahead, this covers it trailing, where the spend is already banked and cannot
    # be capped away. Untested against a real occurrence — as of 2026-08-10 only the
    # other direction has been seen — so if a CPL looks wrong, check here first.
    bq_max = {}
    for r in act_rows:
        m = to_date(r['month'])
        t = to_date(r['bq_through']) if r.get('bq_through') else None
        if t and (m not in bq_max or t > bq_max[m]):
            bq_max[m] = t

    # Last cohort date whose 7-day contact window has closed. Same value the SQL
    # above filtered on, kept as a date so the spend can be trimmed to match.
    lead7_through = MAT.get(('act', 'lead7'), {}).get('through')

    # "Save ad in D0" + its DAU denominator come from the MKT-owned adopt table
    # ct_product_analytics.new_user_adopt_activate (owner ngan_vuthien).
    #
    # That table was rebuilt on 2026-08-21 and the rebuild broke this block for
    # two nightly runs (22/8 and 23/8) — the whole camp-detail section fell into
    # its except handler and republished the previous day's rows, which is why
    # section 6 and the "data đến" badge sat at 08-19 while every other section
    # kept moving. Three things changed, all of them load-bearing here:
    #
    #  1. adopt_users -> save_ad_d0_users. This is the one that raised
    #     "Unrecognized name: adopt_users". The rebuild also split save_ad and
    #     make_lead into d0 / d0_d3 / d0_d7 columns; only the d0 one belongs in a
    #     column labelled "Save ad in D0".
    #  2. report_date used to be first_date + 7, so the cohort month was
    #     report_date - 7 and rows only appeared once the 7-day window had
    #     matured. It is now first_date itself and rows appear the next day —
    #     verified 2026-08-24, max(report_date) = 08-23. Keeping the DATE_SUB
    #     would have silently shifted every cohort a week early instead of
    #     erroring, so this is the more dangerous half of the change.
    #  3. vertical / category / login_status / platform are new dimensions, and
    #     the table's own description warns it does not dedupe: vertical and
    #     category are the union of save_ad + make_lead + view_ad over d0-d7, so
    #     one user lands in every vertical they touched. Without the 'all'
    #     filters DAU double-counts (2026-08-10 iOS/login: 10,970 at vertical
    #     'all' vs 4,772 gds + 4,106 pty + ... summing well past it). There is no
    #     'all' row for login_status or platform, so those two are summed.
    #
    # Regression-checked against the last good run (Jul 2026, per campaign):
    # pty_appinstall_mass_android 25,080 -> 25,136 DAU / 1,358 -> 1,353 save;
    # job_appinstall_inapp_android_adview_7d 23,064 -> 23,903 / 1,986 -> 2,034;
    # gds_appinstall_inapp_android_adview_7d 5,371 -> 4,195 / 436 -> 342. The
    # absolute counts moved a few percent to 20% because the rebuild reattributed
    # them upstream, but save_ad_rate — the number actually on the page — held to
    # within 0.4pp on every row, which is what a dimension mistake would not do.
    adopt_rows = run(f"""
    SELECT
      DATE_TRUNC(report_date, MONTH) as month,
      campaign,
      SUM(dau) as dau,
      SUM(save_ad_d0_users) as save_ad_d0,
      MAX(report_date) as max_cohort
    FROM ct_product_analytics.new_user_adopt_activate
    WHERE channel != 'all'
      AND vertical = 'all'
      AND category = 'all'
      AND report_date >= '2026-01-01'
      AND campaign IN ({in_list})
    GROUP BY 1, 2
    """)
    adopt = {(to_date(r['month']), str(r['campaign'])): r for r in adopt_rows}

    # Last cohort date the adopt table has matured, per month — used to mark the
    # month whose save-ad counts are still filling in.
    adopt_max = {}
    for r in adopt_rows:
        m = to_date(r['month'])
        c = to_date(r['max_cohort']) if r['max_cohort'] else None
        if c and (m not in adopt_max or c > adopt_max[m]):
            adopt_max[m] = c

    # Install, per (month, campaign), from Airbridge. See the note at the top of
    # this section for why it no longer comes from the sheet.
    #
    # Three things about this table are worth not re-deriving:
    #
    #  1. Each row is either a cost row (device_type='Unknown', carries cost and
    #     impressions, installs = 0) or an attribution row (device_type mobile /
    #     other / tablet, carries the installs, cost = 0). They are disjoint, so
    #     summing across all of them double-counts nothing — but it also means a
    #     single row can never yield a CPI on its own.
    #  2. No channel filter. For the campaign names this dashboard tracks, the
    #     paid channels (google.adwords, facebook.business) hold 647,641 installs
    #     over Jan–Aug and every other channel put together holds 66 — 0.01%.
    #     Filtering would buy nothing and would silently drop a campaign if
    #     Airbridge ever relabels a channel.
    #  3. GREATEST of the two install metrics, not either one alone.
    #     app_installs_metric counts events and app_install_users_metric counts
    #     people, so events >= users must hold, and in settled months it does —
    #     at this day grain, `users > events` happens on 0 of the 5,199
    #     campaign-days in Jan through Jul and on 4 of the 472 in August. It
    #     breaks only in the month still filling in, where each metric has its
    #     own holes: ..._b2s_bau_080626_targeting has steady events (164, 128,
    #     164, 180, 200) against erratic users (0, 25, 17, 78, 200), while
    #     gg_growth_veh_... has events 107 then five days of 0 against steady
    #     users (106, 164, 104, 147, 101). Taking the greater picks whichever
    #     side has actually loaded, and self-heals as the backfill arrives: it
    #     adds 516 installs to August and exactly 0 to every closed month.
    #
    # Summed **only over the days the sheet has a cost row for that campaign** —
    # Duyen's rule, 2026-08-18: "cost lấy của campaign nào thì install lấy của
    # campaign đó mapping theo là được". A whole-month cap is not enough, because
    # the sheet's window differs per campaign, not just per month: in March the
    # pty rows disagreed with Airbridge on install by 2.4-3.0x AND on cost by
    # 1.7-2.5x in the same direction, while every job_* row matched both to
    # within 1%. Same-direction cost drift is not an attribution difference, it
    # is a shorter window — so the fix is to give install exactly the window the
    # cost has, campaign by campaign. Anything else divides one span of spend by
    # a different span of installs and calls it CPI.
    ab_rows = run(f"""
    SELECT
      campaign,
      event_date,
      GREATEST(SUM(app_installs_metric),
               SUM(app_install_users_metric)) as install
    FROM chotot_airbridge.airbridge_attributed_impression_raw
    WHERE event_date BETWEEN DATE '{min(sheet_last_day).replace(day=1)}'
                         AND DATE '{max(sheet_last_day.values())}'
      AND campaign IN ({in_list})
    GROUP BY 1, 2
    """)
    # (campaign, day) -> install, then folded up per (month, campaign) against
    # the sheet's own day list. A day Airbridge has but the sheet does not is
    # dropped; a day the sheet has but Airbridge does not contributes 0.
    ab_daily = {}
    for r in ab_rows:
        v = r['install']
        if v is None:
            continue
        ab_daily[(str(r['campaign']), to_date(r['event_date']))] = int(round(v))
    ab_install, ab_days_used, ab_days_dropped = {}, 0, 0
    # NOTE: every name bound here is a MODULE-level global (this block only looks
    # nested because of the enclosing try:). Prefix loop variables with ab_ —
    # plain `days` and `total` would clobber the month-length list and the
    # channel totals that the sections below still read. Both have already
    # broken a CI run once.
    for (m_date, camp), ab_cd in sheet_daily_cost.items():
        ab_total, hit = 0, False
        for d in ab_cd:
            v = ab_daily.get((camp, d))
            if v is not None:
                ab_total += v
                hit = True
        if hit:
            ab_install[(m_date, camp)] = ab_total
        ab_days_used += len(ab_cd)
    ab_days_dropped = sum(
        1 for (camp, d) in ab_daily
        if d not in sheet_daily_cost.get((d.replace(day=1), camp), {}))

    # New user + cost per new user, asked for 2026-10-27. Install stays; this
    # sits beside it because on iOS install alone is not a usable denominator.
    #
    # The reason, from Airbridge's own explanation (Hằng, Slack 2026-10-26) and
    # confirmed against Google Ads the same day: after ATT, Google only claims an
    # iOS install back to the MMP when the user consented to tracking. Roughly
    # 40% of iOS users do, and Google's iOS inventory is mostly YouTube, which
    # carries almost no IDFA. The rest Google counts via *modeled* conversions —
    # an aggregate estimate with no device attached, so it can never be sent to
    # an MMP. Airbridge files those installs under Organic instead.
    #
    # That leaves three numbers for the same campaign, and the honest reading is
    # a range, not a figure (gg_..._makelead30d, 01-26/10):
    #     Airbridge install          363   floor: ATT-consenting only, deduped
    #     new users who opened app   589   measured, no modelling
    #     Google Ads first_open    3,114   ceiling: modeled, 30d, not deduped
    # Across the five Google iOS campaigns Airbridge sees ~15% of what Google
    # reports. CPI on the Airbridge floor therefore reads ~143k ₫ against ~21k ₫
    # for the same spend on Android — an artefact of measurement, not of the
    # campaigns, and the one number on this page most likely to get a campaign
    # killed for the wrong reason.
    #
    # The middle tier is the defensible one: every row is a real client that
    # opened the app, no modelling. Caveat before anyone calls it "acquisition":
    # it keys on clientId, and on iOS a reinstall gets a fresh Firebase instance
    # id, so someone who deleted the app and came back counts as new. Measured
    # on the seven iOS campaigns that is ~29% of Google's new users and ~9% of
    # Facebook's. There is no is_returning flag to filter on yet.
    #
    # SOURCE DECISION, 2026-10-27 — asked directly, "source nào đúng hơn". Two
    # tables can answer "how many new users did this campaign bring":
    # ct_product_analytics.new_user_first_date, and the retention table this
    # section already reads. They are not two estimates of the same thing, they
    # are the same number:
    #     all campaigns, 01-25/10    221,509 vs 221,351     +0.07%
    #     ten months, Jan-Oct        every month inside ±0.22%, no drift
    #     26 campaigns, Oct          median 0.00%, 23/26 inside ±3%
    # What spread remains per campaign is Android attribution assignment only
    # (median -2.6%, worst -7.9%); the iOS rows, which are the whole reason this
    # exists, agree at a median of 0.00%. So neither source is "more correct" at
    # counting users, and every tie-break then favours the retention table: it is
    # already fetched for this section, it is the denominator of RR D1/D7 on the
    # same row and the source sections 3/4/5 run on, and dropping the second
    # query removes an entire failure mode (including the freshness-lag warning
    # this block used to need). Hence ONE column, sourced from d0.
    #
    # Day grain rather than reusing act's monthly SUM(d0), because it is folded
    # over exactly the days the sheet has cost for — the rule install already
    # follows, so cost/new_user and CPI always span the same days. Not cosmetic:
    # a campaign that stopped mid-month keeps accruing d0 on days it did not pay
    # for. Measured over October the section-wide gap is only 2.5%, but 4 of 23
    # campaigns exceed 5% and the two worst are iOS — gg_growth_job_app_ios_...
    # carries 477 d0 across the month against 183 on its 6 spending days, so the
    # naive ratio would divide by a denominator 62% too large and publish a cost
    # per user that much too cheap, on exactly the campaigns this column defends.
    #
    # The full-period figure is still published as `d0`, unchanged, because RR D1
    # and RR D7 are cohort-cut and need it. It is simply no longer a column.
    #
    # Not the same thing as the DAU column, which comes from the adopt table and
    # is a different build of the same cohort: the two agree exactly from Mar to
    # Aug (job_..._adview_7d Jul: 23,903 both sides) but drift on recent months
    # (Sep: adopt 31,871 vs 28,299 here). Keep them on separate sources rather
    # than deriving one from the other, so a divergence stays visible.
    nu_rows = run(f"""
    SELECT
      campaign,
      visit_date,
      SUM(d0) as d0
    FROM ct_digital.dashboard__retention_mapping_activation_by_source_campaign
    WHERE return_status = 'new'
      AND vertical_user = 'all'
      AND channel != 'all'
      AND visit_date >= '2026-01-01'
      AND visit_date <= '{sheet_max}'
      AND campaign IN ({in_list})
    GROUP BY 1, 2
    """)
    nu_daily = {}
    for r in nu_rows:
        v = r['d0']
        if v is None:
            continue
        nu_daily[(str(r['campaign']), to_date(r['visit_date']))] = int(v)
    # nu_ prefix for the same module-scope reason as ab_ above: this block is
    # only visually nested, so every name it binds is a module-level global.
    new_user = {}
    for (m_date, camp), nu_cd in sheet_daily_cost.items():
        nu_total, nu_hit = 0, False
        for d in nu_cd:
            v = nu_daily.get((camp, d))
            if v is not None:
                nu_total += v
                nu_hit = True
        if nu_hit:
            new_user[(m_date, camp)] = nu_total
    # How much the cost-day fold actually removes, printed so the day it stops
    # mattering (or starts mattering a lot more) is visible in the run log rather
    # than having to be re-measured by hand. The query is capped at sheet_max by
    # the same bound act_rows uses, so this can no longer drift ahead of cost.
    nu_full = sum(v for v in nu_daily.values())
    nu_fold = sum(new_user.values())
    if nu_full:
        print(f"  New user: {nu_fold:,} on cost days vs {nu_full:,} over the "
              f"whole window ({100 * (nu_full - nu_fold) / nu_full:.1f}% dropped "
              f"as days with no spend)")

    # Campaign status (running / paused), asked for 2026-08-27 to replace the Ch
    # column: "để biết campaign đó đang active hay off".
    #
    # There is no status field to read. Not in the sheet (columns stop at M and
    # none of them is a status), not in Airbridge, not in the adopt or activation
    # tables. The real one lives in Ads Manager, and CI has no ads-platform
    # credentials — only BigQuery and plain HTTP. So status here is *inferred
    # from spend*, on Duyen's rule: "xem ngày gần nhất, vd hôm nay lúc kéo data
    # ngày hôm qua 26. nếu thấy k có spend thì update status là pause".
    #
    # Two things make that inference safe rather than a guess:
    #  1. Airbridge cost is a day fresher than the sheet — it had 2026-08-26 on
    #     the morning of 08-27, while raw_total was still on 08-24. Judging
    #     "still running" off the sheet would mark three days of live campaigns
    #     as paused.
    #  2. The feed's last day is not half-loaded, which would make every
    #     campaign look paused. Measured 08-20..08-26: of the campaigns spending
    #     on a given day, 0-2 (0.9-1.9%) have no row the next day, and the last
    #     day carries the *highest* campaign count of the week (107). Day-to-day
    #     dropout that small is real pausing, not ingestion lag.
    #
    # The reference day is the whole feed's max, not the max over our campaigns:
    # if every growth campaign paused at once, the latter would silently redefine
    # "today" as the last day we spent and report everything as running.
    #
    # Status is per campaign and current, not per (month, campaign) — Duyen chose
    # "luôn hiện status hiện tại" so a Mar row still answers "is this one alive
    # now". Hence a separate map keyed by name rather than a field on each row.
    status_rows = run(f"""
    SELECT
      campaign,
      MAX(event_date) as last_cost_day,
      (SELECT MAX(event_date)
       FROM chotot_airbridge.airbridge_attributed_impression_raw
       WHERE cost_channel_metric > 0
         AND event_date >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)) as feed_last_day
    FROM chotot_airbridge.airbridge_attributed_impression_raw
    WHERE event_date >= DATE_SUB(CURRENT_DATE(), INTERVAL 180 DAY)
      AND cost_channel_metric > 0
      AND campaign IN ({in_list})
    GROUP BY 1
    """)
    status_asof = max((to_date(r['feed_last_day']) for r in status_rows
                       if r['feed_last_day']), default=None)
    camp_status = {}
    for r in status_rows:
        last = to_date(r['last_cost_day'])
        camp_status[str(r['campaign'])] = {
            'active': bool(status_asof and last >= status_asof),
            'last_cost_day': last.strftime('%Y-%m-%d'),
        }

    def _int(v):
        return int(v) if v is not None else None

    def _rate(num, den):
        """Unlike safe_div, a real zero numerator stays 0.0 instead of becoming
        None — a campaign with genuinely 0 D7 retention must not render as "—".
        """
        if num is None or not den:
            return None
        return round(num / den, 4)

    def _month_end(m_date):
        """Last day of the month m_date starts, capped at today so the current
        month isn't reported as partial merely because it hasn't finished."""
        nxt = datetime.date(m_date.year + (m_date.month == 12),
                            m_date.month % 12 + 1, 1)
        return min(nxt - datetime.timedelta(days=1), today)

    # Sheet-vs-Airbridge install, per month, printed below. Kept because the two
    # sources drift apart per campaign while agreeing in total, so a month-level
    # figure is the only cheap way to notice the day one of them breaks.
    ab_recon = {}
    ab_missing = []

    for (m_date, name), s in sorted(sheet_agg.items()):
        a = act.get((m_date, name), {})
        d0 = _int(a.get('d0'))
        d1, d7 = _int(a.get('d1')), _int(a.get('d7'))
        # Denominators for RR D1 / RR D7: the same d0, restricted to cohorts old
        # enough to have had a D1 (resp. D7). Equal to d0 for every finished
        # month; smaller only where the month is still running.
        d0_d1, d0_d7 = _int(a.get('d0_d1')), _int(a.get('d0_d7'))
        lead = _int(a.get('lead7'))
        # DAU and save-ad-in-D0 both come from the adopt table so the % is an
        # internally consistent ratio. Mixing in the retention table's DAU here
        # would divide an app-only numerator by an all-platform denominator.
        ad = adopt.get((m_date, name), {})
        dau = _int(ad.get('dau'))
        save_ad_d0 = _int(ad.get('save_ad_d0'))
        last_cohort = adopt_max.get(m_date)
        # Install is Airbridge's, not the sheet's. A campaign the sheet has
        # spend for but Airbridge has no row for renders "—" rather than
        # falling back to the ads-manager figure: a silent fallback would put a
        # number from the rejected source into a column labelled as coming from
        # Airbridge, which is the one outcome this change exists to prevent.
        # The sheet still anchors the row, so its cost is published either way.
        cost = round(s['cost'])
        install = ab_install.get((m_date, name))
        nu = new_user.get((m_date, name))
        sheet_install = int(s['install'])
        e = ab_recon.setdefault(m_date, [0, 0, 0, 0])
        e[0] += sheet_install
        e[1] += install or 0
        e[2] += 1
        if install is None:
            e[3] += 1
            ab_missing.append((m_date, name, sheet_install, cost))
        # Cost restricted to the days BigQuery has actually published, so CPL
        # divides like for like. `cost` itself stays whole: it is real money and
        # the progress-vs-target table reconciles it against the sheet, so
        # trimming it there would make the dashboard contradict its own source.
        #
        # Two things can end the lead window early and the tighter one wins: how
        # far the table has published (bq_max) and how far its cohorts have
        # matured (lead7_through = max_date - 7). On a running month the second
        # is always the binding one, and it is the one that used to be missing:
        # a cohort from three days ago has had three of its seven days, so it
        # arrives partly counted and drags the month down without ever looking
        # broken. Spend is trimmed to the same day so Cost/Lead stays like for
        # like; a finished month is untouched, both cutoffs sit past its end.
        cutoff = bq_max.get(m_date)
        if lead7_through is not None:
            cutoff = min(cutoff, lead7_through) if cutoff else lead7_through
        if cutoff is not None and cutoff < sheet_last_day.get(m_date, cutoff):
            lead_cost = round(sum(
                c for d, c in sheet_daily_cost.get((m_date, name), {}).items()
                if d <= cutoff))
        else:
            lead_cost = cost
        # The month's lead figure covers cohorts up to this day. Self-clearing:
        # it is recomputed from the source every run, so a month flagged today
        # loses its star of its own accord once max_date has moved seven days
        # past the month end — no manual reset, no stale asterisk.
        lead_through = min(cutoff, _month_end(m_date)) if cutoff else None
        lead_partial = bool(
            lead_through and lead_through < sheet_last_day.get(m_date, lead_through))
        # Lead EVENTS (lượt, not người) in the period — total_lead, a D0 count
        # that accrues on install days, i.e. the same days the campaign spent, so
        # cpl_event divides by the whole month's cost with no maturity trim.
        le = lead_ev.get((m_date, name), {})
        lead_event = _int(le.get('lead_event'))
        camp_detail.append({
            'name': name,
            'month': m_date.strftime('%b %Y'),
            'channel': s['channel'],
            'vertical': s['vertical'],
            'phase': '+'.join(sorted(s['phases'])),
            'cost': cost,
            'install': install,
            # `and cost` as well as install: a campaign can now have installs
            # with no cost recorded — ChatGPT Ads spend is entered from a
            # monthly screenshot, so the current month reads 0 until someone
            # types it — and a CPI of "0 ₫" reads as free installs rather than
            # as missing data. "—" is the honest rendering of an unknown.
            'cpi': round(cost / install) if (install and cost) else None,
            # Sits next to install on purpose: on Google iOS the two diverge and
            # the gap is measurement, not performance — see the long note at the
            # nu_rows query. Same d0 as the field below, but folded over the
            # campaign's cost days only, so it divides against cost on the same
            # window CPI uses. None (renders "—") when the retention table has no
            # row on any day this campaign spent, which must stay distinguishable
            # from a real zero.
            'new_user': nu,
            'cpnu': round(cost / nu) if (nu and cost) else None,
            'd0': d0,
            'd1': d1,
            'd7': d7,
            'd0_d1': d0_d1,
            'd0_d7': d0_d7,
            'rr_d1': _rate(d1, d0_d1),
            'rr_d7': _rate(d7, d0_d7),
            # New users who contacted a seller within 7 days of installing —
            # people, not contact events, and counted over a 7-day window rather
            # than D0 only. Sections 3 and 4 have always used this column; only
            # this section still summed `lead`, so the two never reconciled.
            'lead': lead,
            # A campaign with cost but zero leads has no CPL to quote — None
            # renders as "—" rather than as a division by zero.
            'cpl': round(lead_cost / lead) if lead else None,
            # Lead EVENTS (lượt) in the period and standard cost per lead —
            # whole-month cost ÷ total_lead (no window trim); 0/None → "—".
            'lead_event': lead_event,
            'cpl_event': round(cost / lead_event) if lead_event else None,
            # Set while the newest cohorts are still inside their 7 days, so the
            # count is real but not yet final. Clears itself once they mature.
            **({'lead_partial': True} if lead_partial else {}),
            **({'lead_through': lead_through.strftime('%d/%m')}
               if lead_partial else {}),
            # Only emitted when it differs from cost, i.e. when BigQuery is
            # behind the sheet; the front end uses it to blend CPL over the
            # same window and to say so.
            **({'lead_cost': lead_cost} if lead_cost != cost else {}),
            'dau': dau,
            'save_ad_d0': save_ad_d0,
            'save_ad_rate': _rate(save_ad_d0, dau),
            # True when the month's cohorts have not all matured yet, so the
            # absolute save-ad/DAU counts are still incomplete. Two ways that
            # happens now: the table has not published to the end of the window
            # yet (first clause), or it has but the newest cohorts are still
            # inside the 7 days the table's own description says its rolling
            # metrics keep self-updating for (second clause). Before the
            # 2026-08-21 rebuild only the first could happen, because rows did
            # not appear at all until they had matured; now they appear the next
            # day, so a month can look complete and still move. Both clauses
            # clear themselves with time.
            'save_partial': bool(
                last_cohort and (last_cohort < _month_end(m_date)
                                 or last_cohort > today - datetime.timedelta(days=7))),
            'save_through': last_cohort.strftime('%d/%m') if last_cohort else None,
        })

    # ── Daily series behind the scorecards (chart "Xu hướng theo ngày") ──────
    # Same sources, filters and maturity rules as the monthly rows above, only
    # at visit_date grain and rolled up to (day, channel, vertical). Cost is the
    # sheet's own daily spend and install is Airbridge over the days the sheet
    # priced that campaign — the exact monthly rule (Duyen, 2026-08-18), applied
    # a day at a time. d1 / lead / dau / lead_event come from three daily
    # queries mirroring act_rows / adopt_rows / ev_rows. Rates are NOT computed
    # here: the numerator and denominator ride along separately (d1 & d0_d1,
    # save_ad_d0 & dau, cost & install/lead/lead_event) so the front end can sum
    # each side across whatever channels/verticals the chips leave on and only
    # then divide. A day whose D1 (resp. 7-day lead) window has not closed yet
    # gets null for that pair, so the rate line stops instead of diving toward
    # zero on cohorts that simply have not had time to come back.
    try:
        camp_cv = {camp: (s['channel'], s['vertical'] or 'other')
                   for (m_date, camp), s in sheet_agg.items()}
        # The monthly cards count a campaign's activation only in months the
        # sheet priced it (camp_detail iterates sheet_agg's (month, campaign)
        # keys). Anchor the daily rollup to the same set so a day's activation is
        # counted only when the sheet has that campaign in that day's month —
        # otherwise the daily sums drift a few tenths of a percent above the
        # cards for campaigns that kept getting installs after their spend
        # stopped (measured: Sep d0 +0.7%, lead_event +0.4%). cost/install come
        # straight from sheet_daily_cost, so they are already anchored.
        sheet_cm = set(sheet_agg.keys())  # {(month_first_day, campaign)}
        def _anchored(camp, d):
            return (datetime.date(d.year, d.month, 1), camp) in sheet_cm
        d1_through = MAT.get(('act', 'd1'), {}).get('through')
        # lead7_through was computed above, next to the monthly lead trim.

        day_act_rows = run(f"""
        SELECT visit_date AS d, campaign,
          SUM(d0) AS d0, SUM(d1) AS d1, SUM(user_1lead_7d) AS lead7
        FROM ct_digital.dashboard__retention_mapping_activation_by_source_campaign
        WHERE return_status = 'new' AND vertical_user = 'all' AND channel != 'all'
          AND visit_date >= '2026-01-01' AND visit_date <= '{sheet_max}'
          AND campaign IN ({in_list})
        GROUP BY 1, 2
        """)
        # No upper date cap here, deliberately: the monthly DAU / Save-ad card
        # (adopt_rows above) is uncapped too, so capping at sheet_max would make
        # the daily sums fall a day short of the card in the running month (Sep
        # DAU read 3,121 low until this was removed). save_ad/dau are an
        # internally consistent pair from the same table, so the extra day past
        # the spend frontier carries a valid % Save even where cost is absent.
        day_adopt_rows = run(f"""
        SELECT report_date AS d, campaign,
          SUM(dau) AS dau, SUM(save_ad_d0_users) AS save_ad_d0
        FROM ct_product_analytics.new_user_adopt_activate
        WHERE channel != 'all' AND vertical = 'all' AND category = 'all'
          AND report_date >= '2026-01-01'
          AND campaign IN ({in_list})
        GROUP BY 1, 2
        """)
        day_ev_rows = run(f"""
        SELECT visit_date AS d, campaign, SUM(total_lead) AS lead_event
        FROM ct_digital.retention_activation_core_event_by_source_channel
        WHERE return_status = 'new'
          AND visit_date >= '2026-01-01' AND visit_date <= '{sheet_max}'
          AND campaign IN ({in_list})
        GROUP BY 1, 2
        """)

        # (date, channel, vertical) -> running sums. The *_seen flags separate a
        # real zero from "no source row for this cell", so an untracked day shows
        # "—" rather than a misleading 0 / 0% .
        dacc = {}
        def _cell(d, ch, vt):
            k = (d, ch, vt)
            c = dacc.get(k)
            if c is None:
                c = dacc[k] = {
                    'cost': 0.0, 'install': 0, 'd0': 0, 'd1': 0, 'lead7': 0,
                    'dau': 0, 'save_ad_d0': 0, 'lead_event': 0,
                    'install_seen': False, 'ret_seen': False,
                    'adopt_seen': False, 'ev_seen': False}
            return c

        # Cost (sheet) + install (Airbridge, only on the days the sheet priced
        # that campaign — same window the monthly install used).
        for (m_date, camp), day_cost in sheet_daily_cost.items():
            cv = camp_cv.get(camp)
            if not cv:
                continue
            ch, vt = cv
            for d, c in day_cost.items():
                cell = _cell(d, ch, vt)
                cell['cost'] += c
                iv = ab_daily.get((camp, d))
                if iv is not None:
                    cell['install'] += iv
                    cell['install_seen'] = True

        for r in day_act_rows:
            camp = str(r['campaign'])
            cv = camp_cv.get(camp)
            d = to_date(r['d'])
            if not cv or not _anchored(camp, d):
                continue
            ch, vt = cv
            cell = _cell(d, ch, vt)
            cell['ret_seen'] = True
            cell['d0'] += int(r['d0'] or 0)
            cell['d1'] += int(r['d1'] or 0)
            cell['lead7'] += int(r['lead7'] or 0)
        for r in day_adopt_rows:
            camp = str(r['campaign'])
            cv = camp_cv.get(camp)
            d = to_date(r['d'])
            if not cv or not _anchored(camp, d):
                continue
            ch, vt = cv
            cell = _cell(d, ch, vt)
            cell['adopt_seen'] = True
            cell['dau'] += int(r['dau'] or 0)
            cell['save_ad_d0'] += int(r['save_ad_d0'] or 0)
        for r in day_ev_rows:
            camp = str(r['campaign'])
            cv = camp_cv.get(camp)
            d = to_date(r['d'])
            if not cv or not _anchored(camp, d):
                continue
            ch, vt = cv
            cell = _cell(d, ch, vt)
            cell['ev_seen'] = True
            cell['lead_event'] += int(r['lead_event'] or 0)

        for (d, ch, vt), c in sorted(dacc.items()):
            mature_d1 = d1_through is None or d <= d1_through
            mature_lead = lead7_through is None or d <= lead7_through
            camp_daily.append({
                'date': d.strftime('%Y-%m-%d'),
                'channel': ch,
                'vertical': vt,
                'cost': round(c['cost']),
                'install': c['install'] if c['install_seen'] else None,
                'd0': c['d0'] if c['ret_seen'] else None,
                # d1 and its matched denominator only once the D1 window closed.
                'd1': (c['d1'] if c['ret_seen'] else None) if mature_d1 else None,
                'd0_d1': (c['d0'] if c['ret_seen'] else None) if mature_d1 else None,
                # user 7-day lead — null until the 7-day window has matured.
                'lead': (c['lead7'] if c['ret_seen'] else None) if mature_lead else None,
                'dau': c['dau'] if c['adopt_seen'] else None,
                'save_ad_d0': c['save_ad_d0'] if c['adopt_seen'] else None,
                'lead_event': c['lead_event'] if c['ev_seen'] else None,
            })
        _dd_days = len({r['date'] for r in camp_daily})
        print(f"  Camp daily: {len(camp_daily)} (day×channel×vertical) rows over "
              f"{_dd_days} days OK")

        # ── Same rollup, kept at CAMPAIGN grain ──────────────────────────────
        # A second pass over the exact same source rows, accumulated by
        # (day, campaign) rather than (day, channel, vertical), so the front end
        # can draw one campaign's daily trend. No new BigQuery reads — it reuses
        # sheet_daily_cost / ab_daily / day_act_rows / day_adopt_rows /
        # day_ev_rows already fetched above, with the same _anchored gate and the
        # same maturity nulling (mature_d1 / mature_lead). Done as its own pass
        # instead of folded into the loops above so a fault here cannot disturb
        # the working channel/vertical chart; summing these rows back over the
        # channels/verticals reproduces camp_daily exactly.
        nacc = {}
        def _ncell(d, camp, ch, vt):
            k = (d, camp)
            c = nacc.get(k)
            if c is None:
                c = nacc[k] = {
                    'channel': ch, 'vertical': vt,
                    'cost': 0.0, 'install': 0, 'd0': 0, 'd1': 0, 'lead7': 0,
                    'dau': 0, 'save_ad_d0': 0, 'lead_event': 0,
                    'install_seen': False, 'ret_seen': False,
                    'adopt_seen': False, 'ev_seen': False}
            return c

        for (m_date, camp), day_cost in sheet_daily_cost.items():
            cv = camp_cv.get(camp)
            if not cv:
                continue
            ch, vt = cv
            for d, c in day_cost.items():
                cell = _ncell(d, camp, ch, vt)
                cell['cost'] += c
                iv = ab_daily.get((camp, d))
                if iv is not None:
                    cell['install'] += iv
                    cell['install_seen'] = True
        for r in day_act_rows:
            camp = str(r['campaign'])
            cv = camp_cv.get(camp)
            d = to_date(r['d'])
            if not cv or not _anchored(camp, d):
                continue
            ch, vt = cv
            cell = _ncell(d, camp, ch, vt)
            cell['ret_seen'] = True
            cell['d0'] += int(r['d0'] or 0)
            cell['d1'] += int(r['d1'] or 0)
            cell['lead7'] += int(r['lead7'] or 0)
        for r in day_adopt_rows:
            camp = str(r['campaign'])
            cv = camp_cv.get(camp)
            d = to_date(r['d'])
            if not cv or not _anchored(camp, d):
                continue
            ch, vt = cv
            cell = _ncell(d, camp, ch, vt)
            cell['adopt_seen'] = True
            cell['dau'] += int(r['dau'] or 0)
            cell['save_ad_d0'] += int(r['save_ad_d0'] or 0)
        for r in day_ev_rows:
            camp = str(r['campaign'])
            cv = camp_cv.get(camp)
            d = to_date(r['d'])
            if not cv or not _anchored(camp, d):
                continue
            ch, vt = cv
            cell = _ncell(d, camp, ch, vt)
            cell['ev_seen'] = True
            cell['lead_event'] += int(r['lead_event'] or 0)

        for (d, camp), c in sorted(nacc.items()):
            # Drop a cell that carries nothing at all (no spend and no source
            # row of any kind) so the payload stays close to the campaigns'
            # real active windows instead of a full day×campaign grid.
            if (not c['cost'] and not c['install_seen'] and not c['ret_seen']
                    and not c['adopt_seen'] and not c['ev_seen']):
                continue
            mature_d1 = d1_through is None or d <= d1_through
            mature_lead = lead7_through is None or d <= lead7_through
            camp_daily_by_name.append({
                'date': d.strftime('%Y-%m-%d'),
                'name': camp,
                'channel': c['channel'],
                'vertical': c['vertical'],
                'cost': round(c['cost']),
                'install': c['install'] if c['install_seen'] else None,
                'd0': c['d0'] if c['ret_seen'] else None,
                'd1': (c['d1'] if c['ret_seen'] else None) if mature_d1 else None,
                'd0_d1': (c['d0'] if c['ret_seen'] else None) if mature_d1 else None,
                'lead': (c['lead7'] if c['ret_seen'] else None) if mature_lead else None,
                'dau': c['dau'] if c['adopt_seen'] else None,
                'save_ad_d0': c['save_ad_d0'] if c['adopt_seen'] else None,
                'lead_event': c['lead_event'] if c['ev_seen'] else None,
            })
        _dn_days = len({r['date'] for r in camp_daily_by_name})
        _dn_camps = len({r['name'] for r in camp_daily_by_name})
        print(f"  Camp daily by name: {len(camp_daily_by_name)} (day×campaign) "
              f"rows · {_dn_camps} campaigns over {_dn_days} days OK")
    except Exception as e:
        note_skipped("Camp daily", e)
        camp_daily = D.get('camp_daily', [])
        camp_daily_by_name = D.get('camp_daily_by_name', [])

    matched = sum(1 for r in camp_detail if r['d0'] is not None)
    save_matched = sum(1 for r in camp_detail if r['save_ad_d0'] is not None)
    # cd_ prefix on purpose: this module already has a module-level `lead_total`
    # (the section-3 activation series, a per-month list) and reusing that name
    # here silently replaced the list with an int, which only blew up 200 lines
    # later where lead_rate indexes into it.
    cd_lead_matched = sum(1 for r in camp_detail if r['lead'] is not None)
    cd_lead_total = sum(r['lead'] or 0 for r in camp_detail)
    by_ch = {}
    for r in camp_detail:
        k = r['channel']
        by_ch.setdefault(k, [0, 0])
        by_ch[k][0] += 1
        if r['save_ad_d0'] is not None:
            by_ch[k][1] += 1
    det_months = sorted({r['month'] for r in camp_detail})

    # How much of each month the spend actually covers. Used by the front end to
    # judge a running month against the pace it should be at, not against a whole
    # month it has not had the days to reach yet.
    for m_date, last in sorted(sheet_last_day.items()):
        # calendar.monthrange, not _month_end() — the latter caps at today, which
        # would make the running month look like a full one (10 of 10 days).
        dim = calendar.monthrange(m_date.year, m_date.month)[1]
        bq_t = bq_max.get(m_date)
        month_cover[m_date.strftime('%b %Y')] = {
            'through': last.strftime('%Y-%m-%d'),
            'days': last.day,
            'days_in_month': dim,
            'elapsed': round(last.day / dim, 4),
            # Only set when BigQuery trails the sheet, so the front end can say
            # which window the lead numbers really cover.
            **({'bq_through': bq_t.strftime('%Y-%m-%d')}
               if bq_t and bq_t < last else {}),
        }
    running = [f"{k} through {v['through']} ({v['days']}/{v['days_in_month']}d"
               f" = {v['elapsed']:.0%})"
               for k, v in month_cover.items() if v['days'] < v['days_in_month']]
    if running:
        print(f"  Month coverage (incomplete): {'; '.join(running)}")

    print(f"  Camp detail: {len(camp_detail)} rows OK "
          f"({matched} matched BQ activation, months: {det_months})")
    ab_rows_ok = sum(e[2] - e[3] for e in ab_recon.values())
    print(f"  Install source: Airbridge, {ab_rows_ok}/{len(camp_detail)} rows "
          f"matched (the rest render \"—\" rather than fall back to the sheet); "
          f"summed over the {ab_days_used:,} campaign-days the sheet has cost "
          f"for, {ab_days_dropped:,} Airbridge campaign-days outside that window "
          f"dropped")
    # NOT `n` — that is the module-level month count this file indexes every
    # published array by, and rebinding it here left it at 27 and blew up
    # ret_d1_gc a thousand lines later with an IndexError.
    for m_date, (s_i, a_i, n_rows, miss) in sorted(ab_recon.items()):
        ab_delta = f"{(a_i - s_i) / s_i:+.1%}" if s_i else "n/a"
        flag = ''
        # A month where the two sources disagree by more than a tenth is worth a
        # human look — not necessarily wrong, but it is no longer the quiet
        # methodology gap the switch was made for.
        if s_i and abs(a_i - s_i) / s_i > 0.10:
            flag = '  <-- check'
        print(f"    {m_date:%b %Y}: sheet {s_i:,} -> Airbridge {a_i:,} "
              f"({ab_delta}, {n_rows - miss}/{n_rows} rows){flag}")
    for ab_m, ab_name, s_i, c in ab_missing[:10]:
        print(f"    no Airbridge row: {ab_m:%b %Y} {ab_name} "
              f"(sheet said {s_i:,} installs on {c:,.0f} ₫)")
    if len(ab_missing) > 10:
        print(f"    ... and {len(ab_missing) - 10} more with no Airbridge row")
    # Install vs new user per channel. The point of printing it is the spread:
    # Facebook and Android Google should sit near 1.0 (GA adds nothing there),
    # while Google iOS runs well above 1 because the new-user table recovers the
    # non-consenting users Airbridge booked as Organic. If Google iOS ever falls
    # back to ~1.0, the GA fallback has stopped working — that is the regression
    # this line exists to catch, and it would otherwise look like a quiet win.
    # Split by channel AND OS, not channel alone: GG blended would average the
    # broken iOS rows against the healthy Android ones and land somewhere
    # unremarkable, which is exactly the signal being looked for. OS comes from
    # the campaign name because camp_detail carries no OS field — naming is a
    # team convention, so a campaign that omits _ios_ lands in "other" rather
    # than being silently counted as Android.
    nu_matched = sum(1 for r in camp_detail if r['new_user'] is not None)
    nu_by_ch = {}
    for r in camp_detail:
        if r['new_user'] is None or not r['install']:
            continue
        # Padded so the match is on a whole underscore-delimited token: plain
        # substring would call every campaign with "android" inside a longer
        # word a match, and `re` is not imported in this script.
        nu_n = '_' + r['name'].lower() + '_'
        nu_os = ('ios' if '_ios_' in nu_n
                 else 'android' if '_android_' in nu_n
                 else 'other')
        e = nu_by_ch.setdefault(f"{r['channel']} {nu_os}", [0, 0])
        e[0] += r['install']
        e[1] += r['new_user']
    print(f"  New user: {nu_matched}/{len(camp_detail)} rows matched "
          f"(d0 from the retention table, same day window as install); "
          # i can legitimately be 0 now that ChatGPT Ads is in: a campaign can
          # have d0 but no attributed install. Without the guard that is a
          # ZeroDivisionError inside this section's try, which would republish
          # the whole of section 6 stale over nothing but a log line.
          + "; ".join(f"{k} install {i:,} -> new user {u:,} "
                      + (f"({u / i:.2f}x)" if i else "(no install)")
                      for k, (i, u) in sorted(nu_by_ch.items())))
    cd_lead_partial = sum(1 for r in camp_detail if r.get('lead_partial'))
    print(f"  Lead: {cd_lead_matched}/{len(camp_detail)} rows have a lead count, "
          f"{cd_lead_total:,} users contacting within 7 days "
          f"(unlike save_ad this covers FB, so a low match rate here is a bug); "
          f"cohorts matured through {lead7_through}, "
          f"{cd_lead_partial} rows still filling in")
    for m_date, last in sorted(sheet_last_day.items()):
        bq_t = bq_max.get(m_date)
        if bq_t and bq_t < last:
            trimmed = sum(r.get('lead_cost', r['cost']) for r in camp_detail
                          if r['month'] == m_date.strftime('%b %Y'))
            full = sum(r['cost'] for r in camp_detail
                       if r['month'] == m_date.strftime('%b %Y'))
            print(f"  CPL window: {m_date:%b %Y} spend runs to {last} but "
                  f"BigQuery only to {bq_t}; CPL divides {trimmed:,} ₫ "
                  f"instead of {full:,} ₫ so it is not inflated by "
                  f"{full - trimmed:,} ₫ of spend with no leads loaded yet")
    print(f"  Save ad in D0: {save_matched}/{len(camp_detail)} rows matched "
          f"new_user_adopt_activate "
          + ' '.join(f'{k}={v[1]}/{v[0]}' for k, v in sorted(by_ch.items()))
          # Was "FB coverage is expected to be low until DA backfills it" — the
          # 2026-08-21 rebuild of the table added Facebook and the first run
          # after it came back FB=141/144, so a low FB number here is now a
          # regression to look into rather than the known state of the world.
          + " (both channels should be near-complete since 2026-08-21)")
    cs_on = sum(1 for v in camp_status.values() if v['active'])
    cs_named = {r['name'] for r in camp_detail}
    print(f"  Campaign status: as of {status_asof} (Airbridge's last day with "
          f"spend), {cs_on} of {len(camp_status)} campaigns still spending, "
          f"{len(cs_named - set(camp_status))} on the table with no Airbridge "
          f"cost row at all (render \"—\")")
except Exception as e:
    note_skipped("Camp detail", e)
    camp_detail = D.get('camp_detail', [])
    camp_daily = D.get('camp_daily', [])
    camp_daily_by_name = D.get('camp_daily_by_name', [])
    month_cover = D.get('month_cover', {})
    camp_status = D.get('camp_status', {})
    status_asof = D.get('camp_status_asof')

# Install from the Demand-phase accounts, for the collapsed panel under section
# 6's scorecard. Install only — no cost, no CPI. There is no Demand spend in
# raw_total to divide by, and asking for one anyway would print a CPI off a cost
# this dashboard cannot see.
#
# Deliberately its own try block rather than part of camp detail above: this
# leans on a tab nothing else reads, and a bad refresh there must not take the
# whole section down with it.
demand_install = D.get('demand_install', [])
demand_install_from = D.get('demand_install_from')
try:
    dm_campaigns, dm_first_run = fetch_demand_campaigns()
    if not dm_campaigns:
        raise RuntimeError('no demand rows found in raw_retention')
    if not sheet_last_day:
        raise RuntimeError('no month windows from raw_total to align against')

    dm_in_list = ','.join(
        "'" + n.replace('\\', '\\\\').replace("'", "\\'") + "'"
        for n in sorted(dm_campaigns))
    # Same GREATEST(events, users) as the App install above — see the long note
    # there for why taking the greater of the two is the self-healing choice.
    dm_rows = run(f"""
    SELECT
      campaign,
      event_date,
      GREATEST(SUM(app_installs_metric),
               SUM(app_install_users_metric)) as install
    FROM chotot_airbridge.airbridge_attributed_impression_raw
    WHERE event_date BETWEEN DATE '{min(sheet_last_day).replace(day=1)}'
                         AND DATE '{max(sheet_last_day.values())}'
      AND campaign IN ({dm_in_list})
    GROUP BY 1, 2
    """)
    # Capped at the same last day per month that the App numbers stop at. The
    # panel's headline is App + Demand, and Airbridge runs a day or two ahead of
    # the hand-filled raw_total, so an uncapped Demand total would quietly add a
    # longer window to a shorter one and call the sum a month.
    dm_agg, dm_dropped = {}, 0
    for r in dm_rows:
        v = r['install']
        if v is None:
            continue
        dm_day = to_date(r['event_date'])
        dm_month = dm_day.replace(day=1)
        dm_cap = sheet_last_day.get(dm_month)
        if dm_cap is None or dm_day > dm_cap:
            dm_dropped += 1
            continue
        dm_ch, dm_vert = dm_campaigns[str(r['campaign'])]
        dm_key = (dm_month, dm_ch, dm_vert)
        dm_agg[dm_key] = dm_agg.get(dm_key, 0) + int(round(v))

    demand_install = [
        {
            'month': m.strftime('%b %Y'),
            'channel': ch,
            'vertical': vert,
            'install': n,
        }
        for (m, ch, vert), n in sorted(dm_agg.items())
    ]
    demand_install_from = dm_first_run.isoformat() if dm_first_run else None

    # Months that ran before the mapping tab started are knowingly incomplete: a
    # Demand campaign that finished before the first run_date was never written
    # down anywhere, so its installs cannot be recovered. The front end greys
    # those months out instead of showing a total that only looks whole.
    dm_short = sorted({
        m for m in sheet_last_day
        if dm_first_run and m < dm_first_run.replace(day=1)
    })
    print(f"  Demand install: {len(demand_install)} month-channel-vertical rows, "
          f"{sum(d['install'] for d in demand_install):,} installs, "
          f"{dm_dropped} campaign-days outside the App window dropped")
    if dm_short:
        print(f"  Demand install: mapping starts {dm_first_run}, so "
              f"{', '.join(m.strftime('%b %Y') for m in dm_short)} "
              f"can only see campaigns that were still live then")
except Exception as e:
    note_skipped("Demand install", e)

# Monthly targets per vertical, for the progress table in section 6.
camp_target = D.get('camp_target', [])
try:
    camp_target, sheet_actuals = fetch_targets()

    # Tripwire: our actuals and the sheet's hand-typed ones should agree, since
    # both ultimately describe the same spend. Warn instead of failing — a stale
    # or half-filled Actual column is normal mid-month and is not our problem.
    ours = {}
    for r in camp_detail:
        k = (r['month'], r['vertical'])
        e = ours.setdefault(k, [0.0, 0.0])
        e[0] += r['cost']
        # install is None on a row Airbridge has no match for — see the camp
        # detail section. Treated as 0 here, which is what the progress table
        # does too, so the tripwire compares the same total the page shows.
        e[1] += r['install'] or 0
    for k, (s_cost, s_inst) in sorted(sheet_actuals.items()):
        o_cost, o_inst = ours.get(k, (0.0, 0.0))
        if s_cost and o_cost and abs(s_cost - o_cost) / s_cost > 0.10:
            print(f"  NOTE target tab Actual spend disagrees for {k[0]} {k[1]}: "
                  f"sheet {s_cost:,.0f} vs raw_total {o_cost:,.0f} "
                  f"({(o_cost - s_cost) / s_cost:+.1%}) — the dashboard uses "
                  f"raw_total")
except Exception as e:
    note_skipped("Targets", e)

# Vertical monthly breakdown — full 2026 trend
def classify_vertical(lc):
    if any(k in lc for k in ['pty','property','bds','nha dat','nha_dat','_5010','_5020','_5030','nha_vua','bat_dong_san']): return 'pty'
    if any(k in lc for k in ['job','viec lam','viec_lam','tuyen dung','tuyen_dung']): return 'job'
    if any(k in lc for k in ['veh','vehicle','autox','_2010','_2020','_2030','_2040']): return 'veh'
    if any(k in lc for k in ['gds','elt','electronics']): return 'gds'
    return 'other'

vertical_monthly = D.get('vertical_monthly', {})
try:
    vm_rows = run("""
    SELECT
      DATE_TRUNC(visit_date, MONTH) as month,
      LOWER(campaign) as campaign_lc,
      SUM(d0) as new_users,
      SUM(user_20adview_7d) as activated_adview
    FROM ct_digital.dashboard__retention_mapping_activation_by_source_campaign
    WHERE return_status = 'new'
      AND campaign NOT IN ('all', '(none)')
      AND channel NOT IN ('all', 'Direct', 'Organic Search', 'web_to_app')
      AND LOWER(campaign) NOT LIKE '%web_to_app%'
      AND LOWER(campaign) NOT LIKE '%web2app%'
      AND vertical_user = 'all'
      AND visit_date >= '2026-01-01'
    GROUP BY 1, 2
    ORDER BY 1, 2
    """)
    # Aggregate by (month, classified_vertical) using campaign name keywords
    vm_lookup = {}
    for r in vm_rows:
        m = to_date(r['month'])
        vert = classify_vertical(str(r.get('campaign_lc', '')))
        if vert == 'other':
            continue
        key = (m, vert)
        if key not in vm_lookup:
            vm_lookup[key] = {'new_users': 0, 'activated_adview': 0}
        vm_lookup[key]['new_users'] += int(r['new_users'] or 0)
        vm_lookup[key]['activated_adview'] += int(r['activated_adview'] or 0)
    def vm_arr(vert, key):
        return [vm_lookup.get((m, vert), {}).get(key, 0) for m in all_months]
    vertical_monthly = {
        'pty_new_users': vm_arr('pty', 'new_users'),
        'job_new_users': vm_arr('job', 'new_users'),
        'veh_new_users': vm_arr('veh', 'new_users'),
        'gds_new_users': vm_arr('gds', 'new_users'),
        'pty_activated': vm_arr('pty', 'activated_adview'),
        'job_activated': vm_arr('job', 'activated_adview'),
        'veh_activated': vm_arr('veh', 'activated_adview'),
        'gds_activated': vm_arr('gds', 'activated_adview'),
    }
    print(f"  Vertical monthly: OK ({len(vm_rows)} rows)")
except Exception as e:
    note_skipped("Vertical monthly", e)

# Attribution assist — % of Direct/Organic users that are Growth-campaign last-touch attributed
attribution_assist = D.get('attribution_assist', {'direct_pct': [None]*n, 'organic_pct': [None]*n})
try:
    aa_rows = run("""
    SELECT
      DATE_TRUNC(visit_date, MONTH) as month,
      channel,
      SUM(CASE WHEN campaign = 'all' THEN d0 ELSE 0 END) as total_channel,
      SUM(CASE WHEN campaign NOT IN ('all','(none)')
           AND NOT REGEXP_CONTAINS(LOWER(campaign), r'web.to.app|web2app')
           THEN d0 ELSE 0 END) as growth_campaign_attributed
    FROM ct_digital.dashboard__retention_mapping_activation_by_source_campaign
    WHERE return_status = 'new'
      AND vertical_user = 'all'
      AND channel IN ('Direct', 'Organic Search')
      AND visit_date >= '2026-01-01'
    GROUP BY 1, 2
    ORDER BY 1, 2
    """)
    aa_lookup = {}
    for r in aa_rows:
        aa_lookup[(to_date(r['month']), r['channel'])] = r
    def aa_pct(ch):
        out_arr = []
        for m in all_months:
            row = aa_lookup.get((m, ch), {})
            total = int(row.get('total_channel') or 0)
            tagged = int(row.get('growth_campaign_attributed') or 0)
            out_arr.append(round(tagged/total, 4) if total else None)
        return out_arr
    attribution_assist = {
        'direct_pct': aa_pct('Direct'),
        'organic_pct': aa_pct('Organic Search'),
    }
    print(f"  Attribution assist: {len(aa_rows)} rows OK")
except Exception as e:
    note_skipped("Attribution assist", e)

# Cost — managed manually via Budget tab in dashboard (localStorage)
# Keep existing cost data from data.json; do not overwrite with BQ or Sheet data.
cost = pad(D['growth_channel']['cost'], n)
new_forecast = D['growth_channel'].get('cost_forecast', [])
gc_new = growth_n
ret_d1_gc=[round(gc_new[i]*(paid_d1[i] or 0)) if gc_new[i] else None for i in range(n)]
ret_d7_gc=[round(gc_new[i]*(paid_d7[i] or 0)) if gc_new[i] else None for i in range(n)]
ret_m1_gc=[round(gc_new[i]*(paid_m1[i] or 0)) if gc_new[i] and paid_m1[i] else None for i in range(n)]

# Build output
out = {
    "updated_at": today.strftime("%Y-%m-%d"),
    "months": months_labels,
    "partial_months": partial,
    "overview": {
        "mau_app": mau_app, "mau_login": mau_login,
        "mau_nonlogin": [a-b if a and b else None for a,b in zip(mau_app,mau_login)],
        "avg_dau": avg_dau, "total_ct_mau": ct_mau,
        "web_other_mau": [a-b if a and b else None for a,b in zip(ct_mau,mau_app)],
        "new_mau": total_n, "new_login_mau": new_login_total,
        "avg_new_dau": daily_or_stored(total_n, bool(new_rows), "overview", "avg_new_dau"),
        "returning_mau": [a-b if a and b else None for a,b in zip(mau_app,total_n)],
        "pct_new": [safe_div(total_n[i],mau_app[i]) for i in range(n)],
        "login_rate": [safe_div(mau_login[i],mau_app[i]) for i in range(n)],
        "new_login_rate": [safe_div(new_login_total[i],total_n[i]) for i in range(n)],
        "pct_app_ct": [safe_div(mau_app[i],ct_mau[i]) for i in range(n)],
    },
    "acquisition": {
        "direct": direct_n, "organic": organic_n, "growth": gc_new, "other": other_n,
        "direct_daily": daily_or_stored(direct_n, bool(new_rows), "acquisition", "direct_daily"),
        "organic_daily": daily_or_stored(organic_n, bool(new_rows), "acquisition", "organic_daily"),
        "growth_daily": daily_or_stored(gc_new, bool(new_rows), "acquisition", "growth_daily"),
        "other_daily": daily_or_stored(other_n, bool(new_rows), "acquisition", "other_daily"),
        "growth_pct_total": [safe_div(gc_new[i],total_n[i]) for i in range(n)],
    },
    "activation": {
        "adview_total": adview_total, "lead_total": lead_total, "save_total": save_total,
        "adview_rate": [safe_div(adview_total[i],total_n[i]) for i in range(n)],
        "lead_rate": [safe_div(lead_total[i],total_n[i]) for i in range(n)],
        "save_rate": [safe_div(save_total[i],total_n[i]) if save_total[i] else None for i in range(n)],
        "adview_daily": daily(adview_total,days), "lead_daily": daily(lead_total,days),
        "save_daily": daily(save_total,days),
        "direct_adview": dir_adv, "organic_adview": org_adv, "growth_adview": growth_adv,
        "direct_lead": dir_lead, "organic_lead": org_lead, "growth_lead": growth_lead,
        "direct_save": dir_save, "organic_save": org_save, "growth_save": growth_save,
        "direct_adview_daily": daily(dir_adv,days), "organic_adview_daily": daily(org_adv,days),
        "growth_adview_daily": daily(growth_adv,days),
        "direct_lead_daily": daily(dir_lead,days), "organic_lead_daily": daily(org_lead,days),
        "growth_lead_daily": daily(growth_lead,days),
        "direct_save_daily": daily(dir_save,days), "organic_save_daily": daily(org_save,days),
        "growth_save_daily": daily(growth_save,days),
    },
    "retention": {
        "total_d1": tot_d1, "total_d7": tot_d7, "total_m1": tot_m1,
        "app_d1": app_d1, "app_d7": app_d7, "app_m1": app_m1,
        "web_d1": web_d1, "web_d7": web_d7, "web_m1": web_m1,
        "nurr_d1": nurr_d1, "nurr_d7": nurr_d7, "nurr_m1": nurr_m1,
        "direct_d1": dir_d1, "direct_d7": dir_d7, "direct_m1": dir_m1,
        "organic_d1": org_d1, "organic_d7": org_d7, "organic_m1": org_m1,
        "growth_d1": paid_d1, "growth_d7": paid_d7, "growth_m1": paid_m1,
    },
    "growth_channel": {
        "new_users": gc_new,
        "avg_new_dau": daily_or_stored(gc_new, bool(new_rows), "growth_channel", "avg_new_dau"),
        "adview_activated": growth_adv, "lead_activated": growth_lead,
        "adview_rate": [safe_div(growth_adv[i],gc_new[i]) for i in range(n)],
        "lead_rate": [safe_div(growth_lead[i],gc_new[i]) for i in range(n)],
        "adview_daily": daily(growth_adv,days), "lead_daily": daily(growth_lead,days),
        "nurr_d1": paid_d1, "nurr_d7": paid_d7, "nurr_m1": paid_m1,
        "cost": cost, "cost_forecast": new_forecast,
        "pct_of_total_new": [safe_div(gc_new[i],total_n[i]) for i in range(n)],
        "retained_d1": ret_d1_gc, "retained_d7": ret_d7_gc, "retained_m1": ret_m1_gc,
        "cpa": [round(cost[i]/gc_new[i]) if cost[i] and gc_new[i] else None for i in range(n)],
        "caa": [round(cost[i]/growth_adv[i]) if cost[i] and growth_adv[i] else None for i in range(n)],
        "crr_d1": [round(cost[i]/ret_d1_gc[i]) if cost[i] and ret_d1_gc[i] else None for i in range(n)],
        "crr_d7": [round(cost[i]/ret_d7_gc[i]) if cost[i] and ret_d7_gc[i] else None for i in range(n)],
        "crr_m1": [round(cost[i]/ret_m1_gc[i]) if cost[i] and ret_m1_gc[i] else None for i in range(n)],
    },
    "vertical_monthly": vertical_monthly,
    "attribution_assist": attribution_assist,
    "campaigns": campaigns,
    "camp_detail": camp_detail,
    # Daily (day×channel×vertical) series behind section 6's scorecards, for the
    # "Xu hướng theo ngày" chart. Falls back to the last good copy if this run's
    # daily rollup was skipped, same as camp_detail.
    "camp_daily": camp_daily,
    # Same series at (day, campaign) grain, for the per-campaign daily-trend
    # chart under the Campaign Detail table in section 6.
    "camp_daily_by_name": camp_daily_by_name,
    "demand_install": demand_install,
    "demand_install_from": demand_install_from,
    "camp_target": camp_target,
    # Keyed by campaign name, not by (month, campaign): this is the campaign's
    # state right now, deliberately the same on a Mar row as on an Aug one. See
    # the block that builds it for why it is inferred from spend rather than read
    # from a status field.
    "camp_status": camp_status,
    "camp_status_asof": status_asof,
    "month_cover": month_cover,
    # The cohort window behind every retention rate on the page, so the front end
    # can name the date instead of leaving a reader to guess why the dashboard and
    # Looker Studio disagree. `stale` marks a column that stopped publishing early
    # rather than one whose newest cohorts are simply too young; `gaps` are days
    # missing inside the window, which understate the rate rather than biasing it
    # any particular way.
    "maturity": {
        f"{src}.{metric}": {
            "through": m['through'].strftime('%Y-%m-%d') if m['through'] else None,
            "stale": m['stale'],
            "gaps": [g.strftime('%Y-%m-%d') for g in m['gaps']],
        }
        for (src, metric), m in sorted(MAT.items())
    },
    "daily_activation": [
        {
            "date": str(r["visit_date"]),
            "channel": str(r["channel"]),
            "new_users": int(r["new_users"]) if r["new_users"] else 0,
            "adview_activated": int(r["adview_activated"]) if r["adview_activated"] else 0,
            "lead_activated": int(r["lead_activated"]) if r["lead_activated"] else 0,
            "save_activated": int(r["save_activated"]) if r["save_activated"] else 0,
        }
        for r in daily_act_rows
    ] if daily_act_rows else D.get("daily_activation", []),
}

with open(DATA_JSON, 'w') as f:
    json.dump(out, f, indent=2, default=str)

print(f"✅ data.json updated — {months_labels}")
_fmt_n = lambda v: f"{v:,}" if v is not None else "n/a (stale)"
print(f"   Latest: {months_labels[-1]} | App MAU: {_fmt_n(mau_app[-1])} "
      f"| New: {_fmt_n(total_n[-1])}")

# Written for the workflow's last step, which fails the run when this file
# exists. See the note next to note_skipped() for why the failure is raised
# there and not here. Deleted when nothing was skipped, so a leftover file from
# an earlier run on the same runner cannot fail a good one.
if SKIPPED:
    with open(SKIPPED_FILE, 'w') as f:
        f.write('\n'.join(SKIPPED) + '\n')
    print(f"⚠️  {len(SKIPPED)} section(s) republished stale data: "
          f"{', '.join(s.split(':')[0] for s in SKIPPED)}")
elif os.path.exists(SKIPPED_FILE):
    os.remove(SKIPPED_FILE)
