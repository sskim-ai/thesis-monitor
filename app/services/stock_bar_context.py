"""Describe Stock bar observations without certifying completed sessions.

Only admitted source/evidence fields are read.  The same projection can therefore
be rebuilt from the private B2 reference, without modifying or re-exporting V1.
The V1 producer declares completion NOT_VERIFIED; a date, an ended-window row or
``current_known_in_progress=False`` is never a completed-session certificate.
"""

CONTRACT = 'stock-observed-bar-context-v1'
TIMEFRAMES = ('daily', 'weekly', 'monthly')


def _mapping(value):
    return value if isinstance(value, dict) else {}


def project_stock_bar_context(handoff):
    """Project source and admitted evidence only; make no calendar inference."""
    handoff = _mapping(handoff)
    source = _mapping(handoff.get('source'))
    evidence = handoff.get('evidence') or []
    source_label = source.get('bar_as_of_label')
    labels = {tf: set() for tf in TIMEFRAMES}
    claims = {tf: set() for tf in TIMEFRAMES}
    if isinstance(source_label, str) and source_label:
        labels['daily'].add(source_label)
    for item in evidence:
        if not isinstance(item, dict) or item.get('kind') != 'summary':
            continue
        data = _mapping(item.get('data'))
        latest, history = _mapping(data.get('latest')), _mapping(data.get('history'))
        # R13 summary evidence exposes input_basis, R14 exposes latest/history.
        basis = {row.get('kind'): row for row in data.get('input_basis', [])
                 if isinstance(row, dict)}
        for tf in TIMEFRAMES:
            period = _mapping(history.get(tf)) or _mapping(basis.get(tf))
            label = _mapping(latest.get(tf)).get('date') or period.get('last_input_bar_label')
            if isinstance(label, str) and label:
                labels[tf].add(label)
            completion = period.get('bar_completion')
            if isinstance(completion, str) and completion:
                claims[tf].add(completion)

    frames = {}
    for tf in TIMEFRAMES:
        known_progress = False
        for item in evidence:
            if not isinstance(item, dict) or item.get('kind') != 'structure_facts':
                continue
            for row in _mapping(item.get('data')).get('structure_facts', []):
                if not isinstance(row, dict) or row.get('timeframe', item.get('timeframe')) != tf:
                    continue
                label = row.get('current_bar_label')
                # A single-axis envelope can locate its own current-bar fact.
                # A multi-axis R13 daily envelope cannot date weekly/monthly facts.
                if label is None and item.get('timeframe') == tf:
                    label = item.get('bar_as_of_label')
                if len(labels[tf]) == 1 and label in labels[tf] and row.get('current_known_in_progress') is True:
                    known_progress = True
        state = ('CONFLICTING_LABELS' if len(labels[tf]) > 1 else
                 'IN_PROGRESS' if known_progress else
                 'COMPLETION_UNVERIFIED' if labels[tf] or claims[tf] else 'NOT_PROVIDED')
        frames[tf] = dict(observed_bar_label=next(iter(labels[tf])) if len(labels[tf]) == 1 else None,
            observed_labels=sorted(labels[tf]), bar_state=state,
            completion_claims=sorted(claims[tf]), completed_session=None,
            completion_verified=False)
    return dict(contract=CONTRACT, observed_bar_label=source_label,
        bar_state=frames['daily']['bar_state'], completed_session=None,
        completion_verified=False, timeframes=frames)
