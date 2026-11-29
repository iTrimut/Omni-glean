"""Injected browser tests; no real browser, user account or network."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

NODE = shutil.which("node") or shutil.which("node.exe")
ROOT = Path(__file__).resolve().parent


@unittest.skipUnless(NODE, "Node.js unavailable")
class DouyinLoginTests(unittest.TestCase):
    def run_js(self, source):
        with tempfile.TemporaryDirectory() as tmp:
            env = {"HOME": tmp, "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
            result = subprocess.run([NODE, "-e", source, str(ROOT / "setup_douyin_login.cjs")],
                                    cwd=tmp, env=env, capture_output=True, text=True, timeout=10, check=True)
            self.assertNotIn("synthetic-secret", result.stdout + result.stderr)
            self.assertEqual(list(Path(tmp).iterdir()), [])
            return json.loads(result.stdout)

    def test_only_official_requests_and_minimal_scoped_cookies(self):
        code = r'''const m=require(process.argv[1]);
        let c=[
          {name:'sessionid',value:'synthetic-secret',domain:'.douyin.com',path:'/'},
          {name:'sessionid',value:'synthetic-secret',domain:'evil.invalid',path:'/'},
          {name:'sessionid',value:'synthetic-secret',domain:'.douyin.com',path:'/other'},
          {name:'unknown',value:'synthetic-secret',domain:'.douyin.com',path:'/'},
          {name:'msToken',value:'expired',domain:'.douyin.com',path:'/',expires:1}];
        const chosen=m.scopedCookies(c,1000);
        process.stdout.write(JSON.stringify({ok:m.allowedRequest('https://www.douyin.com/'),
         cdn:m.allowedRequest('https://x.douyinstatic.com/a'),
         qr:m.allowedRequest('data:image/png;base64,AA=='),
         datahtml:m.allowedRequest('data:text/html;base64,AA=='),
         blob:m.allowedRequest('blob:https://www.douyin.com/synthetic'),
         badblob:m.allowedRequest('blob:https://evil.invalid/synthetic'),
         bad:m.allowedRequest('https://douyin.com.evil.invalid/'),
         http:m.allowedRequest('http://www.douyin.com/'), count:chosen.length,
         correct:chosen[0].name==='sessionid'}));'''
        self.assertEqual(self.run_js(code), {"ok":True,"cdn":True,"qr":True,"datahtml":False,
                                             "blob":True,"badblob":False,"bad":False,"http":False,
                                             "count":1,"correct":True})

    def test_user_initiated_visible_browser_uses_isolated_profile_and_cleans_up(self):
        code = r'''const m=require(process.argv[1]), path=require('path');
        (async()=>{
          let calls=[], captured=[], options, visible, dest;
          const session=path.resolve('synthetic-private-profile');
          const page={setRequestInterception:async v=>calls.push(['intercept',v]),
            on:(name,cb)=>calls.push(['handler',name]),
            goto:async url=>{dest=url;},
            bringToFront:async()=>calls.push(['front']),
            cookies:async url=>[
              {name:'sessionid',value:'synthetic-secret',domain:'.douyin.com',path:'/'},
              {name:'unrelated',value:'synthetic-secret',domain:'.douyin.com',path:'/'}]};
          const browser={newPage:async()=>page,isConnected:()=>true,close:async()=>calls.push(['closed'])};
          const puppeteer={launch:async opts=>{options=opts;return browser;}};
          const helper={prepare:async()=>session,
            commit:async (where,cookies)=>{captured=cookies.map(c=>c.name);calls.push(['saved',where===session]);},
            cleanup:async where=>calls.push(['cleaned',where===session])};
          let notes=[];
          const result=await m.runLogin({puppeteer,executablePath:'synthetic-browser',helper,
            timeoutMs:2000,pollMs:1,notify:x=>notes.push(x)});
          visible=options.headless===false && options.userDataDir===path.join(session,'profile');
          process.stdout.write(JSON.stringify({ok:result.ok,clean:result.cleanup_ok,visible,
            destination:dest===m.LOGIN_URL,selected:captured,closed:calls.some(c=>c[0]==='closed'),
            cleaned:calls.some(c=>c[0]==='cleaned'&&c[1]),notes:notes.length,
            leaked:JSON.stringify(notes).includes('synthetic-secret')}));
        })().catch(()=>process.exit(1));'''
        self.assertEqual(self.run_js(code), {"ok":True,"clean":True,"visible":True,"destination":True,
                                             "selected":["sessionid"],"closed":True,"cleaned":True,
                                             "notes":1,"leaked":False})

    def test_initial_blank_page_reused_and_brought_forward_after_navigation(self):
        code = r'''const m=require(process.argv[1]),path=require('path');
        (async()=>{
          const calls=[];
          const page={url:()=>"about:blank",setRequestInterception:async()=>{},on:()=>{},
            goto:async()=>calls.push('goto'),bringToFront:async()=>calls.push('front'),
            cookies:async()=>[{name:'sessionid',value:'synthetic-secret',domain:'.douyin.com'}]};
          const browser={pages:async()=>[page],newPage:async()=>{calls.push('new');return page;},
            isConnected:()=>true,close:async()=>{}};
          const helper={prepare:async()=>path.resolve('private'),commit:async()=>{},cleanup:async()=>{}};
          const result=await m.runLogin({puppeteer:{launch:async()=>browser},helper,timeoutMs:1000,pollMs:1});
          process.stdout.write(JSON.stringify({ok:result.ok,calls}));
        })().catch(()=>process.exit(1));'''
        self.assertEqual(self.run_js(code), {"ok":True,"calls":["front","goto","front"]})

    def test_missing_blank_page_and_focus_failure_continue_with_warning(self):
        code = r'''const m=require(process.argv[1]),path=require('path');
        (async()=>{
          let created=0,notes=[];
          const page={setRequestInterception:async()=>{},on:()=>{},goto:async()=>{},
            bringToFront:async()=>{throw Error('synthetic-secret');},
            cookies:async()=>[{name:'sessionid',value:'synthetic-secret',domain:'.douyin.com'}]};
          const browser={pages:async()=>[{url:()=>"https://example.invalid"}],
            newPage:async()=>{created++;return page;},isConnected:()=>true,close:async()=>{}};
          const helper={prepare:async()=>path.resolve('private'),commit:async()=>{},cleanup:async()=>{}};
          const result=await m.runLogin({puppeteer:{launch:async()=>browser},helper,timeoutMs:1000,pollMs:1,
            notify:value=>notes.push(value)});
          process.stdout.write(JSON.stringify({ok:result.ok,created,
            warning:notes.some(value=>value.includes('未能自动置前')),
            leaked:JSON.stringify(notes).includes('synthetic-secret')}));
        })().catch(()=>process.exit(1));'''
        self.assertEqual(self.run_js(code), {"ok":True,"created":1,"warning":True,"leaked":False})

    def test_timeout_and_save_error_close_browser_without_echoing_sensitive_error(self):
        code = r'''const m=require(process.argv[1]),path=require('path');
        (async()=>{
          async function trial(commitError){
            let closed=false, cleaned=false, saved=false, clock=0;
            const page={setRequestInterception:async()=>{},on:()=>{},goto:async()=>{},
              cookies:async()=>commitError?[{name:'sessionid',value:'synthetic-secret',domain:'.douyin.com'}]:[]};
            const browser={newPage:async()=>page,isConnected:()=>true,close:async()=>{closed=true;}};
            const helper={prepare:async()=>path.resolve('private'),cleanup:async()=>{cleaned=true;},
              commit:async()=>{saved=true;throw Error('synthetic-secret');}};
            let message='';
            try { await m.runLogin({puppeteer:{launch:async()=>browser},helper,
              now:()=>clock,sleep:async ms=>{clock+=ms;},timeoutMs:3,pollMs:1}); }
            catch(e){message=e.message;}
            return {closed,cleaned,saved,generic:message==='Login did not complete.'};
          }
          process.stdout.write(JSON.stringify({timeout:await trial(false),failure:await trial(true)}));
        })().catch(()=>process.exit(1));'''
        self.assertEqual(self.run_js(code), {
            "timeout":{"closed":True,"cleaned":True,"saved":False,"generic":True},
            "failure":{"closed":True,"cleaned":True,"saved":True,"generic":True},
        })

    def test_ths_writer_uses_stdin_without_echoing_cookie(self):
        code = r'''const m=require(process.argv[1].replace('setup_douyin_login.cjs','refresh_ths_cookie.cjs'));
        let command=[], input='', shell;
        m.saveCookiePrivately('synthetic-secret',{env:{LOCAL_MONITOR_PYTHON_PATH:'fake-python'},
          spawn:(exe,args,opts)=>{command=[exe,...args];input=opts.input;shell=opts.shell;
            return {status:0,stdout:'{"ok":true}'};}});
        process.stdout.write(JSON.stringify({passed:JSON.parse(input).value==='synthetic-secret',
          secretInCommand:command.join(' ').includes('synthetic-secret'),
          shell:Boolean(shell),helper:command.at(-1)==='commit_ths'}));'''
        self.assertEqual(self.run_js(code), {"passed":True,"secretInCommand":False,"shell":False,"helper":True})

    def test_douyin_helper_uses_stdin_without_echoing_cookie(self):
        code = r'''const m=require(process.argv[1]);
        (async()=>{
          let command=[],input='',shell;
          const h=m.createHelper({python:'fake-python',stateEnv:{},spawn:(exe,args,opts)=>{
            command=[exe,...args];input=opts.input;shell=opts.shell;
            return {status:0,stdout:'{"ok":true}'};}});
          await h.commit('/synthetic/private',[{name:'sessionid',value:'synthetic-secret',domain:'.douyin.com'}]);
          process.stdout.write(JSON.stringify({passed:JSON.parse(input).cookies[0].value==='synthetic-secret',
            secretInCommand:command.join(' ').includes('synthetic-secret'),
            shell:Boolean(shell),helper:command.at(-1)==='commit'}));
        })().catch(()=>process.exit(1));'''
        self.assertEqual(self.run_js(code), {"passed":True,"secretInCommand":False,"shell":False,"helper":True})

    def test_cleanup_failure_is_reported_even_if_login_was_saved(self):
        code = r'''const m=require(process.argv[1]),path=require('path');
        (async()=>{
          const page={setRequestInterception:async()=>{},on:()=>{},goto:async()=>{},
            cookies:async()=>[{name:'sessionid',value:'synthetic-secret',domain:'.douyin.com'}]};
          const browser={newPage:async()=>page,isConnected:()=>true,close:async()=>{}};
          const helper={prepare:async()=>path.resolve('private'),commit:async()=>{},cleanup:async()=>{throw Error('synthetic-secret');}};
          const result=await m.runLogin({puppeteer:{launch:async()=>browser},helper,timeoutMs:1000,pollMs:1});
          process.stdout.write(JSON.stringify(result));
        })().catch(()=>process.exit(1));'''
        self.assertEqual(self.run_js(code), {"ok":True,"cleanup_ok":False})

    def test_navigation_timeout_continues_only_on_official_page(self):
        code = r'''const m=require(process.argv[1]),path=require('path');
        (async()=>{
          async function trial(current){
            let closed=false,cleaned=false,committed=false;
            const e=Error('synthetic-secret');e.name='TimeoutError';
            const page={setRequestInterception:async()=>{},on:()=>{},goto:async()=>{throw e;},
              url:()=>current,cookies:async()=>[{name:'sessionid',value:'synthetic-secret',domain:'.douyin.com'}]};
            const browser={newPage:async()=>page,isConnected:()=>true,close:async()=>{closed=true;}};
            const helper={prepare:async()=>path.resolve('private'),cleanup:async()=>{cleaned=true;},
              commit:async()=>{committed=true;}};
            let stage='',kind='',ok=false;
            try{ok=(await m.runLogin({puppeteer:{launch:async()=>browser},helper,timeoutMs:1000,pollMs:1})).ok;}
            catch(err){stage=err.stage;kind=err.kind;}
            return {ok,stage,kind,closed,cleaned,committed};
          }
          process.stdout.write(JSON.stringify({official:await trial('https://www.douyin.com/'),
            blank:await trial('about:blank'),evil:await trial('https://www.douyin.com.evil.invalid/')}));
        })().catch(()=>process.exit(1));'''
        result = self.run_js(code)
        self.assertEqual(result["official"], {"ok":True,"stage":"","kind":"","closed":True,
                                              "cleaned":True,"committed":True})
        expected = {"ok":False,"stage":"navigation","kind":"TimeoutError","closed":True,
                    "cleaned":True,"committed":False}
        self.assertEqual(result["blank"], expected)
        self.assertEqual(result["evil"], expected)

    def test_real_cli_reports_only_safe_navigation_stage_and_cleans_up(self):
        with tempfile.TemporaryDirectory(prefix="login-cli-test-") as tmp:
            root=Path(tmp)
            for name in ("setup_douyin_login.cjs","refresh_ths_cookie.cjs",
                         "secure_cookie_storage.py","setup_support.py","platform_support.py"):
                shutil.copyfile(ROOT/name, root/name)
            state=root/"state";state.mkdir(mode=0o700)
            from secure_cookie_storage import prepare_private_directory
            prepare_private_directory(state)
            old=state/"douyin_cookie.txt";old.write_text("synthetic-existing",encoding="utf-8")
            module=root/"node_modules/puppeteer-core";module.mkdir(parents=True)
            (module/"package.json").write_text(json.dumps({"version":"23.11.1","main":"index.js"}))
            (module/"index.js").write_text('''module.exports={launch:async()=>({
              close:async()=>{}, isConnected:()=>true, newPage:async()=>({
                setRequestInterception:async()=>{},on:()=>{},url:()=>"about:blank",
                goto:async()=>{const e=Error("synthetic-secret");e.name="TimeoutError";throw e;},
                cookies:async()=>[]})})};''',encoding="utf-8")
            browser=root/"synthetic-browser";browser.write_text("not a real browser");browser.chmod(0o700)
            env={"HOME":tmp,"PATH":os.environ.get("PATH","/usr/bin:/bin"),
                 "LOCAL_CONTENT_MONITOR_STATE_DIR":str(state),
                 "LOCAL_MONITOR_PYTHON_PATH":sys.executable,"LOCAL_MONITOR_CHROME_PATH":str(browser),
                 "PYTHONDONTWRITEBYTECODE":"1"}
            for key in ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT"):
                if key in os.environ:
                    env[key] = os.environ[key]
            result=subprocess.run([NODE,str(root/"setup_douyin_login.cjs")],cwd=root,env=env,
                                  capture_output=True,text=True,timeout=90 if sys.platform == 'win32' else 10)
            self.assertNotEqual(result.returncode,0)
            self.assertNotIn("synthetic-secret",result.stdout+result.stderr)
            line=next(line for line in result.stderr.splitlines() if line.startswith("YEREN_LOGIN_STATUS "))
            self.assertEqual(json.loads(line.removeprefix("YEREN_LOGIN_STATUS ")),
                             {"stage":"navigation","kind":"TimeoutError","cleanup_failed":False})
            self.assertEqual(old.read_text(encoding="utf-8"),"synthetic-existing")
            self.assertEqual(list(state.glob(".douyin-login-*")),[])


if __name__ == "__main__":
    unittest.main()
