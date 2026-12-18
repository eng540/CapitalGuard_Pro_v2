const assert = require('node:assert/strict');
const test = require('node:test');
const {readFileSync} = require('node:fs');
const {runInNewContext} = require('node:vm');

function fixture(file) {
    const html = readFileSync(`src/capitalguard/interfaces/api/static/${file}.html`, 'utf8');
    const code = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].at(-1)[1];
    const tg = {initData: 'synthetic-current-a'};
    const listeners = {}, calls = [], nodes = new Map();
    const get = id => {
        if (!nodes.has(id)) nodes.set(id, {
            value: '100', style: {}, classList: {remove(){}},
            replaceChildren() { this.innerText = this.innerHTML = this.textContent = ''; },
            appendChild() {},
        });
        return nodes.get(id);
    };
    runInNewContext(code, {
        URLSearchParams, window: {Telegram: {WebApp: tg}, location: {search: '?id=7'},
            addEventListener(k, cb) { listeners[k] = cb; }},
        document: {getElementById: get, createElement: () => ({style:{}, appendChild(){}})},
        TradingView: {widget: function () {}}, setInterval() {},
        fetch(path, options) { return new Promise(resolve => calls.push({path, options, resolve})); },
    });
    const flush = () => new Promise(resolve => setImmediate(resolve));
    const finish = (index, ok, body) => calls[index].resolve({ok, json: async () => body});
    return {tg, listeners, calls, get, finish, flush};
}

test('legacy portfolio withholds rendered balances after denial and invalidates old requests on page hide', async () => {
    const f = fixture('my_portfolio');
    assert.equal(f.calls[0].path, '/api/webapp/portfolio');
    assert.equal(f.calls[0].options.headers['x-capitalguard-portfolio-init-data'], f.tg.initData);
    f.finish(0, true, {ok: true, portfolio: {items: []}});
    await f.flush();
    assert.equal(f.get('totalPnL').innerText, '0.00%');
    f.listeners.focus();
    f.finish(1, false);
    await f.flush();
    assert.equal(f.get('totalPnL').textContent, '--');
    assert.equal(f.get('list').innerHTML, '');
    f.listeners.focus();
    f.listeners.pagehide();
    f.tg.initData = '';
    f.listeners.pageshow({persisted: true});
    f.finish(2, true, {ok: true, portfolio: {items: []}});
    await f.flush();
    assert.equal(f.calls.length, 3);
    assert.equal(f.get('loader').style.display, 'block');
    assert.equal(f.get('totalPnL').textContent, '--');
});

test('legacy dashboard removes previous output and drops a late result after launch changes', async () => {
    const f = fixture('signal_dashboard');
    const signal = {asset: 'FIXTUREA', side: 'LONG', live_price: 100, pnl: 0, entry: 100, targets: [{price: 101, roi: 1}]};
    f.finish(0, true, {ok: true, signal});
    await f.flush();
    assert.equal(f.get('app').style.display, 'block');
    assert.equal(f.get('asset').innerText, 'FIXTUREA');
    f.listeners.focus();
    f.tg.initData = 'synthetic-current-b';
    f.listeners.focus();
    f.finish(1, true, {ok: true, signal});
    f.finish(2, false, {ok: false});
    await f.flush();
    assert.equal(f.get('asset').innerText, '');
    assert.equal(f.get('app').style.display, 'none');
    assert.equal(f.get('loader').style.display, 'flex');
});
