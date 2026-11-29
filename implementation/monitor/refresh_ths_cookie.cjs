/* Optional anonymous-session renewal. Run only after browser automation is enabled. */
const fs = require('fs');
const path = require('path');
const os = require('os');
const {spawnSync} = require('child_process');
const PINNED_PUPPETEER_VERSION = '23.11.1';

class SetupError extends Error {}

function expandHome(value, home = os.homedir()) {
  return value === '~' ? home : /^~[\\/]/.test(value) ? path.join(home, value.slice(2)) : value;
}

function cookieFilePath({env = process.env, projectDir = __dirname, home = os.homedir()} = {}) {
  const explicit = (env.LOCAL_MONITOR_THS_COOKIE_FILE || '').trim();
  if (explicit) return path.resolve(expandHome(explicit, home));
  const stateDir = env.LOCAL_CONTENT_MONITOR_STATE_DIR || path.join(projectDir, 'state');
  return path.join(path.resolve(expandHome(stateDir, home)), 'ths_cookie.txt');
}

function saveCookiePrivately(value, {env = process.env, spawn = spawnSync} = {}) {
  if (typeof value !== 'string' || !value || value.length > 8192 || /[\x00-\x20\x7f;]/.test(value)) {
    throw new SetupError('Anonymous Tonghuashun session is invalid.');
  }
  const python = env.LOCAL_MONITOR_PYTHON_PATH || (process.platform === 'win32' ? 'python.exe' : 'python3');
  const result = spawn(python, [path.join(__dirname, 'secure_cookie_storage.py'), 'commit_ths'], {
    cwd:__dirname, env, input:JSON.stringify({value}), encoding:'utf8',
    timeout:30000, windowsHide:true, maxBuffer:262144,
  });
  if (!result || result.error || result.status !== 0) throw new SetupError('Private Tonghuashun cookie save failed.');
  try { if (JSON.parse(result.stdout).ok !== true) throw new Error('invalid result'); }
  catch (_) { throw new SetupError('Private Tonghuashun cookie save failed.'); }
}

function loadPuppeteer({projectDir = __dirname, requireModule = require} = {}) {
  const localModule = path.join(projectDir, 'node_modules', 'puppeteer-core');
  const localMetadata = path.join(localModule, 'package.json');
  if (fs.existsSync(localMetadata)) {
    let metadata;
    try { metadata = JSON.parse(fs.readFileSync(localMetadata, 'utf8')); }
    catch (_) { throw new SetupError('Project puppeteer-core metadata is invalid; run npm ci.'); }
    if (metadata.version !== PINNED_PUPPETEER_VERSION) {
      throw new SetupError('Project puppeteer-core version does not match package-lock.json; run npm ci.');
    }
    return requireModule(localModule);
  }
  throw new SetupError('puppeteer-core is missing; run npm ci --ignore-scripts --no-audit --no-fund in the project folder.');
}

function authorPageUrl(userCode) {
  if (typeof userCode !== 'string' || !/^[A-Za-z0-9_-]{1,128}$/.test(userCode)) {
    throw new SetupError('A valid Tonghuashun user_code is required.');
  }
  return `https://t.10jqka.com.cn/lgt/user_page/?user_code=${encodeURIComponent(userCode)}#/`;
}

function matchesAuthorRequest(requestUrl, method, postData, userCode) {
  try {
    authorPageUrl(userCode);
    const url = new URL(requestUrl);
    if (url.protocol !== 'https:' || url.hostname !== 't.10jqka.com.cn' ||
        url.port || url.username || url.password ||
        !url.pathname.endsWith('/content/v2/get_by_uid') || method !== 'POST' ||
        typeof postData !== 'string' || postData.length > 8192) return false;
    let submitted;
    try { submitted = JSON.parse(postData).user_code; }
    catch (_) { submitted = new URLSearchParams(postData).get('user_code'); }
    return submitted === userCode;
  } catch (_) { return false; }
}

function executableFile(filename) {
  try {
    fs.accessSync(filename, fs.constants.X_OK);
    return fs.statSync(filename).isFile();
  } catch (_) { return false; }
}

function findChromeExecutable({env = process.env, platform = process.platform, home = os.homedir(), isExecutable = executableFile} = {}) {
  const nativePath = platform === 'win32' ? path.win32 : path;
  const configured = (env.LOCAL_MONITOR_CHROME_PATH || '').trim();
  if (configured) {
    const expanded = configured === '~' ? home : /^~[\\/]/.test(configured) ? nativePath.join(home, configured.slice(2)) : configured;
    const executable = nativePath.resolve(expanded);
    if (isExecutable(executable)) return executable;
    throw new SetupError('LOCAL_MONITOR_CHROME_PATH does not name an executable Chrome/Chromium browser.');
  }
  const candidates = [];
  if (platform === 'darwin') {
    const apps = [
      ['Google Chrome.app', 'Google Chrome'],
      ['Google Chrome for Testing.app', 'Google Chrome for Testing'],
      ['Google Chrome Canary.app', 'Google Chrome Canary'],
      ['Chromium.app', 'Chromium'],
      ['Microsoft Edge.app', 'Microsoft Edge'],
    ];
    for (const base of ['/Applications', path.join(home, 'Applications')]) {
      for (const [bundle, binary] of apps) candidates.push(path.join(base, bundle, 'Contents/MacOS', binary));
    }
  } else if (platform === 'win32') {
    const bases = [env.ProgramFiles || env.PROGRAMFILES,
      env['ProgramFiles(x86)'] || env['PROGRAMFILES(X86)'], env.LOCALAPPDATA].filter(Boolean);
    for (const base of bases) {
      for (const parts of [
        ['Google', 'Chrome', 'Application', 'chrome.exe'],
        ['Microsoft', 'Edge', 'Application', 'msedge.exe'],
        ['Chromium', 'Application', 'chrome.exe'],
      ]) candidates.push(nativePath.join(base, ...parts));
    }
  } else {
    candidates.push('/usr/bin/google-chrome', '/usr/bin/chromium', '/usr/bin/chromium-browser', '/opt/google/chrome/chrome');
  }
  for (const folder of (env.PATH || env.Path || '').split(nativePath.delimiter).filter(Boolean)) {
    const binaries = platform === 'win32' ? ['chrome.exe', 'msedge.exe', 'chromium.exe'] : ['google-chrome', 'chromium', 'chromium-browser'];
    for (const binary of binaries) candidates.push(nativePath.join(folder, binary));
  }
  const found = candidates.find(isExecutable);
  if (found) return found;
  throw new SetupError('No supported Chrome/Chromium browser was found; set LOCAL_MONITOR_CHROME_PATH to its executable.');
}

async function main() {
  if (process.env.LOCAL_MONITOR_THS_BROWSER_REFRESH !== '1') {
    throw new SetupError('Local browser renewal is not enabled.');
  }
  let target;
  try {
    if (process.stdin.isTTY) throw new Error('stdin required');
    const input = fs.readFileSync(0, 'utf8');
    if (input.length > 2048) throw new Error('input too large');
    const parsed = JSON.parse(input);
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed) ||
        Object.keys(parsed).length !== 1) throw new Error('invalid input');
    target = parsed.user_code;
  } catch (_) { throw new SetupError('A validated target user_code is required via stdin.'); }
  const pageUrl = authorPageUrl(target);
  const puppeteer = loadPuppeteer();
  const browser = await puppeteer.launch({
    executablePath: findChromeExecutable(),
    headless: true,
    timeout: 15000,
    defaultViewport: {width:390,height:844,isMobile:true,hasTouch:true},
    args: ['--lang=zh-CN','--disable-blink-features=AutomationControlled'],
  });
  try {
    const page = await browser.newPage();
    await page.setUserAgent('Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1');
    await page.setRequestInterception(true);
    page.on('request', request => {
      let allowed=false;
      try {
        const u=new URL(request.url());
        allowed=u.protocol==='https:' && ['10jqka.com.cn','thsi.cn'].some(domain => u.hostname===domain || u.hostname.endsWith('.'+domain));
      } catch (_) {}
      (allowed ? request.continue() : request.abort()).catch(()=>{});
    });
    const feedReady = new Promise((resolve,reject) => {
      const timer=setTimeout(()=>reject(new Error('No successful author feed was observed.')),25000);
      page.on('response', async response => {
        const request=response.request();
        if (response.status()!==200 || !matchesAuthorRequest(response.url(), request.method(), request.postData(), target)) return;
        try {
          const body=await response.json();
          if (body.status_code===0 && body.data && Array.isArray(body.data.contents)) {
            clearTimeout(timer); resolve(body.data.contents.length);
          }
        } catch (_) {}
      });
    });
    // Navigation may fail before awaiting this promise; avoid an unhandled rejection.
    feedReady.catch(()=>{});
    await page.goto(pageUrl, {waitUntil:'networkidle2',timeout:25000});
    const feedCount=await feedReady;
    const cookies=await page.cookies('https://t.10jqka.com.cn/');
    const v=cookies.find(item=>item.name==='v' && item.value && /(^|\.)10jqka\.com\.cn$/.test(item.domain));
    if (!v || /[\r\n;]/.test(v.value)) throw new Error('No valid anonymous Tonghuashun session was returned.');
    saveCookiePrivately(v.value);
    process.stdout.write(JSON.stringify({ok:true,renewed_at:new Date().toISOString(),browser_feed_posts:feedCount,cookie_values_logged:false}));
  } finally { await browser.close(); }
}

module.exports = {cookieFilePath, loadPuppeteer, findChromeExecutable, authorPageUrl, matchesAuthorRequest, saveCookiePrivately, PINNED_PUPPETEER_VERSION};

if (require.main === module) {
  main().catch(error => {
    process.stderr.write((error instanceof SetupError ? error.message : 'Anonymous Tonghuashun browser renewal failed; manual verification may be required.')+'\n');
    process.exitCode=1;
  });
}
