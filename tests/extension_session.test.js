// node --test tests/extension_session.test.js。用假账号和 Chrome API 在本地跑完整打开流程。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const worker = fs.readFileSync(path.join(__dirname, '../chrome-extension/background/service-worker.js'), 'utf8');
const cookie = { name: 'web_session', value: 'live', domain: 'xiaohongshu.com', path: '/' };
const signedIn = { isLoggedIn: true, hasMyProfileLink: true, userId: 'abc' };
const signedOut = { isLoggedIn: false, hasLoginButton: true };

function fixture(cookies = [cookie]) {
    const writes = [];
    const result = Promise.withResolvers();
    let listener;
    const chrome = {
        runtime: { onMessage: { addListener: fn => { listener = fn; } }, onInstalled: { addListener() {} } },
        storage: { local: {
            get: (_, cb) => cb({ apikey: 'fake', serverUrl: 'https://test.invalid' }),
            set: data => result.resolve(data.accountSessionResult)
        } },
        windows: { create: async () => ({ id: 8, tabs: [{ id: 4 }] }) },
        cookies: {
            getAllCookieStores: async () => [{ id: '7', tabIds: [4] }],
            getAll: async () => [],
            set: async details => { writes.push(details); return details; }
        },
        tabs: {
            get: async id => ({ id, windowId: 8, url: 'about:blank' }),
            update: async id => ({ id }),
            sendMessage: async () => ({ success: true, loginStatus: signedIn })
        }
    };
    vm.runInNewContext(worker, {
        chrome, console: { log() {}, warn() {} }, setTimeout: queueMicrotask,
        fetch: async () => ({ ok: true, json: async () => ({ cookies }) })
    });
    function open(userId) {
        listener({ action: 'openAccountSession', accountId: 12, userId }, {}, () => {});
        return result.promise;
    }
    return { chrome, writes, open };
}

test('重复凭据按有效期选择，同期优先无前导点，不受输入顺序影响', async () => {
    const now = Date.now() / 1000;
    const live = { ...cookie, expirationDate: now + 7200 };
    for (const domain of ['.xiaohongshu.com', 'www.xiaohongshu.com']) {
        const old = { ...cookie, domain, value: 'old', expires: now + 3600 };
        for (const pair of [[live, old], [old, live]]) {
            const { writes, open } = fixture(pair);
            assert.equal((await open()).success, true);
            assert.deepEqual(writes.map(c => c.value), ['live']);
        }
    }
    const { writes, open } = fixture([live, {
        ...cookie, domain: '.xiaohongshu.com', value: 'old', expires: live.expirationDate
    }]);
    await open();
    assert.deepEqual(writes.map(c => c.value), ['live']);
});

test('过期条目不能删除活凭据，保留路径和独立子域作用域', async () => {
    const { writes, open } = fixture([
        cookie, { ...cookie, expires: 123, domain: '.xiaohongshu.com' },
        { ...cookie, path: '/other' }, { ...cookie, domain: 'creator.xiaohongshu.com' },
        { ...cookie, name: 'other', domain: 'www.xiaohongshu.com' }
    ]);
    await open();
    assert.deepEqual(writes.map(c => [c.domain, c.path, c.storeId]), [
        ['xiaohongshu.com', '/', '7'], ['xiaohongshu.com', '/other', '7'],
        ['creator.xiaohongshu.com', '/', '7'], ['www.xiaohongshu.com', '/', '7']
    ]);
});

test('过期、写入失败、缺少标签页、导航失败时均不能报成功', async () => {
    const expired = fixture([{ ...cookie, expires: 123 }]);
    const removed = [];
    expired.chrome.tabs.remove = async id => removed.push(id);
    const result = await expired.open();
    assert.equal(result.success, false);
    assert.equal(result.loginRequired, true);
    assert.equal(expired.writes.length, 0);
    assert.deepEqual(removed, [4]);
    const rejected = async () => { throw Error('失败'); };
    for (const set of [rejected, async () => null]) {
        const { chrome, open } = fixture();
        chrome.cookies.set = set;
        chrome.tabs.remove = async id => removed.push(id);
        assert.equal((await open()).success, false);
    }
    assert.deepEqual(removed, [4, 4, 4]);
    const missing = fixture();
    missing.chrome.windows.create = async () => ({ id: 8 });
    missing.chrome.tabs.query = async () => [];
    assert.equal((await missing.open()).success, false);
    const broken = fixture();
    broken.chrome.tabs.update = rejected;
    assert.equal((await broken.open()).success, false);
});

test('找不到目标 store 时不清不写，不关用户已操作的标签页', async () => {
    const { chrome, writes, open } = fixture();
    const actions = [];
    let checks = 0;
    chrome.cookies.getAllCookieStores = async () => {
        checks++;
        return [{ id: '1', tabIds: [12] }];
    };
    chrome.cookies.getAll = async () => { actions.push('read'); return []; };
    chrome.tabs.get = async () => ({ windowId: 8, url: 'about:blank', pendingUrl: 'https://test.invalid/' });
    chrome.tabs.remove = async () => actions.push('close');
    const result = await open();
    assert.equal(result.success, false);
    assert.ok(checks > 1 && checks <= 10);
    assert.deepEqual(actions, []);
    assert.deepEqual(writes, []);
});

test('等待内容脚本就绪，短暂出现登录按钮后确认当前账号', async () => {
    const { chrome, open } = fixture();
    let checks = 0;
    chrome.tabs.sendMessage = async (id, message) => {
        assert.equal(id, 4);
        assert.equal(message.action, 'checkPageLogin');
        if (++checks === 1) throw Error('脚本未就绪');
        return { success: true, loginStatus: checks === 2 ? signedOut : signedIn };
    };
    assert.equal((await open('abc')).success, true);
    assert.ok(checks >= 3);
});

test('明确登录按钮、账号不符和无法确认分开反馈', async () => {
    for (const [status, message] of [
        [signedOut, /该窗口需要重新登录/],
        [signedIn, /不符|不一致/],
        [{ ...signedIn, userId: null }, /无法确认|未能确认/],
        [null, /无法确认|未能确认/]
    ]) {
        const { chrome, open } = fixture();
        chrome.tabs.sendMessage = async () => ({ success: true, loginStatus: status });
        const result = await open('other');
        assert.equal(result.success, false);
        assert.equal(result.accountId, 12);
        assert.equal(!!result.loginRequired, status === signedOut);
        assert.match(result.error, message);
    }
});

test('内容脚本读取页面异常时，不能虚报发现登录按钮', async () => {
    let receive;
    const content = fs.readFileSync(path.join(__dirname, '../chrome-extension/content/content.js'), 'utf8');
    vm.runInNewContext(content, {
        chrome: { runtime: { onMessage: { addListener: fn => { receive = fn; } } } },
        document: { querySelector() { throw Error('无法读取页面'); } },
        console: { log() {}, error() {} }
    });
    const { chrome, open } = fixture();
    chrome.tabs.sendMessage = (_, msg) => new Promise(resolve => receive(msg, {}, resolve));
    const result = await open();
    assert.match(result.error, /无法确认/);
    assert.ok(!result.loginRequired);
});

test('旧的个人主页消息提示手动操作，不点击链接，登录检测和信息采集仍可用', () => {
    let receive;
    let clicks = 0;
    const link = {
        href: 'https://test.invalid/user/profile/abc',
        getAttribute: () => '/user/profile/abc',
        click() { clicks++; }
    };
    const content = fs.readFileSync(path.join(__dirname, '../chrome-extension/content/content.js'), 'utf8');
    vm.runInNewContext(content, {
        chrome: { runtime: { onMessage: { addListener: fn => { receive = fn; } } } },
        window: { location: { href: link.href } },
        document: {
            querySelector: selector => selector.includes('title="我"') ? link : null,
            querySelectorAll: () => [],
            evaluate: () => ({ singleNodeValue: null })
        },
        XPathResult: { FIRST_ORDERED_NODE_TYPE: 9 }
    });
    function send(action) {
        let response;
        receive({ action }, {}, result => { response = result; });
        return response;
    }
    const result = send('clickMyProfile');
    assert.equal(clicks, 0);
    assert.equal(result.success, false);
    assert.match(result.error, /手动.*我/);
    assert.equal(send('checkPageLogin').loginStatus.isLoggedIn, true);
    assert.equal(send('getUserInfo').userInfo.user_id, 'abc');
});
