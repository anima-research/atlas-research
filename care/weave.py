"""How separate or interwoven the twelve words are: per text and per being.
solo      one being in the text, one care word
stacked   one being in the text, several care words given to it
ensemble  several beings in the text (each may carry one or several words)"""
import collections
import itertools
import json
import math
import sqlite3
import sys

try:
    from .common import STEMS
except ImportError:
    from common import STEMS


def classify_texts(beings):
    """Group beings by text_id and classify each text as solo, stacked, or ensemble."""
    by_text = collections.defaultdict(list)
    for b in beings:
        by_text[b[1]].append(b)
    kind = {}
    for t, bs in by_text.items():
        if len(bs) > 1:
            kind[t] = 'ensemble'
        elif len(bs[0][3].split()) > 1:
            kind[t] = 'stacked'
        else:
            kind[t] = 'solo'
    return by_text, kind


def stats(rows, cover, nsent):
    """Compute summary shares for a non-empty list of being rows, or None if empty."""
    n = len(rows)
    if n == 0:
        return None
    focus_sum = sum(
        (cover.get(r[0], 0) / nsent[r[1]]) if nsent.get(r[1], 0) > 0 else 0.0
        for r in rows
    )
    return dict(
        n=n,
        cost=sum(r[6] > 0 for r in rows) / n,
        origin=sum(r[7] > 0 for r in rows) / n,
        fate=sum(r[8] > 0 for r in rows) / n,
        focus=focus_sum / n,
        sent=sum(nsent.get(r[1], 0) for r in rows) / n,
    )


def format_stem_row(word, group, parts, st):
    """Format a single stem summary row safely, handling zero-count stems or categories."""
    total = len(group)
    if total == 0:
        share_str = ''.join(f"{'n/a':>{width}}" for _, width in (('solo', 7), ('stacked', 9), ('ensemble', 10)))
    else:
        share_str = ''.join(
            f"{len(parts[k]) / total:>{width}.0%}"
            for k, width in (('solo', 7), ('stacked', 9), ('ensemble', 10))
        )

    def _fmt_metric(category, metric):
        entry = st.get(category)
        if entry is None:
            return f"{'n/a':>5}"
        return f"{entry[metric]:5.0%}"

    cost_str = '  '.join(_fmt_metric(k, 'cost') for k in ('solo', 'stacked', 'ensemble'))
    focus_str = '  '.join(_fmt_metric(k, 'focus') for k in ('solo', 'stacked', 'ensemble'))
    return f"{word:11}{total:7}{share_str} |      {cost_str}    |       {focus_str}"


def _log_comb(n, k):
    if k < 0 or k > n:
        return float('-inf')
    return math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)


def fisher_exact_2x2(a, b, c, d):
    """Exact two-sided Fisher's exact test p-value for a 2x2 table [[a, b], [c, d]]."""
    if min(a, b, c, d) < 0:
        raise ValueError("Contingency table counts must be non-negative")
    r1 = a + b
    r2 = c + d
    c1 = a + c
    n = r1 + r2
    if n == 0:
        return 1.0

    log_denom = _log_comb(n, c1)

    def hypergeom_prob(k):
        return math.exp(_log_comb(r1, k) + _log_comb(r2, c1 - k) - log_denom)

    p_obs = hypergeom_prob(a)
    k_min = max(0, c1 - r2)
    k_max = min(r1, c1)
    cutoff = p_obs * (1.0 + 1e-12)

    p_val = 0.0
    for k in range(k_min, k_max + 1):
        pk = hypergeom_prob(k)
        if pk <= cutoff:
            p_val += pk
    return min(1.0, p_val)


def log_odds_ci(a, b, c, d, z=1.959963984540054, haldane=0.5):
    """Compute log-odds ratio and Wald confidence interval (with Haldane-Anscombe correction for zero cells)."""
    if min(a, b, c, d) < 0:
        raise ValueError("Contingency table counts must be non-negative")
    if 0 in (a, b, c, d):
        aa, bb, cc, dd = a + haldane, b + haldane, c + haldane, d + haldane
    else:
        aa, bb, cc, dd = float(a), float(b), float(c), float(d)

    log_or = math.log((aa * dd) / (bb * cc))
    se = math.sqrt(1.0 / aa + 1.0 / bb + 1.0 / cc + 1.0 / dd)
    ci_low = log_or - z * se
    ci_high = log_or + z * se
    return {
        'log_or': log_or,
        'se': se,
        'ci_low': ci_low,
        'ci_high': ci_high,
        'odds_ratio': math.exp(log_or),
        'or_ci_low': math.exp(ci_low),
        'or_ci_high': math.exp(ci_high),
    }


def bh_fdr(p_values):
    """Compute Benjamini-Hochberg FDR-adjusted q-values, preserving input order."""
    m = len(p_values)
    if m == 0:
        return []
    for p in p_values:
        if p < 0.0 or p > 1.0 or math.isnan(p):
            raise ValueError(f"Invalid p-value: {p}")

    order = sorted(range(m), key=lambda i: p_values[i])
    q_sorted = [0.0] * m
    for rank_idx, orig_idx in enumerate(order):
        rank = rank_idx + 1
        q_sorted[rank_idx] = p_values[orig_idx] * m / rank

    # Enforce monotonicity from largest to smallest rank
    for i in range(m - 2, -1, -1):
        if q_sorted[i] > q_sorted[i + 1]:
            q_sorted[i] = q_sorted[i + 1]

    q_values = [0.0] * m
    for rank_idx, orig_idx in enumerate(order):
        q_values[orig_idx] = min(1.0, max(0.0, q_sorted[rank_idx]))
    return q_values


def analyze_pair_cooccurrence(beings, stems=STEMS):
    """Evaluate all C(len(stems), 2) care-stem stacking pairs with Fisher exact, log-odds CI, and BH FDR."""
    nb = len(beings)
    wb = collections.Counter()
    on_being = collections.Counter()
    for b in beings:
        ws = sorted(set(b[3].split()))
        wb.update(ws)
        on_being.update(itertools.combinations(ws, 2))

    pairs = []
    for w1, w2 in itertools.combinations(sorted(stems), 2):
        a = on_being.get((w1, w2), 0)
        b_cnt = wb.get(w1, 0) - a
        c_cnt = wb.get(w2, 0) - a
        d_cnt = nb - a - b_cnt - c_cnt
        expected = (wb.get(w1, 0) * wb.get(w2, 0) / nb) if nb > 0 else 0.0
        lift = (a / expected) if expected > 0 else float('nan')
        p_val = fisher_exact_2x2(a, b_cnt, c_cnt, d_cnt)
        ci = log_odds_ci(a, b_cnt, c_cnt, d_cnt)
        pairs.append({
            'pair': (w1, w2),
            'observed': a,
            'expected': expected,
            'lift': lift,
            'table': (a, b_cnt, c_cnt, d_cnt),
            'p_value': p_val,
            **ci,
        })

    q_vals = bh_fdr([row['p_value'] for row in pairs])
    for row, q in zip(pairs, q_vals):
        row['q_value'] = q
    return pairs


def load_weave_data(db_path='data/care.db'):
    """Load beings, sentence counts, and sentence coverage from the care SQLite database."""
    with sqlite3.connect(db_path) as db:
        beings = db.execute(
            "select id, text_id, model, words, n_role, n_relation, n_cost, n_origin, n_fate "
            "from beings where words != ''"
        ).fetchall()
        nsent = dict(db.execute("select text_id, n_sentences from texts"))
        cover = dict(db.execute("select being_id, count(distinct no) from sentences group by 1"))
    return beings, nsent, cover


def main(db_path='data/care.db', out_path='data/weave.json'):
    B, nsent, cover = load_weave_data(db_path)
    T, kind = classify_texts(B)

    c = collections.Counter(kind.values())
    N = len(T)
    print('texts', N, {k: f"{v} ({v / N:.0%})" if N else "0 (n/a)" for k, v in c.items()})
    print('\nbeings by kind of text: share with cost/origin/fate, focus = share of the text\'s sentences listed for the being, mean text length')
    for k in ('solo', 'stacked', 'ensemble'):
        s = stats([b for b in B if kind[b[1]] == k], cover, nsent)
        if s is None:
            print(f"  {k:9} beings      0  cost  n/a origin  n/a fate  n/a  focus  n/a  sentences n/a")
        else:
            print(
                f"  {k:9} beings {s['n']:6}  cost {s['cost']:.0%} origin {s['origin']:.0%} "
                f"fate {s['fate']:.0%}  focus {s['focus']:.0%}  sentences {s['sent']:.0f}"
            )

    print('\nensemble texts: are the beings\' words the same or different?')
    same = sum(1 for t, bs in T.items() if kind[t] == 'ensemble' and len({b[3] for b in bs}) == 1)
    ens = c['ensemble']
    dw = collections.Counter(len({w for b in bs for w in b[3].split()}) for t, bs in T.items() if kind[t] == 'ensemble')
    print(f"  all beings carry the same word(s): {same} of {ens}; distinct words across the text: {sorted(dw.items())}")

    print('\nper word: how its beings are distributed (solo / stacked on one being with other words / in an ensemble), and what they get')
    print(f"{'word':11}{'beings':>7}{'solo':>7}{'stacked':>9}{'ensemble':>10} | cost: solo stacked ensemble | focus: solo stacked ensemble")
    for w in STEMS:
        g = [b for b in B if w in b[3].split()]
        parts = {k: [b for b in g if kind[b[1]] == k] for k in ('solo', 'stacked', 'ensemble')}
        st = {k: stats(v, cover, nsent) for k, v in parts.items()}
        print(format_stem_row(w, g, parts, st))

    # pairs: stacked on one being, and on different beings of one text
    pair_stats = analyze_pair_cooccurrence(B, STEMS)
    across = collections.Counter()
    for t, bs in T.items():
        for x, y in itertools.combinations(range(len(bs)), 2):
            for p in {tuple(sorted((a, c2))) for a in bs[x][3].split() for c2 in bs[y][3].split() if a != c2}:
                across[p] += 1

    print('\npairs given to ONE being (stacking): count, lift, log-OR [95% CI], Fisher p, BH q')
    for row in sorted(pair_stats, key=lambda r: -r['observed'])[:16]:
        if row['observed'] == 0:
            continue
        a, c2 = row['pair']
        print(
            f"  {a:10} + {c2:10} {row['observed']:5}  lift {row['lift']:.1f}  "
            f"logOR {row['log_or']:+.2f} [{row['ci_low']:+.2f}, {row['ci_high']:+.2f}]  "
            f"p={row['p_value']:.2g}  q={row['q_value']:.2g}"
        )

    print('  lowest lift among pairs with expected >= 30:')
    low = sorted(
        (r for r in pair_stats if r['expected'] >= 30 and r['observed'] > 0),
        key=lambda r: r['lift'],
    )[:8]
    for row in low:
        a, c2 = row['pair']
        print(
            f"  {a:10} + {c2:10} {row['observed']:5}  lift {row['lift']:.1f}  "
            f"logOR {row['log_or']:+.2f} [{row['ci_low']:+.2f}, {row['ci_high']:+.2f}]  "
            f"q={row['q_value']:.2g}"
        )

    print('\npairs on DIFFERENT beings of one text (division of roles): pairs of beings')
    for (a, c2), v in sorted(across.items(), key=lambda kv: -kv[1])[:16]:
        print(f"  {a:10} | {c2:10} {v:5}")

    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump({'kind': kind}, f)


if __name__ == '__main__':
    main()
