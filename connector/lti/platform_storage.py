"""OIDC ``state`` through Canvas's platform storage, for launches whose state
cookie the browser blocks (Safari blocks every third-party cookie inside
Canvas's iframes).

Canvas signals support with an ``lti_storage_target`` parameter on the login
and launch requests. The tool then stores the state with ``lti.put_data``
before it leaves for Canvas's authorize endpoint, and reads it back with
``lti.get_data`` when the launch arrives (Instructure: "LTI Launch Overview"
and "Using window.postMessage in LTI Tools"). Messages go to
``window.parent.frames[lti_storage_target]`` with the OIDC authorize origin as
the target origin; when that frame does not answer in time (in the Rich
Content Editor it may be missing), to ``window.parent`` with ``"*"``.

The cookie stays the first check: it works in every top-level launch and in
browsers that allow it in iframes. These pages are the fallback.
"""

from __future__ import annotations

from fastapi.responses import HTMLResponse

from ..origins import frame_ancestors
from .html import esc, new_nonce, page, script_json

_HELPER = """
(function(){
var cfg=JSON.parse(document.getElementById("lti-storage").textContent);
function newId(){if(window.crypto&&crypto.randomUUID){return crypto.randomUUID();}
return String(Date.now())+Math.random().toString(16).slice(2);}
function allowed(origin){if(origin===cfg.origin){return true;}
for(var i=0;i<cfg.parents.length;i++){var p=cfg.parents[i];
if(p.indexOf("https://*.")===0){var suffix=p.slice(9);
if(origin.indexOf("https://")===0&&origin.length>8+suffix.length&&origin.slice(-suffix.length)===suffix){return true;}}
else if(origin===p){return true;}}
return false;}
function ask(win,targetOrigin,message,ms){return new Promise(function(resolve,reject){var timer;
function done(){clearTimeout(timer);window.removeEventListener("message",onMessage);}
function onMessage(event){var data=event.data;
if(typeof data==="string"){try{data=JSON.parse(data);}catch(e){return;}}
if(!data||typeof data!=="object"||data.message_id!==message.message_id){return;}
if(data.subject!==message.subject+".response"){return;}
if(!allowed(event.origin)){return;}
done();if(data.error){reject(data.error);}else{resolve(data);}}
window.addEventListener("message",onMessage);
timer=setTimeout(function(){done();reject(new Error("timeout"));},ms);
try{win.postMessage(message,targetOrigin);}catch(e){done();reject(e);}});}
function storageFrame(){if(cfg.target==="_parent"){return window.parent;}
try{return window.parent.frames[cfg.target]||null;}catch(e){return null;}}
function send(subject,fields){function message(){var m={subject:subject,message_id:newId()};
for(var k in fields){if(Object.prototype.hasOwnProperty.call(fields,k)){m[k]=fields[k];}}return m;}
var frame=storageFrame();
var first=frame?ask(frame,cfg.origin,message(),2000):Promise.reject(new Error("no frame"));
return first.catch(function(){return ask(window.parent,"*",message(),2000);});}
window.__ltiStorage={send:send,framed:window.parent!==window};
})();
"""

_LOGIN = """
(function(){
var login=JSON.parse(document.getElementById("lti-login").textContent);
function go(){window.location.replace(login.auth_url);}
var s=window.__ltiStorage;
if(!s.framed){go();return;}
s.send("lti.put_data",{key:login.key,value:login.value}).then(go,go);
})();
"""

_CHECK = """
(function(){
var check=JSON.parse(document.getElementById("lti-check").textContent);
var s=window.__ltiStorage;
function fail(){document.getElementById("status").hidden=true;
document.getElementById("failed").hidden=false;}
if(!s.framed){fail();return;}
s.send("lti.get_data",{key:check.key}).then(function(data){
if(data&&data.value===check.value){document.getElementById("verified").submit();}else{fail();}
},fail);
})();
"""


def storage_key(state: str) -> str:
    return f"state_{state}"


def _storage_config(target: str, oidc_origin: str) -> str:
    parents = [*frame_ancestors(), "https://*.canvaslms.com"]
    return script_json({"target": target, "origin": oidc_origin, "parents": parents})


def login_page(*, auth_url: str, state: str, target: str, oidc_origin: str) -> HTMLResponse:
    """Store the state in Canvas, then continue to its authorize endpoint.

    In a top-level window there is no parent to store anything in, so the
    page goes straight on and the state cookie does the work.
    """
    nonce = new_nonce()
    body = (
        "<main>"
        "<h1>Connecting to Canvas</h1>"
        '<p class="lede" role="status">One moment&hellip;</p>'
        f'<noscript><p><a href="{esc(auth_url)}">Continue to Canvas</a></p></noscript>'
        "</main>"
        f'<script type="application/json" id="lti-storage">{_storage_config(target, oidc_origin)}</script>'
        '<script type="application/json" id="lti-login">'
        f'{script_json({"auth_url": auth_url, "key": storage_key(state), "value": state})}'
        "</script>"
    )
    return page("Connecting to Canvas", body, nonce=nonce, script=_HELPER + _LOGIN)


def check_page(*, token: str, state: str, target: str, oidc_origin: str) -> HTMLResponse:
    """Read the state back from Canvas; on a match, finish the launch."""
    nonce = new_nonce()
    body = (
        "<main>"
        "<h1>Confirming this launch</h1>"
        '<p id="status" class="lede" role="status">Checking with Canvas&hellip;</p>'
        '<div id="failed" class="alert" role="alert" hidden>'
        "<p><strong>Canvas couldn&rsquo;t confirm this launch in this browser.</strong></p>"
        "<p>Close this window and open the tool again from Canvas. If it keeps happening, "
        "allow cookies for this site or try another browser.</p>"
        "</div>"
        '<form id="verified" method="post" action="/lti/launch/verified">'
        f'<input type="hidden" name="token" value="{esc(token)}">'
        "</form>"
        "</main>"
        f'<script type="application/json" id="lti-storage">{_storage_config(target, oidc_origin)}</script>'
        '<script type="application/json" id="lti-check">'
        f'{script_json({"key": storage_key(state), "value": state})}'
        "</script>"
    )
    return page("Confirming launch", body, nonce=nonce, script=_HELPER + _CHECK)
