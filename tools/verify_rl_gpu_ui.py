"""Compare Kronos Small/Base and policy widths 32/128 through the offline CUDA PPO UI."""
from argparse import ArgumentParser
from hashlib import sha256
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from verify_phase1_ui import ROOT, expect, isolated_app, sync_playwright
from verify_phase452_ui import api

CASES = (('small', 32), ('base', 32), ('small', 128))
FIXED = dict(source='demo', dataset='', symbol='980001', model='both', epochs=4, seed=46,
             interval=5, capital=10000000, cost_bps=20, slip_bps=2, idle_only=True)


def check_export(obj, job, variant, width):
    assert obj['order_enabled'] is False and obj['job'] == job
    cfg = job['config']
    assert cfg == dict(cfg, **FIXED, device='cuda', kronos=variant, width=width)
    src, report = obj['payload'], job['report']
    assert src['config'] == cfg and src['data_id'] == job['data_id'] and src['origin'] == 'demo'
    assert src['train_days'] == report['train_days'] == 8 and len(src['days']) == 12
    assert report['eval_days'] == 4 and report['order_enabled'] is False
    assert 0 < report['peak_vram_gb'] <= cfg['vram_gb'] and report['peak_ram_gb'] > 0
    k = report['kronos']
    assert k['device'] == 'cuda' and k['model'] == 'Kronos-' + variant
    assert k['model_id'] == k['sha256'][k['model']] and len(k['model_id']) == len(k['forecast_id']) == 64
    assert set(k['sha256']) == set(k['revisions']) == {k['model'], 'Kronos-Tokenizer-base'}
    assert k['forecasts'] == sum(len(day['bars']) - k['warmup'] for day in src['days']) > 0
    assert k['batches'] > 0 and k['elapsed_ms'] > 0 and k['horizon'] == 1
    rows = {row['strategy']: row for row in report['rows']}
    assert set(rows) == {'ppo', 'recurrent', 'cash', 'hold', 'rule'}
    assert {t['strategy']: t['device'] for t in report['training']} == {'ppo': 'cpu', 'recurrent': 'cuda'}
    assert set(obj['policies']) == {'ppo', 'recurrent'}
    for t in report['training']:
        assert t['epochs'] == 4 and t['steps'] > 0 and t['parameters'] > 0 and t['resumed_epochs'] == 0
        saved = obj['policies'][t['strategy']]
        policy = saved['body']
        assert len(saved['digest']) == 64 and policy['strategy'] == t['strategy']
        assert policy['kronos'] == variant and policy['symbol'] == '980001' and policy['width'] == width
    for row in rows.values():
        assert [entry['day'] for entry in row['days']] == [d['date'] for d in src['days'][8:]]
        assert sum(d['profit'] for d in row['days']) == row['profit']
        assert sum(d['costs'] for d in row['days']) == row['costs']
        assert row['ci_low'] is None and row['ci_high'] is None
    print('PASS', k['model'], 'width', width, report['device_name'], k['forecasts'], 'forecasts', k['elapsed_ms'],
          'ms, elapsed', report['elapsed_s'], 's, peak RAM / VRAM', report['peak_ram_gb'], '/',
          report['peak_vram_gb'], 'GiB', flush=True)
    print('  daily return % / fills / costs', {key: (round(row['return_pct'], 6), row['fills'], row['costs'])
                                               for key, row in rows.items()}, flush=True)


def train(page, variant, width):
    find = lambda name: page.locator('#pq-' + name)
    expect(find('reset')).to_be_enabled(timeout=20000)
    find('reset').click()
    expect(find('width')).to_have_value('32')
    expect(find('width option')).to_have_count(3)
    expect(find('budget-summary')).to_contain_text('GiB')
    find('model').select_option('both')
    find('kronos').select_option(variant)
    find('width').select_option(str(width))
    expect(find('kronos')).to_have_value(variant)
    find('device').select_option('cuda')
    expect(find('epochs')).to_have_value('4')
    expect(find('seed')).to_have_value('46')
    expect(find('submit')).to_be_enabled()
    with page.expect_response(lambda r: r.url.endswith('/rl') and r.request.method == 'POST', timeout=30000) as event:
        find('submit').click()
    response = event.value
    state = response.json()
    assert response.ok and state['order_enabled'] is False, (response.status, state.get('error'))
    uid = state['jobs'][0]['id']
    item = find('jobs').locator('li[data-id="' + uid + '"]')
    page.wait_for_function("""id => {
        const item = document.querySelector('#pq-jobs li[data-id="' + id + '"]');
        return !!document.querySelector('#pq-error').textContent ||
            (item && !['queued','running'].includes(item.dataset.status));
    }""", arg=uid, timeout=300000)
    expect(find('error')).to_be_hidden()
    assert item.get_attribute('data-status') == 'completed', item.inner_text()
    expect(item).to_contain_text(f'폭 {width}')
    item.locator('[data-rl-action=open]').click()
    expect(find('primary')).to_have_value(uid)
    expect(find('table tr')).to_have_count(5)
    expect(find('details')).to_contain_text('Kronos-' + variant)
    with page.expect_download(timeout=30000) as download:
        find('export').click()
    exported = json.loads(download.value.path().read_bytes())
    job = api(page, '/rl')['jobs'][0]
    assert job['id'] == uid and job['status'] == 'completed'
    check_export(exported, job, variant, width)
    find('tab-work').click()
    return exported


def comparison(page, left, right, changed):
    a, b = left['job'], right['job']
    assert a['id'] != b['id'] and a['data_id'] == b['data_id']
    assert left['payload']['days'] == right['payload']['days']
    assert [key for key in a['config'] if a['config'][key] != b['config'][key]] == [changed]
    r, s = a['report'], b['report']
    assert r['fingerprint'] == s['fingerprint']
    if changed == 'width':
        assert r['kronos']['model_id'] == s['kronos']['model_id']
        assert r['kronos']['forecast_id'] == s['kronos']['forecast_id']
        for old, new in zip(r['training'], s['training'], strict=True):
            assert old['strategy'] == new['strategy'] and old['parameters'] < new['parameters']
    else:
        assert r['kronos']['model_id'] != s['kronos']['model_id']
        assert r['kronos']['forecast_id'] != s['kronos']['forecast_id']
    assert r['signature'] != s['signature']
    baseline = lambda report: [row for row in report['rows'] if row['strategy'] in ('cash', 'hold', 'rule')]
    assert baseline(r) == baseline(s)
    find = lambda name: page.locator('#pq-' + name)
    find('tab-results').click()
    find('primary').select_option(a['id'])
    find('secondary').select_option(b['id'])
    expect(find('match')).to_contain_text(f"A 폭 32 · B 폭 {b['config']['width']}")
    expect(find('table tr')).to_have_count(7)
    expect(find('details details')).to_have_count(4)
    for i, job in enumerate((a, b)):
        record = find('details .pq-meta').nth(i)
        expect(record).to_contain_text('Kronos-' + job['config']['kronos'])
        expect(record).to_contain_text(f"폭 {job['config']['width']}")
        expect(record).to_contain_text('GiB')
    expect(find('bands .pq-band')).to_have_count(6)
    expect(find('days tr')).to_have_count(4)
    expect(find('warnings')).to_contain_text('합성')
    for key, title in [('Appo', 'A · PPO'), ('Arecurrent', 'A · Recurrent PPO'),
                       ('Bppo', 'B · PPO'), ('Brecurrent', 'B · Recurrent PPO')]:
        find('strategy').select_option(key)
        expect(find('legend')).to_contain_text(title)
        expect(find('chart svg')).to_be_visible()


def exercise(page, saved=None):
    origin = urlsplit(page.url)
    sent, denied = [], []

    def restrict(route):
        request = route.request
        target = urlsplit(request.url)
        if (target.scheme, target.netloc) == (origin.scheme, origin.netloc):
            if request.method == 'GET':
                return route.continue_()
            if not saved and request.method == 'POST' and target.path == '/rl' and len(sent) < len(CASES):
                body = request.post_data_json
                cfg = body.get('config', {})
                variant, width = CASES[len(sent)]
                expected = dict(cfg, **FIXED, device='cuda', kronos=variant, width=width)
                if body.get('action') == 'submit' and cfg == expected:
                    sent.append((cfg['kronos'], cfg['width']))
                    return route.continue_()
        denied.append((request.method, target.path))
        route.abort()

    def balance():
        s = api(page, '/state')
        assert s['mode'] == 'off' and s['live_enabled'] is False
        return {k: s[k] for k in ('cash', 'assets', 'reserved', 'count')}

    page.route('**/*', restrict)
    try:
        initial = balance()
        page.locator('#show-rl').click()
        expect(page.locator('#pq-reset')).to_be_enabled(timeout=20000)
        expect(page.locator('#pq-error')).to_be_hidden()
        state = api(page, '/rl')
        rt = state['runtime']
        assert all(rt[k] for k in ('ready', 'cuda', 'small', 'base')), rt
        assert not state['order_enabled'] and not state['datasets'] and not state['blocked']
        if saved is None:
            assert state['jobs'] == []
            runs = [train(page, variant, width) for variant, width in CASES]
            assert tuple(sent) == CASES
        else:
            previous, runs = saved
            assert previous == initial
            assert state['jobs'] == [run['job'] for run in reversed(runs)]
        comparison(page, runs[0], runs[1], 'kronos')
        comparison(page, runs[0], runs[2], 'width')
        assert not denied and (saved is None or not sent), (denied, sent)
        assert balance() == initial
        print('PASS', 'restart without resubmission' if saved else 'same inputs and distinct predictions',
              'Small/Base and width 32/128 comparison, CUDA/CPU policy traces and unchanged account', flush=True)
        return initial, runs
    finally:
        page.unroute('**/*', restrict)


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--exe', type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(prefix='argos-rl-gpu-ui-') as tmp, sync_playwright() as pw:
        binary = Path(shutil.copyfile(args.exe, Path(tmp) / 'Argos.exe'))
        print('Argos.exe SHA256', sha256(binary.read_bytes()).hexdigest(), flush=True)
        profile = ('--db', str(Path(tmp) / 'gpu.sqlite3'), '--rl-runtime-dir', str(ROOT))
        browser = pw.chromium.launch(channel='msedge', headless=True)
        try:
            with isolated_app(binary, browser, profile_args=profile, start_dashboard=True) as page:
                saved = exercise(page)
            with isolated_app(binary, browser, profile_args=profile, start_dashboard=True) as page:
                exercise(page, saved)
        finally:
            browser.close()
