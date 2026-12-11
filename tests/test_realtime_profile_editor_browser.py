"""Optional Chromium regression test for the audio profile editor."""
import json
import shutil
from pathlib import Path
import pytest


def test_realtime_profile_save_feedback():
    playwright = pytest.importorskip("playwright.sync_api")
    chromium = shutil.which("chromium") or shutil.which("chromium-browser")
    if not chromium:
        pytest.skip("Chromium is not installed")
    html = (Path(__file__).resolve().parents[1] / "admin.html").read_text()
    profile = dict(id="test-rt", stt="stt", llm="llm", tts="tts", voice="voice",
                   vision_enabled=True, vision_image_mib=5, vision_max_images=32,
                   vision_total_mib=32)
    state = dict(csrf="test", backends=[], models=[], keys=[], metrics=[], voices=[],
                 realtime=[profile], mcp_servers=[], builtin_tools=[], yomi_profiles=[])
    stub = """<script>
    window.posts=[]; window.fail=true;
    window.fetch=async (url,opts)=>{
      if(url.endsWith('/setup-status'))return {ok:true,json:async()=>({needs_setup:false})};
      if(url.endsWith('/state'))return {ok:true,json:async()=>(STATE)};
      if(url.endsWith('/audio-profiles/realtime')){
        posts.push(JSON.parse(opts.body));
        return {ok:!fail,json:async()=>fail?{detail:'Default voice required'}:{ok:true}};
      }
      return {ok:true,json:async()=>({})};
    };
    </script>""".replace("STATE", json.dumps(state))
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium, args=["--no-sandbox"])
        try:
            page = browser.new_page()
            page.set_content(html.replace("<head>", "<head>" + stub, 1))
            page.wait_for_function('typeof state !== "undefined" && state !== null')
            page.evaluate("switchTab('realtime'); audioEditor('realtime',state.realtime[0])")
            form = page.locator('#rt-editor form')
            save = form.locator('button[type=submit]')
            feedback = form.locator('[role=status]')
            number = form.locator('input[type=number]').first
            number.fill('99')
            save.click()
            assert page.evaluate('posts.length') == 0
            assert feedback.inner_text()
            number.fill('5')
            save.click()
            page.wait_for_function("document.querySelector('#rt-editor [role=status]').textContent.includes('Default voice required')")
            assert page.evaluate('posts.length') == 1
            assert save.is_enabled()
            page.evaluate('fail=false')
            save.click()
            page.wait_for_function("!document.querySelector('#rt-editor form')")
            assert page.evaluate('posts.length') == 2
            assert page.evaluate('posts.at(-1).vision_image_mib') == 5
        finally:
            browser.close()
