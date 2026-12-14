const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const source = readFileSync(join(__dirname, '../chrome-extension/popup/popup.js'), 'utf8');
const now = Date.parse('2026-12-14T06:00:00Z');
const recent = '2026-12-14T05:55:00.123456';
process.env.TZ = 'Asia/Shanghai';

function popup(storage = {}) {
    const element = () => ({
        children: [], dataset: {}, style: {},
        get classList() { return { contains: name => this.className.split(' ').includes(name) }; },
        appendChild(child) { this.children.push(child); },
        addEventListener(event, listener) { this[event] = listener; }
    });
    const list = element();
    const messages = [];
    const context = vm.createContext({
        document: {
            getElementById: id => id === 'accounts-list' ? list : element(),
            addEventListener() {}, createElement: element
        },
        chrome: {
            storage: { local: {
                get: async () => ({ ...storage }),
                set: data => Object.assign(storage, data),
                remove: key => { delete storage[key]; }
            } },
            runtime: { sendMessage: message => messages.push(message) }
        },
        Date: class extends Date { static now() { return now; } },
        URL, setTimeout() {}
    });
    vm.runInContext(source + "\nsavedApikey = 'fake';", context);
    function card(fields) {
        const row = context.buildAccountCard({ id: 1, cookie_status: 'valid', ...fields });
        list.appendChild(row);
        return { badge: row.children[1].children[1], open: row.children[2].children[1] };
    }
    return { context, list, card, messages };
}

test('过期、无效、未来或重新导入之前的检测结果不标绿', () => {
    const { card } = popup();
    for (const last_check_at of [null, 'bad', '2026-12-14T06:01:00', '2026-10-28T03:20:00']) {
        const { badge } = card({ last_check_at });
        assert.equal(badge.textContent, '待复检');
        assert.doesNotMatch(badge.className, /\bvalid\b/);
    }
    for (const cookie_status of ['valid', 'invalid']) {
        assert.equal(card({ cookie_status, last_check_at: recent, last_login_at: '2026-12-14T05:56:00' }).badge.textContent, '待复检');
    }
});

test('无时区时间按 UTC 处理，带时区的时间按原偏移处理，检测时清空旧提示', () => {
    const { context, card } = popup();
    const { badge } = card({ last_check_at: '2026-12-14T05:55:00.000000' });
    assert.equal(badge.textContent, '5分钟前有效');
    assert.match(badge.title, /13:55:00/);
    assert.equal(card({ last_check_at: '2026-12-14T12:00:00+08:00' }).badge.textContent, '2小时前有效');
    assert.equal(card({ last_check_at: '2026-12-14T05:59:59Z' }).badge.textContent, '刚检测有效');
    context.setBadge(badge, 'checking');
    assert.equal(badge.title, '');
    for (const cookie_status of ['invalid', 'restricted', 'captcha', 'unknown']) {
        assert.equal(card({ cookie_status }).badge.className, 'account-badge ' + cookie_status);
    }
});

test('打开时透传预期身份，仅在明确要求登录时撤下对应绿标', async () => {
    const { context, card, messages } = popup();
    const { badge, open } = card({ id: 8, user_id: 'expected', last_check_at: recent });
    await open.click();
    assert.deepEqual({ ...messages[0] }, { action: 'openAccountSession', accountId: 8, userId: 'expected' });
    context.showAccountSessionResult({ accountId: 8, success: false, error: '未确认' });
    assert.match(badge.className, /\bvalid\b/);
    context.showAccountSessionResult({ accountId: 8, success: false, loginRequired: true, ts: now });
    assert.doesNotMatch(badge.className, /\bvalid\b/);
    assert.match(badge.textContent, /需登录/);
});

test('迟到的无痕结果不能打断手动检测或把已失效的账号改回绿色', async () => {
    const { context, card } = popup();
    const { badge } = card({ last_check_at: '2026-10-28T03:20:00' });
    const failed = { accountId: 1, loginRequired: true, ts: now };
    context.showAccountSessionResult(failed);
    assert.match(badge.textContent, /需登录/);
    const fresh = card({ id: 2, last_check_at: recent });
    context.fetch = async (url, options) => ({
        ok: true, json: async () => options.method === 'POST' ? { check_id: 'fake' } : { status: 'invalid' }
    });
    context.setTimeout = callback => callback();
    const check = context.triggerCookieCheck(2, fresh.badge, {});
    context.showAccountSessionResult({ ...failed, accountId: 2 });
    assert.equal(fresh.badge.textContent, '检测中...');
    await check;
    assert.equal(fresh.badge.textContent, '失效');
    context.showAccountSessionResult({ accountId: 2, success: true, ts: now });
    assert.equal(fresh.badge.textContent, '失效');
});

test('无痕提示跨弹窗保留，复检、重登或确认成功后解除，刷新不发起检测', async () => {
    const storage = {};
    const account = { id: 8, cookie_status: 'valid', last_check_at: recent };
    const failed = { accountId: 8, loginRequired: true, ts: now - 60000 };
    const first = popup(storage);
    first.card(account);
    first.context.showAccountSessionResult(failed);
    async function reopen(fields = {}) {
        const { context, list } = popup(storage);
        context.fetch = async (url, options) => {
            assert.equal(options.method || 'GET', 'GET');
            assert.match(url, /\/api\/accounts$/);
            return { ok: true, json: async () => ({ accounts: [{ ...account, ...fields }] }) };
        };
        await context.loadAccounts();
        return { context, badge: list.children.at(-1).children[1].children[1] };
    }
    assert.match((await reopen()).badge.textContent, /需登录/);
    const newer = '2026-12-14T05:59:30Z';
    assert.equal((await reopen({ last_login_at: newer })).badge.textContent, '待复检');
    const rechecked = await reopen({ last_check_at: newer });
    rechecked.context.showAccountSessionResult(failed);
    assert.equal(rechecked.badge.textContent, '刚检测有效');
    const opened = await reopen();
    opened.context.showAccountSessionResult({ accountId: 8, success: true, ts: now });
    assert.match(opened.badge.className, /\bvalid\b/);
    assert.match((await reopen()).badge.className, /\bvalid\b/);
});
