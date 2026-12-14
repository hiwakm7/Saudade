"""Kodlås för terminalen, rapporterna och databasen på grenen data-state.

Är miljövariabeln SAUDADE_KOD satt krypteras allt som sparas på data-state:
  * index.html och reports/*.html → en låst sida som frågar efter koden och dekrypterar i webbläsaren
    (Web Crypto: PBKDF2-SHA256 → AES-256-GCM, innehållet gzippat före krypteringen).
  * databasen → state/agents.db.enc.NNN (samma nyckel).
Saltet och antalet iterationer står öppet i state/lock.json (de är inte hemliga). Utan rätt kod går
innehållet inte att läsa – inte heller via källkoden eller repot.

Koden skrivs ALDRIG i en fil. Byter du kod måste den gamla finnas kvar under bytet (SAUDADE_KOD_GAMMAL),
annars går den sparade databasen inte att öppna.
"""
from __future__ import annotations

import base64
import gzip
import json
import os
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

ENV, ENV_OLD = "SAUDADE_KOD", "SAUDADE_KOD_GAMMAL"
ITERATIONS = 600_000
MARK = 'id="saudade-lock"'
MIN_LEN = 10


class LockError(RuntimeError):
    """Databasen är låst och koden saknas eller är fel – körningen ska stoppa, inte börja om."""


def code(old: bool = False) -> str | None:
    v = os.environ.get(ENV_OLD if old else ENV, "").strip()
    return v or None


def b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def unb64(s: str) -> bytes:
    return base64.b64decode(s)


def new_params() -> dict:
    return {"v": 1, "salt": b64(secrets.token_bytes(16)), "iter": ITERATIONS}


class Lock:
    def __init__(self, passcode: str, params: dict):
        self.params = params
        kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=unb64(params["salt"]),
                         iterations=int(params["iter"]))
        self.key = kdf.derive(passcode.encode("utf-8"))
        self.aes = AESGCM(self.key)

    def encrypt(self, data: bytes) -> bytes:
        iv = secrets.token_bytes(12)
        return iv + self.aes.encrypt(iv, data, None)

    def decrypt(self, blob: bytes) -> bytes:
        try:
            return self.aes.decrypt(blob[:12], blob[12:], None)
        except InvalidTag as e:
            raise LockError("Fel kod: databasen på data-state går inte att låsa upp med SAUDADE_KOD") from e

    # ------------------------------------------------------------ sidor
    def lock_html(self, html: str, title: str = "Saudade") -> str:
        blob = self.encrypt(gzip.compress(html.encode("utf-8"), compresslevel=9))
        payload = json.dumps({"salt": self.params["salt"], "iter": int(self.params["iter"]),
                              "iv": b64(blob[:12]), "ct": b64(blob[12:])})
        return PAGE.replace("__TITLE__", title).replace("__PAYLOAD__", payload)

    def unlock_html(self, page: str) -> str:
        """Samma steg som webbläsaren gör (används av testerna)."""
        a = page.index(MARK)
        a = page.index(">", a) + 1
        d = json.loads(page[a:page.index("</script>", a)])
        return gzip.decompress(self.decrypt(unb64(d["iv"]) + unb64(d["ct"]))).decode("utf-8")


def is_locked(html: str) -> bool:
    return MARK in html[:20000]


PAGE = """<!DOCTYPE html>
<html lang="sv"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>__TITLE__</title>
<style>
html,body{margin:0;height:100%;background:#0B1120;color:#E2E8F0;font:15px/1.5 Inter,system-ui,-apple-system,"Segoe UI",sans-serif}
main{min-height:100%;display:flex;align-items:center;justify-content:center;padding:24px;box-sizing:border-box}
form{width:100%;max-width:340px;display:flex;flex-direction:column;gap:14px}
.logo{letter-spacing:.42em;font-weight:500;font-size:22px;text-align:center;margin-bottom:10px}
input[type=password]{background:#111A2E;border:1px solid #1E293B;border-radius:10px;color:#E2E8F0;padding:12px 14px;font-size:16px;outline:none}
input[type=password]:focus{border-color:#22D3EE}
label{display:flex;gap:8px;align-items:center;color:#94A3B8;font-size:13px}
button{background:#22D3EE;color:#0B1120;border:0;border-radius:10px;padding:12px;font-weight:600;font-size:15px;cursor:pointer}
button:disabled{opacity:.6;cursor:wait}
#e{min-height:20px;margin:0;color:#F87171;font-size:13px;text-align:center}
</style></head><body><main>
<form id="f" autocomplete="on"><div class="logo">SAUDADE</div>
<input id="k" type="password" placeholder="Kod" autocomplete="current-password" required autofocus>
<label><input type="checkbox" id="m"> Kom ihåg den här enheten</label>
<button id="b" type="submit">Öppna</button><p id="e"></p></form></main>
<script type="application/json" id="saudade-lock">__PAYLOAD__</script>
<script>
(async()=>{
  const L=JSON.parse(document.getElementById("saudade-lock").textContent);
  const bin=s=>Uint8Array.from(atob(s),c=>c.charCodeAt(0));
  const txt=u=>btoa(String.fromCharCode(...u));
  const KEY="saudade:nyckel:"+L.salt, $=id=>document.getElementById(id);
  if(!(window.crypto&&crypto.subtle&&window.DecompressionStream)){$("e").textContent="Webbläsaren saknar stöd för kryptering – använd en nyare webbläsare.";return}
  async function show(raw){
    const key=await crypto.subtle.importKey("raw",raw,"AES-GCM",false,["decrypt"]);
    const pt=await crypto.subtle.decrypt({name:"AES-GCM",iv:bin(L.iv)},key,bin(L.ct));
    const html=await new Response(new Blob([pt]).stream().pipeThrough(new DecompressionStream("gzip"))).text();
    document.open();document.write(html);document.close();
  }
  const get=k=>{try{return localStorage.getItem(k)||sessionStorage.getItem(k)}catch(e){return null}};
  const saved=get(KEY);
  if(saved){try{await show(bin(saved));return}catch(e){try{localStorage.removeItem(KEY);sessionStorage.removeItem(KEY)}catch(_){}}}
  $("f").addEventListener("submit",async ev=>{
    ev.preventDefault();$("b").disabled=true;$("e").textContent="";
    try{
      const base=await crypto.subtle.importKey("raw",new TextEncoder().encode($("k").value.trim()),"PBKDF2",false,["deriveBits"]);
      const raw=new Uint8Array(await crypto.subtle.deriveBits({name:"PBKDF2",hash:"SHA-256",salt:bin(L.salt),iterations:L.iter},base,256));
      await crypto.subtle.decrypt({name:"AES-GCM",iv:bin(L.iv)},await crypto.subtle.importKey("raw",raw,"AES-GCM",false,["decrypt"]),bin(L.ct));
      try{sessionStorage.setItem(KEY,txt(raw));if($("m").checked)localStorage.setItem(KEY,txt(raw))}catch(e){}
      await show(raw);
    }catch(e){$("e").textContent="Fel kod.";$("b").disabled=false;$("k").select()}
  });
})();
</script></body></html>
"""
