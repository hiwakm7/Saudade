"""Kodlås med behörighetsnivåer för terminalen, rapporterna och databasen på grenen data-state.

Nivåer (koderna sätts som miljövariabler i molnmiljön, aldrig i en fil):
  3  SAUDADE_KOD             allt (alla sidor, alla rapporter) – krävs för att låset ska slås på
  2  SAUDADE_KOD_RAPPORTER   Översikt + de veckovisa rapporterna (sammanfattning och omfattande veckoanalys)
  1  SAUDADE_KOD_OVERSIKT    bara Översikt

Varje nivå får en EGEN version av terminalen med bara sin data. Versionerna krypteras var för sig
(AES-256-GCM med en slumpad innehållsnyckel), och innehållsnyckeln krypteras med nyckeln för varje nivå
som får se den (nyckeln härleds ur koden med PBKDF2-SHA256). En lägre kod kan alltså inte läsa mer –
inte heller via källkoden. Databasen krypteras bara med nivå 3.

Saltet och antalet iterationer står öppet i state/lock.json (de är inte hemliga).
Byte av huvudkoden: lägg den gamla i SAUDADE_KOD_GAMMAL under en körning.
"""
from __future__ import annotations

import base64
import gzip
import json
import os
import secrets
import unicodedata

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

ENV = "SAUDADE_KOD"
ENV_OLD = "SAUDADE_KOD_GAMMAL"
LEVEL_ENV = {3: "SAUDADE_KOD", 2: "SAUDADE_KOD_RAPPORTER", 1: "SAUDADE_KOD_OVERSIKT"}
LEVEL_NAME = {3: "allt", 2: "Översikt + veckorapporter", 1: "bara Översikt"}
ITERATIONS = 600_000
MARK = 'id="saudade-lock"'
MIN_LEN = 10


class LockError(RuntimeError):
    """Databasen är låst och koden saknas eller är fel – körningen ska stoppa, inte börja om."""


def normalize(v: str | None) -> str:
    """Samma tolkning som sidan: utan mellanslag i kanterna, utan omslutande citattecken, Unicode NFC
    (å/ä/ö kodas lika oavsett enhet)."""
    v = unicodedata.normalize("NFC", (v or "").strip())
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = unicodedata.normalize("NFC", v[1:-1].strip())
    return v


def code(old: bool = False) -> str | None:
    v = normalize(os.environ.get(ENV_OLD if old else ENV))
    return v or None


def code_variants(old: bool = False) -> list[str]:
    """Koden som den tolkas nu och som den stod i miljön (äldre lås kan ha gjorts med den otolkade)."""
    raw = os.environ.get(ENV_OLD if old else ENV, "").strip()
    return list(dict.fromkeys(v for v in (normalize(raw), raw) if v))


def level_codes() -> dict[int, str]:
    """Koderna per nivå. Lägre nivåer gäller bara när huvudkoden finns; en kod som redan används
    av en högre nivå hoppas över (samma kod kan inte ge två behörigheter)."""
    out: dict[int, str] = {}
    for lvl in (3, 2, 1):
        c = normalize(os.environ.get(LEVEL_ENV[lvl]))
        if c and c not in out.values():
            out[lvl] = c
    return out if 3 in out else {}


def b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def unb64(s: str) -> bytes:
    return base64.b64decode(s)


def new_params() -> dict:
    return {"v": 1, "salt": b64(secrets.token_bytes(16)), "iter": ITERATIONS}


def _derive(passcode: str, params: dict) -> bytes:
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=unb64(params["salt"]),
                     iterations=int(params["iter"]))
    return kdf.derive(passcode.encode("utf-8"))


def _enc(key: bytes, data: bytes) -> tuple[bytes, bytes]:
    iv = secrets.token_bytes(12)
    return iv, AESGCM(key).encrypt(iv, data, None)


class Keyring:
    """Nycklar per nivå (härledda ur koderna med samma salt)."""

    def __init__(self, codes: dict[int, str], params: dict):
        if 3 not in codes:
            raise ValueError("Huvudkoden (nivå 3) krävs")
        self.params = params
        self.keys = {lvl: _derive(c, params) for lvl, c in codes.items()}

    @property
    def key(self) -> bytes:
        return self.keys[3]

    # ------------------------------------------------------------ databasen (bara nivå 3)
    def encrypt(self, data: bytes) -> bytes:
        iv, ct = _enc(self.key, data)
        return iv + ct

    def decrypt(self, blob: bytes) -> bytes:
        try:
            return AESGCM(self.key).decrypt(blob[:12], blob[12:], None)
        except InvalidTag as e:
            raise LockError("Fel kod: databasen på data-state går inte att låsa upp med SAUDADE_KOD") from e

    # ------------------------------------------------------------ sidor
    def lock_html(self, contents: list[tuple[str, list[int]]], title: str = "Saudade") -> str:
        """contents: [(html, [nivåer som får öppna den])]. Nivåer utan kod hoppas över."""
        parts = []
        for html, levels in contents:
            levels = [lv for lv in levels if lv in self.keys]
            if not levels:
                continue
            cek = secrets.token_bytes(32)
            iv, ct = _enc(cek, gzip.compress(html.encode("utf-8"), compresslevel=9))
            wrapped = []
            for lv in levels:
                kiv, w = _enc(self.keys[lv], cek)
                wrapped.append({"iv": b64(kiv), "w": b64(w)})
            parts.append({"iv": b64(iv), "ct": b64(ct), "k": wrapped})
        payload = json.dumps({"v": 2, "salt": self.params["salt"], "iter": int(self.params["iter"]), "p": parts})
        return PAGE.replace("__TITLE__", title).replace("__PAYLOAD__", payload)

    def unlock_html(self, page: str) -> tuple[str, int]:
        """(html, nivå) – samma steg som webbläsaren (används vid omlåsning och av testerna)."""
        d = read_payload(page)
        if d.get("v", 1) == 1:                      # första versionen: en del, bara huvudnyckeln
            html = gzip.decompress(self.decrypt(unb64(d["iv"]) + unb64(d["ct"]))).decode("utf-8")
            return html, 3
        for lvl in sorted(self.keys, reverse=True):
            for p in d["p"]:
                for k in p["k"]:
                    try:
                        cek = AESGCM(self.keys[lvl]).decrypt(unb64(k["iv"]), unb64(k["w"]), None)
                        pt = AESGCM(cek).decrypt(unb64(p["iv"]), unb64(p["ct"]), None)
                        return gzip.decompress(pt).decode("utf-8"), lvl
                    except InvalidTag:
                        continue
        raise LockError("Ingen av koderna öppnar sidan")


Lock = Keyring        # bakåtkompatibelt namn


def read_payload(page: str) -> dict:
    a = page.index(MARK)
    a = page.index(">", a) + 1
    return json.loads(page[a:page.index("</script>", a)])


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
  const norm=v=>{v=String(v||"").trim().normalize("NFC");if(v.length>=2&&v[0]==v[v.length-1]&&String.fromCharCode(34,39).includes(v[0]))v=v.slice(1,-1).trim().normalize("NFC");return v};
  const S={get:k=>{try{return localStorage.getItem(k)||sessionStorage.getItem(k)}catch(e){return null}},
           del:k=>{try{localStorage.removeItem(k);sessionStorage.removeItem(k)}catch(e){}}};
  if(/[?&]logga-ut\\b/.test(location.search)){S.del(KEY);$("e").textContent="Du är utloggad på den här enheten."}
  if(!(window.crypto&&crypto.subtle&&window.DecompressionStream)){$("e").textContent="Webbläsaren saknar stöd för kryptering – använd en nyare webbläsare.";return}
  const aes=raw=>crypto.subtle.importKey("raw",raw,"AES-GCM",false,["decrypt"]);
  const dec=(key,iv,ct)=>crypto.subtle.decrypt({name:"AES-GCM",iv:bin(iv)},key,bin(ct));
  async function open(raw){                      /* innehållet nivån får se, eller null */
    const lk=await aes(raw);
    for(const p of L.p||[])for(const k of p.k){
      try{const cek=await dec(lk,k.iv,k.w);return await dec(await aes(new Uint8Array(cek)),p.iv,p.ct)}catch(e){}}
    return null}
  async function show(pt){
    const html=await new Response(new Blob([pt]).stream().pipeThrough(new DecompressionStream("gzip"))).text();
    document.open();document.write(html);document.close()}
  const saved=S.get(KEY);
  if(saved&&!/[?&]logga-ut\\b/.test(location.search)){
    const pt=await open(bin(saved)).catch(()=>null);
    if(pt){await show(pt);return}
    $("e").textContent="Din kod ger inte tillgång till den här sidan. Ange en kod med högre behörighet."}
  $("f").addEventListener("submit",async ev=>{
    ev.preventDefault();$("b").disabled=true;$("e").textContent="";
    try{
      const base=await crypto.subtle.importKey("raw",new TextEncoder().encode(norm($("k").value)),"PBKDF2",false,["deriveBits"]);
      const raw=new Uint8Array(await crypto.subtle.deriveBits({name:"PBKDF2",hash:"SHA-256",salt:bin(L.salt),iterations:L.iter},base,256));
      const pt=await open(raw);
      if(!pt)throw new Error("fel");
      try{sessionStorage.setItem(KEY,txt(raw));if($("m").checked)localStorage.setItem(KEY,txt(raw))}catch(e){}
      await show(pt);
    }catch(e){$("e").textContent="Fel kod, eller koden ger inte tillgång till den här sidan.";$("b").disabled=false;$("k").select()}
  });
})();
</script></body></html>
"""
