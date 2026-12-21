"""Exercise the packaged depth workspace using a temporary profile and local data only."""
from argparse import ArgumentParser
from hashlib import sha256
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from verify_phase1_ui import expect, isolated_app, sync_playwright
from verify_phase452_ui import api


def layout(page, folder, name):
    for width in (320, 375, 768, 1024, 1380):
        page.set_viewport_size(dict(width=width, height=1024))
        assert page.locator("#depth-view").evaluate("""view =>
            document.documentElement.scrollWidth <= innerWidth &&
            view.scrollWidth <= view.clientWidth + 1 &&
            [...view.querySelectorAll('button,input,select,textarea')].every(item => !item.offsetWidth ||
              item.closest('.scroll') ||
              (item.getBoundingClientRect().left >= 0 && item.getBoundingClientRect().right <= innerWidth + 1))"""), (name, width)
        if folder and width in (375, 1380):
            folder.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=folder / f"depth-{name}-{width}.png", full_page=True)


def tape():
    lines = []
    for i in range(60):
        ts = 1797811200000 + 1000*i
        base = dict(ts=ts, exchange_ts=ts, symbol="000660")
        lines.append(dict(base, kind="book", bids=[[69900, 20+i]], asks=[[70000, 10+i]]))
        lines.append(dict(base, kind="tick", price=70000, volume=1, cumulative=10+i, side=1))
    return "\n".join(json.dumps(row) for row in lines).encode()


def exercise(page, restart, folder=None):
    origin = urlsplit(page.url)
    sent, denied = [], []
    find = lambda name: page.locator('#dp-' + name)

    def restrict(route):
        request = route.request
        target = urlsplit(request.url)
        if (target.scheme, target.netloc) == (origin.scheme, origin.netloc):
            if request.method == 'GET':
                return route.continue_()
            if request.method == 'POST' and target.path == '/depth':
                body = request.post_data_json
                if body['action'] in ('settings', 'demo', 'pin', 'show', 'save_recipe', 'backup', 'verify', 'import') or (
                        body['action'] == 'analyze' and body['model'] in ('rule', 'replay') and body['confirmed'] is False):
                    sent.append(body)
                    return route.continue_()
        denied.append((request.method, target.path))
        route.abort()

    def save(button, action=None):
        with page.expect_response(lambda r: r.url.endswith('/depth') and r.request.method == 'POST', timeout=90000) as event:
            find(button).click()
        response = event.value
        data = response.json()
        assert response.ok and data['order_enabled'] is False, (button, response.status, data.get('error'))
        assert sent[-1]['action'] == (action or button)
        expect(page.locator('#dp-work[disabled]')).to_have_count(0, timeout=90000)
        expect(find('error')).to_be_hidden()
        state = api(page, '/depth')
        assert not state['busy'] and not state['error'] and not state['order_enabled'], (button, state['error'])
        return state

    page.route('**/*', restrict)
    try:
        initial = api(page, '/state')
        page.locator('#show-depth').click()
        expect(page.locator('#dp-work[disabled]')).to_have_count(0, timeout=15000)
        expect(find('error')).to_be_hidden()
        if not restart:
            expect(find('go-study')).to_be_disabled()
            find('src-stream').click()
            expect(find('stream')).to_be_disabled()
            find('src-import').click()
            expect(find('import')).to_be_disabled()
            layout(page, folder, 'import')
            find('file').set_input_files({'name': 'tape.jsonl', 'mimeType': 'application/json', 'buffer': tape()})
            imported = save('import')['batches']
            assert len(imported) == 1 and imported[0]['source'] == 'import' and imported[0]['ticks'] == 60
            find('src-demo').click()
            find('go-storage').click()
            find('levels').select_option('5')
            find('max_gb').fill('0')
            find('settings').click()
            assert len(sent) == 1
            find('max_gb').fill('25')
            find('free_gb').fill('1')
            find('on_full').select_option('oldest')
            expect(find('auto-note')).to_contain_text('오래된 순서로 삭제')
            with page.expect_event('dialog') as warning:
                settings = save('settings')['settings']
            assert '보관일이 남은 기록' in warning.value.message and settings['on_full'] == 'oldest'
            expect(find('cleanup')).to_contain_text('이력 없음')
            find('on_full').select_option('stop')
            settings = save('settings')['settings']
            assert settings['levels'] == 5 and settings['max_gb'] == 25 and settings['on_full'] == 'stop'
            layout(page, folder, 'storage')
            find('tab-archive').click()
            state = save('demo')
            generated = [b for b in state['batches'] if b['source'] == 'demo']
            assert len(generated) == 5 and all(b['ticks'] and b['books'] for b in generated)
            expect(find('batches input:checked')).to_have_count(5)
            expect(find('batches')).not_to_contain_text('000660')
            selected = save('pin')['batches']
            assert sum(b['pinned'] for b in selected) == 5
            assert not any(b['pinned'] for b in save('unpin', 'pin')['batches'])
            layout(page, folder, 'archive')
            print('PASS import, policy bounds, five-day demo, source isolation and manual protection', flush=True)
            find('go-study').click()
            find('model').select_option('jev')
            expect(find('analyze')).to_be_disabled()
            expect(find('jev-consent')).to_be_disabled()
            find('model').select_option('replay')
            find('answers').fill('[{"action":"BUY"}]')
            expect(find('analyze')).to_be_disabled()
            find('model').select_option('rule')
            for kind, unit in [('minute', '분'), ('tick', '틱'), ('volume', '주'), ('value', '거래대금'), ('range', '범위')]:
                find('bar').select_option(kind)
                expect(find('size-unit')).to_contain_text(unit)
            find('defaults').click()
            expect(find('bar')).to_have_value('second')
            find('cost_bps').fill('21')
            layout(page, folder, 'study')
            state = save('analyze')
            r = state['result']
            assert r['config']['cost_bps'] == 21 and r['model'] == 'rule'
            assert r['profile']['days'] == 5 and r['summary']['decisions'] > 0
            assert all(b['protected'] for b in state['batches'] if b['source'] == 'demo')
            expect(find('chart svg')).to_be_visible()
            expect(find('ladder .dp-ask').first).to_be_visible()
            expect(find('ladder .dp-bid').first).to_be_visible()
            expect(find('volume .dp-amount').first).to_be_visible()
            expect(find('compare tr')).to_have_count(len(r['comparison']))
            expect(find('split')).to_contain_text('검증 2일')
            layout(page, folder, 'report')
            find('name').fill('5초 실험')
            saved = save('save', 'save_recipe')
            assert saved['presets'][0]['config']['cost_bps'] == 21
            find('tab-study').click()
            find('defaults').click()
            find('presets').select_option(label='5초 실험')
            expect(find('cost_bps')).to_have_value('21')
            print('PASS six bar units, cost override, chart, ladder, comparison, recipe and five widths', flush=True)
            find('model').select_option('replay')
            history = r['summary']['history']
            answers = [{k: h[k] for k in ('ts', 'action', 'latency_ms')} for h in history]
            assert answers
            find('answers').fill(json.dumps(answers))
            replay = save('analyze')['result']
            assert replay['model'] == 'replay' and not replay['calls']
            expect(find('compare')).to_contain_text('응답 재생')
            find('answer-panel summary').click()
            assert json.loads(find('output').input_value()) == replay['answers']
            find('tab-storage').click()
            storage = save('backup')['storage']
            assert storage['backup_bytes'] > 0 and storage['auto_removed'] == storage['auto_bytes'] == 0
            assert find('meter').evaluate('meter => meter.value') == storage['backup_bytes'] + storage['bytes']
            save('verify')
            print('PASS local model replay and response export, backup, integrity check', flush=True)
        else:
            find('tab-storage').click()
            expect(find('max_gb')).to_have_value('25')
            expect(find('levels')).to_have_value('5')
            expect(find('folder')).to_be_disabled()
            find('tab-study').click()
            expect(find('presets option')).to_have_count(2)
            expect(find('runs option')).to_have_count(2)
            find('runs').select_option(index=1)
            restored = save('show')
            expect(find('chart svg')).to_be_visible()
            assert len(restored['batches']) == 6 and len(restored['runs']) == 2
            assert [body['action'] for body in sent] == ['show']
            print('PASS saved policy, batches and experiment retrieval after restart without rerunning', flush=True)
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
    with TemporaryDirectory(prefix='argos-depth-ui-') as tmp, sync_playwright() as pw:
        binary = Path(shutil.copyfile(args.exe, Path(tmp) / 'Argos.exe'))
        print('Argos.exe SHA256', sha256(binary.read_bytes()).hexdigest(), flush=True)
        db = Path(tmp) / 'depth-test.sqlite3'
        browser = pw.chromium.launch(channel='msedge', headless=True)
        try:
            for restarting in (False, True):
                with isolated_app(binary, browser, profile_args=('--db', str(db)), start_dashboard=True) as page:
                    exercise(page, restarting, args.screenshots)
        finally:
            browser.close()
