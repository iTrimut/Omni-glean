/* Explicit, user-driven Douyin login using an isolated temporary profile. */
'use strict';
const path = require('path');
const {spawnSync} = require('child_process');
const {loadPuppeteer, findChromeExecutable} = require('./refresh_ths_cookie.cjs');

const LOGIN_URL = 'https://www.douyin.com/';
const COOKIE_URL = 'https://www.douyin.com/aweme/v1/web/aweme/post/';
const DOMAINS = ['douyin.com', 'douyincdn.com', 'douyinstatic.com', 'iesdouyin.com',
  'byteimg.com', 'bytedance.com', 'bytedance.net', 'snssdk.com', 'toutiao.com',
  'zijieapi.com', 'byteacctimg.com', 'bytegoofy.com', 'bytedapm.com',
  'bytedapm.net', 'volccdn.com', 'pstatp.com', 'amemv.com', 'bytednsdoc.com'];
// Persist only names explicitly consumed by the collector.
const COOKIE_NAMES = new Set(['sessionid','msToken','UIFID','UIFID_TEMP']);

function allowedRequest(requestUrl) {
  try {
    // Embedded image data never makes a network request; QR codes sometimes
    // use it. Other data URLs remain blocked.
    if (/^data:image\/(?:png|jpeg|gif|webp);base64,/i.test(requestUrl)) return true;
    const url = new URL(requestUrl), host = url.hostname.toLowerCase();
    if (url.protocol === 'blob:') {
      const origin = new URL(url.origin), originHost = origin.hostname.toLowerCase();
      return origin.protocol === 'https:' && !origin.port &&
        DOMAINS.some(domain => originHost === domain || originHost.endsWith('.' + domain));
    }
    return url.protocol === 'https:' && !url.username && !url.password && !url.port &&
      DOMAINS.some(domain => host === domain || host.endsWith('.' + domain));
  } catch (_) { return false; }
}

function officialLoginPage(value) {
  try {
    const url = new URL(value);
    return url.protocol === 'https:' && url.hostname.toLowerCase() === 'www.douyin.com' &&
      !url.username && !url.password && !url.port;
  } catch (_) { return false; }
}

function errorKind(error) {
  const kind = error && typeof error.name === 'string' ? error.name : '';
  return ['Error','TypeError','TimeoutError','ProtocolError','TargetCloseError','AbortError'].includes(kind) ? kind : 'Error';
}

function scopedCookies(cookies, now = Date.now() / 1000) {
  if (!Array.isArray(cookies) || cookies.length > 500) return [];
  return cookies.filter(cookie => {
    if (!cookie || !COOKIE_NAMES.has(cookie.name) || typeof cookie.value !== 'string' ||
        !cookie.value || cookie.value.length > 8192 || /[\x00-\x20\x7f;]/.test(cookie.value) ||
        typeof cookie.domain !== 'string') return false;
    const domain = cookie.domain.toLowerCase().replace(/^\./, '');
    if (domain !== 'douyin.com' && domain !== 'www.douyin.com') return false;
    const cookiePath = cookie.path === undefined ? '/' : cookie.path;
    const requestPath = new URL(COOKIE_URL).pathname;
    if (typeof cookiePath !== 'string' || !cookiePath.startsWith('/') ||
        !(cookiePath === '/' || requestPath === cookiePath ||
          requestPath.startsWith(cookiePath.replace(/\/$/, '') + '/'))) return false;
    return !(typeof cookie.expires === 'number' && cookie.expires > 0 && cookie.expires <= now);
  }).map(cookie => ({name:cookie.name, value:cookie.value, domain:cookie.domain,
                     path:cookie.path, expires:cookie.expires}));
}

function createHelper({python, stateEnv = process.env, spawn = spawnSync} = {}) {
  const executable = python || stateEnv.LOCAL_MONITOR_PYTHON_PATH ||
    (process.platform === 'win32' ? 'python.exe' : 'python3');
  const script = path.join(__dirname, 'secure_cookie_storage.py');
  function invoke(action, payload) {
    const result = spawn(executable, [script, action], {
      cwd: __dirname, env: stateEnv, input: payload ? JSON.stringify(payload) : '',
      encoding: 'utf8', timeout: 30000, windowsHide: true, maxBuffer: 262144,
    });
    if (!result || result.error || result.status !== 0) throw new Error('Private login storage failed.');
    try {
      const data = JSON.parse(result.stdout);
      if (!data || typeof data !== 'object') throw new Error('invalid');
      return data;
    } catch (_) { throw new Error('Private login storage returned an invalid result.'); }
  }
  return {
    prepare: async () => {
      const data = invoke('prepare');
      if (typeof data.session !== 'string' || !data.session) throw new Error('Private session is unavailable.');
      return data.session;
    },
    commit: async (session, cookies) => { if (invoke('commit', {session, cookies}).ok !== true) throw new Error('Private save failed.'); },
    cleanup: async session => { if (invoke('cleanup', {session}).ok !== true) throw new Error('Private cleanup failed.'); },
  };
}

/** Dependencies are injectable so tests never launch a browser or log in. */
async function runLogin({puppeteer, executablePath, helper, sleep = ms => new Promise(r => setTimeout(r, ms)),
                         now = () => Date.now(), timeoutMs = 180000, pollMs = 1000,
                         signal, notify = () => {}}) {
  if (!puppeteer || typeof puppeteer.launch !== 'function' || !helper ||
      !Number.isFinite(timeoutMs) || timeoutMs <= 0 || !Number.isFinite(pollMs) || pollMs <= 0) {
    throw new Error('Invalid login setup.');
  }
  let session, browser, succeeded = false, cleanupOk = true;
  let stage = 'prepare', failureStage = 'prepare', failureKind = 'Error';
  try {
    session = await helper.prepare();
    if (typeof session !== 'string' || !session || !path.isAbsolute(session)) throw new Error('Private session is unavailable.');
    if (signal && signal.aborted) throw new Error('Login cancelled.');
    stage = 'browser_launch';
    browser = await puppeteer.launch({executablePath, headless:false,
      userDataDir:path.join(session, 'profile'), timeout:30000,
      defaultViewport:null, args:['--lang=zh-CN']});
    stage = 'page_setup';
    // Puppeteer normally starts the isolated browser with an about:blank page.
    // Reuse that page so the user is not left with an extra blank tab. If a
    // browser does not expose a suitable initial page, create one as before.
    let page;
    if (typeof browser.pages === 'function') {
      try {
        const pages = await browser.pages();
        if (Array.isArray(pages)) {
          page = pages.find(candidate => candidate && typeof candidate.url === 'function' &&
            candidate.url() === 'about:blank');
        }
      } catch (_) { /* fall back to a fresh page */ }
    }
    if (!page) page = await browser.newPage();
    await page.setRequestInterception(true);
    page.on('request', request => {
      (allowedRequest(request.url()) ? request.continue() : request.abort()).catch(() => {});
    });
    // Show the window while the site loads; a slow navigation can otherwise
    // hide the browser until its timeout has already elapsed.
    try { if (typeof page.bringToFront === 'function') await page.bringToFront(); }
    catch (_) { /* report a failed attempt after navigation below */ }
    stage = 'navigation';
    try {
      await page.goto(LOGIN_URL, {waitUntil:'domcontentloaded', timeout:30000});
    } catch (error) {
      // Some resources can keep DOMContentLoaded pending even after Chrome
      // has reached the official site. Let the user finish login there; never
      // continue from a blank, unexpected, or non-HTTPS page.
      if (errorKind(error) !== 'TimeoutError' || typeof page.url !== 'function' ||
          !officialLoginPage(page.url())) throw error;
      notify('页面加载较慢，请在已打开的抖音窗口继续完成登录。');
    }
    // Activate the login tab where supported. This is best effort: operating
    // systems may still keep the separate browser application in background.
    try {
      if (typeof page.bringToFront !== 'function') throw new Error('Unavailable.');
      await page.bringToFront();
    } catch (_) {
      notify('未能自动置前，请切换到独立浏览器窗口完成登录。');
    }
    stage = 'wait_for_login';
    notify('请在新打开的抖音窗口自行登录并完成页面要求的验证。');
    const until = now() + timeoutMs;
    while (now() < until) {
      if ((signal && signal.aborted) || (typeof browser.isConnected === 'function' && !browser.isConnected())) {
        throw new Error('Login cancelled.');
      }
      const cookies = scopedCookies(await page.cookies(COOKIE_URL), now() / 1000);
      if (cookies.some(cookie => cookie.name === 'sessionid')) {
        stage = 'private_save';
        await helper.commit(session, cookies);
        succeeded = true;
        break;
      }
      await sleep(pollMs);
    }
    if (!succeeded) throw new Error('Login timed out.');
  } catch (error) {
    // Failure details can contain account values or URLs.  The caller only
    // receives a fixed generic error after cleanup below.
    failureStage = stage;
    failureKind = errorKind(error);
  } finally {
    if (browser) { try { await browser.close(); } catch (_) {} }
    if (session) { try { await helper.cleanup(session); } catch (_) { cleanupOk = false; } }
  }
  if (!succeeded) {
    const error = new Error('Login did not complete.');
    error.cleanupFailed = !cleanupOk;
    error.stage = failureStage;
    error.kind = failureKind;
    throw error;
  }
  return {ok:true, cleanup_ok:cleanupOk};
}

async function main() {
  if (process.argv.includes('--help')) {
    process.stdout.write('打开隔离的抖音登录窗口，由你本人完成登录；会话仅保存到本机私有状态目录。\n');
    return;
  }
  const controller = new AbortController();
  const stop = () => controller.abort();
  process.once('SIGINT', stop); process.once('SIGTERM', stop);
  try {
    const result = await runLogin({puppeteer:loadPuppeteer(), executablePath:findChromeExecutable(),
      helper:createHelper(), signal:controller.signal,
      notify:message => process.stdout.write(message+'\n')});
    if (!result.cleanup_ok) {
      process.stderr.write('登录信息已保存，但临时资料清理失败；请检查本机 state 目录。\n');
      // Session was committed; distinguish cleanup failure from login failure.
      process.exitCode = 2;
    } else {
      process.stdout.write('抖音会话已安全保存到本机；未显示密钥。\n');
    }
  } finally {
    process.removeListener('SIGINT', stop); process.removeListener('SIGTERM', stop);
  }
}

module.exports = {LOGIN_URL, COOKIE_URL, allowedRequest, officialLoginPage, errorKind, scopedCookies, createHelper, runLogin};
if (require.main === module) {
  main().catch(error => {
    // Browser and helper exceptions may contain private values; never echo them.
    const stages=['prepare','browser_launch','page_setup','navigation','wait_for_login','private_save'];
    const kinds=['Error','TypeError','TimeoutError','ProtocolError','TargetCloseError','AbortError'];
    const diagnostic={stage:stages.includes(error && error.stage) ? error.stage : 'unknown',
      kind:kinds.includes(error && error.kind) ? error.kind : 'Error',
      cleanup_failed:Boolean(error && error.cleanupFailed)};
    process.stderr.write(error && error.cleanupFailed ?
      '抖音登录未完成，临时资料清理失败；请检查本机 state 目录。\n' :
      '抖音登录未完成或验证失败；没有显示会话信息。\n');
    process.stderr.write('YEREN_LOGIN_STATUS ' + JSON.stringify(diagnostic) + '\n');
    process.exitCode=1;
  });
}
