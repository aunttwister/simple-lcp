function esc(s){return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')}

const escC = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

// ── per-tab init ───────────────────────────────────────────────────────────
// A block registers its own start-up work instead of calling it at parse time: only
// ONE tab's markup is emitted, so an unguarded `loadProviderHealth()` anywhere else
// would poll an element that is not in the document and fail silently on every read.
function $t(fn){ try { fn(); } catch (e) { if (window.console) console.error('providers init:', e); } }
// ── per-provider Google sign-in (gemini subscriptions) ─────────────────────
// The sign-in belongs to a PROVIDER, not the deployment: that is what lets a
// second Gemini subscription exist with its own Google account. Every call is
// addressed by provider name, so two sign-ins never cross.
function _provIsSubscription(){
  var t=document.getElementById('provType');
  var v=(t&&(t.value||'').toLowerCase())||'';
  return v==='gemini'||v==='chatgpt';
}
function _provVendorWord(){
  // Human word for the account a subscription provider signs in with.
  var t=document.getElementById('provType');
  var v=(t&&(t.value||'').toLowerCase())||'';
  return v==='chatgpt'?'ChatGPT':'Google';
}
function _provTypeSummary(){
  // Say which credential model the selected Type uses, in one sentence, at the
  // top of the form. Without it a subscription looks like a broken HTTP provider
  // (two fields greyed, no URL) and an API-key Gemini looks identical to it.
  var el=document.getElementById('provTypeSummary');
  if(!el) return;
  var t=(document.getElementById('provType')||{}).value||'';
  var txt={
    gemini:'Subscription — signs in a Google account through the <code>agy</code> binary over stdio. No URL, no key; each provider holds its own account.',
    gemini_api:'API key — Google AI Studio key over HTTP at <code>generativelanguage.googleapis.com</code>. Needs a key and a base URL; no Google sign-in.',
    chatgpt:'Subscription — signs in a ChatGPT account through the <code>codex</code> binary (<code>codex exec</code>). No URL, no key; each provider holds its own sign-in.',
    anthropic:'API key — Anthropic Messages API. Needs a key and a base URL.',
    commandcode:'API key — CommandCode account. Needs a key; the base URL is preset.',
    opencode:'API key — OpenCode account. Needs a key; the base URL is preset.',
    deepseek:'API key — DeepSeek platform account. Needs a key and a base URL.',
    local:'Self-hosted — a llama.cpp/OpenAI-compatible server on your network. Needs a base URL; the key is usually blank.'
  }[t];
  el.innerHTML=txt||'Pick a Type: it decides the credential model (sign-in vs API key), the wire, and which Usage panel serves this provider.';
}
function refreshProviderIdentity(){
  var box=document.getElementById('provIdentity');
  if(!box) return;
  var name=document.getElementById('provName').value.trim();
  _provTypeSummary();
  if(_codexPollTimer){clearTimeout(_codexPollTimer);_codexPollTimer=null}
  if(typeof _provIdentityCopy==='function')_provIdentityCopy();
  if(!_provIsSubscription()){
    box.style.display='none';
    var _u=document.getElementById('provUrl');
    if(_u){_u.disabled=false;_u.placeholder='https://api.openai.com/v1'}
    var _k=document.getElementById('provKeyVal');
    if(_k){_k.disabled=false;_k.placeholder='sk-…'}
    return;
  }
  // The field is closed as soon as the TYPE says subscription — including on ADD,
  // before Save. It used to be closed only while editing an existing row, so
  // adding a second subscription offered an editable URL again: the exact field
  // whose leftover value sent the probe to an HTTP endpoint (found on prod).
  var _urlNew=document.getElementById('provUrl');
  if(_urlNew){_urlNew.value='';_urlNew.disabled=true;_urlNew.placeholder='not used — this provider has no HTTP endpoint'}
  // The KEY is meaningless for a subscription too (the credential is a Google
  // account in the provider's own HOME). Leaving it editable invited the
  // operator to type an AI Studio key into a row that will never read it —
  // use the gemini-api type for that.
  var _keyNew=document.getElementById('provKeyVal');
  if(_keyNew){_keyNew.value='';_keyNew.disabled=true;_keyNew.placeholder='not used — a subscription signs in with a Google account';if(_provVendorWord()!=='Google')_keyNew.placeholder='not used — a subscription signs in with a '+_provVendorWord()+' account';}
  if(!_editingProvider||!_editingProvider.length){
    // No row yet, so there is nothing to sign in. Say so instead of a silent
    // empty panel: the sign-in lives in the provider's own directory and that
    // directory is created by Save.
    box.style.display='';
    var _st=document.getElementById('provIdentityState');
    if(_st){_st.textContent='save first';_st.className='sc-pill'}
    var _bd=document.getElementById('provIdentityStatus');
    if(_bd){_bd.textContent='Sign-in is per subscription. Save this provider, then Edit it to sign in its own '+_provVendorWord()+' account.'}
    var _lg=document.getElementById('provIdentityLogin');
    if(_lg&&_lg.style)_lg.style.display='none';
    return;
  }
  box.style.display='';
  // A subscription has no HTTP endpoint: the field is disabled and cleared, so
  // "missing api_base" cannot lure anyone into typing a URL (the operator did
  // exactly that, and the URL then produced a bogus 401 "Authentication
  // failed" instead of using the Google sign-in).
  var _url=document.getElementById('provUrl');
  if(_url){_url.value='';_url.disabled=true;_url.placeholder='not used — this provider has no HTTP endpoint'}
  var st=document.getElementById('provIdentityState');
  st.textContent='checking…'; st.className='sc-pill';
  api('GET','/api/providers/'+encodeURIComponent(name)+'/identity').then(function(d){
    if(d.error){st.textContent='error';st.className='sc-pill';document.getElementById('provIdentityStatus').textContent=d.error;return}
    var signed=!!d.signed_in, inst=d.tools&&d.tools.installed;
    st.textContent=signed?'signed in':(inst?'not signed in':'binary missing');
    st.className='sc-pill'+(signed?' on':'');
    // A card that says "signed in" while still offering "Sign in with Google"
    // reads as if the sign-in had not taken — the operator hit exactly that on a
    // provider that WAS signed in. The primary action is therefore driven by the
    // sign-in state: signed in offers Sign OUT, not sign-in again.
    var btn=document.getElementById('provIdentityStart');
    if(btn){btn.textContent=signed?'Sign out':'Sign in with Google';
            if(_provVendorWord()!=='Google'){btn.textContent=signed?'Sign out':('Sign in with '+_provVendorWord());}
            btn.setAttribute('data-mode',signed?'out':'in');}
    var cancelBtn=document.getElementById('provIdentityCancel');
    if(cancelBtn){cancelBtn.style.display='none'}
    var bits=[];
    if(signed) bits.push("this provider's own "+_provVendorWord()+" account");
    var _tool=(_provVendorWord()==='ChatGPT')?'codex':'agy';
    if(d.tools) bits.push(d.tools.installed?(_tool+' '+(d.tools.version||'installed')):(_tool+' not installed for this provider'));
    bits.push('credential dir: '+d.home);
    document.getElementById('provIdentityStatus').textContent=bits.join(' · ');
    renderProviderLogin(d.login||{});
  }).catch(function(){st.textContent='error';st.className='sc-pill'});
}
var _codexPollTimer=null;
function _provIdentityCopy(){
  var cg=(typeof _provVendorWord==='function' && _provVendorWord()==='ChatGPT');
  var t=document.getElementById('provIdentityTitle');
  if(t) t.textContent=cg?'ChatGPT sign-in':'Google sign-in';
  var h=document.getElementById('provIdentityHelp');
  if(h){
    h.innerHTML=cg
      ? 'This subscription\'s own ChatGPT account. Sign-in is stored in this provider\'s private credential directory (<code>codex-home</code>), so several ChatGPT subscriptions can coexist — each with its own account.'
      : 'This subscription\'s own account. Sign-in is stored in this provider\'s private credential directory, so several Gemini subscriptions can coexist — each with its own Google account and its own <code>agy</code> copy.';
  }
  var l=document.getElementById('provIdentityCodeLabel');
  // (no separate label element — the Gemini paste row keeps its own label)
  if(l) l.textContent='Authorization code';
}
function renderProviderLogin(login){
  var st=(login&&login.state)||'idle';
  var cg=(typeof _provVendorWord==='function' && _provVendorWord()==='ChatGPT');
  var show=(st==='pending'||st==='failed'||st==='submitting');
  document.getElementById('provIdentityUrlRow').style.display=show?'':'none';
  var devRow=document.getElementById('provIdentityDeviceCodeRow');
  var devCode=document.getElementById('provIdentityDeviceCode');
  if(cg){
    document.getElementById('provIdentityCodeRow').style.display='none';
    var hasCode=!!(login&&login.code);
    if(devRow) devRow.style.display=(show&&hasCode)?'':'none';
    if(devCode) devCode.textContent=(login&&login.code)||'';
  } else {
    if(devRow) devRow.style.display='none';
    document.getElementById('provIdentityCodeRow').style.display=show?'':'none';
  }
  var u=document.getElementById('provIdentityUrl');
  if(login&&login.url){u.href=login.url;u.textContent='Open '+_provVendorWord()+' sign-in ↗'}
  else if(show){u.href='#';u.textContent='no URL yet — try again'}
  var sup=document.getElementById('provIdentitySubmit');
  if(sup) sup.disabled=(st==='submitting');
  if(login&&login.detail) document.getElementById('provIdentityStatus').textContent=login.detail;
  else if(cg && st==='pending'){
    var _sb=document.getElementById('provIdentityStatus');
    if(_sb) _sb.textContent='Open the link above, enter the code shown here, then wait — this card refreshes itself.';
  }
  if(_codexPollTimer){clearTimeout(_codexPollTimer);_codexPollTimer=null}
  if(cg&&st==='pending'){
    _codexPollTimer=setTimeout(function(){refreshProviderIdentity()},3000);
  }
}
function providerIdentityStart(){
  var name=document.getElementById('provName').value.trim();
  if(!name){alert('Name the provider first (e.g. gemini-sub2)');return}
  if(!_editingProvider){alert('Save the provider once, then sign in — the sign-in is stored per provider');return}
  var btn=document.getElementById('provIdentityStart');
  // One button, two meanings, decided by the server's own answer: a provider
  // that is signed in offers sign-OUT. Rendering "Sign in with Google" on a row
  // that already holds a Google account made the operator think the sign-in had
  // been lost.
  if(btn && btn.getAttribute('data-mode')==='out'){
    if(!confirm('Sign out '+name+'?\n\nOnly this provider\'s credential is removed; other subscriptions keep theirs. Requests to it fail until you sign in again.')) return;
    var so=document.getElementById('provIdentityStatus');
    so.textContent='signing out…';
    api('POST','/api/providers/'+encodeURIComponent(name)+'/identity/signout',{}).then(function(d){
      if(d.error){so.textContent=d.error;return}
      so.textContent='signed out — sign in again to use this provider.';
      refreshProviderIdentity();
    });
    return;
  }
  var s=document.getElementById('provIdentityStatus');
  s.textContent='provisioning '+((_provVendorWord()==='ChatGPT')?'codex':'agy')+' for this provider and starting sign-in…';
  api('POST','/api/providers/'+encodeURIComponent(name)+'/identity/login',{}).then(function(d){
    if(d.error){s.textContent=d.error;return}
    renderProviderLogin(d);
    if(d.url){s.textContent=((_provVendorWord()==='ChatGPT')
      ? 'Open the link above, enter the code shown here, then wait — this card refreshes itself.'
      : 'Open the link above, sign in, then paste the code below.')}
  });
}
function providerIdentitySubmit(){
  var name=document.getElementById('provName').value.trim();
  var code=document.getElementById('provIdentityCode').value.trim();
  var s=document.getElementById('provIdentityStatus');
  if(!code){s.textContent='Paste the code (or the full redirect URL) first.';return}
  s.textContent='verifying…';
  api('POST','/api/providers/'+encodeURIComponent(name)+'/identity/code',{code:code}).then(function(d){
    if(d.ok){s.textContent='signed in — this provider now serves its own '+_provVendorWord()+' account.';document.getElementById('provIdentityCode').value='';refreshProviderIdentity()}
    else{s.textContent=d.error||'the code did not verify'}
  });
}
function providerIdentityCancel(){
  var name=document.getElementById('provName').value.trim();
  api('POST','/api/providers/'+encodeURIComponent(name)+'/identity/cancel',{}).then(function(){
    document.getElementById('provIdentityStatus').textContent='sign-in cancelled.';
    refreshProviderIdentity();
  });
}
