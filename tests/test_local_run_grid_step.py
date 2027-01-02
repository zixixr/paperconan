"""Synthetic checks of local-run grid scoring and its independent support."""
import numpy as np
import pytest

from paperconan import _local_runs as A


def _fixed_holdout(model, compared, excluded):
    """The former fixed-parameter check, used to demonstrate selection steering."""
    keep = np.asarray(compared, bool).copy()
    keep[list(excluded)] = False
    keep = keep[model['ix']]
    return A._local_lattice_gate(model['x'][keep], model['q'][keep], model['step'],
                                 model['origin'], model['search']) is not None


@pytest.mark.parametrize('step,origin', [(1/193, 0), (100/193, 0), (1.03, 0), (.01, .003721)])
def test_additive_lattice(step, origin):
    rng = np.random.default_rng(710)
    v = np.round(origin + rng.integers(1, 90, 32)*step, 8)
    model = A._local_lattice(v, np.full(len(v), 1e-8))
    assert model is not None
    assert model['step'] == pytest.approx(step, rel=1e-5)


def test_log_lattice():
    v = np.round(2.**(-np.random.default_rng(31).integers(10, 200, 32)/100), 8)
    model = A._local_lattice(v, np.full(len(v), 1e-8), log=True)
    assert model is not None
    assert model['step'] == pytest.approx(.01, rel=1e-5)


@pytest.mark.parametrize('n', [4, 6, 12, 32, 128, 512])
@pytest.mark.parametrize('distribution', ['normal', 'uniform'])
def test_continuous_null(n, distribution):
    claims = [0, 0]
    for seed in range(32):
        rng = np.random.default_rng(20261018 + seed)
        v = np.round(rng.normal(3, 1, n) if distribution == 'normal' else rng.uniform(.1, 10, n), 7)
        for j, log in enumerate((False, True)):
            claims[j] += A._local_lattice(v, np.full(n, 1e-7), log=log) is not None
    assert claims == [0, 0], (n, distribution, claims)


def _line(seed=83, n=32):
    return np.round(np.random.default_rng(seed).integers(1, 100, n)/193, 8)


def _group(first=3, last=8):
    return dict(positions=list(range(first, last+1)), informative=list(range(first, last+1)),
                segments=[(first, last)])


def test_both_sides_required():
    a = _line()
    b = np.round(np.random.default_rng(12).uniform(.1, 10, len(a)), 8)
    q = np.full(len(a), 1e-8)
    scoring = A._local_grid_quantums(a, b, q, q, _group(), 'ratio')
    np.testing.assert_array_equal(scoring[0], q)
    np.testing.assert_array_equal(scoring[1], q)


def test_holdout_short_majority():
    a = np.array([11, 31, 5, 42, 19])/193
    a = np.round(a, 8)
    b = np.round(a*1.2345789, 8)
    b[0] = 3.82717312
    q = np.full(5, 1e-8)
    assert A._local_lattice(a, q) is not None
    assert A._local_lattice(b, q) is not None
    sa, sb = A._local_grid_quantums(a, b, q, q, _group(1, 4), 'ratio')
    np.testing.assert_array_equal(sa, q)
    np.testing.assert_array_equal(sb, q)


def test_own_search_cannot_be_steered_by_group():
    # Synthetic count-grid draw: the scaled stretch selects a finer whole-line grid.
    a = np.array([.032609, .043478, .043478, .038043, .010870, .005435,
                  .027174, .038043, .027174, .043478, .005435, .010870])
    b = np.array([.016304, .059783, .038043, .070792, .020227, .010114,
                  .050567, .054348, .048913, .065217, .016304, .027174])
    qa, qb = A._effective_line_quantums(a), A._effective_line_quantums(b)
    group = _group(3, 6)
    whole = A._local_lattice(b, qb)
    assert whole is not None and whole['steps'][6] > qb[6]
    assert _fixed_holdout(whole, np.ones(12, bool), group['positions'])
    sa, sb = A._local_grid_quantums(a, b, qa, qb, group, 'ratio')
    np.testing.assert_array_equal(np.asarray(sa)[group['positions']], np.asarray(qa)[group['positions']])
    np.testing.assert_array_equal(np.asarray(sb)[group['positions']], np.asarray(qb)[group['positions']])


def test_cross_search_cannot_be_steered_by_pair():
    import random
    from tests import test_local_run_bench_baseline as B
    rng = random.Random('20261015:planted_grid:fraction:ratio:rows:4')
    for _ in range(186):
        block, ia, ib, start = B._planted_grid(rng, 'fraction', 'rows', 4, 'ratio')
    line = np.asarray(block)[:, start+1]
    q = A._effective_line_quantums(line)
    model = A._local_lattice(line, q)
    assert model is not None and model['steps'][ia] > 0 and model['steps'][ib] > 0
    assert _fixed_holdout(model, np.ones(len(line), bool), [ia, ib])
    hits = B._found(B._local(B._grid_sheet(block), skip_columns=True), 'local_ratio_run',
                    start+2, start+5)
    assert any({f['row_a_idx'], f['row_b_idx']} == {ia+1, ib+1} for f in hits)


def test_scoring_discount_and_determinism():
    a, b = _line(), _line(84)
    q = np.full(len(a), 1e-8)
    group = _group()
    sa, sb = A._local_grid_quantums(a, b, q, q, group, 'offset')
    assert np.count_nonzero(sa[group['positions']] > q[group['positions']]) >= 4
    assert A._local_group_bits(a, b, sa, sb, group, 100) < A._local_group_bits(a, b, q, q, group, 100)
    for _ in range(2):
        ca, cb = A._local_grid_quantums(a, b, q, q, group, 'offset')
        np.testing.assert_array_equal(ca, sa)
        np.testing.assert_array_equal(cb, sb)


def test_log_never_discounts_offset():
    a = np.round(2.**(-np.random.default_rng(11).integers(10, 200, 32)/100), 8)
    b = np.round(2.**(-np.random.default_rng(12).integers(10, 200, 32)/100), 8)
    q = np.full(len(a), 1e-8)
    sa, sb = A._local_grid_quantums(a, b, q, q, _group(), 'offset')
    np.testing.assert_array_equal(sa, q)
    np.testing.assert_array_equal(sb, q)
    sa, sb = A._local_grid_quantums(a, b, q, q, _group(), 'ratio')
    assert np.any(sa > q) and np.any(sb > q)


@pytest.mark.parametrize('case', ['cells', 'share', 'bins', 'bits', 'parameters', 'search', 'misfits'])
def test_lattice_evidence_guards(case, monkeypatch):
    # Each control sits beyond the other gates; removing its named guard admits it.
    x, q, search = np.arange(4.), np.full(4, 1e-5), 0.
    if case == 'cells':
        x, q = np.arange(3.), np.full(3, 1e-20)
    elif case == 'share':
        x = np.r_[np.arange(6.), [6.13, 7.27, 8.39, 9.46]]
        q = np.full(10, 1e-10)
    elif case == 'bins':
        x, q = np.array([0., 1., 0., 1.]), np.full(4, 1e-8)
        monkeypatch.setattr(A, '_LOCAL_GRID_MIN_BITS', 0.)
    elif case == 'bits':
        q[:] = .001
    elif case == 'parameters':
        q[:] = .01
    elif case == 'search':
        search = 15.
    elif case == 'misfits':
        x, q, search = np.r_[np.arange(6.), 6.13, 7.27], np.full(8, .01), 3.
    assert A._local_lattice_gate(x, q, 1., 0., search) is None


def test_fixed_grid_fit_uses_half_printed_step():
    x = np.arange(12.)
    x[-1] += 5.1e-6
    q = np.full(12, 1e-5)
    fit = A._local_lattice_gate(x, q, 1., 0., 0.)
    assert fit is not None and not fit[-1]


def test_group_projection_uses_half_printed_step():
    rng = np.random.default_rng(832)
    a, b = rng.integers(1, 100, (2, 32))*.01 + .003721
    a[3:9] += .75e-6
    b[3:9] += .75e-6
    q = np.full(32, 1e-6)
    sa, sb = A._local_grid_quantums(a, b, q, q, _group(), 'offset')
    np.testing.assert_array_equal(sa[3:9], q[3:9])
    np.testing.assert_array_equal(sb[3:9], q[3:9])


def test_repeated_bins_do_not_buy_evidence():
    x = np.tile(np.arange(4.), 10)
    assert A._local_lattice_gate(x, np.full(len(x), .01), 1., 0., 0.) is None


def test_repeated_bin_uses_coarsest_printed_quantum():
    x = np.tile(np.arange(4.), 2)
    q = np.r_[np.full(4, .01), np.full(4, 1e-8)]
    assert A._local_lattice_gate(x, q, 1., 0., 0.) is None


def test_log_excludes_zero_and_invalid_cells():
    v = np.r_[0., np.nan, np.inf,
              np.round(2.**(-np.random.default_rng(31).integers(10, 200, 32)/100), 8)]
    model = A._local_lattice(v, np.full(len(v), 1e-8), log=True)
    assert model is not None
    assert np.all(model['ix'] >= 3)
    assert np.all(model['steps'][:3] == 0)


def test_own_search_uses_compared_cells():
    rng = np.random.default_rng(832)
    a, b = np.round(rng.integers(1, 100, (2, 32))*.01 + .003721, 6)
    b[8:20], a[20:] = np.nan, np.nan
    q = np.full(len(a), 1e-6)
    sa, sb = A._local_grid_quantums(a, b, q, q, _group(3, 7), 'ratio')
    np.testing.assert_array_equal(sa, q)
    np.testing.assert_array_equal(sb, q)


def test_group_geometry_keeps_printed_steps(monkeypatch):
    a, b = _line(n=40), _line(84, n=40)
    b[10:16] = np.round(a[10:16] + 5/193, 8)
    q = np.full(40, 1e-8)
    monkeypatch.setattr(A, '_LOCAL_RUN_MIN_BITS', -100.)
    discounted = A._best_local_group(a, b, q, q, 80)
    printed = A._best_local_group(a, b, q, q, 80, grid_score=lambda g, r: (q, q))
    assert discounted is not None and printed is not None
    assert discounted[:2] == printed[:2]
    assert discounted[3] == printed[3]
    assert discounted[2] < printed[2]
    # The production path also uses printed q for these guards: verify their arguments.
    for name in ('_identity_steps', '_edge_steps', '_outside_departure'):
        original = getattr(A, name)
        if name == '_identity_steps':
            def checking(spans, inf, k, relation, original=original):
                interval = A._symmetric_ratio_interval if relation == 'ratio' else A._symmetric_offset_interval
                assert spans == [interval(x, y, u, v) for x, y, u, v in zip(a, b, q, q)]
                return original(spans, inf, k, relation)
        else:
            def checking(av, bv, qa, qb, *rest, original=original):
                np.testing.assert_array_equal(qa, q)
                np.testing.assert_array_equal(qb, q)
                return original(av, bv, qa, qb, *rest)
        monkeypatch.setattr(A, name, checking)
    assert A._best_local_group(a, b, q, q, 80) == discounted


def _cross_block():
    rng = np.random.default_rng(923)
    origins = rng.uniform(.001, .003, 12)
    raw = rng.integers(1, 100, (24, 12))*.01 + origins
    block = np.round(raw, 8)
    block[1, 3:9] = np.round(raw[0, 3:9] + .05, 8)
    return block


def test_cross_lattice_has_independent_support(monkeypatch):
    from paperconan._sheet import Sheet
    block = _cross_block()
    sheet = Sheet.from_rows(block.tolist())
    hits = A.detect_local_pair_runs(sheet, 0, 24, 0, 12, [], skip_columns=True)
    assert not any(f['row_a_idx'] == 0 and f['row_b_idx'] == 1 for f in hits)
    # Disable the column support. The same printed match is then visible.
    original = A._local_lattice
    def no_cross(v, q, log=False):
        return None if len(v) == 24 else original(v, q, log)
    monkeypatch.setattr(A, '_local_lattice', no_cross)
    hits = A.detect_local_pair_runs(sheet, 0, 24, 0, 12, [], skip_columns=True)
    assert any(f['row_a_idx'] == 0 and f['row_b_idx'] == 1 for f in hits)


def test_cross_holdout_excludes_the_pair():
    v = np.array([1., 5., 2., 7., 11.]) / 193
    q = np.full(len(v), 1e-8)
    model = A._local_lattice(v, q)
    assert model is not None
    keep = np.ones(len(v), bool)
    keep[[0, 1]] = False
    assert A._local_lattice_outside(v, q, keep) is None


@pytest.mark.parametrize('mixed', [False, True])
def test_cross_search_passes_full_outside_gate(mixed):
    # Exercise removal of repeats, distinct bins, nonfits and missing cells.
    v = np.r_[np.tile(np.arange(8.), 3), 8.123, np.nan]
    q = np.full(len(v), 1e-5)
    if mixed:
        q[::2] = 1e-6
    for i in range(len(v)):
        for j in range(i+1, len(v)):
            keep = np.ones(len(v), bool)
            keep[[i, j]] = False
            model = A._local_lattice_outside(v, q, keep)
            assert model is not None
            assert i not in model['ix'] and j not in model['ix']
            assert A._local_lattice_gate(model['x'], model['q'], model['step'],
                                         model['origin'], model['search']) is not None


def test_cached_panel_cells_cannot_supply_compared_holdout(monkeypatch):
    from paperconan._sheet import Sheet
    rng = np.random.default_rng(78)
    raw = rng.integers(1, 100, (32, 3))/193
    raw[27:31, 1] = raw[27:31, 0] + 5/193
    raw[27:31, 2] = raw[27:31, 0] + 8/193
    block = np.round(raw, 8)
    original = A._local_lattice
    calls = []
    def recording(v, q, log=False):
        if len(v) == 32:
            calls.append((np.asarray(v).tobytes(), log))
        return original(v, q, log)
    monkeypatch.setattr(A, '_local_lattice', recording)
    hits = A.detect_local_pair_runs(Sheet.from_rows(block.tolist()), 0, 32, 0, 3, [],
                                   panels=[(0, 27, 0, 3)])
    assert any(f['kind'] == 'local_offset_run' and f['segments'] == [[28, 31]] for f in hits)
    assert calls and len(calls) == len(set(calls))


def test_own_cache_distinguishes_compared_masks():
    from paperconan._sheet import Sheet
    block = np.round(np.random.default_rng(832).integers(1, 100, (32, 3))*.01 + .003721, 6)
    block += np.array([0., 2., 4.])
    block[5:10, 1] = np.round(block[5:10, 0] + .05, 6)
    block[:5, 2] = np.round(block[:5, 1] + .08, 6)
    hits = A.detect_local_pair_runs(Sheet.from_rows(block.tolist()), 0, 32, 0, 3, [],
                                   panels=[(0, 5, 0, 2), (5, 10, 1, 3)])
    assert not any(f['col_a_idx'] == 1 and f['col_b_idx'] == 2 for f in hits if f['orientation'] == 'cols')


def test_own_cache_distinguishes_excluded_positions(monkeypatch):
    from paperconan._sheet import Sheet
    block = np.round(np.random.default_rng(832).integers(1, 100, (32, 3))*.01 + .003721, 6)
    block[3:9, 1] = np.round(block[3:9, 0] + .05, 6)
    block[12:18, 2] = np.round(block[12:18, 0] + .08, 6)
    original = A._local_grid_quantums
    seen = []
    def checking(a, b, qa, qb, group, relation, models=None, cross=None):
        for side in models:
            for model in side:
                if model is not None:
                    assert not set(model['ix']).intersection(group['positions'])
                    seen.append(tuple(group['positions']))
        return original(a, b, qa, qb, group, relation, models, cross)
    monkeypatch.setattr(A, '_local_grid_quantums', checking)
    A.detect_local_pair_runs(Sheet.from_rows(block.tolist()), 0, 32, 0, 3, [])
    assert len(set(seen)) >= 2


def test_cross_cache_distinguishes_excluded_pairs(monkeypatch):
    from paperconan._sheet import Sheet
    block = _cross_block()
    block[23, 3:9] = np.round(block[22, 3:9] + .05, 8)
    original = A._local_lattice_outside
    exclusions = []
    def recording(v, q, keep, log=False):
        if len(v) == 24:
            exclusions.append(tuple(np.flatnonzero(~keep)))
        return original(v, q, keep, log)
    monkeypatch.setattr(A, '_local_lattice_outside', recording)
    hits = A.detect_local_pair_runs(Sheet.from_rows(block.tolist()), 0, 24, 0, 12, [], skip_columns=True)
    assert (0, 1) in exclusions and (22, 23) in exclusions
    assert not any((f['row_a_idx'], f['row_b_idx']) in ((0, 1), (22, 23)) for f in hits)


def test_grid_search_caps_keep_printed_findings_and_complete_status(monkeypatch, capsys):
    from paperconan._coverage import ScanCoverage
    from paperconan._sheet import Sheet
    original = A._local_lattice
    calls = []
    def recording(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)
    monkeypatch.setattr(A, '_LOCAL_GRID_MAX_OWN_SEARCHES', 1, raising=False)
    monkeypatch.setattr(A, '_LOCAL_GRID_MAX_CROSS_SEARCHES', 0, raising=False)
    monkeypatch.setattr(A, '_local_lattice', recording)
    coverage = ScanCoverage(files_discovered=1, files_succeeded=1)
    hits = A.detect_local_pair_runs(Sheet.from_rows(_cross_block().tolist()), 0, 24, 0, 12, [],
                                   skip_columns=True, coverage=coverage)
    assert len(calls) == 1
    assert any(f['row_a_idx'] == 0 and f['row_b_idx'] == 1 for f in hits)
    assert coverage.status == 'complete'
    assert not coverage.limitations
    messages = capsys.readouterr().err.splitlines()
    assert len(messages) == 1 and 'grid search cap reached' in messages[0]


def test_exhausted_cross_cap_does_not_starve_later_own_search(monkeypatch, capsys):
    from paperconan._sheet import Sheet
    block = _cross_block()
    rng = np.random.default_rng(9231)
    block[22:24] = np.round(rng.integers(1, 100, (2, 12))*.01 + .003721, 6)
    block[23, 3:9] = np.round(block[22, 3:9] + .05, 6)
    monkeypatch.setattr(A, '_LOCAL_GRID_MAX_CROSS_SEARCHES', 1, raising=False)
    sheet = Sheet.from_rows(block.tolist())
    hits = A.detect_local_pair_runs(sheet, 0, 24, 0, 12, [], skip_columns=True)
    assert 'cross-line grid search cap reached' in capsys.readouterr().err
    assert not any(f['row_a_idx'] == 22 and f['row_b_idx'] == 23 for f in hits)
    monkeypatch.setattr(A, '_LOCAL_GRID_MAX_OWN_SEARCHES', 0, raising=False)
    hits = A.detect_local_pair_runs(sheet, 0, 24, 0, 12, [], skip_columns=True)
    assert any(f['row_a_idx'] == 22 and f['row_b_idx'] == 23 for f in hits)


def test_cross_line_too_short_for_holdout_is_not_searched(monkeypatch):
    from paperconan._sheet import Sheet
    a, b = _line(), _line(84)
    b[3:9] = np.round(a[3:9] + 5/193, 8)
    original = A._local_lattice
    lengths = []
    def recording(v, q, log=False):
        lengths.append(len(v))
        return original(v, q, log)
    monkeypatch.setattr(A, '_local_lattice', recording)
    A.detect_local_pair_runs(Sheet.from_rows(np.column_stack((a, b)).tolist()), 0, 32, 0, 2, [])
    assert lengths and min(lengths) >= A._LOCAL_GRID_MIN_FIT + 2


def test_fitted_lines_reuse_prepared_printed_quantums(monkeypatch):
    from paperconan._sheet import Sheet
    a, b = _line(), _line(84)
    b[3:9] = np.round(a[3:9] + 5/193, 8)
    original = A._panelled_line_quantums
    calls = []
    def recording(v, pieces):
        if len(v) == 32:
            calls.append(1)
        return original(v, pieces)
    monkeypatch.setattr(A, '_panelled_line_quantums', recording)
    A.detect_local_pair_runs(Sheet.from_rows(np.column_stack((a, b)).tolist()), 0, 32, 0, 2, [])
    assert len(calls) == 2


def test_log_refit_ignores_extreme_outlier():
    v = np.r_[2.**(-np.random.default_rng(31).integers(10, 200, 32)/100), 1e200]
    with np.errstate(over="raise"):
        model = A._local_lattice(v, np.full(len(v), 1e-8), log=True)
    assert model["step"] == pytest.approx(.01, rel=1e-5)
    assert model["steps"][-1] == 0
