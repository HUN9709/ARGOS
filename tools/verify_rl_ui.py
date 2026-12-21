"""Exercise the packaged PPO workspace with isolated synthetic data and local CPU workers."""
from argparse import ArgumentParser
from hashlib import sha256
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from verify_phase1_ui import ROOT, expect, isolated_app, sync_playwright
from verify_phase452_ui import api


def layout(page, folder, name):
    for width in (320, 375, 551, 768, 1024, 1091, 1380):
        page.set_viewport_size(dict(width=width, height=1024))
        assert page.locator('#rl-view').evaluate("""view =>
            document.documentElement.scrollWidth <= innerWidth &&
            view.scrollWidth <= view.clientWidth + 1 &&
            [...view.querySelectorAll('button,input,select,svg')].every(item => !item.offsetWidth ||
              item.closest('.scroll') ||
              (item.getBoundingClientRect().left >= 0 && item.getBoundingClientRect().right <= innerWidth + 1))"""), (name, width)
        if folder and width in (375, 1380):
            folder.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=folder / f'ppo-{name}-{width}.png', full_page=True)


def exercise(page, restart, folder=None):
    origin = urlsplit(page.url)
    sent, denied = [], []
    find = lambda name: page.locator('#pq-' + name)

    def restrict(route):
        request = route.request
        target = urlsplit(request.url)
        if (target.scheme, target.netloc) == (origin.scheme, origin.netloc):
            if request.method == 'GET':
                return route.continue_()
            if request.method == 'POST' and target.path == '/rl':
                body = request.post_data_json
                cfg = body.get('config', {})
                if body['action'] in ('pause', 'resume', 'cancel') or (
                    body['action'] == 'submit' and cfg['source'] == 'demo' and cfg['device'] == 'cpu'
                    and cfg['kronos'] == 'off' and cfg['epochs'] in (1, 100)
                ):
                    sent.append(body)
                    return route.continue_()
        denied.append((request.method, target.path))
        route.abort()

    def action(button, expected):
        with page.expect_response(lambda r: r.url.endswith('/rl') and r.request.method == 'POST', timeout=30000) as event:
            button.click()
        response = event.value
        data = response.json()
        assert response.ok and data['order_enabled'] is False, (expected, response.status, data.get('error'))
        assert sent[-1]['action'] == expected
        expect(find('form')).to_be_enabled(timeout=20000)
        expect(find('error')).to_be_hidden()
        return data['jobs'][0]['id']

    def wait_for(job_id, status):
        item = find('jobs').locator('li[data-id="' + job_id + '"]')
        page.wait_for_function("""args => {
            const job = document.querySelector('#pq-jobs li[data-id="' + args[0] + '"]');
            return !!document.querySelector('#pq-error').textContent ||
                (job && [args[1], 'failed', 'completed', 'cancelled'].includes(job.dataset.status));
        }""", arg=[job_id, status], timeout=180000)
        expect(find('error')).to_be_hidden()
        assert item.get_attribute('data-status') == status, (status, item.inner_text())
        return item

    page.route('**/*', restrict)
    try:
        initial = api(page, '/state')
        page.locator('#show-rl').click()
        expect(find('form')).to_be_enabled(timeout=20000)
        expect(find('error')).to_be_hidden()
        state = api(page, '/rl')
        assert state['runtime']['ready'] and not state['order_enabled'], state['runtime'].get('reason')
        expect(page.locator('#rl-view [data-action]')).to_have_count(0)
        expect(page.locator('#rl-source')).to_be_hidden()  # Existing studio stays separate.
        if not restart:
            assert not state['jobs'] and not state['datasets']
            find('tab-results').click()
            expect(find('no-report')).to_be_visible()
            find('create').click()
            find('source').select_option('history')
            expect(find('submit')).to_be_disabled()
            find('reset').click()
            find('epochs').fill('0')
            expect(find('submit')).to_be_disabled()
            find('reset').click()
            find('budget summary').click()
            if state['runtime']['cuda'] and state['runtime']['vram_gb'] < 24:
                find('device').select_option('cuda')
                expect(find('submit')).to_be_enabled()
                find('vram_gb').fill(str(int(state['runtime']['vram_gb']) + 1))
                expect(find('submit')).to_be_disabled()
                expect(find('issue')).to_contain_text('VRAM')
            find('reset').click()
            find('cost summary').click()
            find('slip_bps').fill('201')
            expect(find('submit')).to_be_disabled()
            find('reset').click()
            expect(find('submit')).to_be_enabled()
            layout(page, folder, 'setup')
            find('cost summary').click()
            find('budget summary').click()
            print('PASS seven layouts, empty reports, unavailable history, fees and device limits', flush=True)

            find('epochs').fill('100')
            trial = action(find('submit'), 'submit')
            running = wait_for(trial, 'running')
            action(running.locator('[data-rl-action=pause]'), 'pause')
            paused = wait_for(trial, 'paused')
            action(paused.locator('[data-rl-action=resume]'), 'resume')
            running = wait_for(trial, 'running')
            action(running.locator('[data-rl-action=cancel]'), 'cancel')
            wait_for(trial, 'cancelled')
            find('filter-active').click()
            expect(find('jobs li')).to_have_count(0)
            find('filter-failed').click()
            expect(find('jobs li')).to_have_count(1)
            print('PASS worker pause, resume, confirmed cancellation and status filtering', flush=True)

            find('epochs').fill('1')
            both = action(find('submit'), 'submit')
            wait_for(both, 'completed')
            find('model').select_option('ppo')
            single = action(find('submit'), 'submit')
            wait_for(single, 'completed')
            layout(page, folder, 'queue')
            assert [s['action'] for s in sent] == ['submit', 'pause', 'resume', 'cancel', 'submit', 'submit']
            print('PASS CPU training for both policies and matching individual trial', flush=True)
        else:
            assert not sent and len(state['jobs']) == 3
            assert [j['status'] for j in state['jobs']] == ['completed', 'completed', 'cancelled']
            single, both = [j['id'] for j in state['jobs'][:2]]

        find('jobs').locator('li[data-id="' + both + '"] [data-rl-action=open]').click()
        expect(find('table tr')).to_have_count(5)
        expect(find('warnings')).to_contain_text('합성')
        expect(find('chart svg')).to_be_visible()
        expect(find('bands .pq-band')).to_have_count(4)
        expect(find('days tr')).to_have_count(4)
        expect(find('secondary')).to_be_enabled()
        find('secondary').select_option(single)
        expect(find('table tr')).to_have_count(6)
        find('strategy').select_option('Bppo')
        expect(find('legend')).to_contain_text('B · PPO')
        expect(find('details details')).to_have_count(3)
        if not restart:
            layout(page, folder, 'comparison')
            with page.expect_download(timeout=30000) as download:
                find('export').click()
            report = json.loads(download.value.path().read_bytes())
            assert report['order_enabled'] is False and report['job']['id'] == both
            assert len(report['payload']['days']) == 12 and set(report['policies']) == {'ppo', 'recurrent'}
            print('PASS same-input A/B comparison, daily chart, confidence warnings and JSON with both policies', flush=True)
        else:
            assert not sent
            print('PASS restart restores results without replaying training', flush=True)
        assert not denied, denied
        after = api(page, '/state')
        assert after['mode'] == 'off' and all(initial[k] == after[k] for k in ('cash', 'assets', 'reserved', 'count'))
    finally:
        page.unroute('**/*', restrict)


if __name__ == '__main__':
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--exe', type=Path, required=True)
    parser.add_argument('--screenshots', type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix='argos-rl-ui-') as tmp, sync_playwright() as pw:
        binary = Path(shutil.copyfile(args.exe, Path(tmp) / 'Argos.exe'))
        print('Argos.exe SHA256', sha256(binary.read_bytes()).hexdigest(), flush=True)
        db = Path(tmp) / 'rl-test.sqlite3'
        browser = pw.chromium.launch(channel='msedge', headless=True)
        try:
            for restarting in (False, True):
                with isolated_app(binary, browser, profile_args=('--db', str(db), '--rl-runtime-dir', str(ROOT)),
                                  start_dashboard=True) as page:
                    exercise(page, restarting, args.screenshots)
        finally:
            browser.close()
